"""Read-only localhost viewer for the incrementally synced WeChat cache.

页面读的是 ``cache/``（由 ``sync.py`` 从微信源库增量同步出来的明文副本），
所以数据是活的：源库写一页，这里两秒内就能看到。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import zstandard
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

import ai
import globalcfg
import groupcfg
import models
import prompts as prompts_store
import refstore
import replyref
import store
import tags
from logging_setup import Logger, RequestLogger
from sync import CACHE, KEYS_PATH, Syncer, default_source
ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "frontend"
RUNTIME = ROOT / "runtime"
log = Logger(RUNTIME / "logs" / "server.log")
SHARD_NAME = re.compile(r"(?:biz_)?message_(?:0|[1-9][0-9]*)\.db")
MESSAGE_TABLE = re.compile(r"Msg_[0-9a-f]{32}")
PRIVATE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
ZSTD_MAGIC = bytes.fromhex("28b52ffd")
XML_REF = re.compile(r"&#(x[0-9a-fA-F]+|[0-9]+);")
XML_DECL = re.compile(r"<\?xml\s[^?]*\?>")
HEX32 = re.compile(r"[0-9a-f]{32}")
MESSAGE_COLUMNS = {"local_id", "sort_seq", "create_time", "local_type", "real_sender_id", "message_content"}

# 聊天列表保留哪些 contact.local_type：1=通讯录好友 2=未加入通讯录的群 5=企微好友
KEEP_KINDS = {1, 2, 5}

# 微信把这些标记成"联系人"，但其实是系统号/客服入口，不该出现在聊天列表
HIDDEN_USERS = {
    "weixin",                  # 微信团队
    "notifymessage",           # 服务通知
    "qqmail",                  # QQ邮箱提醒
    "newsapp",                 # 腾讯新闻
    "weixinguanhaozhushou",    # 微信公众平台
    "mphelper",                # 公众平台安全助手
    "cmb4008205555",           # 招商银行信用卡（通讯录里被标成 lt=1，但不是人）
    "@placeholder_foldgroup",  # 折叠群占位符（摘要会抄真实群，导致同一群显示两次）
    "brandservicesessionholder",
    "brandsessionholder",
    "brandservicebox@hardcode",
    "brandprivatemsg@hardcode",
    "@opencustomerservicemsg",
    "@blacklist", "@brandsessionholder", "@foldgroup",
}
# 注：filehelper（文件传输助手）按用户要求保留，故意不在名单里

BASE_LABELS = {3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情", 48: "位置", 50: "通话"}
APP_LABELS = {
    4: "链接", 5: "链接", 6: "文件", 8: "表情", 19: "聊天记录", 24: "笔记",
    33: "小程序", 51: "视频号", 53: "接龙", 57: "引用回复", 62: "拍一拍",
    2000: "转账", 2001: "红包",
}

V2_MAGIC = bytes.fromhex("070856320807")
V1_MAGIC = b"\x07\x08V1\x08\x07"
IMAGE_MAGICS = (
    ("jpg", b"\xff\xd8\xff\xe0"),   # JFIF
    ("jpg", b"\xff\xd8\xff\xe1"),   # Exif —— 手机拍的图几乎都是这个
    ("jpg", b"\xff\xd8\xff\xdb"),
    ("jpg", b"\xff\xd8\xff\xee"),   # Adobe
    ("png", b"\x89PNG"),
    ("gif", b"GIF87a"),
    ("gif", b"GIF89a"),
    ("wxgf", b"wxgf"),
)
_MISS = object()   # image 缓存的"未命中"哨兵（None 是合法值，表示确认不可用）

def _stamp_assets(page: str) -> str:
    """给 index.html 里的 css/js 加 ?v=<mtime> 版本号。

    没有版本号时浏览器会按 ETag/Last-Modified 缓存，改完前端刷新页面
    看到的还是旧代码，很容易被当成"改了没生效"。这里用文件修改时间做戳，
    文件一改 URL 就变，浏览器必然重新拉。
    """
    def repl(m):
        attr, name = m.group(1), m.group(2)
        try:
            ver = int((WEB / name).stat().st_mtime)
        except OSError:
            return m.group(0)
        return f'{attr}="{name}?v={ver}"'

    return re.sub(r'(href|src)="([\w.-]+\.(?:css|js))"', repl, page)


def _extra_sub(buf: bytes | None) -> str:
    """从 hardlink 的 extra_buffer（protobuf）里取子目录名。

    type=4 的记录把真实文件名摊平了（像 `18`、`4_2`），真正的目录藏在
    extra_buffer 的 field 1（string）里，例如 `d1d5929b23c4f4e3`。

    只做最小解析：按 varint 走，遇到 length-delimited 的 field 1 就返回。
    不引入 protobuf 依赖 —— 这里只需要一个字段，也不该为一个字段装包。
    """
    if not buf:
        return ""
    i, n = 0, len(buf)
    try:
        while i < n:
            tag = buf[i]
            i += 1
            fieldno, wire = tag >> 3, tag & 7
            if wire == 2:                       # length-delimited
                ln = buf[i]
                i += 1
                if ln >= 0x80:                  # 变长长度，极少见但处理一下
                    shift, val = 0, 0
                    i -= 1
                    while i < n:
                        b = buf[i]
                        i += 1
                        val |= (b & 0x7F) << shift
                        shift += 7
                        if not b & 0x80:
                            break
                    ln = val
                val = buf[i:i + ln]
                i += ln
                if fieldno == 1:
                    return val.decode("ascii", "ignore")
            elif wire == 0:                     # varint
                while i < n and buf[i] & 0x80:
                    i += 1
                i += 1
            elif wire == 5:                     # 32-bit
                i += 4
            elif wire == 1:                     # 64-bit
                i += 8
            else:
                break
    except (IndexError, ValueError):
        return ""
    return ""


IMAGE_MIME = {"jpg": "image/jpeg", "png": "image/png", "wxgf": "image/jpeg", "gif": "image/gif",
              "bmp": "image/bmp", "bmff": "image/avif"}

# ---------------------------------------------------------------- wxgf 转码
# 微信用 wxgf 容器装 HEVC 静态图（ffprobe 显示 hevc Main Still Picture）。
# 浏览器不支持，必须转 JPEG。ffmpeg 可以直接读这个容器。
WXGF_CACHE = CACHE / "_wxgf"
_FFMPEG = None
_FFMPEG_TRIED = False
_FFMPEG_LOCK = threading.Lock()


def find_ffmpeg() -> str | None:
    """找 ffmpeg.exe。PATH 里没有就扫常见的 winget / scoop 安装位置。"""
    global _FFMPEG, _FFMPEG_TRIED
    with _FFMPEG_LOCK:
        if _FFMPEG_TRIED:
            return _FFMPEG
        _FFMPEG_TRIED = True
        found = shutil.which("ffmpeg")
        if found:
            _FFMPEG = found
            return found
        import glob
        patterns = [
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*\ffmpeg*\bin\ffmpeg.exe"),
            os.path.expandvars(r"%USERPROFILE%\scoop\shims\ffmpeg.exe"),
            r"C:\ffmpeg\bin\ffmpeg.exe",
        ]
        for pat in patterns:
            hits = glob.glob(pat)
            if hits:
                _FFMPEG = hits[0]
                log(f"[img] wxgf 转码使用 ffmpeg: {_FFMPEG}")
                return _FFMPEG
        log.warn("[img] 未找到 ffmpeg，wxgf 图片将无法显示（装 ffmpeg 即可自动启用）")
        return None


def wxgf_to_jpeg(blob: bytes, cache_key: str = "") -> bytes | None:
    """wxgf → JPEG。结果落盘缓存，同一张图只转一次。

    ffmpeg 对 HEVC 静态图只出 1 帧，所以固定 -frames:v 1。
    转码失败返回 None，调用方跳过这张（不抛异常，不影响其他图）。
    """
    if cache_key:
        cached = WXGF_CACHE / (cache_key + ".jpg")
        if cached.exists() and cached.stat().st_size > 0:
            try:
                return cached.read_bytes()
            except OSError:
                pass
    exe = find_ffmpeg()
    if not exe:
        return None
    tmp_in = tmp_out = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".wxgf", delete=False) as fi:
            fi.write(blob)
            tmp_in = fi.name
        tmp_out = tmp_in + ".jpg"
        proc = subprocess.run(
            [exe, "-hide_banner", "-loglevel", "error", "-y",
             "-i", tmp_in, "-frames:v", "1", "-q:v", "3", tmp_out],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0:
            return None
        with open(tmp_out, "rb") as f:
            data = f.read()
        if not data.startswith(b"\xff\xd8\xff"):
            return None
        if cache_key:
            try:
                WXGF_CACHE.mkdir(parents=True, exist_ok=True)
                (WXGF_CACHE / (cache_key + ".jpg")).write_bytes(data)
            except OSError:
                pass
        return data
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        for p in (tmp_in, tmp_out):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


class SnapshotError(RuntimeError):
    pass


# ---------------------------------------------------------------- 文本与 XML
def unpack_text(value) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, bytes):
        return ""
    try:
        if value.startswith(ZSTD_MAGIC):
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(value)) as stream:
                value = stream.read()
        return value.decode("utf-8")
    except (UnicodeError, zstandard.ZstdError):
        return ""


def strip_sender_prefix(text: str, session: str, sender: str | None, account: str) -> str:
    """群聊里他人消息会带 `wxid:\\r\\n` 前缀；实测也有 `wxid: ` 单空格的写法。"""
    if not (text and session.endswith("@chatroom") and sender and sender != account):
        return text
    for suffix in (":\r\n", ":\n", ": "):
        prefix = sender + suffix
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def xml_root(text: str):
    text = (text or "").strip("\x00 \t\r\n")
    if not text:
        return None
    if not text.startswith("<"):
        cut = text.find("<")
        if cut < 0:
            return None
        text = text[cut:]
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        def legal_ref(match):
            token = match[1]
            if len(token) > 10:
                return "\ufffd"
            n = int(token[1:], 16) if token.startswith("x") else int(token)
            valid = n in (9, 10, 13) or 32 <= n <= 0xD7FF or 0xE000 <= n <= 0xFFFD or 0x10000 <= n <= 0x10FFFF
            return match[0] if valid else "\ufffd"

        repaired = XML_REF.sub(legal_ref, XML_DECL.sub("", text))
        if repaired != text:
            try:
                return ET.fromstring(repaired)
            except ET.ParseError:
                pass
        return None


def system_text(text: str) -> str:
    """把系统消息的 XML 变成人能读的一行。

    要处理几种不同结构，之前只认 revokemsg/replacemsg，遇到
    sysmsgtemplate（入群邀请、群公告、拍一拍等）就露馅了：
    原样把 XML 吐给前端 —— 而且因为群聊里这类内容常带
    `12345678@chatroom:\\n` 前缀，开头不是 '<'，会直接走第一个 return。

    sysmsgtemplate 的结构是：template 里一段带 $占位符$ 的文本，
    link_list 里给出每个占位符对应的成员（nickname）。把它们填回去即可。
    """
    raw = (text or "").strip()
    if not raw:
        return "[系统消息]"

    # 去掉群聊前缀（形如 `12345678@chatroom:` 或 `<wxid>:`），后面才是 XML
    body = raw
    if not body.lstrip().startswith("<"):
        nl = body.find("\n")
        head, rest = (body[:nl], body[nl + 1:]) if nl != -1 else ("", body)
        if rest.lstrip().startswith("<"):
            body = rest
        elif head.strip():
            # 前缀后面没有 XML，说明这条本来就是纯文本系统消息
            return raw

    if not body.lstrip().startswith("<"):
        return raw

    root = xml_root(body)
    if root is None:
        # 解不出 XML 又确实不是纯文本，退回纯文本而不是把 XML 抛给用户
        plain = raw
        if plain.lstrip().startswith("<"):
            return "[系统消息]"
        return plain

    # 撤回消息
    reason = root.findtext("revokemsg/replacemsg") or root.findtext("replacemsg")
    if reason:
        return reason

    # 模板型系统消息（入群邀请、群公告、拍一拍…）
    tmpl_node = root.find(".//template")
    if tmpl_node is not None:
        tmpl = (tmpl_node.text or "").strip()
        if tmpl:
            return _fill_template(root, tmpl)

    # 其他：优先用 plain，其次给出兜底
    plain = root.findtext(".//plain") or ""
    plain = plain.strip()
    if plain:
        return plain
    return "[系统消息]"


def _fill_template(root, tmpl: str) -> str:
    """把 template 里的 $name$ 占位符替换成 link_list 中对应的昵称。

    同一占位符对应多个成员时用 separator（微信默认是「、」）连接。
    """
    sep = root.findtext(".//separator") or "、"
    mapping: dict[str, str] = {}
    for link in root.iter("link"):
        key = link.get("name") or ""
        if not key:
            continue
        names: list[str] = []
        for member in link.iter("member"):
            nick = (member.findtext("nickname") or "").strip()
            if nick and nick not in names:
                names.append(nick)
        if names:
            mapping[key] = sep.join(names)

    out = tmpl
    for key, val in mapping.items():
        out = out.replace(f"${key}$", val)
    # 清掉没被替换的占位符（例如 $history$、$others$ 这类可缺省的）
    out = re.sub(r"\$[A-Za-z0-9_]+\$", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    return out or "[系统消息]"


def quoted_text(refer) -> str:
    text = refer.findtext("content") or ""
    author = refer.findtext("chatusr")
    if author and text.startswith(author + ":"):
        candidate = text[len(author) + 1:].lstrip()
        if candidate.startswith(("<?xml", "<msg", "<appmsg")):
            text = candidate
    if text.lstrip().startswith(("<?xml", "<msg", "<appmsg")):
        root = xml_root(text)
        if root is None:
            return "[引用消息]"
        appmsg = root if root.tag == "appmsg" else root.find("appmsg")
        if appmsg is not None:
            return appmsg.findtext("title") or "[引用卡片]"
        for tag, label in (("img", "图片"), ("emoji", "表情"), ("videomsg", "视频"), ("voicemsg", "语音")):
            if root.tag == tag or root.find(tag) is not None:
                return f"[{label}]"
        return "[引用消息]"
    return text


def _attr(node, name, default=""):
    if node is None:
        return default
    return node.get(name) or default


def _int(node, name, default=0):
    try:
        return int(_attr(node, name, "") or default)
    except (TypeError, ValueError):
        return default


def message_body(local_type: int, text: str) -> dict:
    """把一条消息解析成前端可直接渲染的结构；拿不到的都退化成文字。"""
    base = (local_type or 0) & 0xFFFFFFFF
    subtype = (local_type or 0) >> 32

    if base == 1:
        return {"kind": "text", "text": text or "[文本不可读]"}
    if base in (10000, 10002):
        return {"kind": "system", "text": system_text(text)}
    if base == 3:
        root = xml_root(text)
        img = None if root is None else (root if root.tag == "img" else root.find("img"))
        md5 = _attr(img, "md5")
        if not HEX32.fullmatch(md5 or ""):
            return {"kind": "system", "text": "[图片]"}
        return {"kind": "image", "text": "[图片]", "media": {
            "md5": md5,
            "w": _int(img, "cdnthumbwidth") or 200,
            "h": _int(img, "cdnthumbheight") or 150,
            "size": _int(img, "length") or _int(img, "hevc_mid_size"),
        }}
    if base == 34:
        root = xml_root(text)
        voice = None if root is None else (root if root.tag == "voicemsg" else root.find("voicemsg"))
        ms = _int(voice, "voicelength") or _int(voice, "length")
        return {"kind": "voice", "text": "[语音]", "media": {"duration": max(1, round(ms / 1000)) if ms else 0}}
    if base == 43:
        root = xml_root(text)
        video = None if root is None else (root if root.tag == "videomsg" else root.find("videomsg"))
        md5 = _attr(video, "md5")
        return {"kind": "video", "text": "[视频]", "media": {
            "md5": md5 if HEX32.fullmatch(md5 or "") else "",
            "duration": _int(video, "playlength"),
            "w": _int(video, "cdnthumbwidth") or 220,
            "h": _int(video, "cdnthumbheight") or 150,
            "size": _int(video, "length"),
        }}
    if base == 47:
        root = xml_root(text)
        emoji = None if root is None else (root if root.tag == "emoji" else root.find("emoji"))
        md5 = _attr(emoji, "md5")
        return {"kind": "emoticon", "text": "[表情]", "media": {
            "md5": md5 if HEX32.fullmatch(md5 or "") else "",
            "size": _int(emoji, "len"),
        }}
    if base == 48:
        root = xml_root(text)
        loc = None if root is None else (root if root.tag == "location" else root.find("location"))
        label = _attr(loc, "label") or _attr(loc, "poiname")
        return {"kind": "location", "text": label or "[位置]", "media": {
            "x": _attr(loc, "x"), "y": _attr(loc, "y"), "label": label,
            "poi": _attr(loc, "poiname"), "city": _attr(loc, "cityname"),
        }}
    if base == 42:
        root = xml_root(text)
        card = None if root is None else (root if root.tag == "msg" else root.find("msg"))
        name = _attr(card, "nickname") or _attr(card, "displayname")
        return {"kind": "card", "text": name or "[名片]", "media": {
            "nickname": name, "username": _attr(card, "username"),
            "avatar": _attr(card, "smallheadimgurl"),
        }}
    if base == 50:
        return {"kind": "call", "text": text or "[通话]"}
    if base != 49:
        return {"kind": "text", "text": f"[{BASE_LABELS.get(base, '未识别消息')}]"}

    # ---------------- appmsg ----------------
    root = xml_root(text)
    appmsg = None if root is None else (root if root.tag == "appmsg" else root.find("appmsg"))
    title = (appmsg.findtext("title") or "").strip() if appmsg is not None else ""
    if subtype == 57 and appmsg is not None:
        refer = appmsg.find("refermsg")
        if refer is not None:
            return {"kind": "quote", "text": title or "[引用回复]",
                    "quote": {"author": refer.findtext("displayname") or "", "text": quoted_text(refer)}}
    if appmsg is None:
        return {"kind": "text", "text": f"[{APP_LABELS.get(subtype, '卡片')}] {title}".rstrip()}

    if subtype in (4, 5):
        thumb = (appmsg.findtext("thumburl") or "").strip()
        return {"kind": "link", "text": f"[链接] {title}".strip(), "media": {
            "title": title, "desc": (appmsg.findtext("des") or "").strip(),
            "url": (appmsg.findtext("url") or "").strip(),
            "source": (appmsg.findtext("sourcedisplayname") or "").strip(),
            "thumb": thumb,
        }}
    if subtype == 6:
        attach = appmsg.find("appattach")
        size = _int(attach.find("totallen") if attach is not None else None, "totallen")
        ext = _attr(attach.find("fileext") if attach is not None else None, "fileext")
        ext = (attach.findtext("fileext") if attach is not None else "") or ext
        total = 0
        if attach is not None:
            try:
                total = int(attach.findtext("totallen") or 0)
            except ValueError:
                total = 0
        return {"kind": "file", "text": f"[文件] {title}".strip(), "media": {
            "filename": title, "size": total or size, "ext": (ext or Path(title).suffix.lstrip(".")).lower(),
            "month": None,
        }}
    if subtype == 8:
        attach = appmsg.find("appattach")
        md5 = ""
        if attach is not None:
            md5 = (attach.findtext("emoticonmd5") or "").strip()
            if not HEX32.fullmatch(md5 or ""):
                aid = attach.findtext("attachid") or ""
                tail = aid.rsplit(":", 1)[-1].strip()
                md5 = tail if HEX32.fullmatch(tail or "") else ""
        return {"kind": "emoticon", "text": "[表情]", "media": {"md5": md5, "size": 0}}
    if subtype == 19:
        record = appmsg.find("recorditem")
        count = 0
        if record is not None and record.text:
            inner = xml_root(record.text.lstrip("\ufeff").strip())
            if inner is not None:
                node = inner.find("datalist")
                if node is not None:
                    try:
                        count = int(node.get("count") or 0)
                    except ValueError:
                        count = 0
        return {"kind": "chathistory", "text": f"[聊天记录] {title}".strip(),
                "media": {"title": title, "count": count,
                          "preview": (appmsg.findtext("des") or "").strip()[:200]}}
    if subtype == 33:
        info = appmsg.find("weappinfo")
        return {"kind": "miniprogram", "text": f"[小程序] {title}".strip(), "media": {
            "title": title, "app": (appmsg.findtext("sourcedisplayname") or "").strip()
            or _attr(info, "appname") or "小程序",
            "url": (appmsg.findtext("url") or "").strip(),
            "icon": _attr(info, "weappiconurl"),
        }}
    if subtype == 51:
        return {"kind": "channels", "text": f"[视频号] {title}".strip(), "media": {
            "title": title, "desc": (appmsg.findtext("des") or "").strip(),
            "thumb": (appmsg.findtext("thumburl") or "").strip(),
        }}
    if subtype == 24:
        return {"kind": "note", "text": f"[笔记] {title}".strip(), "media": {"title": title}}
    if subtype == 53:
        return {"kind": "solitaire", "text": f"[接龙] {title}".strip(), "media": {"title": title}}
    if subtype in (2000, 2001):
        label = "转账" if subtype == 2000 else "红包"
        return {"kind": "pay", "text": f"[{label}] {title}".strip() if title else f"[{label}]",
                "media": {"pay": label, "title": title}}
    if subtype == 62:
        return {"kind": "system", "text": f"[拍一拍] {title}".rstrip() if title else "[拍一拍]"}
    return {"kind": "text", "text": f"[{APP_LABELS.get(subtype, '卡片')}] {title}".rstrip()}


# ---------------------------------------------------------------- 图片解密
class ImageDecoder:
    """V2 / V1 / 纯 XOR / 明文 四种 .dat，统一解出图片字节。"""

    def __init__(self, aes_key: str, xor_key: int | None = None):
        # AES 密钥缺失时，V2 显示占位，V1 / XOR / 明文仍可解码。
        key = (aes_key or "").encode("ascii")[:16]
        self.ecb = AES.new(key, AES.MODE_ECB) if len(key) == 16 else None
        self.xor_key = 0x52 if xor_key is None else xor_key  # 兼容未记录 XOR 值的旧配置

    def decode(self, data: bytes, xor_hint: int | None = None) -> tuple[str, bytes]:
        if data[:6] == V2_MAGIC:
            kind, blob = self._v2(data)
        elif data[:7] == V1_MAGIC:
            kind, blob = self._v1(data)
        else:
            kind, blob = self._legacy(data, xor_hint)
        if blob[:4] == b"wxgf":
            return "wxgf", blob
        return kind, blob

    @staticmethod
    def _guess(blob: bytes) -> str:
        """按完整魔数判断格式。

        原来写的是 `blob.startswith(magic[:4])`——把魔数砍成 4 字节再比。
        于是 jpg 的 `\\xff\\xd8\\xff\\xe0` 变成 `\\xff\\xd8\\xff\\xe0`（够用），
        但 Exif JPEG 是 `\\xff\\xd8\\xff\\xe1`，第 4 字节不同，就判成 bin 了。
        实测「蜗牛和朋友们」里 429KB 的大图全部因此解码失败。
        """
        for name, magic in IMAGE_MAGICS:
            if blob.startswith(magic):
                return name
        # 只要前 3 字节是 SOI 就是 JPEG，不管后面是哪个 APPn 段
        if blob[:3] == b"\xff\xd8\xff":
            return "jpg"
        if blob[:2] == b"BM":
            return "bmp"
        if blob[4:8] == b"ftyp":
            return "bmff"
        if blob[:6] in (b"GIF87a", b"GIF89a"):
            return "gif"
        return "bin"

    def _v2(self, data: bytes) -> tuple[str, bytes]:
        if self.ecb is None:
            return "bin", data          # 没有图片密钥：当作解不开，调用方会跳过
        n, x = struct.unpack_from("<II", data, 6)
        end = 15 + 16 * (n // 16 + 1)
        head = unpad(self.ecb.decrypt(data[15:end]), 16)
        cut = len(data) - x
        tail = bytes(b ^ self.xor_key for b in data[cut:]) if x else b""
        return self._guess(head), head + data[end:cut] + tail

    def _v1(self, data: bytes) -> tuple[str, bytes]:
        key = b"cfcd208495d565ef"
        n, x = struct.unpack_from("<II", data, 7)
        end = 11 + 16 * (n // 16 + 1)
        cipher = AES.new(key, AES.MODE_ECB)
        head = unpad(cipher.decrypt(data[11:end]), 16)
        cut = len(data) - x
        tail = bytes(b ^ self.xor_key for b in data[cut:]) if x else b""
        return self._guess(head), head + data[end:cut] + tail

    def _legacy(self, data: bytes, hint: int | None) -> tuple[str, bytes]:
        if data[:3] == b"\xff\xd8\xff" or data[:4] == b"\x89PNG" or data[:4] == b"wxgf":
            return self._guess(data), data
        keys = [hint] if hint is not None else []
        keys += [self.xor_key]
        for key in keys:
            if key is None:
                continue
            head = bytes(b ^ key for b in data[:4])
            for name, magic in IMAGE_MAGICS:
                if head.startswith(magic[:4]):
                    return name, bytes(b ^ key for b in data)
        return "bin", data


# ---------------------------------------------------------------- 数据模型
@dataclass
class Shard:
    name: str
    path: Path
    tables: set[str]
    senders: dict[int, str]


@dataclass(frozen=True)
class Position:
    sort_seq: int | None
    shard: str
    local_id: int

    def order(self):
        return (self.sort_seq is not None, self.sort_seq or 0, self.shard, self.local_id)

    def encode(self, session: str) -> str:
        value = json.dumps([1, session, self.sort_seq, self.shard, self.local_id], separators=(",", ":"))
        return base64.urlsafe_b64encode(value.encode()).rstrip(b"=").decode("ascii")

    @classmethod
    def decode(cls, token: str, session: str, shards: set[str]) -> "Position":
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise ValueError
            raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            version, sid, sort_seq, shard, local_id = json.loads(raw)
            i64 = lambda v: type(v) is int and -(1 << 63) <= v < (1 << 63)  # noqa: E731
            if (type(version) is not int or version != 1 or sid != session
                    or not isinstance(shard, str) or shard not in shards
                    or (sort_seq is not None and not i64(sort_seq)) or not i64(local_id)):
                raise ValueError
        except (ValueError, TypeError, RecursionError, binascii.Error):
            raise HTTPException(400, "分页游标无效，请重新打开会话") from None
        return cls(sort_seq, shard, local_id)

    def before_sql(self, shard: str) -> tuple[str, tuple]:
        if self.sort_seq is None:
            if shard > self.shard:
                return " WHERE 0", ()
            if shard == self.shard:
                return " WHERE sort_seq IS NULL AND local_id < ?", (self.local_id,)
            return " WHERE sort_seq IS NULL", ()
        if shard == self.shard:
            return (" WHERE sort_seq IS NULL OR sort_seq < ? OR (sort_seq = ? AND local_id < ?)",
                    (self.sort_seq, self.sort_seq, self.local_id))
        cmp = "<=" if shard < self.shard else "<"
        return f" WHERE sort_seq IS NULL OR sort_seq {cmp} ?", (self.sort_seq,)


def table_for(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8"), usedforsecurity=False).hexdigest()


def read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while i < len(buf):
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
    return value, i


def parse_room_aliases(blob: bytes) -> dict[str, str]:
    """chat_room.ext_buffer 的 protobuf：重复 {1: wxid, 2: 群昵称, 3: varint}。"""
    out: dict[str, str] = {}
    if not blob:
        return out
    i = 0
    while i < len(blob):
        tag, i = read_varint(blob, i)
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            size, i = read_varint(blob, i)
            chunk, i = blob[i:i + size], i + size
            if field == 1:
                j = 0
                user = name = ""
                while j < len(chunk):
                    sub, j = read_varint(chunk, j)
                    f, w = sub >> 3, sub & 7
                    if w == 2:
                        n, j = read_varint(chunk, j)
                        val = chunk[j:j + n].decode("utf-8", "ignore")
                        j += n
                        if f == 1:
                            user = val
                        elif f == 2:
                            name = val
                    elif w == 0:
                        _, j = read_varint(chunk, j)
                    else:
                        break
                if user and name:
                    out[user] = name
        elif wire == 0:
            _, i = read_varint(blob, i)
        else:
            break
    return out


class Viewer:
    """一次 reload 重建一份不可变快照，请求只读。

    所有读缓存的 SQL 都必须持有 `syncer.lock`：缓存文件是被逐页改写的，
    不持锁就会读到"半个事务"（两页提交只落了第一页）。`immutable=1` 不能去掉——
    实测 `mode=ro` 会在缓存目录里自己创建 `-wal`/`-shm` 并开始读它们，
    等于凭空多出一层 WAL；`immutable=1` 才是真正的纯读。
    """

    def __init__(self, cache: Path, source: Path, keys: dict, logger=print, lock=None):
        self.cache = Path(cache)
        self.source = Path(source)
        self.keys = keys
        self.log = logger
        # None 时退化成空锁：单独跑 Viewer（如测试、脚本）不需要外部同步器
        self.lock = lock if lock is not None else threading.RLock()
        self.att = self.source.parent / "msg"
        self.decode = ImageDecoder(keys.get("image_aes_key", ""), keys.get("image_xor_key"))
        self.ready = False
        self.error = ""
        self.synced_at = 0.0
        self.sessions: dict[str, dict] = {}
        self.session_tables: dict[str, str] = {}
        self.shards: dict[str, list[Shard]] = defaultdict(list)
        self.account = ""
        self.self_name = ""
        self.names: dict[str, str] = {}
        self.member_names: dict[tuple[str, str], str] = {}
        self.member_count: dict[str, int] = {}
        self.kinds: dict[str, int] = {}          # username -> contact.local_type
        self.images: dict[str, list[tuple[str, str, str, str]]] = {}
        self.videos: dict[str, str] = {}
        self._sig: dict[str, tuple] = {}
        self._contact_sig: tuple = ()
        self._hardlink_sig: tuple = ()
        self._image_mtime: dict[str, float] = {}
        # 图片解码结果缓存：(md5, thumb) -> (mime, blob) 或 None（确认不可用）。
        # 同一张图在页面上可能出现好几次，浏览器会各发一次请求；不缓存的话
        # 每次都要遍历磁盘路径 + 解密 + 转码。None 也要缓存，否则"不在本地"
        # 的图每次都会被重新扫一遍盘。
        self._img_cache: dict[tuple[str, bool], tuple[str, bytes] | None] = {}
        self.avatar_users: set[str] = set()
        self._avatar_sig: tuple = ()

    # ---------- 快照重建 ----------
    def reload(self) -> None:
        """整段持锁：请求线程读到的要么是旧快照、要么是新快照，不会看到中间态。

        原来是先 `self.shards = tables` 再清空 `session_tables` 重建，中间有个窗口
        里 session_tables 是空的，同一个会话会查成 0 条（"假空会话"），实测 2 → 0 → 2。
        实测 reload 耗时 51~281ms，占 2s 周期的 2.5%，串行化代价可接受。
        """
        with self.lock:
            self._reload()

    def _reload(self) -> None:
        # 每轮同步后清图片缓存：微信可能刚把某张图下载到本地，
        # 之前缓存的 None（不可用）会一直挡着不让它显示。
        self._img_cache.clear()
        shards = self._load_shards()
        tables: dict[str, list[Shard]] = defaultdict(list)
        source_names: dict[str, str] = {}
        accounts: set[str] = set()
        for shard in shards:
            accounts.update(shard.senders.values())
            for table in shard.tables:
                tables[table].append(shard)
            for username in shard.senders.values():
                table = table_for(username)
                if table in shard.tables:
                    source_names[table] = username
        if not tables:
            raise SnapshotError("缓存目录没有发现消息表，请先运行 sync.py")

        self._load_contacts()
        self.account = self._account()
        self.self_name = self.names.get(self.account, "我")
        self._load_sessions()
        self._load_media_index()
        self._load_avatars()

        # 先把新快照在局部建完，最后一次性发布，避免"shards 已换、session_tables 还空"的窗口
        new_session_tables: dict[str, str] = {}
        for session, item in self.sessions.items():
            table = table_for(session)
            if table in tables:
                new_session_tables[session] = table
                item["_table"] = table
        represented = set(new_session_tables.values())
        for table in tables.keys() - represented:
            username = source_names.get(table, "chat_" + table[4:])
            latest, _ = self._rows_for(table, None, 1, shards=tables)
            seq, text = 0, ""
            if latest:
                position, row, shard = latest[0]
                got = self._message_item(username, table, position, row, shard)
                seq, text = got["seq"], got.get("text", "")
            item = self._session_item(username, None, 0, seq, text, 0, "", 0)
            item["_table"] = table
            self.sessions[username] = item
            new_session_tables[username] = table
        self.shards = tables
        self.session_tables = new_session_tables
        self.ready = True
        self.synced_at = time.time()

    def _load_shards(self) -> list[Shard]:
        out: list[Shard] = []
        for path in sorted((self.cache / "message").glob("*.db")):
            if not SHARD_NAME.fullmatch(path.name):
                continue
            sig = (path.stat().st_mtime_ns, path.stat().st_size)
            cached = self._sig.get(path.name)
            if cached and cached[0] == sig:
                out.append(cached[1])
                continue
            with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
                db.row_factory = sqlite3.Row
                with self.lock:
                    tables = {name for (name,) in db.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'Msg_*'")
                        if MESSAGE_TABLE.fullmatch(name)}
                    senders = {row[0]: row[1] for row in db.execute("SELECT rowid,user_name FROM Name2Id") if row[1]} \
                        if tables else {}
            shard = Shard(path.name, path, tables, senders)
            self._sig[path.name] = (sig, shard)
            out.append(shard)
        return out

    def _account(self) -> str:
        """账号目录名 `wxid_xxx_cd05` 里就带着 wxid，不用猜。"""
        match = re.search(r"(wxid_[A-Za-z0-9_-]+)_[0-9a-f]{4}", str(self.source))
        if match:
            return match.group(1)
        saved = self.keys.get("_account")
        if saved:
            return saved
        raise SnapshotError("无法确认本机账号，请在 keys.json 里补 _account")

    def _load_contacts(self) -> None:
        path = self.cache / "contact" / "contact.db"
        if not path.exists():
            return
        sig = (path.stat().st_mtime_ns, path.stat().st_size)
        if sig == self._contact_sig:
            return
        self._contact_sig = sig
        names: dict[str, str] = {}
        ids: dict[int, str] = {}
        rooms: dict[int, tuple[str, bytes]] = {}
        member: dict[str, int] = defaultdict(int)
        aliases: dict[tuple[str, str], str] = {}
        kinds: dict[str, int] = {}
        with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
            with self.lock:
                for cid, username, remark, nick, ltype in db.execute(
                        "SELECT id,username,remark,nick_name,local_type FROM contact"):
                    if not username:
                        continue
                    ids[cid] = username
                    kinds[username] = ltype
                    label = (remark or nick or "").strip()
                    if label:
                        names[username] = label
                for rid, username, blob in db.execute("SELECT id,username,ext_buffer FROM chat_room"):
                    if username:
                        rooms[rid] = (username, blob)
                for room_id, member_id in db.execute("SELECT room_id,member_id FROM chatroom_member"):
                    room = rooms.get(room_id)
                    if room:
                        member[room[0]] += 1
                for username, blob in ((name, blob) for name, blob in rooms.values()):
                    for user, alias in parse_room_aliases(blob).items():
                        if alias:
                            aliases[(username, user)] = alias
        self.names = names
        self.member_count = dict(member)
        self.member_names = {k: v for k, v in aliases.items() if v}
        self.kinds = kinds

    def _load_sessions(self) -> None:
        path = self.cache / "session" / "session.db"
        sessions: dict[str, dict] = {}
        if path.exists():
            with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
                db.row_factory = sqlite3.Row
                with self.lock:
                    # 草稿要从 SessionDraft 表读，不能用 SessionTable.draft。
                    # 后者是旧版本遗留的冗余字段，微信现在既不维护也不清理：
                    # 实测 13 条"草稿"全是残留（有一条只是一个顿号'、'），
                    # 而真正的 SessionDraft 表是 0 行 —— 用户根本没有草稿。
                    # 读废弃字段的结果就是把脏数据当草稿显示，界面上出现
                    # "[草稿] [图片]"这种假信息。
                    drafts: dict[str, str] = {}
                    try:
                        for drow in db.execute(
                                "SELECT username,draft_data FROM SessionDraft "
                                "WHERE draft_data IS NOT NULL"):
                            raw = unpack_text(drow["draft_data"])
                            if raw:
                                drafts[drow["username"]] = raw
                    except sqlite3.Error:
                        pass    # 老版本没有这张表，当作无草稿

                    for row in db.execute(
                            "SELECT username,unread_count,summary,last_timestamp,sort_timestamp,"
                            "last_sender_display_name,last_msg_type,last_msg_sub_type FROM SessionTable"):
                        if not row["username"]:
                            continue
                        u = row["username"]
                        sessions[u] = self._session_item(
                            u, row["summary"], row["unread_count"] or 0,
                            (row["last_timestamp"] or 0) * 1000,
                            row["summary"] or "", row["sort_timestamp"] or 0,
                            drafts.get(u, ""), row["last_sender_display_name"] or "")
        self.sessions = sessions

    def _session_item(self, username, summary, unread, last_ms, last_text, sort_ts, draft, sender):
        kind = ("self" if username == self.account else "room" if username.endswith("@chatroom")
                else "official" if username.startswith(("gh_", "brandsessionholder")) else "c2c")
        name = self.names.get(username) or ""
        if not name:
            if username.endswith("@chatroom"):
                name = "群聊 " + username.split("@")[0][-6:]
            elif username in ("brandsessionholder",):
                name = "公众号消息"
            else:
                name = username
        preview = last_text or summary or ""
        if kind == "room" and sender and not preview.startswith(sender + ": "):
            preview = f"{sender}: {preview}" if preview else sender
        if draft:
            preview = "[草稿] " + draft
        return {
            "id": username, "name": name, "type": kind,
            "members": self.member_count.get(username, 0),
            "pinned": bool(sort_ts and last_ms and sort_ts * 1000 - last_ms > 60_000),
            "muted": False, "unread": unread, "lastTime": last_ms,
            "lastText": preview, "draft": draft, "hasAvatar": username in self.avatar_users,
            "_table": None,
            "_sort": (sort_ts or 0) if sort_ts else (last_ms // 1000 if last_ms else 0),
        }

    def session_list(self, include_all: bool = False) -> list[dict]:
        items = sorted(self.sessions.values(), key=lambda q: (-q["_sort"], q["id"]))
        if not include_all:
            items = [s for s in items if self._keep_session(s["id"])]
        return [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]

    def _keep_session(self, username: str) -> bool:
        """聊天列表只留"群 + 通讯录里的真人"。

        `contact.local_type` 是微信自己的关系分类（已用 chatroom_member 交叉验证）：
          0 未知/历史残留   1 通讯录好友   2 未加入通讯录的群   3 群中的陌生人
          4 旧公众号        5 企微好友     6 群里遇到的陌生企微  7 客服号

        只保留 1/2/5：
          - 1 里混着手动关注的公众号（gh_ 开头，159 个），要单独剔掉
          - 3 有 21049 条、62% 是群成员，是"群里见过但没加好友"的人，不进列表
        注意不能靠"在不在通讯录"判断群——微信的"群聊"计数只算手动保存的群，
        照那个筛会把 226 个正常群删掉 225 个。
        """
        if username in HIDDEN_USERS:
            return False
        if username.startswith("gh_"):
            return False
        return self.kinds.get(username) in KEEP_KINDS

    # ---------- 媒体索引 ----------
    def _load_media_index(self) -> None:
        path = self.cache / "hardlink" / "hardlink.db"
        if not path.exists():
            return
        sig = (path.stat().st_mtime_ns, path.stat().st_size)
        if sig == self._hardlink_sig:
            return
        self._hardlink_sig = sig
        images: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
        videos: dict[str, str] = {}
        with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
            with self.lock:
                months = {rowid: name for rowid, name in db.execute("SELECT rowid,username FROM dir2id")}
                for md5, fname, d1, d2, ty, extra in db.execute(
                        "SELECT md5,file_name,dir1,dir2,type,extra_buffer "
                        "FROM image_hardlink_info_v4 WHERE md5 IS NOT NULL"):
                    chat, month = months.get(d1), months.get(d2)
                    if not (md5 and fname and chat and month):
                        continue
                    # type=4（微信 4.0.3+ 的新存储）比老格式多一层目录：
                    #   {chat}/{月份}/Rec/{extra_buffer 里的 sub}/Img/{file_name}
                    # 老格式是 {chat}/{月份}/Img/{file_name}。
                    # 不看 type 的话，这 1507 条会全部解析成不存在的路径 ——
                    # 实测文件确实在 Rec/ 下面，同在 Img/ 找不到。
                    sub = _extra_sub(extra) if ty == 4 else ""
                    images[md5].append((chat, month, fname, sub))
                for md5, fname in db.execute("SELECT md5,file_name FROM video_hardlink_info_v4 WHERE md5 IS NOT NULL"):
                    if md5 and fname:
                        videos[md5] = fname
        self.images, self.videos = dict(images), videos

    def _load_avatars(self) -> None:
        path = self.cache / "head_image" / "head_image.db"
        if not path.exists():
            return
        sig = (path.stat().st_mtime_ns, path.stat().st_size)
        if sig == self._avatar_sig:
            return
        self._avatar_sig = sig
        with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
            with self.lock:
                self.avatar_users = {u for (u,) in db.execute("SELECT username FROM head_image") if u}

    # ---------- 消息 ----------
    def _rows_for(self, table: str, before: Position | None, limit: int, shards=None,
                  since: int | None = None, until: int | None = None):
        rows = []
        total = 0
        # 整段持锁：一次读就是一个事务边界，不能读到"两页提交只落了第一页"的中间态；
        # 也不能让分片之间落在不同的同步点上（会串出重复或缺口）。
        # reload 期间 self.shards 还是旧快照，所以要能显式传入新分片表。
        with self.lock:
            for shard in (self.shards if shards is None else shards).get(table, ()):
                clause, params = before.before_sql(shard.name) if before else ("", ())
                if since is not None:
                    clause = (clause + " AND " if clause else " WHERE ") + "create_time >= ?"
                    params = (*params, since)
                if until is not None:
                    clause = (clause + " AND " if clause else " WHERE ") + "create_time <= ?"
                    params = (*params, until)
                with closing(sqlite3.connect(f"file:{shard.path}?mode=ro&immutable=1", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    total += db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                    sql = (f'SELECT local_id,sort_seq,create_time,local_type,real_sender_id,message_content '
                           f'FROM "{table}"{clause} ORDER BY sort_seq DESC, local_id DESC LIMIT ?')
                    rows.extend((Position(row["sort_seq"], shard.name, row["local_id"]), row, shard)
                                for row in db.execute(sql, (*params, limit)))
        rows.sort(key=lambda item: item[0].order(), reverse=True)
        return rows[:limit], total

    def select_range(self, session: str, since: int | None, until: int | None,
                     cap: int = 20000) -> dict:
        """按时间范围挑出可被"总结"的消息，只回 id，不回正文。

        为什么单独做接口：页面上只加载了最近 30 条，前端拿内存里的消息
        去筛"今日"必然漏掉绝大部分（实测某群 27579 条，只加载 30 条）。
        这里直接在库里按 create_time 过滤，一次把该范围的 id 全取回来。

        只回 id 是为了省流量：正文已经通过 /api/messages 分页展示，
        选中只需要 id 集合。系统消息和纯非文本消息也要排除，
        否则"选 200 条"里一半是撤回提示。
        """
        table = self.session_tables.get(session)
        if table is None:
            if session in self.sessions:
                return {"ids": [], "count": 0, "capped": False}
            raise HTTPException(404, "会话不存在")

        ids: list[str] = []
        capped = False
        # 分片并发不需要，逐片扫；每片单独 limit，最后合并截断
        for shard in self.shards.get(table, ()):
            if len(ids) >= cap:
                capped = True
                break
            clause, params = "", []
            if since is not None:
                clause += (" AND " if clause else " WHERE ") + "create_time >= ?"
                params.append(since)
            if until is not None:
                clause += (" AND " if clause else " WHERE ") + "create_time <= ?"
                params.append(until)
            with closing(sqlite3.connect(f"file:{shard.path}?mode=ro&immutable=1", uri=True)) as db:
                db.row_factory = sqlite3.Row
                sql = (f'SELECT local_id, sort_seq, create_time, local_type, message_content '
                       f'FROM "{table}"{clause} ORDER BY sort_seq DESC LIMIT ?')
                for row in db.execute(sql, (*params, cap - len(ids))):
                    kind = message_body(row["local_type"],
                                        unpack_text(row["message_content"])).get("kind")
                    if kind in ("system",):
                        continue
                    ids.append(f"{table[4:]}:{shard.name}:{row['local_id']}")
            if len(ids) >= cap:
                capped = True
        return {"ids": ids, "count": len(ids), "capped": capped}

    def active_days(self, session: str, since: int, until: int) -> dict:
        """某段时间内哪些天有消息（供日历打点）。

        原来日历是前端遍历已加载的 30 条算出来的，于是只有"最近看过的那天"
        有圆点，翻到上个月全是空白。这里直接在库里 SELECT DISTINCT 日期。
        """
        table = self.session_tables.get(session)
        if table is None:
            return {"days": []}
        seen: set[str] = set()
        for shard in self.shards.get(table, ()):
            with closing(sqlite3.connect(f"file:{shard.path}?mode=ro&immutable=1", uri=True)) as db:
                sql = (f'SELECT DISTINCT create_time FROM "{table}" '
                       f'WHERE create_time >= ? AND create_time <= ?')
                for (ct,) in db.execute(sql, (since, until)):
                    if ct:
                        seen.add(time.strftime("%Y-%m-%d", time.localtime(ct)))
        return {"days": sorted(seen)}

    def messages_by_ids(self, session: str, ids: set[str], cap: int = 5000) -> dict:
        """按 id 集合取消息正文，用于「生成总结」和「导出」。

        为什么需要它：选中的消息可能分散在几万条里（比如"全选"选了 10369 条），
        而页面只加载最近 30 条。前端如果拿内存里的消息去拼 prompt，会静默丢掉
        绝大部分内容 —— 用户以为总结的是全部，实际只有几十条。
        这里按 id 精确回库取，内容才完整。

        id 形如 `{表哈希}:{分片名}:{local_id}`，按分片分组后一次性 IN 查询。
        """
        table = self.session_tables.get(session)
        if table is None:
            return {"items": [], "count": 0}

        want: dict[str, set[int]] = defaultdict(set)   # 分片名 -> local_id 集合
        for raw in ids:
            parts = str(raw).split(":")
            if len(parts) != 3:
                continue
            try:
                want[parts[1]].add(int(parts[2]))
            except ValueError:
                continue

        out = []
        for shard in self.shards.get(table, ()):
            local_ids = want.get(shard.name)
            if not local_ids:
                continue
            with closing(sqlite3.connect(f"file:{shard.path}?mode=ro&immutable=1", uri=True)) as db:
                db.row_factory = sqlite3.Row
                marks = ",".join("?" * len(local_ids))
                sql = (f'SELECT local_id,sort_seq,create_time,local_type,real_sender_id,message_content '
                       f'FROM "{table}" WHERE local_id IN ({marks}) '
                       f'ORDER BY sort_seq, local_id LIMIT ?')
                for row in db.execute(sql, (*local_ids, cap - len(out))):
                    pos = Position(row["sort_seq"], shard.name, row["local_id"])
                    out.append(self._message_item(session, table, pos, row, shard))
            if len(out) >= cap:
                break

        out.sort(key=lambda m: m.get("seq") or 0)
        return {"items": out, "count": len(out)}

    def _sender_name(self, session: str, username: str | None) -> str:
        if not username:
            return "未知发送者"
        return (self.member_names.get((session, username))
                or self.names.get(username) or username)

    def _message_item(self, session, table, pos, row, shard):
        sender = shard.senders.get(row["real_sender_id"])
        raw = unpack_text(row["message_content"])
        text = strip_sender_prefix(raw, session, sender, self.account)
        seq = pos.sort_seq if pos.sort_seq is not None else (row["create_time"] or 0) * 1000
        return {
            "id": f"{table[4:]}:{shard.name}:{pos.local_id}",
            "seq": seq,
            "isSelf": sender == self.account,
            "sender": {"username": sender, "name": self._sender_name(session, sender),
                       "avatar": bool(sender and sender in self.avatar_users)},
            **message_body(row["local_type"], text),
        }

    def messages(self, session: str, token: str | None, limit: int) -> dict:
        table = self.session_tables.get(session)
        if table is None:
            if session in self.sessions:
                # 从未收发过消息（或全被删）的会话：给个空页，不要报错
                return {"items": [], "hasMore": False, "total": 0, "nextBefore": None}
            raise HTTPException(404, "会话不存在")
        names = {shard.name for shard in self.shards.get(table, ())}
        before = Position.decode(token, session, names) if token else None
        rows, total = self._rows_for(table, before, limit + 1)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [self._message_item(session, table, pos, row, shard) for pos, row, shard in reversed(rows)],
            "hasMore": has_more, "total": total,
            "nextBefore": rows[-1][0].encode(session) if has_more else None,
        }

    def unread(self, session: str) -> dict:
        """未读消息：全量返回，不截断。

        为什么不做"精确未读起点"：session.db 里确实有
        `unread_first_pat_msg_sort_seq`，但实测 83 个有未读的会话里多数是 0
        （微信自己没记录起点），只有 unread_count 这个数字可信。
        与其做两套逻辑、还得让前端区分精确/近似，不如统一取最后 N 条——
        对"总结一下最近没看的"这个用途，结果是一样的。

        为什么不设上限：实测最坏情况（922 条未读的群）全量取也只要
        52ms / 255KB。硬截断只会让用户看到残缺数据，而收益为零。
        """
        table = self.session_tables.get(session)
        if table is None:
            if session in self.sessions:
                return {"items": [], "count": 0}
            raise HTTPException(404, "会话不存在")
        count = int(self.sessions.get(session, {}).get("unread") or 0)
        if count <= 0:
            return {"items": [], "count": 0}
        rows, _ = self._rows_for(table, None, count)
        return {
            "items": [self._message_item(session, table, pos, row, shard)
                      for pos, row, shard in reversed(rows)],
            "count": count,
        }

    # ---------- 媒体读取 ----------
    def image_paths(self, md5: str) -> list[Path]:
        out: list[Path] = []
        for chat, month, fname, sub in self.images.get(md5, ()):
            base = self.att / "attach" / chat / month
            if sub:
                out.append(base / "Rec" / sub / "Img" / fname)
                # 新格式的文件也可能已被微信挪回老位置，两个都试
                out.append(base / "Img" / fname)
            else:
                out.append(base / "Img" / fname)
        return out

    def image_bytes(self, md5: str, thumb: bool) -> tuple[str, bytes] | None:
        key = (md5, thumb)
        hit = self._img_cache.get(key, _MISS)
        if hit is not _MISS:
            return hit
        got = self._image_bytes_uncached(md5, thumb)
        self._img_cache[key] = got
        return got

    def _image_bytes_uncached(self, md5: str, thumb: bool) -> tuple[str, bytes] | None:
        for path in self.image_paths(md5):
            target = path
            if thumb:
                alt = path.with_name(path.stem + "_t" + path.suffix)
                if alt.exists():
                    target = alt
            try:
                data = target.read_bytes()
            except OSError:
                continue
            kind, blob = self.decode.decode(data)
            if kind == "bin":
                continue
            if kind == "wxgf":
                # wxgf 是微信自己的容器，里面装的是 HEVC 静态图（Main Still Picture）。
                # 浏览器完全不认，必须转成 JPEG。ffmpeg 能直接读。
                converted = wxgf_to_jpeg(blob, cache_key=f"{md5}_{'t' if thumb else 'f'}")
                if converted is None:
                    continue
                return "image/jpeg", converted
            mime = IMAGE_MIME.get(kind, "application/octet-stream")
            return mime, blob
        return None

    def avatar(self, username: str) -> bytes | None:
        path = self.cache / "head_image" / "head_image.db"
        if not path.exists():
            return None
        with closing(sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)) as db:
            with self.lock:
                row = db.execute("SELECT image_buffer FROM head_image WHERE username=?", (username,)).fetchone()
        return row[0] if row and row[0] else None

    def video_file(self, md5: str) -> Path | None:
        fname = self.videos.get(md5)
        if not fname:
            return None
        return self._find_under("video", fname)

    def video_cover(self, md5: str) -> Path | None:
        fname = self.videos.get(md5)
        if not fname:
            return None
        for suffix in ("_thumb.jpg", ".jpg"):
            got = self._find_under("video", Path(fname).stem + suffix)
            if got:
                return got
        return None

    def file_path(self, name: str, size: int = 0) -> Path | None:
        """文件消息的 XML 里没有 md5，只能按文件名 + 大小在 msg/file 下找。"""
        root = self.att / "file"
        if not root.exists() or not name or "/" in name or "\\" in name or name in (".", ".."):
            return None
        hits = list(root.glob("*/" + name))
        if not hits:
            return None
        if size:
            exact = [p for p in hits if p.stat().st_size == size]
            if exact:
                return max(exact, key=lambda p: p.stat().st_mtime)
        return max(hits, key=lambda p: p.stat().st_mtime)

    def _find_under(self, kind: str, name: str) -> Path | None:
        root = self.att / kind
        if not root.exists() or not name or "/" in name or "\\" in name:
            return None
        direct = list(root.glob("*/" + name))
        return direct[0] if direct else None

    # ---------- 给定时任务用 ----------
    def range_messages(self, session: str, start_ms: int, end_ms: int,
                       limit: int = 2000) -> list[dict]:
        """取某会话在时间窗内的消息（升序），给定时任务拼 prompt 用。

        直接走 SQL 的 create_time 过滤，不靠分页翻——翻页要几十次往返，
        而这里一次查询就够（时间窗天然有界）。
        """
        table = self.session_tables.get(session)
        if table is None:
            return []
        out: list[dict] = []
        with self.lock:
            for shard in self.shards.get(table, ()):
                with closing(sqlite3.connect(f"file:{shard.path}?mode=ro&immutable=1", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    sql = (f'SELECT local_id,sort_seq,create_time,local_type,real_sender_id,message_content '
                           f'FROM "{table}" WHERE create_time>=? AND create_time<=? '
                           f'ORDER BY sort_seq ASC, local_id ASC LIMIT ?')
                    for row in db.execute(sql, (start_ms // 1000, end_ms // 1000, limit)):
                        pos = Position(row["sort_seq"], shard.name, row["local_id"])
                        out.append(self._message_item(session, table, pos, row, shard))
        out.sort(key=lambda m: m.get("seq", 0))
        return out


def extract_summary(text: str) -> str:
    """把模型返回里的总结正文取出来。

    偶发情况：开了 response_format 后，模型偶尔会把参数本身当内容返回，
    形如 {"type":"json_object","content":"一句话结论\n..."}。
    content 里其实是正常的 Markdown。这里剥一层，让下游拿到真正的内容，
    而不是把 JSON 字符串直接显示给用户。
    """
    t = (text or "").strip()
    if not t.startswith("{"):
        return t
    try:
        obj = json.loads(t)
    except ValueError:
        return t
    if isinstance(obj, dict) and isinstance(obj.get("content"), str):
        # 只有 content 而没有我们的业务字段，才认定是包装结构
        if not obj.get("conclusion") and not obj.get("groups"):
            inner = obj["content"].strip()
            # content 内部也可能是 JSON 字符串，再试一次
            if inner.startswith("{"):
                try:
                    obj2 = json.loads(inner)
                    if isinstance(obj2, dict) and (obj2.get("conclusion") or obj2.get("groups")):
                        return inner
                except ValueError:
                    pass
            return inner
    return t


def wants_json(prompt: str) -> bool:
    """判断这条提示词是否要求 JSON 输出。

    不能无脑开 response_format —— 用户可能自己在设置里写了一套 Markdown 版提示词，
    那时强制 JSON 会打架。

    判据只用关键词，不能看有没有「{」：build_prompt 会把 {name}/{date}/{count}
    这些占位符替换掉，而我们的模板里恰好只有占位符含花括号，替换后一个都不剩。
    """
    head = (prompt or "")[:2000]
    low = head.lower()
    return ("json" in low) or ("字段说明" in head) or ("字符串数组" in head)


def filter_messages(items: list[dict], cfg: dict) -> tuple[list[dict], dict]:
    """按生效配置过滤消息。和前端 buildPayload() 保持同一套规则。

    两边必须一致：否则用户在界面上看到"已过滤 30 条"，
    定时任务却按另一套规则算，结果对不上。
    """
    import re
    dropped = {"sys": 0, "noise": 0, "words": 0, "non": 0}
    out = []
    non_kinds = ("image", "voice", "video", "file", "sticker", "emoticon")
    noise_re = None
    if cfg.get("noise"):
        pat = cfg.get("noisePattern") or "^(收到|好的|好|嗯+|哦+|在吗|ok|okay|1)$"
        try:
            noise_re = re.compile(pat, re.I)
        except re.error:
            noise_re = None
    words = [w for w in (cfg.get("wordList") or []) if w]

    for m in items:
        kind = m.get("kind") or "text"
        text = (m.get("text") or "").strip()
        if cfg.get("sys") and kind == "system":
            dropped["sys"] += 1
            continue
        if cfg.get("non") and kind in non_kinds:
            dropped["non"] += 1
            continue
        if kind == "system":
            out.append(m)
            continue
        if noise_re and noise_re.match(text):
            dropped["noise"] += 1
            continue
        if cfg.get("words") and words:
            if any(w in (m.get("text") or "") for w in words):
                dropped["words"] += 1
                continue
        out.append(m)
    return out, dropped


def model_cfg(mid: str) -> dict | None:
    """按模型 id 取调用配置；id 为空或已删除返回 None（调用方退回当前选中的模型）。

    手动生成和定时任务共用：群配置里选的模型，两条路径都要按它来调。
    """
    if not mid:
        return None
    m = next((x for x in models.load_all().get("models", []) if x.get("id") == mid), None)
    if not m:
        return None
    return {
        "baseUrl": m.get("baseUrl", ""), "model": m.get("model", ""),
        "temperature": m.get("temperature", 0.3),
        "apiKey": m.get("apiKey", ""), "timeout": 120,
    }


def prompt_name(label: str) -> str:
    """模板显示名：去掉「（推荐）」这类列表里才需要的后缀。前端 promptName 同一规则。"""
    return re.sub(r"[（(][^）)]*[）)]\s*$", "", label or "").strip()


def resolve_prompt(cfg: dict) -> dict:
    """按生效配置里的 promptId 取提示词条目 {id, text, sections}。取不到就退回内置第一个。"""
    merged = prompts_store.list_all(ai.BUILTIN_PROMPTS)
    pid = cfg.get("promptId") or merged.get("selected") or ""
    for it in merged["items"]:
        if it["id"] == pid:
            return it
    b = ai.BUILTIN_PROMPTS[0]
    return {"id": b["key"], "label": b["label"], "text": b["text"],
            "sections": dict(b.get("sections") or {})}



def build_prompt(session_name: str, items: list[dict], template: str) -> str:
    """和前端 buildPromptText() 保持同一种格式，这样两边的总结风格一致。

    前端格式：`[2026/11/24 15:00:00] 谁：内容` + 分隔线 + 提示词
    """
    lines = []
    for m in items:
        ts = m.get("seq") or 0
        when = time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(ts / 1000)) if ts else ""
        who = "我" if m.get("isSelf") else (m.get("sender") or {}).get("name", "?")
        body = m.get("text") or f"[{m.get('kind', '?')}]"
        lines.append(f"[{when}] {who}：{body}")
    tpl = template or "请总结以下聊天记录。"
    head = (tpl.replace("{name}", session_name)
               .replace("{date}", time.strftime("%Y-%m-%d"))
               .replace("{count}", str(len(items))))
    return head + "\n\n---\n" + "\n".join(lines)


# ---------------------------------------------------------------- 应用

def _write_image_keys(keys_path: Path, keys: dict, aes_key: str, xor_key: int | None) -> dict:
    updated = {**keys, "image_aes_key": aes_key}
    # 内存扫描只提供 AES，保留配置中已知的 XOR 值。
    if xor_key is not None:
        updated["image_xor_key"] = xor_key
    tmp = keys_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, keys_path)
    return updated


def create_app(cache: Path = CACHE, source: Path | None = None,
               keys_path: Path = KEYS_PATH, background: bool = True,
               port: int = 8899, metrics: bool = True):
    keys_path = Path(keys_path)
    t_boot = time.time()
    has_keys_file = keys_path.exists()
    log(f"[init] 启动中：密钥文件 {keys_path}（{'已存在' if has_keys_file else '不存在'}）")
    # 首次启动：keys.json 不存在就从运行中的微信进程内存里提取密钥（只读，不改微信）。
    # 提取失败（微信没开/版本变化）则给出面向用户的提示后退出，让用户开微信再启动。
    if not has_keys_file:
        import wxkey
        log("[init] 未找到密钥文件，尝试从微信进程读取…")
        res = wxkey.build_keys(keys_path, str(source) if source else None, log=log)
        if not res["ok"]:
            log.error(f"[init] 密钥提取失败：{res['error']}")
            raise SystemExit(f"[密钥提取失败] {res['error']}")
    keys = json.loads(keys_path.read_text(encoding="utf-8"))
    source = Path(source) if source else default_source(keys_path)
    if has_keys_file:
        # 已有配置：每次启动校验图片密钥，缺失 / 失效 / 缺 XOR 时离线重推导。
        # 刚生成的配置（上面 build_keys）已经推导并校验过，不用再查一遍。
        import wxkey
        try:
            image = wxkey.ensure_image_key(str(source), keys, log)
            if image:
                keys = _write_image_keys(keys_path, keys, *image)
                log("[init] 已更新图片密钥（AES + XOR）")
        except Exception as exc:  # noqa: BLE001 - 图片密钥是可选项，失败时仍用原配置启动
            log(f"[init] 图片密钥检查失败（{type(exc).__name__}），继续启动")
    n_db = sum(1 for k in keys if not k.startswith("_") and isinstance(keys[k], dict))
    has_img = bool(keys.get("image_aes_key"))
    log(f"[init] 密钥：数据库 {n_db} 个，图片密钥{'已有' if has_img else '暂无'}")
    if not has_img:
        log("[init] 暂无图片密钥：部分图片会显示占位。确认微信已登录后重启 chatview 会再试一次。")
    account = source.parent.name
    masked_account = f"{account[:4]}…{account[-4:]}" if len(account) > 8 else "…"
    log(f"[init] 微信数据目录：{source.parent.parent / masked_account / source.name}")
    log(f"[init] 解密缓存目录：{Path(cache)}")
    syncer = Syncer(source, Path(cache), keys_path)
    viewer = Viewer(Path(cache), source, keys, lock=syncer.lock)   # 读写共用一把锁
    status = {"syncError": None, "ticks": 0, "startedAt": time.time(), "tickAt": 0.0}

    def loop():
        while True:
            try:
                syncer.tick()
                status["syncError"] = None
            except Exception as exc:  # noqa: BLE001
                status["syncError"] = f"{type(exc).__name__}: {exc}"
                log.error(f"[sync] 异常：{status['syncError']}")
            try:
                viewer.reload()
                status["ticks"] += 1
                status["tickAt"] = time.time()
            except Exception as exc:  # noqa: BLE001
                log.error(f"[viewer] 刷新异常：{exc}")
            time.sleep(2)

    t = time.time()
    log(f"[init] 同步解密缓存（{len(syncer.state)} 个库，首次或源库变化时较慢）…")
    syncer.ensure()
    log(f"[init] 缓存就绪，用时 {time.time() - t:.1f}s")
    t = time.time()
    viewer.reload()
    log(f"[init] 已加载 {len(viewer.sessions)} 个会话，用时 {time.time() - t:.1f}s")
    if background:
        threading.Thread(target=loop, name="sync", daemon=True).start()

    # 定时任务：跑在服务端，页面关了照样执行（用户明确要求）
    def run_task(task: dict) -> tuple[bool, str]:
        import store as _store
        sid = (task.get("sids") or [None])[0]
        if not sid:
            return False, "任务没有绑定会话"
        name = viewer.sessions.get(sid, {}).get("name") or sid
        start, end = _store.range_window(task.get("range") or "今日")
        items = viewer.range_messages(sid, start, end)
        if not items:
            return True, "时间窗内没有消息，跳过"

        # 按「群配置 → 全局」取生效设置。
        # 任务自己带了 prompt 就用任务的（手动建任务时的快照），
        # 否则用群里选的那套提示词。
        gcfg = globalcfg.load()
        gmodels = models.load_all()
        eff = groupcfg.effective(
            sid, gcfg,
            gcfg.get("promptId") or prompts_store.list_all(ai.BUILTIN_PROMPTS).get("selected", ""),
            gcfg.get("modelId") or gmodels.get("selected", ""),
        )
        # 过滤：和前端 buildPayload 同一套规则
        items, dropped = filter_messages(items, eff)
        if not items:
            return True, f"过滤后没有剩余消息（丢掉 {sum(dropped.values())} 条），跳过"

        # 任务自带提示词时没有对应模板，段落标题用默认
        picked = {"id": "", "sections": {}} if task.get("prompt") else resolve_prompt(eff)
        tpl = task.get("prompt") or picked["text"]
        prompt = build_prompt(name, items, tpl)
        # 用群配置指定的模型（如果和当前全局不同）
        run_cfg = model_cfg(eff.get("modelId") or "")
        if wants_json(prompt):
            got = ai.call_summary(prompt, cfg=run_cfg)
        else:
            got = ai.call_model(prompt, cfg=run_cfg)
        rec = {
            "id": f"r{int(time.time() * 1000)}",
            "sid": sid, "name": name,
            "type": viewer.sessions.get(sid, {}).get("type", "c2c"),
            "count": len(items), "model": got["model"],
            "range": task.get("range") or "今日",
            "task": task.get("name") or "定时任务",
            "promptId": picked["id"], "labels": picked.get("sections") or {},
            "promptLabel": prompt_name(picked.get("label") or ("任务自定义" if task.get("prompt") else "")),
            "body": extract_summary(got["text"]),
        }
        _store.add_result(rec)
        return True, f"{len(items)} 条 → {got['ms']}ms"

    scheduler = None
    if background:
        try:
            scheduler = store.Scheduler(run_task, logger=print).start()
            log(f"[sched] 调度已启动（任务数 {len(store.list_tasks())}）")
        except Exception as exc:  # noqa: BLE001
            log.warn(f"[sched] 调度启动失败（不影响其他功能）：{exc}")

    # 自监控：只采自己这个进程（ctypes，不碰 WMI），每 5s 落一行 metrics.csv
    sampler = None
    if metrics:
        try:
            from monitor import Sampler
            log_dir = RUNTIME / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            sampler = Sampler(pid=os.getpid(), port=port,
                              csv_path=log_dir / "metrics.csv").start()
            log(f"[monitor] 自监控已启动 pid={os.getpid()} → runtime/logs/metrics.csv")
        except Exception as exc:  # noqa: BLE001
            log.warn(f"[monitor] 自监控启动失败（不影响服务）：{exc}")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.add_middleware(RequestLogger, log=log, slow_ms=800)

    @app.get("/")
    @app.get("/index.html")
    def index():
        page = (WEB / "index.html").read_text(encoding="utf-8")
        # 给静态资源加内容哈希，避免浏览器拿旧的 app.js/style.css。
        # 之前没有版本号，每次改前端都要用户手动强刷（Ctrl+F5）才生效，
        # 否则界面上跑的还是上一版代码 —— 表现为"改了但没变化"，
        # 极容易误判成没修好。
        page = _stamp_assets(page)
        return HTMLResponse(page, headers={**PRIVATE_HEADERS,
                                          "Cache-Control": "no-store"})

    @app.get("/favicon.ico")
    def favicon():
        # 内联一个 16x16 的 SVG，省得浏览器每次开页面都报一条 404。
        # 不落文件：图标不该占一个静态资源的维护成本。
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
               '<rect width="16" height="16" rx="4" fill="#3b7ddd"/>'
               '<path d="M4 5.5h8M4 8h8M4 10.5h5" stroke="#fff" stroke-width="1.4" '
               'stroke-linecap="round"/></svg>')
        return Response(svg, media_type="image/svg+xml",
                        headers={**PRIVATE_HEADERS, "Cache-Control": "public, max-age=86400"})

    @app.get("/api/status")
    def api_status():
        info = syncer.status()
        latest = max((s.get("lastTime") or 0 for s in viewer.sessions.values()), default=0)
        return JSONResponse({
            **info,
            "tickAt": status["tickAt"],
            "latestMessage": latest,
            "self": {"username": viewer.account, "name": viewer.self_name,
                     "avatar": viewer.account in viewer.avatar_users},
            "sessions": len(viewer.sessions),
            "ticks": status["ticks"],
            "syncError": status["syncError"],
            "uptime": round(time.time() - status["startedAt"], 1),
        }, headers=PRIVATE_HEADERS)

    def _wechat_install_dir() -> Path | None:
        """找本机微信客户端的安装目录。

        优先看正在运行的进程路径（最准），退而求其次试几个常见安装位置。
        只读路径，不启动任何东西。
        """
        common = (
            Path(r"D:\Program Files\Tencent\Weixin"),
            Path(r"C:\Program Files\Tencent\Weixin"),
            Path(r"C:\Program Files (x86)\Tencent\Weixin"),
            Path(r"D:\Program Files\Tencent\WeChat"),
            Path(r"C:\Program Files (x86)\Tencent\WeChat"),
        )
        for d in common:
            if d.exists():
                return d
        return None

    def _wechat_version(d: Path | None) -> str:
        """读客户端版本号。

        实测 Weixin 4.x 安装目录下是「4.1.15.56」「4.2.0.52」这样的版本子目录，
        升级后旧目录会留着 —— 所以取版本号最大的那个，那才是当前在用的。
        比读 exe 版本资源简单：不用外部程序、不碰注册表。
        """
        if d is None:
            return ""
        found: list[tuple[int, ...]] = []
        try:
            for sub in d.iterdir():
                name = sub.name.strip("[]")
                parts = name.split(".")
                if sub.is_dir() and len(parts) == 4 and all(p.isdigit() for p in parts):
                    found.append(tuple(int(p) for p in parts))
        except OSError:
            return ""
        if not found:
            return ""
        return ".".join(str(x) for x in max(found))

    @app.get("/api/wechat/info")
    def wechat_info():
        """设置页「外观」里的只读信息：客户端版本、数据目录。"""
        d = _wechat_install_dir()
        data_dir = ""
        try:
            raw = json.loads(keys_path.read_text(encoding="utf-8"))
            data_dir = raw.get("_db_dir") or ""
        except (OSError, ValueError):
            pass
        return JSONResponse({"version": _wechat_version(d), "dataDir": data_dir},
                            headers=PRIVATE_HEADERS)

    @app.get("/api/health")
    def api_health():
        """一眼看结论：ok / 告警原因 + 最新一条采样。"""
        if sampler is None:
            return JSONResponse({"ok": True, "warns": ["自监控未启用"], "now": {}},
                                headers=PRIVATE_HEADERS)
        return JSONResponse(sampler.health(), headers=PRIVATE_HEADERS)

    @app.get("/api/sessions")
    def sessions(all: bool = False):
        """默认只返回"群 + 通讯录里的人"；?all=1 看全量（含公众号、群中陌生人）。"""
        items = viewer.session_list(include_all=all)
        # 顺带把用户打的标签带上：左栏一眼看出这是客户还是家里人，不用点进去确认
        saved = groupcfg.load_all()
        for it in items:
            own = saved.get(it.get("id"))
            if isinstance(own, dict):
                tags = groupcfg.clean_tags(own.get("tags"))
                if not tags and isinstance(own.get("tag"), str) and own["tag"].strip():
                    tags = [own["tag"].strip()]
                if tags:
                    it["tags"] = tags
        return JSONResponse({"self": {"username": viewer.account, "name": viewer.self_name,
                                      "avatar": viewer.account in viewer.avatar_users},
                             "sessions": items,
                             "total": len(items),
                             "all": bool(all),
                             "syncedAt": viewer.synced_at}, headers=PRIVATE_HEADERS)

    @app.get("/api/messages")
    def messages(session: str = Query(min_length=1, max_length=256),
                 before: str | None = Query(default=None, max_length=2048),
                 limit: int = Query(default=30, ge=1, le=100)):
        try:
            return JSONResponse(viewer.messages(session, before, limit), headers=PRIVATE_HEADERS)
        except (sqlite3.Error, SnapshotError):
            raise HTTPException(503, "缓存读取失败，请稍后重试") from None

    @app.get("/api/unread")
    def unread(session: str = Query(min_length=1, max_length=256)):
        try:
            return JSONResponse(viewer.unread(session), headers=PRIVATE_HEADERS)
        except (sqlite3.Error, SnapshotError):
            raise HTTPException(503, "缓存读取失败，请稍后重试") from None

    @app.get("/api/select")
    def select(session: str = Query(min_length=1, max_length=256),
               since: int | None = None, until: int | None = None):
        """按时间范围（秒级时间戳）挑出可总结的消息 id。

        页面只加载最近 30 条，靠前端内存筛"今日"会漏掉绝大部分；
        这个接口直接在库里按 create_time 过滤，只回 id，供前端勾选。
        """
        try:
            return JSONResponse(viewer.select_range(session, since, until),
                                headers=PRIVATE_HEADERS)
        except (sqlite3.Error, SnapshotError):
            raise HTTPException(503, "缓存读取失败，请稍后重试") from None

    @app.get("/api/activedays")
    def activedays(session: str = Query(min_length=1, max_length=256),
                   since: int = 0, until: int = 0):
        """日历打点：某段时间内哪些天有消息。"""
        try:
            return JSONResponse(viewer.active_days(session, since, until or 2 ** 31 - 1),
                                headers=PRIVATE_HEADERS)
        except (sqlite3.Error, SnapshotError):
            raise HTTPException(503, "缓存读取失败，请稍后重试") from None

    @app.post("/api/messages/byids")
    def messages_by_ids(payload: dict):
        """按 id 集合取消息正文：生成总结和导出用。

        选中可能横跨几万条（"全选"上万条），而页面只有最近 30 条，
        前端拿内存数据拼 prompt 会静默丢内容。这里按 id 回库精确取。
        """
        session = (payload or {}).get("session") or ""
        ids = (payload or {}).get("ids") or []
        if not session or not isinstance(ids, list):
            raise HTTPException(400, "缺少 session 或 ids")
        try:
            return JSONResponse(viewer.messages_by_ids(session, set(map(str, ids))),
                                headers=PRIVATE_HEADERS)
        except (sqlite3.Error, SnapshotError):
            raise HTTPException(503, "缓存读取失败，请稍后重试") from None

    # ---------- AI ----------
    @app.get("/api/ai/config")
    def ai_config_get():
        # 只回 hasKey，绝不回明文密钥
        return JSONResponse(ai.public_config(), headers=PRIVATE_HEADERS)

    # ---------- 全局配置 ----------
    @app.get("/api/global-config")
    def global_cfg_get():
        return JSONResponse(globalcfg.load(), headers=PRIVATE_HEADERS)

    @app.post("/api/global-config")
    def global_cfg_save(payload: dict):
        try:
            return JSONResponse(globalcfg.save(payload or {}), headers=PRIVATE_HEADERS)
        except OSError as exc:
            raise HTTPException(500, f"写入失败：{exc}") from None

    # ---------- 群配置 ----------
    @app.get("/api/group-config")
    def group_cfg_get(sid: str = ""):
        """某个群的实际生效配置。

        返回 own（本群自己存了什么，null=跟随全局）+ effective（算好的生效值）。
        前端打开面板时用 effective 填控件，用户不动就是跟随、动了就固化。
        """
        if not sid:
            raise HTTPException(400, "缺少 sid")
        g = globalcfg.load()
        merged = prompts_store.list_all(ai.BUILTIN_PROMPTS)
        data = models.load_all()
        eff = groupcfg.effective(sid, g,
                                 g.get("promptId") or merged.get("selected", ""),
                                 g.get("modelId") or data.get("selected", ""))
        return JSONResponse({
            "sid": sid,
            "own": groupcfg.get(sid),      # null = 未固化
            "effective": eff,
        }, headers=PRIVATE_HEADERS)

    def sync_task(sid: str) -> None:
        """按这个群当前生效的定时设置（开关 / 时间 / 范围）更新它的任务。"""
        g = globalcfg.load()
        eff = groupcfg.effective(sid, g)
        old = next((t for t in store.list_tasks() if t.get("id") == store.group_task_id(sid)), {})
        name = viewer.sessions.get(sid, {}).get("name") or (old.get("names") or [sid])[0]
        store.sync_group_task(sid, name, bool(eff.get("schedOn")),
                              eff.get("schedTime") or "23:30", eff.get("schedRange") or "今日")

    @app.post("/api/group-config")
    def group_cfg_save(payload: dict):
        sid = (payload or {}).get("sid")
        if not isinstance(sid, str) or not sid:
            raise HTTPException(400, "缺少 sid")
        try:
            saved = groupcfg.save(sid, payload or {})
            sync_task(sid)
            return JSONResponse({"sid": sid, "own": saved}, headers=PRIVATE_HEADERS)
        except OSError as exc:
            raise HTTPException(500, f"写入失败：{exc}") from None

    @app.post("/api/group-config/reset")
    def group_cfg_reset(payload: dict):
        sid = (payload or {}).get("sid")
        if not isinstance(sid, str) or not sid:
            raise HTTPException(400, "缺少 sid")
        ok = groupcfg.reset(sid)
        store.delete_task(store.group_task_id(sid))   # 回到跟随全局 = 没有定时
        return JSONResponse({"sid": sid, "reset": ok}, headers=PRIVATE_HEADERS)

    # ---------- 回复参考 ----------
    @app.get("/api/tags")
    def tags_get():
        """标签候选词。不是固定枚举 —— 用户加过的都在这里。"""
        return JSONResponse({"items": tags.load()}, headers=PRIVATE_HEADERS)

    @app.post("/api/tags")
    def tags_add(payload: dict):
        """加一个自定义标签。重名不报错，直接回现有列表。"""
        try:
            return JSONResponse({"items": tags.add((payload or {}).get("name", ""))},
                                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/tags/delete")
    def tags_delete(payload: dict):
        """从候选里去掉一个词。已打了这个词的会话不受影响。"""
        return JSONResponse({"items": tags.remove((payload or {}).get("name", ""))},
                            headers=PRIVATE_HEADERS)

    @app.post("/api/session-tags")
    def session_tags(payload: dict):
        """给某个会话打标签，可多个。写进 group_config.json 的 tags 字段。

        标签是用户对这个会话的定性描述（客户 / 价格敏感 / 老客户），
        存服务端文件，刷新、重启、换浏览器都还在。
        """
        sid = (payload or {}).get("session")
        if not isinstance(sid, str) or not sid:
            raise HTTPException(400, "缺少 session")
        tags = groupcfg.clean_tags((payload or {}).get("tags"))
        try:
            groupcfg.save(sid, {"tags": tags})
        except OSError as exc:
            raise HTTPException(500, f"写入失败：{exc}") from None
        return JSONResponse({"session": sid, "tags": tags}, headers=PRIVATE_HEADERS)

    @app.post("/api/reply-ref")
    def reply_ref(payload: dict):
        """判断局面 + 给一条回复。

        part = "all"   完整一遍：局面判断 + 拆解 + 回复
        part = "reply" 只重写回复，判断和拆解由前端回传（换一个 / 换方向走这条）

        上下文在后端取：前端只加载了可视范围（30 条），拿它拼 50 条会静默
        少一半，而"情绪走势"恰恰需要跨天的那几条才能看出来。
        """
        p = payload or {}
        sid = p.get("session")
        if not isinstance(sid, str) or not sid:
            raise HTTPException(400, "缺少 session")
        part = "reply" if p.get("part") == "reply" else "all"
        try:
            ctx = int(p.get("ctx") or 50)
        except (TypeError, ValueError):
            ctx = 50
        ctx = max(10, min(100, ctx))
        dir_key = p.get("dir") if p.get("dir") in replyref.DIRS else "base"
        try:
            seed = max(0, min(49, int(p.get("seed") or 0)))
        except (TypeError, ValueError):
            seed = 0

        # 多取几条再截断：最后几条可能全是自己发的，要往前找对方的
        got = viewer.messages(sid, None, min(100, ctx + 10))
        items = got.get("items") or []
        if not replyref.target_of(items):
            return JSONResponse({"empty": True, "total": got.get("total", 0)},
                                headers=PRIVATE_HEADERS)
        items = items[-ctx:]

        g = globalcfg.load()
        eff = groupcfg.effective(sid, g,
                                 g.get("promptId") or prompts_store.list_all(ai.BUILTIN_PROMPTS).get("selected", ""),
                                 g.get("modelId") or models.load_all().get("selected", ""))
        # 请求里带的标签优先（前端刚从群配置读出来），没有就用生效配置里的
        tags = groupcfg.clean_tags(p.get("tags")) or (eff.get("tags") or [])
        name = viewer.sessions.get(sid, {}).get("name") or sid
        group = viewer.sessions.get(sid, {}).get("type") == "room"
        target = replyref.target_of(items) or {}
        to_name = replyref._short_name(((target.get("sender") or {}).get("name") or ""))

        avoid = []
        if part == "reply":
            analysis = p.get("analysis") if isinstance(p.get("analysis"), dict) else {}
            if not (analysis.get("need") or analysis.get("verdict")):
                raise HTTPException(400, "缺少 analysis：只重写回复时需要把已给出的判断带回来")
            # 已经给过的那几条一起喂回去，否则模型每次都在同一批说法里打转
            raw_avoid = p.get("avoid")
            avoid = [x for x in raw_avoid if isinstance(x, str)][:8] if isinstance(raw_avoid, list) else []
            prompt = replyref.build_reply_prompt(name, items, tags, dir_key, seed,
                                                 analysis, avoid, group=group)
        else:
            prompt = replyref.build_prompt(name, items, tags, dir_key, seed, group=group)

        parse_fn = replyref.parse_reply if part == "reply" else replyref.parse
        temp = replyref.TEMP_REPLY if part == "reply" else replyref.TEMP_ALL
        cfg = model_cfg(eff.get("modelId") or "")

        def _run(pr):
            o = ai.call_model(pr, cfg=cfg, json_mode=True,
                              system=replyref.SYSTEM, temperature=temp)
            return o, parse_fn(o["text"])

        try:
            out, data = _run(prompt)
            # 坏词 / 超长 / 和上一版雷同由代码查，命中就带原因重写一次。
            # 只重试一次：第二版还不行也照样给出去，别让用户干等。
            probs = replyref.check(data["reply"]["text"], dir_key, group, avoid)
            if probs:
                log(f"[ref] 首版不合格，重试：{'；'.join(probs)}")
                try:
                    out2, data2 = _run(replyref.retry_prompt(prompt, data["reply"]["text"], probs))
                    out2["ms"] += out["ms"]
                    out, data = out2, data2
                except (ai.AIError, ValueError) as exc:
                    log.warn(f"[ref] 重试失败，沿用首版：{exc}")
        except ai.AIError as exc:
            log.warn(f"[ref] 失败 {exc.code}: {exc.message}")
            return JSONResponse({"error": exc.code, "message": exc.message},
                                status_code=exc.status, headers=PRIVATE_HEADERS)
        except ValueError as exc:
            log.warn(f"[ref] 解析失败：{exc}")
            return JSONResponse({"error": "bad_json", "message": str(exc)},
                                status_code=502, headers=PRIVATE_HEADERS)

        data["reply"]["text"] = replyref.with_at(data["reply"]["text"], to_name, group)
        data.update({"tags": tags, "model": out["model"], "ms": out["ms"]})
        if part == "all":
            data.update({
                "to": {
                    "name": to_name,
                    "time": replyref._when(target.get("seq")),
                    "group": group,
                },
                "ctx": len(items),
                "total": got.get("total", 0),
            })
        log(f"[ref] {name} part={part} dir={dir_key} seed={seed} {out['model']} {out['ms']}ms "
            f"in={out['usage'].get('prompt_tokens', '?')} out={out['usage'].get('completion_tokens', '?')}")
        return JSONResponse(data, headers=PRIVATE_HEADERS)

    # ---------- 回复参考的落盘 ----------
    @app.get("/api/ref-state")
    def ref_state(sid: str = ""):
        """上次生成的那份参考。切会话、刷新页面都靠它恢复，不然一切换就没了。"""
        rec = refstore.get(sid)
        if not rec:
            return JSONResponse({"has": False}, headers=PRIVATE_HEADERS)
        out = {"has": True}
        out.update(rec)
        return JSONResponse(out, headers=PRIVATE_HEADERS)

    @app.post("/api/ref-state")
    def ref_state_save(payload: dict):
        p = payload or {}
        sid = p.get("sid")
        if not isinstance(sid, str) or not sid:
            raise HTTPException(400, "缺少 sid")
        rec = refstore.save(sid, p)
        if not rec:
            raise HTTPException(400, "没有可保存的内容")
        return JSONResponse({"ok": True, "ts": rec["ts"]}, headers=PRIVATE_HEADERS)

    @app.post("/api/ref-state/clear")
    def ref_state_clear(payload: dict):
        """参数变了（上下文条数、标签、模型）旧结果就不成立，连盘上那份一起清掉。"""
        p = payload or {}
        sid = p.get("sid")
        if isinstance(sid, str) and sid:
            refstore.clear(sid)
        return JSONResponse({"ok": True}, headers=PRIVATE_HEADERS)

    # ---------- 模型库 ----------
    @app.get("/api/models")
    def models_list():
        return JSONResponse(models.public_view(), headers=PRIVATE_HEADERS)

    @app.post("/api/models/select")
    def models_select(payload: dict):
        mid = (payload or {}).get("id")
        if not isinstance(mid, str) or not mid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(models.select(mid), headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.post("/api/models/create")
    def models_create(payload: dict):
        p = payload or {}
        try:
            return JSONResponse(models.create(
                name=p.get("name", ""), provider=p.get("provider", "custom"),
                base_url=p.get("baseUrl", ""), api_key=p.get("apiKey", ""),
                model=p.get("model", ""),
                temperature=p.get("temperature", models.DEFAULT_TEMPERATURE),
            ), headers=PRIVATE_HEADERS)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/models/update")
    def models_update(payload: dict):
        p = payload or {}
        mid = p.get("id")
        if not isinstance(mid, str) or not mid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(models.update(mid, p), headers=PRIVATE_HEADERS)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/models/delete")
    def models_delete(payload: dict):
        mid = (payload or {}).get("id")
        if not isinstance(mid, str) or not mid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(models.delete(mid), headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    # ---------- 提示词库 ----------
    @app.get("/api/prompts")
    def prompts_list():
        """当前完整的提示词列表（内置合过 override + 自定义）。"""
        return JSONResponse(prompts_store.list_all(ai.BUILTIN_PROMPTS),
                            headers=PRIVATE_HEADERS)

    @app.post("/api/prompts/select")
    def prompts_select(payload: dict):
        pid = (payload or {}).get("id")
        if not isinstance(pid, str) or not pid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(prompts_store.select(pid, ai.BUILTIN_PROMPTS),
                                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.post("/api/prompts/save")
    def prompts_save(payload: dict):
        pid = (payload or {}).get("id")
        text = (payload or {}).get("text")
        if not isinstance(pid, str) or not pid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(prompts_store.save_text(pid, text, ai.BUILTIN_PROMPTS),
                                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/prompts/restore")
    def prompts_restore(payload: dict):
        pid = (payload or {}).get("id")
        if not isinstance(pid, str) or not pid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(prompts_store.restore(pid, ai.BUILTIN_PROMPTS),
                                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/prompts/create")
    def prompts_create(payload: dict):
        payload = payload or {}
        try:
            return JSONResponse(prompts_store.create(
                payload.get("label", ""), payload.get("desc", ""),
                payload.get("text", ""), ai.BUILTIN_PROMPTS),
                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/prompts/delete")
    def prompts_delete(payload: dict):
        pid = (payload or {}).get("id")
        if not isinstance(pid, str) or not pid:
            raise HTTPException(400, "缺少 id")
        try:
            return JSONResponse(prompts_store.delete(pid, ai.BUILTIN_PROMPTS),
                                headers=PRIVATE_HEADERS)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/ai/prompt-presets")
    def prompt_presets():
        """预制提示词模板，给前端「示例」浮层用。

        模板放后端而不是前端硬编码：以后调措辞只改 ai.py 一处，
        前后端不会各存一份导致不一致。
        """
        merged = prompts_store.list_all(ai.BUILTIN_PROMPTS)
        return JSONResponse({"items": merged["items"],
                             "selected": merged["selected"],
                             "default": ai.PROMPT_FILTER,
                             # 前端所有默认配置一起下发，前端不再自己存一份
                             "defaults": ai.UI_DEFAULTS},
                            headers=PRIVATE_HEADERS)

    @app.post("/api/ai/config")
    def ai_config_set(payload: dict):
        try:
            saved = ai.save_config(payload or {})
        except OSError as exc:
            raise HTTPException(500, f"配置写入失败：{exc}") from None
        log("[ai] 配置已更新（密钥不回显）")
        return JSONResponse(saved, headers=PRIVATE_HEADERS)

    @app.post("/api/ai/test")
    def ai_test(payload: dict | None = None):
        # 可指定测哪个模型；不传就测当前选中的
        mid = (payload or {}).get("id") if isinstance(payload, dict) else None
        try:
            return JSONResponse(ai.test_connection(mid), headers=PRIVATE_HEADERS)
        except ai.AIError as exc:
            return JSONResponse({"ok": False, "code": exc.code, "message": exc.message},
                                status_code=exc.status, headers=PRIVATE_HEADERS)

    @app.post("/api/ai/summarize")
    def ai_summarize(payload: dict):
        """前端已经把消息拼成纯文本 prompt 了，这里只负责转发。

        不解析 messages 数组：那样会把"怎么组织上下文"耦合到后端，
        而前端才是知道用户配了什么提示词、过滤了哪些消息的一方。
        """
        prompt = (payload or {}).get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(400, "prompt 为空")
        if len(prompt) > 400_000:
            raise HTTPException(413, "内容过长，请缩小时间范围")
        # 群配置选了模型就用它，否则用模型库当前选中的
        run_cfg = model_cfg(str((payload or {}).get("modelId") or ""))
        try:
            got = (ai.call_summary(prompt, cfg=run_cfg) if wants_json(prompt)
                   else ai.call_model(prompt, cfg=run_cfg))
        except ai.AIError as exc:
            log.warn(f"[ai] 总结失败 {exc.code}: {exc.message}")
            return JSONResponse({"error": exc.code, "message": exc.message},
                                status_code=exc.status, headers=PRIVATE_HEADERS)
        log(f"[ai] 总结完成 {got['model']} {got['ms']}ms "
              f"in={got['usage'].get('prompt_tokens', '?')} out={got['usage'].get('completion_tokens', '?')}")
        return JSONResponse({"text": extract_summary(got["text"]), "model": got["model"],
                             "usage": got["usage"], "ms": got["ms"]},
                            headers=PRIVATE_HEADERS)

    # ---------- 汇总结果 / 定时任务（存 JSON，刷新不丢） ----------
    @app.get("/api/results")
    def results_get(sid: str = Query(default="", max_length=256),
                    q: str = Query(default="", max_length=100),
                    kw: str = Query(default="", max_length=100),
                    day: str = Query(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$"),
                    page: int = Query(default=1, ge=1),
                    size: int = Query(default=20, ge=1, le=100)):
        """分页：{items, total, page, size}。

        sid 限定某个会话，q 按会话名搜索（汇总中心用），
        kw 按本群历史的内容搜索（历史面板用，搜标题等价于搜正文第一行）。
        kw 只匹配正文，不含会话名 —— 本群里会话名是常量，带上就等于搜什么都全命中。
        day 按生成日期筛，和 kw 同时生效（交集），格式 2026-12-02。
        """
        return JSONResponse(store.list_results(sid, q, page, size, kw, day),
                            headers=PRIVATE_HEADERS)

    @app.post("/api/results")
    def results_add(payload: dict):
        if not isinstance(payload, dict) or not payload.get("sid"):
            raise HTTPException(400, "缺少 sid")
        try:
            return JSONResponse(store.add_result(payload), headers=PRIVATE_HEADERS)
        except OSError as exc:
            raise HTTPException(500, f"写入失败：{exc}") from None

    @app.delete("/api/results/{rid}")
    def results_del(rid: str):
        return JSONResponse({"deleted": store.delete_result(rid)}, headers=PRIVATE_HEADERS)

    @app.get("/api/collapsed")
    def collapsed_get():
        """折叠的会话 id 列表。只影响界面显示，不影响同步和定时任务。"""
        return JSONResponse({"ids": store.list_collapsed()}, headers=PRIVATE_HEADERS)

    @app.post("/api/collapsed")
    def collapsed_toggle(payload: dict):
        sid = str((payload or {}).get("session") or "")
        if not sid:
            raise HTTPException(400, "缺少 session")
        on = bool((payload or {}).get("on"))
        return JSONResponse({"ids": store.set_collapsed(sid, on)},
                            headers=PRIVATE_HEADERS)

    @app.get("/api/tasks")
    def tasks_get():
        return JSONResponse({"items": store.list_tasks()}, headers=PRIVATE_HEADERS)

    @app.post("/api/tasks/run")
    def tasks_run(payload: dict):
        """手动触发一次，方便验证配置对不对（不等定时）。"""
        tid = (payload or {}).get("id")
        task = next((t for t in store.list_tasks() if t.get("id") == tid), None)
        if task is None:
            raise HTTPException(404, "任务不存在")
        # 有调度器就走调度器：和定时执行共用一把锁，避免同时调用两次模型
        runner = scheduler or store.Scheduler(run_task)
        try:
            got = runner.run_now(task)
        except ai.AIError as exc:
            return JSONResponse({"ok": False, "code": exc.code, "message": exc.message},
                                status_code=exc.status, headers=PRIVATE_HEADERS)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "message": f"{type(exc).__name__}: {exc}"},
                                status_code=500, headers=PRIVATE_HEADERS)
        if got is None:
            return JSONResponse({"ok": False, "message": "有任务正在执行，请稍后再试"},
                                status_code=409, headers=PRIVATE_HEADERS)
        ok, note = got
        return JSONResponse({"ok": ok, "note": note}, headers=PRIVATE_HEADERS)

    @app.get("/api/avatar")
    def avatar(u: str = Query(min_length=1, max_length=128)):
        blob = viewer.avatar(u)
        if not blob:
            raise HTTPException(404, "没有头像")
        return Response(blob, media_type="image/jpeg", headers={**PRIVATE_HEADERS,
                                                               "Cache-Control": "public, max-age=3600"})

    @app.get("/api/media/image")
    def media_image(md5: str = Query(pattern="^[0-9a-f]{32}$"), thumb: bool = False, v: str = ""):
        got = viewer.image_bytes(md5, thumb)
        if not got:
            raise HTTPException(404, "图片不在本地")
        mime, blob = got
        return Response(blob, media_type=mime,
                        headers={**PRIVATE_HEADERS, "Cache-Control": "public, max-age=86400"})

    @app.get("/api/media/video")
    def media_video(md5: str = Query(pattern="^[0-9a-f]{32}$")):
        path = viewer.video_file(md5)
        if not path:
            raise HTTPException(404, "视频不在本地")
        return FileResponse(path, media_type="video/mp4", headers=PRIVATE_HEADERS)

    @app.get("/api/media/cover")
    def media_cover(md5: str = Query(pattern="^[0-9a-f]{32}$")):
        path = viewer.video_cover(md5)
        if not path:
            raise HTTPException(404, "没有封面")
        return FileResponse(path, media_type="image/jpeg",
                            headers={**PRIVATE_HEADERS, "Cache-Control": "public, max-age=86400"})

    @app.get("/api/media/file")
    def media_file(name: str = Query(min_length=1, max_length=200),
                   size: int = Query(default=0, ge=0)):
        path = viewer.file_path(name, size)
        if not path:
            raise HTTPException(404, "文件不在本地")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=mime,
                            headers={**PRIVATE_HEADERS,
                                     "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}"})

    app.mount("/", StaticFiles(directory=WEB), name="web")
    app.state.viewer = viewer
    app.state.syncer = syncer
    log(f"[init] 初始化完成，用时 {time.time() - t_boot:.1f}s，开始监听 http://127.0.0.1:{port}")
    return app


def main():
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="本地聊天查看器（增量同步缓存）")
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--keys", type=Path, default=KEYS_PATH)
    parser.add_argument("--no-sync", action="store_true", help="不启动后台同步线程")
    parser.add_argument("--no-metrics", action="store_true", help="不写 metrics.csv 自监控")
    args = parser.parse_args()
    app = create_app(args.cache, args.source, args.keys, background=not args.no_sync,
                     port=args.port, metrics=not args.no_metrics)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
