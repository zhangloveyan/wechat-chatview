# -*- coding: utf-8 -*-
"""汇总结果与定时任务的持久化 + 调度。

为什么用 JSON 而不是 SQLite：
- 数据量小（结果几百份、任务几条），一个文件就够
- 你能直接打开看、直接改、直接备份
- 不用建表、不用迁移

并发安全：所有写入走同一把 RLock + 原子替换（写 .tmp 再 os.replace），
读走内存副本。文件很小，整体读写比增量维护简单且不容易错。
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE.parent / "runtime" / "data"
CONFIG_DIR = HERE.parent / "config"
# 生成结果与界面状态是"数据"，留 runtime/data
RESULTS_PATH = DATA_DIR / "results.json"
COLLAPSED_PATH = DATA_DIR / "collapsed.json"
# 定时任务是用户设的规则，和其他配置一起放 config
TASKS_PATH = CONFIG_DIR / "tasks.json"

# 两个目录都先建好，避免首次运行时写入路径不存在
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_DIR.mkdir(parents=True, exist_ok=True)

_LOCK = threading.RLock()


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 汇总结果
# HTML 标签。要求后面跟着 >，所以「A<B」这种纯比较不会被误剥。
_TAG = re.compile(r"<[^>]+>")


def _json_text(obj) -> str:
    """把一个 JSON 对象里所有字符串值拼起来，丢掉 key。"""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return "\n".join(_json_text(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return "\n".join(_json_text(v) for v in obj)
    return ""


def _plain(body: str) -> str:
    """记录正文剥成纯文本，只留给 kw 做内容匹配。

    body 现在有两种形态，而且历史上两种都存过：
      - 新记录：模型原文，是个 JSON 串（{"conclusion": [...], "groups": [...]}）
      - 老记录：已经渲染好的 HTML 片段
    直接拿原文去匹配会搜出一堆噪音：实测搜 div / span / class 各命中 12~13 条，
    搜 concl 命中 13 条 —— 命中的全是标签名和 JSON 字段名，不是用户想找的内容。
    所以这里先归一成纯文本：JSON 只取值不取 key，HTML 剥标签，最后反转义实体。
    """
    s = (body or "").strip()
    if not s:
        return ""
    if s[0] in "[{":
        try:
            s = _json_text(json.loads(s))
        except ValueError:
            pass          # 脏 JSON 就当普通文本处理，不至于整条搜不到
    s = html.unescape(_TAG.sub(" ", s))
    return " ".join(s.split())     # 压掉换行和连续空格，免得 kw 里带空格时对不上


def _hay(rec: dict) -> str:
    """这条记录里可以被 kw 搜到的文本。

    **只有正文**。会话名曾经也放进来，但历史列表本来就按 sid 限死在一个群里，
    所有记录的 name 完全相同 —— 搜群名等于全选（实测 23 条全命中），
    看起来像搜索没生效。跨群按群名找记录是「汇总中心」的事，那边用 q。

    date / range / model 也不进索引：日期有日历选择框，范围（今日/昨日）
    和模型不是用户会拿去搜的东西，放进来只会让结果变脏。
    """
    return _plain(str(rec.get("body") or "")).lower()


def _rec_day(rec: dict) -> str:
    """这条记录落在哪一天，返回 YYYY-MM-DD（本地时区）。比不出来时返回空串。

    以 ts 为准。date 字段历史上存过两种写法（"2026-11-30"、"11月30日"），
    只有前一种能直接拿来比，所以只把它当 ts 缺失时的兜底，
    而且长度和分隔符都要对上才认 —— 宁可这条筛不出来，也不要筛错一天。
    """
    try:
        return datetime.fromtimestamp(int(str(rec.get("ts"))) / 1000).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        d = str(rec.get("date") or "")
        return d if len(d) == 10 and d[4] == "-" and d[7] == "-" else ""


def list_results(sid: str = "", q: str = "", page: int = 1, size: int = 20,
                 kw: str = "", day: str = "") -> dict:
    """分页取汇总结果，按 ts 倒序。返回 {items, total, page, size}。

    前端用 page * size < total 判断有没有下一页。
    翻页期间插入新记录会让下一页重复出现一条，前端按 id 去重即可，不会漏。

    q 和 kw 是两种搜索，别混：
      q  按会话名搜（顶部「汇总中心」跨群列表用）
      kw 按正文内容搜（本群历史里的搜索框用）。历史里 sid 已经把群定死了，
         q 永远命中不了什么，得用 kw。索引只有正文，会话名不参与 ——
         理由见 _hay。

    day 是按生成日期筛（YYYY-MM-DD）。它和 kw 是**同时生效**的：
    两个都给就是「那天生成、且内容里有这个词」的交集。
    """
    got = _read(RESULTS_PATH, [])
    if not isinstance(got, list):
        got = []
    got = [r for r in got if isinstance(r, dict)]
    if sid:
        got = [r for r in got if r.get("sid") == sid]
    q = (q or "").strip().lower()
    if q:
        got = [r for r in got if q in str(r.get("name") or "").lower()]
    kw = (kw or "").strip().lower()
    if kw:
        got = [r for r in got if kw in _hay(r)]
    day = (day or "").strip()
    if day:
        got = [r for r in got if _rec_day(r) == day]
    got.sort(key=lambda r: r.get("ts", 0), reverse=True)
    page = max(1, page)
    size = max(1, size)
    start = (page - 1) * size
    return {"items": got[start:start + size], "total": len(got), "page": page, "size": size}



def add_result(rec: dict) -> dict:
    with _LOCK:
        got = _read(RESULTS_PATH, [])
        if not isinstance(got, list):
            got = []
        rec = dict(rec)
        rec.setdefault("ts", int(time.time() * 1000))
        rec.setdefault("id", f"r{rec['ts']}")
        # 日期统一由 ts 推出（前端显示也按 ts 算），这里只为了直接看 JSON 时好读
        when = datetime.fromtimestamp(rec["ts"] / 1000)
        rec["date"] = when.strftime("%Y-%m-%d")
        rec["hm"] = when.strftime("%H:%M")
        got.insert(0, rec)
        _write(RESULTS_PATH, got[:2000])       # 只保留最近 2000 份，防无限膨胀
        return rec


def delete_result(rid: str) -> bool:
    with _LOCK:
        got = _read(RESULTS_PATH, [])
        if not isinstance(got, list):
            return False
        kept = [r for r in got if not (isinstance(r, dict) and r.get("id") == rid)]
        if len(kept) == len(got):
            return False
        _write(RESULTS_PATH, kept)
        return True


# ---------------------------------------------------------------- 定时任务
# ---------- 折叠（用户手动标记"不看这条"的会话） ----------
# 只影响界面显示：同步照常跑、定时任务照常总结（用户明确要求 B 方案）。
# 存后端而不是 localStorage，这样换浏览器/换设备状态还在，
# 定时任务将来要读也读得到。

def list_collapsed() -> list[str]:
    """折叠的会话 id 列表。"""
    got = _read(COLLAPSED_PATH, [])
    return [str(x) for x in got] if isinstance(got, list) else []


def set_collapsed(sid: str, on: bool) -> list[str]:
    """折叠 / 取消折叠一条会话，返回最新列表。"""
    with _LOCK:
        cur = list_collapsed()
        if on and sid not in cur:
            cur.append(sid)
        elif not on and sid in cur:
            cur.remove(sid)
        _write(COLLAPSED_PATH, cur)
        return cur


def list_tasks() -> list[dict]:
    got = _read(TASKS_PATH, [])
    return got if isinstance(got, list) else []


def group_task_id(sid: str) -> str:
    return f"task_{sid}"


def sync_group_task(sid: str, name: str, on: bool, when: str, range_: str) -> dict | None:
    """按群配置的定时设置更新这个群的任务（每群一条，id = task_<sid>）。

    任务由后端在保存群配置时派生，前端不再整表写回 —— 原来前端拿旧副本
    POST 整个列表，会把调度器刚写的 last / lastOk / lastNote 覆盖掉。
    关掉定时只把任务标成暂停（on=False），任务页还能看到并重新打开；
    从没开过定时的群不建任务。运行记录原样保留。
    """
    with _LOCK:
        got = list_tasks()
        tid = group_task_id(sid)
        old = next((t for t in got if t.get("id") == tid), None)
        if old is None and not on:
            return None
        task = {**(old or {}), "id": tid, "name": f"{name} 每日整理", "time": when,
                "range": range_, "on": bool(on), "names": [name], "sids": [sid]}
        task.setdefault("prompt", "")     # 空 = 运行时按群配置取提示词
        if old is None:
            got.append(task)
        else:
            got[got.index(old)] = task
        _write(TASKS_PATH, got)
        return task


def delete_task(tid: str) -> bool:
    with _LOCK:
        got = list_tasks()
        kept = [t for t in got if t.get("id") != tid]
        if len(kept) == len(got):
            return False
        _write(TASKS_PATH, kept)
        return True


def mark_run(tid: str, ok: bool, note: str = "") -> None:
    """记录一次执行结果。last 用 'YYYY-MM-DD HH:MM'，前端直接显示。"""
    with _LOCK:
        got = list_tasks()
        for t in got:
            if t.get("id") == tid:
                t["last"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                t["lastOk"] = ok
                t["lastNote"] = note[:200]
                break
        _write(TASKS_PATH, got)


# ---------------------------------------------------------------- 调度
class Scheduler:
    """每 30 秒看一次任务，到点就跑。

    关键设计：
    - **不依赖浏览器**：任务存在服务端，页面关掉照样执行（用户明确要求）
    - **默认关闭**：`on` 为 False 的一律跳过，避免误开烧钱
    - **同一分钟内不重复跑**：`last` 记到分钟，比较时分即可
    - **任务串行**：同一时刻只跑一个，避免并发把模型打爆
    """

    def __init__(self, runner, logger=print):
        self.runner = runner          # runner(task) -> (ok: bool, note: str)
        self.log = logger
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._running = threading.Lock()

    def start(self) -> "Scheduler":
        if self.thread and self.thread.is_alive():
            return self
        self.thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self.thread.start()
        return self

    def run_now(self, task: dict) -> tuple[bool, str] | None:
        """手动立即执行。和定时执行共用一把锁：已有任务在跑时返回 None，不并发调用模型。"""
        if not self._running.acquire(blocking=False):
            return None
        try:
            return self._run(task)
        finally:
            self._running.release()

    def _run(self, task: dict) -> tuple[bool, str]:
        """执行一次并记录结果。异常照样记下失败原因后再抛给调用方。"""
        try:
            ok, note = self.runner(task)
        except Exception as exc:          # noqa: BLE001
            mark_run(task["id"], False, getattr(exc, "message", "") or f"{type(exc).__name__}: {exc}")
            raise
        mark_run(task["id"], ok, note)
        return ok, note

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as exc:      # noqa: BLE001  调度线程不能死
                self.log(f"[sched] 调度异常：{type(exc).__name__}: {exc}")
            self.stop.wait(30)

    def tick(self) -> None:
        now = datetime.now()
        stamp = now.strftime("%Y-%m-%d %H:%M")
        for task in list_tasks():
            if not task.get("on"):
                continue
            when = (task.get("time") or "").strip()
            if when != now.strftime("%H:%M"):
                continue
            if (task.get("last") or "") == stamp:
                continue                   # 这一分钟已经跑过
            if not self._running.acquire(blocking=False):
                return                     # 上一个还没跑完，等下一轮
            try:
                self.log(f"[sched] 开始执行任务 {task.get('name')}（{when}）")
                ok, note = self._run(task)
                self.log(f"[sched] 任务 {task.get('name')} 结束：{'成功' if ok else '失败'} {note[:80]}")
            except Exception as exc:      # noqa: BLE001  失败原因已由 _run 记下
                self.log(f"[sched] 任务 {task.get('id')} 失败：{exc}")
            finally:
                self._running.release()


def range_window(kind: str, now: datetime | None = None) -> tuple[int, int]:
    """把范围标识翻成 (起始毫秒, 结束毫秒)。

    优先用稳定的 key（today / yesterday / 3d）。中文文案是历史遗留的传法，
    继续兼容 —— 但新增范围请用 key，别再用中文串，文案一改就断。
    """
    now = now or datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind in ("昨天全天", "yesterday"):
        start = today - timedelta(days=1)
        return int(start.timestamp() * 1000), int(today.timestamp() * 1000) - 1
    if kind in ("近三天", "3d"):
        return int((today - timedelta(days=2)).timestamp() * 1000), int(now.timestamp() * 1000)
    return int(today.timestamp() * 1000), int(now.timestamp() * 1000)
