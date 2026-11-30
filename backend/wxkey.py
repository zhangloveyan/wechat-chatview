# -*- coding: utf-8 -*-
"""微信本地库密钥提取（Windows，只读）。

首次启动时如果 config/keys.json 不存在，chatview 调用本模块从正在运行的
Weixin.exe 进程内存里把数据库密钥读出来，写成 keys.json，用户不必手工准备。

**全程只读，不碰微信**：
  - 用 OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION) 打开微信进程。
    这两个权限只能「读内存 / 查信息」，不能写内存、不能创建远程线程、不能注入
    代码；也不需要管理员权限（打开的是当前用户自己的进程）。
  - 用 ReadProcessMemory 把内存页读出来，在其中定位密钥，不改微信任何一个字节。
  - 不联网、不发消息、不动微信的任何磁盘文件。

**为什么只能读内存**：微信 4.x 的数据库密钥不在磁盘上，只在运行时缓存于
Weixin.exe 进程内存。磁盘上的 db_storage 里没有可直接解密的密钥文件。所以
唯一办法是「微信开着 → 读它的内存 → 找出密钥」。

两条提取路径（都只读）：
  1. Config.Cipher 扫描（4.1/4.2 主路径）：在内存里找 WCDB 的配置对象，顺指针
     取出存着密钥的 blob，异或还原后拿到候选密钥。
  2. 原始 hex 扫描（旧版/兜底）：直接在可读内存里找 `x'<64hex><32salt>'` 形态的
     密钥串。
每个候选密钥都用真实库首页的 HMAC 做判定式校验，只有校验通过才采用，杜绝误报。

格式与偏移量来自对微信 4.1/4.2（Windows x64）的研究，参考 im-mcp（MIT，见
README 致谢），代码为独立实现。大版本升级后偏移量可能失效，那时数据库密钥会
提取不到，chatview 会提示「重启微信后重试」。
"""
from __future__ import annotations

import ctypes
import glob
import hashlib
import hmac as hmac_mod
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

from Crypto.Cipher import AES

# ---------------------------------------------------------------- 常量
PAGE = 4096
SALT_SZ = 16
KEY_SZ = 32
IV_SZ = 16
RESERVE = 80                      # 页尾：IV(16) + HMAC(64)
SQLITE_HDR = b"SQLite format 3\x00"

WECHAT_PROC = "Weixin.exe"

# Config.Cipher 路径用到的常量（微信 4.1/4.2 Windows x64）
CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_BLOB_MAX = 1024
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
MAX_USER_ADDRESS = 0x0000_8000_0000_0000
CONFIG_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
# 旧版/兜底：内存里直接出现的 x'<enc_key><salt>' 串
RAW_HEX_RE = re.compile(rb"x'([0-9a-fA-F]{96,192})'")

# 图片 AES 密钥：内存里是 32 个 alnum 字符的 ASCII 串，取前 16 字节作 AES-128 key
V2_MAGIC = b"\x07\x08V2\x08\x07"

# OpenProcess 权限：只读内存 + 查询信息，没有任何写/注入权限
_PROCESS_VM_READ = 0x0010
_PROCESS_QUERY_INFORMATION = 0x0400
_MEM_COMMIT = 0x1000
_READABLE = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}
_WRITABLE = {0x04, 0x08, 0x40, 0x80}


class KeyExtractError(RuntimeError):
    """提取失败，message 面向用户，可直接显示。"""


# ---------------------------------------------------------------- 库文件 + 校验

def verify_enc_key(enc_key: bytes, page1: bytes) -> bool:
    """用库首页的 HMAC 校验候选密钥是否正确（SQLCipher 的标准校验）。"""
    salt = page1[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=KEY_SZ)
    hmac_data = page1[SALT_SZ:PAGE - RESERVE + IV_SZ]
    stored = page1[PAGE - 64:PAGE]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hm.digest() == stored


def collect_db_files(db_dir: str) -> tuple[list, dict]:
    """遍历 db_storage，返回 (db_files, salt_to_dbs)。

    db_files 每项：(rel, path, size, salt_hex, page1)
    salt_to_dbs：salt_hex -> [rel, ...]（同密钥的库共用一个 salt）
    """
    db_files: list = []
    salt_to_dbs: dict[str, list[str]] = {}
    for root, _dirs, files in os.walk(db_dir):
        for name in files:
            if not name.endswith(".db"):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
                if size < PAGE:
                    continue
                with open(path, "rb") as f:
                    page1 = f.read(PAGE)
            except OSError:
                continue
            rel = os.path.relpath(path, db_dir)
            salt = page1[:SALT_SZ].hex()
            db_files.append((rel, path, size, salt, page1))
            salt_to_dbs.setdefault(salt, []).append(rel)
    return db_files, salt_to_dbs


# ---------------------------------------------------------------- 数据目录探测

def auto_detect_db_dir() -> str | None:
    """自动定位 db_storage：读 %APPDATA%\\Tencent\\xwechat\\config\\*.ini，
    回退到「文档」目录，匹配 xwechat_files\\*\\db_storage；多账号取最近活跃的。"""
    if sys.platform != "win32":
        return None
    roots: list[str] = []
    cfg = os.path.join(os.environ.get("APPDATA", ""), "Tencent", "xwechat", "config")
    if os.path.isdir(cfg):
        for ini in glob.glob(os.path.join(cfg, "*.ini")):
            for enc in ("utf-8-sig", "utf-8", "gbk"):
                try:
                    with open(ini, "r", encoding=enc) as f:
                        content = f.read(1024).strip()
                    break
                except (UnicodeDecodeError, OSError):
                    content = None
                    continue
            if content and os.path.isdir(content):
                roots.append(content)
    doc = os.path.join(os.path.expanduser("~"), "Documents")
    if os.path.isdir(doc):
        roots.append(doc)

    found: list[str] = []
    for r in roots:
        for m in glob.glob(os.path.join(r, "xwechat_files", "*", "db_storage")):
            if os.path.isdir(m) and m not in found:
                found.append(m)
    if not found:
        return None
    found.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    return found[0]


# ---------------------------------------------------------------- 内存读取原语（只读）

def _kernel32():
    return ctypes.windll.kernel32


class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_uint64), ("AllocationBase", ctypes.c_uint64),
        ("AllocationProtect", ctypes.c_ulong), ("_pad1", ctypes.c_ulong),
        ("RegionSize", ctypes.c_uint64), ("State", ctypes.c_ulong),
        ("Protect", ctypes.c_ulong), ("Type", ctypes.c_ulong), ("_pad2", ctypes.c_ulong),
    ]


def _pids() -> list[int]:
    """按内存占用降序列出 Weixin.exe 的 PID（内存大的通常是主进程）。"""
    import subprocess
    r = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {WECHAT_PROC}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    out: list[tuple[int, int]] = []
    for line in r.stdout.strip().splitlines():
        if not line.strip():
            continue
        p = line.strip('"').split('","')
        if len(p) >= 5:
            try:
                pid = int(p[1])
                mem = int(p[4].replace(",", "").replace(" K", "").strip() or "0")
                out.append((pid, mem))
            except ValueError:
                continue
    out.sort(key=lambda x: x[1], reverse=True)
    return [pid for pid, _ in out]


def _read_mem(h, addr: int, size: int) -> bytes | None:
    buf = ctypes.create_string_buffer(size)
    n = ctypes.c_size_t(0)
    if _kernel32().ReadProcessMemory(h, ctypes.c_uint64(addr), buf, size, ctypes.byref(n)):
        return buf.raw[:n.value]
    return None


def _enum_regions(h, rw_only: bool = False, max_region: int = 500 * 1024 * 1024):
    """枚举已提交、可读（可选仅可写）的内存区域，返回 [(base, size), ...]。"""
    k = _kernel32()
    allowed = _WRITABLE if rw_only else _READABLE
    regs: list[tuple[int, int]] = []
    addr = 0
    mbi = _MBI()
    while addr < 0x7FFF_FFFF_FFFF:
        if k.VirtualQueryEx(h, ctypes.c_uint64(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        if mbi.State == _MEM_COMMIT and mbi.Protect in allowed and 0 < mbi.RegionSize < max_region:
            regs.append((mbi.BaseAddress, mbi.RegionSize))
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt
    return regs


def _open_read(pid: int):
    """只读打开进程。返回句柄或 None。"""
    return _kernel32().OpenProcess(_PROCESS_VM_READ | _PROCESS_QUERY_INFORMATION, False, pid)


def _iter_chunks(h, regions, chunk=2 * 1024 * 1024, overlap=0):
    """按块读内存，相邻块可留 overlap 重叠，避免目标串跨块被切断。"""
    for base, size in regions:
        off = 0
        tail = b""
        tail_base = base
        while off < size:
            cur = min(chunk, size - off)
            data = (tail + (_read_mem(h, base + off, cur) or b""))
            if data:
                yield (tail_base if tail else base + off), data
                if overlap:
                    tail = data[-overlap:]
                    tail_base = (tail_base if tail else base + off) + max(0, len(data) - overlap)
                else:
                    tail = b""
                    tail_base = base + off + cur
            else:
                tail = b""
                tail_base = base + off + cur
            off += cur


def _find_all(h, regions, needle: bytes) -> set[int]:
    addrs: set[int] = set()
    overlap = max(0, len(needle) - 1)
    for base, data in _iter_chunks(h, regions, overlap=overlap):
        pos = data.find(needle)
        while pos >= 0:
            addrs.add(base + pos)
            pos = data.find(needle, pos + 1)
    return addrs


def _u64(data: bytes, off: int) -> int:
    if off < 0 or off + 8 > len(data):
        return 0
    return struct.unpack_from("<Q", data, off)[0]


def _probable_key(b: bytes) -> bool:
    return len(b) == KEY_SZ and len(set(b)) >= 15 and b not in (b"\x00" * KEY_SZ, b"\xff" * KEY_SZ)


# ---------------------------------------------------------------- Config.Cipher 扫描

def _config_candidates(blob: bytes) -> list[tuple[str, str | None]]:
    """从一个 Config.Cipher blob 里解出 (enc_key_hex, salt_hex|None) 候选。"""
    if not blob or len(blob) > CONFIG_BLOB_MAX:
        return []
    decoded = bytes(v ^ CONFIG_XOR_MASK[i % len(CONFIG_XOR_MASK)] for i, v in enumerate(blob))
    out: list[tuple[str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()
    for m in CONFIG_LITERAL_RE.finditer(decoded):
        run = m.group(1).decode("ascii").lower()
        starts = [0]
        if len(run) > 96:
            starts += list(range(0, len(run) - 63, 32)) + [len(run) - 64]
        for start in dict.fromkeys(starts):
            if start < 0 or start + 64 > len(run):
                continue
            enc_hex = run[start:start + 64]
            try:
                if not _probable_key(bytes.fromhex(enc_hex)):
                    continue
            except ValueError:
                continue
            salt_hex = run[start + 64:start + 96] if start + 96 <= len(run) else None
            item = (enc_hex, salt_hex)
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _try_candidate(enc_hex, salt_hint, db_files, key_map, remaining) -> int:
    try:
        enc = bytes.fromhex(enc_hex)
    except ValueError:
        return 0
    if not _probable_key(enc):
        return 0
    matched = 0
    targets = [salt_hint] if salt_hint in remaining else list(remaining)
    for salt in targets:
        if salt not in remaining:
            continue
        for _rel, _p, _sz, s, page1 in db_files:
            if s == salt and verify_enc_key(enc, page1):
                key_map[salt] = enc_hex
                remaining.discard(salt)
                matched += 1
                break
    return matched


def _scan_config_cipher(h, regions, db_files, key_map, remaining) -> None:
    """只读：定位 WCDB Config.Cipher 对象，顺指针取 blob，解出并校验密钥。"""
    needle_addrs = _find_all(h, regions, CONFIG_CIPHER_NAME)
    if not needle_addrs:
        return
    patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(CONFIG_CIPHER_NAME)) for a in needle_addrs]
    seen_cand: set[tuple[str, str | None]] = set()
    for base, data in _iter_chunks(h, regions, overlap=0x80):
        if not remaining:
            break
        for pat in patterns:
            pos = data.find(pat)
            while pos >= 0:
                qaddr = base + pos
                node = _read_mem(h, qaddr - 0x10, 0x50)
                if (node and len(node) >= 0x40
                        and _u64(node, 0x10) in needle_addrs
                        and _u64(node, 0x18) == len(CONFIG_CIPHER_NAME)):
                    cfg_ptr = _u64(node, 0x28)
                    if 0x10000 <= cfg_ptr < MAX_USER_ADDRESS:
                        obj = _read_mem(h, cfg_ptr + 0x88, 0x28)
                        if obj and len(obj) >= 0x18:
                            dptr, dlen = _u64(obj, 0x8), _u64(obj, 0x10)
                            if 0 < dlen <= CONFIG_BLOB_MAX and 0x10000 <= dptr < MAX_USER_ADDRESS:
                                blob = _read_mem(h, dptr, int(dlen))
                                if blob and len(blob) == dlen:
                                    for enc_hex, salt_hint in _config_candidates(blob):
                                        if (enc_hex, salt_hint) in seen_cand:
                                            continue
                                        seen_cand.add((enc_hex, salt_hint))
                                        _try_candidate(enc_hex, salt_hint, db_files, key_map, remaining)
                pos = data.find(pat, pos + 1)


def _scan_raw_hex(h, regions, db_files, key_map, remaining) -> None:
    """兜底：内存里直接出现 x'<enc_key><salt>' 的旧格式。"""
    for _base, data in _iter_chunks(h, regions, overlap=0xC0):
        if not remaining:
            break
        for m in RAW_HEX_RE.finditer(data):
            hex_str = m.group(1).decode()
            if len(hex_str) < 96:
                continue
            enc_hex, salt = hex_str[:64], hex_str[64:96]
            if salt not in remaining:
                continue
            try:
                enc = bytes.fromhex(enc_hex)
            except ValueError:
                continue
            for _rel, _p, _sz, s, page1 in db_files:
                if s == salt and verify_enc_key(enc, page1):
                    key_map[salt] = enc_hex
                    remaining.discard(salt)
                    break


def extract_db_keys(db_files: list, salt_to_dbs: dict, log=lambda *a: None) -> dict[str, str]:
    """从微信进程内存提取所有库的密钥，返回 {salt_hex: enc_key_hex}。

    先走 Config.Cipher 主路径，没覆盖全再走原始 hex 兜底。只读打开进程。
    """
    if sys.platform != "win32":
        raise KeyExtractError("密钥提取仅支持 Windows 版微信")
    pids = _pids()
    if not pids:
        raise KeyExtractError("没检测到正在运行的微信（Weixin.exe）。请先打开并登录微信，再启动 chatview。")

    key_map: dict[str, str] = {}
    remaining = set(salt_to_dbs.keys())
    t0 = time.time()

    # 第一轮：Config.Cipher（主路径）
    for pid in pids:
        if not remaining:
            break
        h = _open_read(pid)
        if not h:
            log(f"[wxkey] 打不开进程 PID={pid}，跳过")
            continue
        try:
            _scan_config_cipher(h, _enum_regions(h), db_files, key_map, remaining)
        finally:
            _kernel32().CloseHandle(h)

    # 第二轮：原始 hex 兜底（仅在还有未解出的库时）
    if remaining:
        for pid in pids:
            if not remaining:
                break
            h = _open_read(pid)
            if not h:
                continue
            try:
                _scan_raw_hex(h, _enum_regions(h), db_files, key_map, remaining)
            finally:
                _kernel32().CloseHandle(h)

    log(f"[wxkey] 数据库密钥：{len(key_map)}/{len(salt_to_dbs)} 个 salt，用时 {time.time()-t0:.1f}s")
    if not key_map:
        raise KeyExtractError(
            "没能从微信进程内存读到数据库密钥。请确认微信已登录；若刚升级过微信版本，"
            "密钥格式可能变了，暂时无法自动提取。"
        )
    return key_map


# ---------------------------------------------------------------- 图片密钥

def _find_v2_samples(attach_dir: Path) -> list[bytes]:
    """优先取近期缩略图，必要时用其他 .dat 补齐两个不同的 V2 首块。"""
    cands: list[tuple[bool, float, str]] = []
    dirs = [str(attach_dir)]
    while dirs:
        try:
            with os.scandir(dirs.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append(entry.path)
                        elif entry.name.endswith(".dat"):
                            # Windows 目录项已有时间戳，避免为每张图片单独查询。
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                            cands.append((entry.name.endswith("_t.dat"), mtime, entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    cands.sort(reverse=True)
    samples: list[bytes] = []
    for _thumb, _mt, path in cands:
        try:
            with open(path, "rb") as f:
                head = f.read(31)
        except OSError:
            continue
        if head[:6] == V2_MAGIC and len(head) >= 31:
            block = head[15:31]
            if block not in samples:
                samples.append(block)
                if len(samples) == 2:
                    break
    return samples


def _image_key_hit(key16: bytes, cipher_block: bytes) -> str | None:
    try:
        dec = AES.new(key16, AES.MODE_ECB).decrypt(cipher_block)
    except Exception:  # noqa: BLE001
        return None
    if dec[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if dec[:4] == b"\x89PNG":
        return "png"
    if dec[:4] == b"RIFF" and dec[8:12] == b"WEBP":
        return "webp"
    if dec[:3] == b"GIF":
        return "gif"
    if dec[:4] == b"wxgf":
        return "wxgf"
    return None


def _derive_image_key(account: Path, log, samples: list[bytes] | None = None) -> tuple[str, int]:
    # 派生思路参考 ChatTrace，候选选择与多样本校验为独立实现：
    # https://github.com/qiaodogbear/ChatTrace/blob/main/src/chattrace/service/image_key.py
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise KeyExtractError("未设置 APPDATA，无法定位 kvcomm 目录")
    kvcomm = Path(appdata) / "Tencent" / "xwechat" / "net" / "kvcomm"
    pattern = re.compile(r"key_([0-9]+)_.+\.statistic", re.IGNORECASE)
    try:
        with os.scandir(kvcomm) as entries:
            codes = {int(match[1]) for entry in entries
                     if (match := pattern.fullmatch(entry.name)) and entry.is_file()}
    except (FileNotFoundError, NotADirectoryError):
        raise KeyExtractError("微信 kvcomm 目录不存在") from None
    except OSError:
        raise KeyExtractError("无法读取微信 kvcomm 目录") from None
    if not codes:
        raise KeyExtractError("微信 kvcomm 目录中没有 key_<code>_*.statistic 候选文件")

    if samples is None:
        samples = _find_v2_samples(account / "msg" / "attach")
    if not samples:
        raise KeyExtractError("账号附件中没有可用于校验的 V2 图片样本")
    if len(samples) == 1:
        log("[wxkey] 图片密钥离线推导：只有 1 个不同的 V2 密文块，使用单样本校验")

    wxid, _, suffix = account.name.rpartition("_")
    if not wxid or not re.fullmatch(r"[0-9a-fA-F]{4}", suffix):
        wxid, suffix = account.name, ""
    # 后缀只用来优先选候选，是否可用仍由图片魔数决定。
    preferred = {code for code in codes
                 if hashlib.md5(str(code).encode("ascii")).hexdigest()[:4] == suffix.lower()}
    for group in (preferred, codes - preferred):
        hits = []
        for code in group:
            aes = hashlib.md5(f"{code}{wxid}".encode("utf-8")).hexdigest()
            if all(_image_key_hit(aes[:16].encode("ascii"), block) for block in samples):
                hits.append((aes, code & 0xff))
        if len(hits) > 1:
            raise KeyExtractError("多个 kvcomm 候选通过 V2 图片校验，无法确定唯一密钥")
        if hits:
            aes, xor = hits[0]
            log(f"[wxkey] 图片密钥来源：离线推导（{len(samples)} 个 V2 密文块已校验，{aes[:4]}…{aes[-4:]}）")
            return aes, xor
    raise KeyExtractError("所有 kvcomm 候选均未通过 V2 图片魔数校验")


def ensure_image_key(db_dir: str, keys: dict, log=lambda *a: None) -> tuple[str, int] | None:
    """启动时检查已有配置里的图片密钥，需要时重新离线推导。

    三种情况要重推导：
      - 缺 AES；
      - AES 解不开当前账号的 V2 图片（换了账号、微信重新生成了 code）；
      - 缺 XOR（旧配置只存了 AES。XOR = code & 0xff 因账号而异，不能一直按 0x52 猜）。
    每次启动都校验，所以不再需要设置页的「刷新图片密钥」按钮：重启即重读。
    返回需要写回的 (AES, XOR)；已有密钥可用或推导失败时返回 None（原因已写日志）。
    """
    account = Path(db_dir).absolute().parent
    aes = keys.get("image_aes_key") or ""
    samples = _find_v2_samples(account / "msg" / "attach")
    if not aes:
        reason = "配置里没有图片密钥"
    elif samples and not all(_image_key_hit(aes.encode("ascii", "ignore")[:16], b) for b in samples):
        reason = "已有图片密钥解不开当前账号的图片"
    elif keys.get("image_xor_key") is None:
        reason = "配置里缺图片 XOR 值（旧配置）"
    else:
        log(f"[wxkey] 图片密钥校验通过（{len(samples)} 个 V2 密文块）" if samples
            else "[wxkey] 没有 V2 图片样本，沿用已有图片密钥")
        return None
    log(f"[wxkey] {reason}，重新离线推导…")
    try:
        return _derive_image_key(account, log, samples)
    except KeyExtractError as exc:
        log(f"[wxkey] 图片密钥离线推导失败：{exc}")
        return None


# 图片密钥候选：独立的 32 位字母数字串。用 translate + find 在 C 层找，
# 比等价正则 (?<!alnum)[0-9A-Za-z]{32}(?!alnum) 快约 6 倍（实测主进程 600MB：1.4s vs 8.8s）。
_ALNUM = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ALNUM_TABLE = bytes(0x61 if i in _ALNUM else 0 for i in range(256))
_RUN32 = b"a" * 32


def _image_key_candidates(data: bytes):
    t = data.translate(_ALNUM_TABLE)
    pos = t.find(_RUN32)
    while pos >= 0:
        end = t.find(b"\0", pos)
        if end < 0:
            end = len(t)
        if end - pos == 32 and (pos == 0 or t[pos - 1] == 0):
            yield data[pos:pos + 32]
        pos = t.find(_RUN32, end)


def _scan_image_key_once(pids: list[int], sample: bytes) -> tuple[str | None, int]:
    """把所有微信进程的可写内存扫一遍。返回 (密钥或 None, 扫描字节数)。"""
    rejected: set[bytes] = set()
    scanned = 0
    for pid in pids:                  # 按工作集降序扫描，优先检查主进程
        h = _open_read(pid)
        if not h:
            continue
        try:
            for b, size in _enum_regions(h, rw_only=True):
                data = _read_mem(h, b, size)
                if not data:
                    continue
                scanned += len(data)
                for cand in _image_key_candidates(data):
                    if cand in rejected:
                        continue
                    if _image_key_hit(cand[:16], sample):
                        return cand.decode("ascii"), scanned
                    rejected.add(cand)
        finally:
            _kernel32().CloseHandle(h)
    return None, scanned


def extract_image_key(db_dir: str, log=lambda *a: None) -> tuple[tuple[str, int | None] | None, str]:
    """返回 ((AES, 可选 XOR), 失败原因)，先离线推导，再单轮扫描内存。"""
    account = Path(db_dir).absolute().parent
    # 每次读取当前附件，两条路径共用样本，避免沿用旧密文。
    samples = _find_v2_samples(account / "msg" / "attach")
    try:
        return _derive_image_key(account, log, samples), ""
    except KeyExtractError as exc:
        offline_failure = f"离线推导失败：{exc}"
        log(f"[wxkey] 图片密钥{offline_failure}")

    if not samples:
        memory_failure = "内存扫描未命中（缺少 V2 图片校验样本，已跳过）"
    elif sys.platform != "win32":
        memory_failure = "内存扫描未命中（仅支持 Windows，已跳过）"
    elif not (pids := _pids()):
        memory_failure = "内存扫描未命中（微信进程未运行）"
    else:
        t0 = time.monotonic()
        key, scanned = _scan_image_key_once(pids, samples[0])
        elapsed = time.monotonic() - t0
        if key:
            log(f"[wxkey] 图片密钥来源：内存扫描（{key[:4]}…{key[-4:]}，用时 {elapsed:.1f}s）")
            return (key, None), ""
        if scanned:
            memory_failure = f"内存扫描未命中（单轮读取 {scanned >> 20} MiB，用时 {elapsed:.1f}s）"
        else:
            memory_failure = "内存扫描未命中（未读到可写内存区域）"
    log(f"[wxkey] 图片密钥未取到：{memory_failure}")
    return None, f"{offline_failure}。{memory_failure}。"


# ---------------------------------------------------------------- 编排：写 keys.json

def build_keys(keys_path: Path, db_dir: str | None = None,
               want_image: bool = True, log=lambda *a: None) -> dict:
    """提取密钥并写 keys.json（chatview 格式）。

    返回 {ok, db_dir, written, total, image, error}。失败时 ok=False、error 面向用户。
    """
    try:
        if not db_dir:
            db_dir = auto_detect_db_dir()
        if not db_dir or not os.path.isdir(db_dir):
            raise KeyExtractError(
                "没找到微信数据目录（db_storage）。可用环境变量 WECHAT_DB 或 --source 指定。")

        db_files, salt_to_dbs = collect_db_files(db_dir)
        if not db_files:
            raise KeyExtractError(f"{db_dir} 里没有可解密的 .db 文件。")

        log(f"[wxkey] 正在读取微信进程获取密钥（只读，不修改微信）…")
        key_map = extract_db_keys(db_files, salt_to_dbs, log)

        result: dict = {}
        for rel, _p, sz, salt, _page1 in db_files:
            if salt in key_map:
                result[rel] = {"enc_key": key_map[salt], "salt": salt,
                               "size_mb": round(sz / 1024 / 1024, 1)}
        result["_db_dir"] = str(db_dir).replace("\\", "/")

        image = None
        if want_image:
            log("[wxkey] 尝试读取图片密钥（优先离线推导）…")
            try:
                image, _ = extract_image_key(db_dir, log)
            except Exception as exc:  # noqa: BLE001 - 图片密钥是可选项，失败不影响主流程
                log(f"[wxkey] 图片密钥未取到：读取出错（{type(exc).__name__}）")
            if image:
                aes, xor = image
                result["image_aes_key"] = aes
                if xor is not None:
                    result["image_xor_key"] = xor

        keys_path = Path(keys_path)
        keys_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = keys_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, keys_path)
        log(f"[wxkey] 已写入 {keys_path}（{len(key_map)} 个库密钥"
            f"{'，含图片密钥' if image else '，无图片密钥'}）")
        return {"ok": True, "db_dir": result["_db_dir"], "written": len(key_map),
                "total": len(salt_to_dbs), "image": bool(image), "error": None}
    except KeyExtractError as exc:
        log(f"[wxkey] 提取失败：{exc}")
        return {"ok": False, "db_dir": db_dir, "written": 0, "total": 0,
                "image": False, "error": str(exc)}


def main() -> int:
    import argparse
    from sync import KEYS_PATH
    ap = argparse.ArgumentParser(description="从运行中的微信进程内存提取数据库密钥（只读）")
    ap.add_argument("--keys", type=Path, default=KEYS_PATH, help="写入的 keys.json 路径")
    ap.add_argument("--source", default=None, help="db_storage 目录；省略则自动探测")
    ap.add_argument("--no-image", action="store_true", help="不提取图片密钥")
    args = ap.parse_args()
    res = build_keys(args.keys, args.source, want_image=not args.no_image, log=print)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
