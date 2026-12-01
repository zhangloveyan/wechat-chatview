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

import json
import os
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
def list_results(sid: str = "", q: str = "", page: int = 1, size: int = 20) -> dict:
    """分页取汇总结果，按 ts 倒序。返回 {items, total, page, size}。

    前端用 page * size < total 判断有没有下一页。
    翻页期间插入新记录会让下一页重复出现一条，前端按 id 去重即可，不会漏。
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


def save_tasks(tasks: list[dict]) -> list[dict]:
    with _LOCK:
        clean = [t for t in (tasks or []) if isinstance(t, dict) and t.get("id")]
        _write(TASKS_PATH, clean)
        return clean


def upsert_task(task: dict) -> dict:
    with _LOCK:
        got = list_tasks()
        tid = task.get("id")
        for i, old in enumerate(got):
            if old.get("id") == tid:
                got[i] = {**old, **task}
                break
        else:
            got.append(task)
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
                ok, note = self.runner(task)
                mark_run(task["id"], ok, note)
                self.log(f"[sched] 任务 {task.get('name')} 结束：{'成功' if ok else '失败'} {note[:80]}")
            except Exception as exc:      # noqa: BLE001
                mark_run(task["id"], False, f"{type(exc).__name__}: {exc}")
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
