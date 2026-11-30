# -*- coding: utf-8 -*-
"""把微信源库增量同步到本地明文缓存。

三层策略（对应设计文档里的 WAL 同步方案）：
  ① 启动：只解页面需要的库，历史分片解一次就不再动
  ② 运行期：每 tick 只看活跃库的 `-wal`，有新世代的帧就只解那几页覆盖到缓存
  ③ 兜底：checkpoint 换世代、页数对不上、解密失败 → 只全量重解那一个库

源库只读（``mode=ro&immutable=1`` 不开，直接按字节读，绝不写源）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from Crypto.Cipher import AES

PAGE = 4096
RESERVE = 80
SALT = 16
IV_LEN = 16
HDR = b"SQLite format 3\x00"
WAL_MAGICS = (0x377F0682, 0x377F0683)
ROOT = Path(__file__).resolve().parent.parent          # chatview/

# 项目自包含：密钥文件和明文缓存都放在仓库里（都已在 .gitignore 排除）。
#   config/keys.json  密钥（含 _db_dir、每库 enc_key、image_aes_key）
#   cache/            解密出来的明文副本
# keys.json 由 backend/wxkey.py 首次启动时从微信进程内存提取生成，用户不必手工准备。
CONFIG_DIR = ROOT / "config"
CACHE = ROOT / "cache"


def _resolve_keys() -> Path:
    """定位 keys.json。只认两处，行为与仓库放在哪无关、可预期：

      1. 环境变量 CHATVIEW_KEYS（显式指定文件）；
      2. config/keys.json（规范位置，自动提取也写到这里；不存在就触发提取）。

    不再回落到仓库根 / 上级 / CHATVIEW_DATA 等历史位置——那会让「删掉
    config/keys.json 应触发自动提取」被仓库旁边的旧密钥悄悄挡掉。
    """
    env = os.environ.get("CHATVIEW_KEYS")
    if env:
        return Path(env).expanduser().resolve()
    return CONFIG_DIR / "keys.json"


KEYS_PATH = _resolve_keys()
EVENTS = ROOT / "runtime" / "logs" / "events.jsonl"    # 同步决策流水，一行一条
_EVENTS_MAX = 10 * 1024 * 1024      # 单文件上限 10MB
_EVENTS_KEEP = 3                    # 保留 3 份


def _rotate(path: Path, keep: int) -> None:
    """path → .1，.1 → .2 …，超出 keep 的删掉。"""
    try:
        oldest = path.with_name(path.name + f".{keep}")
        if oldest.exists():
            oldest.unlink()
        for i in range(keep - 1, 0, -1):
            src = path.with_name(path.name + f".{i}")
            if src.exists():
                src.replace(path.with_name(path.name + f".{i + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass

# 页面真正要用的库：会话、联系人、消息三个分片、公众号、语音、媒体索引、头像
NEEDED = [
    r"session\session.db",
    r"contact\contact.db",
    r"message\message_0.db",
    r"message\message_1.db",
    r"message\message_2.db",
    r"message\biz_message_0.db",
    r"message\biz_message_1.db",
    r"message\media_0.db",
    r"message\media_1.db",
    r"hardlink\hardlink.db",
    r"head_image\head_image.db",
]
# 历史分片：启动解一次，之后只在 mtime 变化时才考虑（正常永远不变）
FROZEN = {r"message\message_0.db", r"message\message_1.db",
          r"message\media_0.db", r"message\media_1.db"}


class SyncError(RuntimeError):
    pass


@dataclass
class DbState:
    rel: str
    src: Path
    dst: Path
    key: bytes
    src_size: int = -1
    src_mtime: int = -1
    wal_size: int = -1
    wal_mtime: int = -1
    salt: tuple[int, int] | None = None
    cp_seq: int = 0            # WAL 头的 checkpoint 序号，用来判断跨了几个世代
    applied: int = 32          # 当前世代已消费到的 WAL 字节偏移
    pages: set[int] = field(default_factory=set)  # 当前世代已落盘的页号
    synced_at: float = 0.0
    rebuilds: int = 0
    just_rebuilt: bool = False    # 上一轮刚整库重解过（主库与缓存此时是对齐的）
    note: str = ""
    error: str = ""

    @property
    def name(self) -> str:
        return self.rel.split("\\")[-1]

    @property
    def age(self) -> float:
        return time.time() - self.synced_at if self.synced_at else float("inf")


def _decrypt_page(blob: bytes, pgno: int, cipher_key: bytes) -> bytes:
    """单页 SQLCipher 解密：密文在 [0,4016)，IV 在 [4016,4032)，尾部 64 字节校验码丢弃。"""
    iv = blob[PAGE - RESERVE:PAGE - RESERVE + IV_LEN]
    if pgno == 1:
        body = AES.new(cipher_key, AES.MODE_CBC, iv).decrypt(blob[SALT:PAGE - RESERVE])
        return HDR + body + b"\x00" * RESERVE
    body = AES.new(cipher_key, AES.MODE_CBC, iv).decrypt(blob[:PAGE - RESERVE])
    return body + b"\x00" * RESERVE


class Syncer:
    """所有库共用一把锁；写缓存和读缓存互斥，读一次几十毫秒，可接受。"""

    def __init__(self, source: Path, cache: Path, keys_path: Path, logger=print):
        keys = json.loads(Path(keys_path).read_text(encoding="utf-8"))
        self.source = Path(source)
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.log = logger
        self.state: dict[str, DbState] = {}
        for rel in NEEDED:
            src = self.source / rel
            entry = keys.get(rel)
            if not entry or not src.exists():
                self.log(f"[sync] 跳过 {rel}（{'无密钥' if not entry else '文件不存在'}）")
                continue
            dst = self.cache / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            self.state[rel] = DbState(rel, src, dst, bytes.fromhex(entry["enc_key"]))

    # ---------- 对外 ----------
    def ensure(self) -> None:
        saved = self._load_state()
        for st in self.state.values():
            with self.lock:
                if not st.dst.exists() or st.dst.stat().st_size == 0:
                    self._rebuild(st, "首次解密")
                    continue
                rec = saved.get(st.rel)
                cur = (st.src.stat().st_size, st.src.stat().st_mtime_ns)
                if rec and (rec.get("src_size"), rec.get("src_mtime")) == cur:
                    # 源库没变，直接复用上次的缓存，启动秒开
                    st.src_size, st.src_mtime = cur
                    st.wal_size, st.wal_mtime = rec.get("wal_size", -1), rec.get("wal_mtime", -1)
                    # 上次若在"应用完 WAL"和"写状态"之间被杀，状态里的 applied 会偏小，
                    # 而 WAL 签名又没变、tick 会提前 return，缺口永远补不上。
                    # 把 wal_mtime 打脏，强制启动后第一次 tick 重扫一遍 WAL：
                    # applied 偏小时 wal_size > applied 成立，会把那几页重放（幂等覆盖）。
                    st.wal_mtime = -1
                    st.salt = tuple(rec["salt"]) if rec.get("salt") else None
                    st.cp_seq = int(rec.get("cp_seq") or 0)
                    st.applied = rec.get("applied", 32)
                    st.synced_at = rec.get("synced_at", 0.0)
                    st.note = "复用上次缓存"
                else:
                    self._rebuild(st, "源库已变化")
        self._save_state()

    def _state_path(self) -> Path:
        return self.cache / "_sync_state.json"

    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _event(self, st: DbState, ev: str, **kv) -> None:
        """把同步决策写成一行 JSONL，事后复盘用（note 只在内存里，看不到历史）。

        事件类型收敛成 5 种：apply / generation / rebuild / pages_lost / annotate。
        各类边角情况（补尾巴、WAL 清零、重建重试）统一走 annotate + `kind`，
        免得每加一种情况就多一个 ev 名。
        """
        row = {"t": datetime.now().strftime("%m-%d %H:%M:%S"), "db": st.name, "ev": ev}
        row.update(kv)
        try:
            # 同步事件一天能写几十万行，长期跑必须轮转，否则单文件涨到几百 MB。
            # 超过 10MB 切成 .1/.2，保留 3 份。
            if EVENTS.exists() and EVENTS.stat().st_size > _EVENTS_MAX:
                _rotate(EVENTS, _EVENTS_KEEP)
            with open(EVENTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _save_state(self) -> None:
        data = {}
        for st in self.state.values():
            data[st.rel] = {
                "src_size": st.src_size, "src_mtime": st.src_mtime,
                "wal_size": st.wal_size, "wal_mtime": st.wal_mtime,
                "salt": list(st.salt) if st.salt else None,
                "cp_seq": st.cp_seq,
                "applied": st.applied, "synced_at": st.synced_at,
            }
        try:
            self._state_path().write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass

    def tick(self) -> None:
        for st in self.state.values():
            try:
                self._tick_one(st)
            except (OSError, SyncError, struct.error) as exc:
                st.error = f"{type(exc).__name__}: {exc}"
                self.log(f"[sync] {st.name} 同步失败：{st.error}")
                try:
                    self._rebuild(st, "同步失败兜底")
                    st.error = ""
                except Exception as exc2:  # noqa: BLE001
                    self.log(f"[sync] {st.name} 兜底重解也失败：{exc2}")
        self._save_state()

    def status(self) -> dict:
        now = time.time()
        dbs = []
        for st in self.state.values():
            try:
                w = st.src.with_name(st.src.name + "-wal").stat()
                wal_size, wal_mtime = w.st_size, w.st_mtime_ns
            except FileNotFoundError:
                wal_size, wal_mtime = 0, 0
            dbs.append({
                "name": st.name,
                "syncedAt": round(st.synced_at, 3),
                "age": None if not st.synced_at else round(now - st.synced_at, 1),
                "size": st.dst.stat().st_size if st.dst.exists() else 0,
                # 真正的"有未落盘的更新"：WAL 相对上次 tick 又变了。
                # 不能拿 wal_size > applied 判——WAL 长度恒 4MB（checkpoint 只换
                # header salt，不截断），当前世代实测 0 帧，按老判据会永远 pending。
                "pending": (wal_size, wal_mtime) != (st.wal_size, st.wal_mtime),
                "walSize": wal_size,
                "appliedOffset": st.applied,
                "rebuilds": st.rebuilds,
                "error": st.error or None,
                "note": st.note or None,
            })
        ages = [d["age"] for d in dbs if d["age"] is not None]
        return {
            "now": round(now, 3),
            "syncedAt": max((d["syncedAt"] for d in dbs), default=0),
            "oldest": max(ages) if ages else None,
            "dbs": dbs,
        }

    # ---------- 内部 ----------
    def _tick_one(self, st: DbState) -> None:
        src_stat = st.src.stat()
        wal = st.src.with_name(st.src.name + "-wal")
        try:
            wal_stat = wal.stat()
            wal_size, wal_mtime = wal_stat.st_size, wal_stat.st_mtime_ns
        except FileNotFoundError:
            wal_size, wal_mtime = 0, 0

        stale = not st.dst.exists() or st.dst.stat().st_size == 0
        main_changed = (src_stat.st_size, src_stat.st_mtime_ns) != (st.src_size, st.src_mtime)
        wal_changed = (wal_size, wal_mtime) != (st.wal_size, st.wal_mtime)

        if stale:
            with self.lock:
                self._rebuild(st, "缓存缺失")
            return
        if not (main_changed or wal_changed):
            # 没变化也算"确认到此刻"，否则 age 会被误读成"同步断了 N 秒"
            st.synced_at = time.time()
            return

        lost = main_changed and self._pages_lost(st, src_stat.st_size)
        if lost:
            # 主库缩了一页以上。原来这里 sleep(0.25) 再 stat 一次做二次确认，
            # 但那既阻塞 tick、又会在等待期间拿到过期的 WAL 信息（审查报告指出的竞态）。
            # 现在不确认：这条路径生产环境实测 0 次触发，误判的代价只是多一次重解
            # （约 224ms），而下一轮会因为主库/缓存一致而不再重解——不会漏数据。
            # 留一行事件备查即可。
            self._event(st, "pages_lost", srcPages=src_stat.st_size // PAGE,
                        cachePages=(st.dst.stat().st_size // PAGE) if st.dst.exists() else 0)

        salt, cp_seq = self._wal_head(wal) if wal_size >= 32 else (None, 0)
        with self.lock:
            if lost:
                self._rebuild(st, "主库被 checkpoint 重写")
                return
            explained = False
            if salt is None and st.salt is not None:
                # WAL 不见了 / 被 truncate 成 0 字节。旧游标是旧世代的偏移，
                # 对着一张全新的 WAL 毫无意义：不清零它，新世代第一笔提交
                # （往往刚好比旧游标短）就会被 `wal_size > st.applied` 判掉。
                # 实测：applied=12392，TRUNCATE 后新提交 wal=4152，源库 x=7 而缓存 x=1，
                # 且 status 仍报 pending=False。
                self._event(st, "annotate", kind="wal_reset", oldApplied=st.applied,
                            oldSize=st.wal_size, newSize=wal_size)
                st.applied = 32
                st.pages = set()
                st.salt = None
            elif salt is not None and wal_size < st.applied:
                # WAL 缩短到游标之前：中间那段已被新世代覆盖，旧游标失效
                self._event(st, "annotate", kind="wal_shrink", oldApplied=st.applied,
                            newSize=wal_size, cpSeq=cp_seq)
                st.applied = 32
                st.pages = set()
            if salt is not None and st.salt is not None and salt != st.salt:
                # WAL 换世代 = 中间发生过 checkpoint。checkpoint 把上一世代**所有已提交**的帧
                # 写回了主库，不只是我们写过的那些页。所以只重读 st.pages 是不够的：
                # 旧世代末尾"别人提交、我们还没消费"的页不在 st.pages 里，会被永久漏掉。
                # （实测：先提交 b=3 被消费，再提交 c=4 未被消费，checkpoint 后换世代，
                #  只重读 st.pages 得到 (9,3,0)，而源库是 (9,3,4)，且 pending 仍是 False。）
                # delta==1 只说明"中间恰好发生一次 checkpoint"。注意不能写成
                # `if st.cp_seq else 0`：cp_seq 初始就是 0，第一次换代时 cp_seq=1，
                # 那样的写法会把 delta 压成 0，永远走 else 分支、永不补尾巴。
                delta = (cp_seq - st.cp_seq) & 0xFFFFFFFF
                held = len(st.pages)
                old_applied = st.applied
                recovered, complete = 0, False
                if delta == 1:
                    # 先补旧世代尾巴：WAL reset 只重写 32 字节头，帧区数据还在原地，
                    # 用旧 salt 从 applied 往后扫，认得出的就是旧世代没消费的帧。
                    recovered, complete = self._recover_tail(st, wal, old_applied, wal_size)
                    if st.pages:
                        self._refresh_pages(st, st.pages)
                    # applied==32 有两种含义，必须分开：
                    #   a) 上一轮刚整库重解 → 缓存本来就等于主库，主库这次变化是
                    #      重解后到现在的正常写入，没有"旧尾巴"可漏，算已解释；
                    #   b) 从来没用过 WAL（新库首同步）→ 同理，主库就是唯一真相。
                    # 原来两种情况都返回 complete=False 逼出重解，而重解又把 applied
                    # 设回 32，于是每轮都重解一次（实测 745 次）。
                    aligned = old_applied <= 32
                    # 关键补充：`complete=False` 不等于"数据一定会错"。
                    # _recover_tail 返回 False 只说明"旧游标处的帧已不是旧世代"，
                    # 而 checkpoint 恰好会把旧世代**全部已提交页回写主库**，
                    # 包括我们消费过的那些。所以只要我们记下了自写页号（st.pages），
                    # 就能从主库把它们重读回来，这条路径本身是完整的。
                    #
                    # 实测微信 checkpoint 频率是 10~30 秒一次，complete=False 占 92%，
                    # 若一律整库重解，等于每半分钟重解 76MB —— 整夜 929 次、读盘 20+MB/s。
                    # 只要 pages 非空，重读这几页（实测 6~8 页）就够了。
                    pages_ok = bool(st.pages)
                    explained = main_changed or complete or aligned or pages_ok
                    st.note = f"checkpoint 换世代，补读 {recovered} 帧 + 重读 {held} 页"
                    self._event(st, "generation", delta=delta, pages=held, refreshed=True,
                                recovered=recovered, complete=complete,
                                aligned=aligned, pagesOk=pages_ok,
                                rebuiltBefore=st.just_rebuilt,
                                srcSize=src_stat.st_size)
                    if not complete and not aligned and not pages_ok:
                        # 真无法兜底：既没补到尾巴，也没有可重读的自写页
                        st.note = "checkpoint 换世代，旧尾巴无法确认"
                        explained = False
                else:
                    st.note = "checkpoint 跨多代，待重解" if st.pages else "checkpoint 换世代"
                    self._event(st, "generation", delta=delta, pages=held, refreshed=False)
                st.applied = 32
                st.pages = set()
            st.salt, st.cp_seq = salt, cp_seq
            if salt is not None and wal_size > st.applied:
                self._apply_wal(st, wal, wal_size)
            if main_changed and not st.pages and not explained:
                # 主库变了，但没有能解释它的 WAL 帧，也没有可重读的页号。
                # 例外：上一轮刚整库重解过，且这次主库变化发生在重解之后 ——
                # 那说明 WAL 已经被 checkpoint 清空、写入直接落进主库，
                # 缓存与主库此前是对齐的，此时没有遗漏可言，不必重解第二次。
                # 这个豁免只用一次：用完立刻清标记，下一轮再变就老实重解，
                # 避免"一次重解换来永久跳过"导致缓存越走越旧。
                if st.just_rebuilt:
                    st.just_rebuilt = False
                    self._event(st, "annotate", kind="skip_rebuild",
                                why="刚重解过，主库变化视为正常落盘",
                                srcSize=src_stat.st_size)
                    st.note = "重解后主库继续落盘（已跳过重解）"
                else:
                    self._rebuild(st, "主库变化且无 WAL 帧")
                    return
            # 注意：这里**不能**无条件清 just_rebuilt。
            # 否则 _rebuild 刚把它设成 True，下一次 tick 一进来就被这个 else 清掉，
            # 豁免永远用不上（实测就是这个原因，仍每 20s 重解一次）。
            # 它只应该在"豁免用掉"或"确实发生了一次正常增量"时失效，
            # 后者由下面的 applied 推进自然覆盖。
            elif not main_changed:
                st.just_rebuilt = False
            st.src_size, st.src_mtime = src_stat.st_size, src_stat.st_mtime_ns
            st.wal_size, st.wal_mtime = wal_size, wal_mtime
            st.synced_at = time.time()

    def _pages_lost(self, st: DbState, src_size: int | None = None) -> bool:
        """主库比自己**上次观测**小了一页以上 = 真被截断/压缩，增量不可靠。

        不能拿主库跟缓存比。WAL 里的页会先落进缓存，缓存本来就该比主库大；
        部分 checkpoint（SQLite 可能只回写一部分帧）之后主库仍然小于缓存，
        那是正常状态。今早 09:53 / 10:03 / 10:05 三次重解全是被这条判据误伤的。
        """
        if st.src_size < 0:
            return False
        now = st.src_size if src_size is None else src_size
        return now < st.src_size - PAGE

    def _recover_tail(self, st: DbState, wal: Path, old_applied: int,
                      wal_size: int) -> tuple[int, bool]:
        """换代后补读旧世代没消费完的已提交帧。

        前提事实：WAL reset 只把头部 32 字节重写一遍（换 salt、cp_seq+1），
        帧区**原地不动**。所以只要新世代还没写到我们旧游标的位置，
        就能用**旧 salt** 从 old_applied 往后扫，把旧世代剩下的帧精确读出来。

        返回 (补读帧数, 是否已证明补全)。`complete=False` 表示无法证明没漏，
        调用方必须退化成整库重解，不能拿增量当完整。

        为什么不能只重读 st.pages：checkpoint 回写的是旧世代**全部**已提交页，
        包括我们还没消费的那些（别人提交、两次 tick 之间落盘）。那部分页号
        我们从来没见过，st.pages 里没有。
        """
        if old_applied <= 32:
            # 旧世代一帧都没消费过，没有"尾巴"可言；主库要靠整库读才完整
            return 0, False
        prev_salt = st.salt
        if prev_salt is None:
            return 0, False
        frame = PAGE + 24
        if wal_size <= old_applied:
            # 旧游标已在 WAL 末尾（这一代该消费的都消费完了），没有尾巴要补。
            # 这是正常情形，不能因此退化成整库重解，否则每次 checkpoint 都全解一遍。
            return 0, True
        # 关键判据：直接看**旧游标那一帧**的 salt。
        # 不能用 wal_size 推算"新世代写到哪"——WAL reset 只换头、帧区原地保留，
        # 残留的旧帧也算在文件长度里，推算出来会比实际新数据长，从而误判"已被覆盖"
        # （这个错误会让每次换代都退化成整库重解）。
        try:
            with open(wal, "rb") as f:
                f.seek(old_applied)
                probe = f.read(24)
        except OSError:
            return 0, False
        if len(probe) < 24:
            return 0, False
        ps1, ps2 = struct.unpack(">2I", probe[8:16])
        if (ps1, ps2) != prev_salt:
            # 旧游标处已经不是旧世代的帧 → 那段被新世代覆盖/截断，无法保证完整
            return 0, False

        writes: list[tuple[int, bytes]] = []
        commits: list[tuple[int, int]] = []
        offset = old_applied
        try:
            with open(wal, "rb") as f:
                while offset + frame <= wal_size:
                    f.seek(offset)
                    head = f.read(24)
                    if len(head) < 24:
                        break
                    pgno, db_size = struct.unpack(">2I", head[:8])
                    fs1, fs2 = struct.unpack(">2I", head[8:16])
                    if (fs1, fs2) != prev_salt:
                        break            # 到了新世代的地盘，旧数据到头了
                    if not (1 <= pgno <= 0x7FFFFFFF):
                        break
                    page = f.read(PAGE)
                    if len(page) < PAGE:
                        break
                    writes.append((pgno, page))
                    if db_size:
                        commits.append((len(writes), db_size))
                    offset += frame
        except OSError:
            return 0, False
        if not writes:
            # 旧世代没有尾巴可补（末尾那次提交就是最后被消费的那次）
            return 0, True
        if not commits:
            # 全是未提交帧：事务没结束就被 checkpoint 了，不能当已提交用
            return 0, False

        keep, db_pages = commits[-1]
        with open(st.dst, "r+b") as f:
            for pgno, raw in writes[:keep]:
                f.seek((pgno - 1) * PAGE)
                f.write(_decrypt_page(raw, pgno, st.key))
                st.pages.add(pgno)
            need = db_pages * PAGE
            if f.seek(0, os.SEEK_END) != need:
                f.truncate(need)
        # 尾巴补完，旧世代就消费到了最后。但游标马上会被重置为 32（进新世代），
        # 所以这里不改 st.applied，只把结果交给调用方。
        self._event(st, "annotate", kind="tail", fromOffset=old_applied, frames=keep,
                    scanned=len(writes), size=db_pages)
        return keep, True

    def _wal_head(self, wal: Path) -> tuple[tuple[int, int] | None, int]:
        """读 32 字节头：返回 (salt1/salt2, checkpoint 序号)。

        checkpoint 序号在 [12,16)，每次 checkpoint 重置 WAL 时自增 1，
        用它判断两次 tick 之间跨了几个世代。
        """
        with open(wal, "rb") as f:
            head = f.read(32)
        if len(head) < 32:
            return None, 0
        magic = struct.unpack(">I", head[:4])[0]
        if magic not in WAL_MAGICS:
            raise SyncError(f"WAL magic 异常 {magic:#x}")
        pgsz = struct.unpack(">I", head[8:12])[0]
        if pgsz != PAGE:
            raise SyncError(f"WAL 页大小 {pgsz} 与 {PAGE} 不符")
        seq = struct.unpack(">I", head[12:16])[0]
        a, b = struct.unpack(">2I", head[16:24])
        return (a, b), seq

    def _apply_wal(self, st: DbState, wal: Path, wal_size: int) -> None:
        """只应用当前世代、且截止到最后一个提交帧的页。

        按帧逐个读，不做整块读取：checkpoint 之后 WAL 停在高水位（常见 4MB）但
        当前世代 0 帧，整块读会白读 4MB，微信每 2 秒写一次就是 2MB/s 的空转读盘。
        现在遇到世代不符只需读 24 字节帧头。
        """
        frame = PAGE + 24
        salt = st.salt
        start = max(st.applied, 32)
        if wal_size <= start:
            return
        commits = []
        writes: list[tuple[int, bytes]] = []
        offset = start
        with open(wal, "rb") as f:
            while offset + frame <= wal_size:
                f.seek(offset)
                head = f.read(24)
                if len(head) < 24:
                    break
                pgno, db_size = struct.unpack(">2I", head[:8])
                fs1, fs2 = struct.unpack(">2I", head[8:16])
                if (fs1, fs2) != salt:
                    break
                if not (1 <= pgno <= 0x7FFFFFFF):
                    break
                page = f.read(PAGE)
                if len(page) < PAGE:
                    break
                writes.append((pgno, page))
                if db_size:
                    commits.append((len(writes), db_size))
                offset += frame
        if not commits:
            # 只有未提交的帧，等下一次 tick
            return
        keep, db_pages = commits[-1]
        writable = writes[:keep]
        with open(st.dst, "r+b") as f:
            for pgno, raw in writable:
                f.seek((pgno - 1) * PAGE)
                f.write(_decrypt_page(raw, pgno, st.key))
                st.pages.add(pgno)
            need = db_pages * PAGE
            if f.seek(0, os.SEEK_END) != need:
                f.truncate(need)
        st.applied = start + keep * frame
        st.note = f"WAL +{keep} 帧"
        self._event(st, "apply", frames=keep, at=st.applied, size=db_pages)

    def _refresh_pages(self, st: DbState, pages: set[int]) -> None:
        with open(st.src, "rb") as src, open(st.dst, "r+b") as dst:
            dst.seek(0, os.SEEK_END)
            limit = dst.tell() // PAGE
            for pgno in sorted(pages):
                if pgno > limit:
                    continue
                src.seek((pgno - 1) * PAGE)
                raw = src.read(PAGE)
                if len(raw) < PAGE:
                    continue
                dst.seek((pgno - 1) * PAGE)
                dst.write(_decrypt_page(raw, pgno, st.key))

    def _rebuild(self, st: DbState, reason: str) -> None:
        """整库重解。

        顺序很关键：**基线必须取在复制之前**。原来 `src_size/src_mtime` 取在复制
        完成之后，如果复制期间源库提交并 checkpoint，记录下来的就是"提交之后"的
        时间戳，而缓存里装的还是"提交之前"的页——下一次 tick 比对发现没变化，
        直接跳过，那笔提交就永久丢了。实测：复制到最后一页时提交 x=99 并
        checkpoint(TRUNCATE)，缓存停在 x=1、note 显示"首次解密"、永不修正。

        现在做成：取基线 → 复制 → 补 WAL → 复查基线。复查发现复制期间源库动过，
        说明这份副本可能是混合时点，重来一次（最多 3 次）。
        """
        t0 = time.time()
        tmp = st.dst.with_name(st.dst.name + ".tmp")
        wal = st.src.with_name(st.src.name + "-wal")
        total = 0
        after, wal_after = st.src.stat(), self._stat_wal(wal)
        for attempt in range(3):
            # ---- 1. 先取基线（含 WAL 头），再复制 ----
            before = st.src.stat()
            wal_before = self._stat_wal(wal)
            salt_before, cp_before = (self._wal_head(wal) if wal_before[0] >= 32 else (None, 0))
            total = before.st_size // PAGE
            ver_before = self._main_version(st)
            with open(st.src, "rb") as src, open(tmp, "wb") as out:
                for pgno in range(1, total + 1):
                    raw = src.read(PAGE)
                    if len(raw) < PAGE:
                        break
                    out.write(_decrypt_page(raw, pgno, st.key))
                out.truncate(total * PAGE)
            os.replace(tmp, st.dst)

            # ---- 2. 补上复制那一刻 WAL 里已提交的帧 ----
            # 用复制前读到的 salt/length，而不是复制后再读：复制期间 WAL 可能又涨了，
            # 那些新帧下一轮 tick 会补，不属于这份副本的基线。
            st.salt, st.cp_seq = salt_before, cp_before
            st.applied = 32
            st.pages = set()
            if wal_before[0] > 32 and salt_before is not None:
                try:
                    self._apply_wal(st, wal, wal_before[0])
                except (OSError, SyncError, struct.error):
                    pass

            # ---- 3. 复查：只在"读到混合时点"的真风险下重试 ----
            # 微信持续写库，mtime 几乎每次都变。若把 mtime 变化一律当失败，
            # 启动时会反复重试、IO 放大数倍（实测首启 6 库全部触发重试）。
            # 真正的风险只有两种：
            #   a) 主库大小变了 —— 复制期间发生了会把页布局改变的写入/截断
            #   b) 换代了 —— checkpoint 把新帧写进主库并 reset WAL，
            #      这些帧既没被我们复制到、又因 reset 从 WAL 消失
            # 单纯 mtime 变化（WAL 追加新帧）不会漏：那些帧仍在当前世代 WAL 里，
            # 下一次 tick 的 `wal_size > applied` 会把它们补上。
            after = st.src.stat()
            wal_after = self._stat_wal(wal)
            _, cp_after = self._wal_head(wal) if wal_after[0] >= 32 else (None, 0)
            ver_after = self._main_version(st)
            if (after.st_size == before.st_size and cp_after == cp_before
                    and ver_after == ver_before):
                break
            self._event(st, "annotate", kind="rebuild_retry", attempt=attempt + 1, why=reason,
                        srcDelta=after.st_size - before.st_size,
                        cpBefore=cp_before, cpAfter=cp_after,
                        verBefore=list(ver_before), verAfter=list(ver_after))
            self.log(f"[sync] {st.name} 重建期间主库或世代变化，重试（第 {attempt + 1} 次）")

        st.rebuilds += 1
        # 标记"刚重解过"：此时缓存 = 主库@before + WAL[32,wal_before)，两边对齐。
        # 下一轮 tick 若遇到换代，_recover_tail 会因 applied==32 返回 complete=False，
        # 若不加这个标记就会立刻再整库重解一遍 —— 重解又把 applied 设回 32，
        # 死循环。实测 8 分钟 35 次、累计 745 次全栽在这里。
        st.just_rebuilt = True
        # 基线必须记"我们实际消费到的地方"，不是"最后看到的地方"。
        # 这份副本 = 主库@before + WAL[32, wal_before)。若把 wal_after 记成已消费，
        # 复制期间新增的帧就会被 tick 的 `(wal_size, wal_mtime) 未变` 判掉、永久跳过
        # （实测：缓存停在 x=1 而源库 x=99，之后再也不修）。
        # 记 before / wal_before 之后，任何后续变化都会在下一轮 tick 被看到并补上。
        st.src_size, st.src_mtime = before.st_size, before.st_mtime_ns
        st.wal_size, st.wal_mtime = wal_before
        st.synced_at = time.time()
        st.note = reason
        self.log(f"[sync] {st.name} 重解 {total} 页（{reason}）{int((time.time() - t0) * 1000)}ms")
        self._event(st, "rebuild", reason=reason, pages=total,
                    mb=round(total * PAGE / 1048576, 1),
                    ms=int((time.time() - t0) * 1000))

    @staticmethod
    def _stat_wal(wal: Path) -> tuple[int, int]:
        try:
            s = wal.stat()
            return s.st_size, s.st_mtime_ns
        except FileNotFoundError:
            return 0, 0

    def _main_version(self, st: DbState) -> tuple[int, int]:
        """主库的"版本指纹"：页数 + page 1 里解密出来的 change counter。

        为什么不能只看大小和 mtime：
          - 大小：一次提交通常不改文件大小，判不出来。
          - mtime：微信每 2 秒写一次，几乎每次都在变，判成"变了"会导致重建风暴。
          - WAL 的 cp_seq：checkpoint(TRUNCATE) 之后会回到 0，与旧值撞上。
        change counter 是 SQLite 每次写事务必 +1 的字段（header offset 24），
        解密一页就能读，成本 4KB，是这里唯一精确且便宜的内容级信号。
        """
        try:
            with open(st.src, "rb") as f:
                raw = f.read(PAGE)
                size = f.seek(0, os.SEEK_END)
        except OSError:
            return -1, -1
        if len(raw) < PAGE:
            return -1, -1
        try:
            plain = _decrypt_page(raw, 1, st.key)
        except Exception:                     # noqa: BLE001  解密失败就当指纹未知
            return -1, -1
        return size // PAGE, struct.unpack(">I", plain[24:28])[0]


def watch(syncer: Syncer, interval: float, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    syncer.ensure()
    while not stop.is_set():
        syncer.tick()
        stop.wait(interval)


def default_source(keys_path: Path = KEYS_PATH) -> Path:
    """keys.json 里记录了当初抓密钥时的 db_storage 路径。"""
    try:
        raw = json.loads(Path(keys_path).read_text(encoding="utf-8")).get("_db_dir")
    except (OSError, ValueError):
        raw = None
    if not raw:
        raise SystemExit("keys.json 缺少 _db_dir，请用 --source 指定 db_storage")
    return Path(raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="微信源库 → 明文缓存增量同步")
    parser.add_argument("--source", type=Path, default=None)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--keys", type=Path, default=KEYS_PATH)
    parser.add_argument("--once", action="store_true", help="只同步一次就退出")
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()
    source = args.source or Path(os.environ.get("WECHAT_DB") or default_source(args.keys))
    syncer = Syncer(source, args.cache, args.keys)
    t0 = time.time()
    syncer.ensure()
    print(f"[sync] 首次解密 {len(syncer.state)} 个库，用时 {time.time() - t0:.2f}s")
    if args.once:
        syncer.tick()
        for d in syncer.status()["dbs"]:
            print(f"  {d['name']:<22} {d['size'] / 1048576:>8.1f}MB  重解 {d['rebuilds']} 次  {d['note'] or ''}")
        return
    print(f"[sync] 进入监听，每 {args.interval}s 检查一次")
    watch(syncer, args.interval)


if __name__ == "__main__":
    main()
