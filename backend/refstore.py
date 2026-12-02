# -*- coding: utf-8 -*-
"""回复参考的落盘：每个会话留最近一次生成的结果。

## 为什么放后端

用户切到别的群再切回来、或者关掉浏览器重开，刚才的判断和挑到一半的候选
不能没了。前端内存撑不住这个 —— 一换会话就 refReset，全清。

## 为什么一个会话只留一条

这是「上次看到哪儿」的断点，不是历史归档。留多条用户分不清哪份作数，
「重新生成」也就失去了意义。要追溯历史，那是另一个功能。

## 数据结构（runtime/data/ref_history.json）

    {
      "50554811889@chatroom": {
        "ts": 1764660000000,        # 生成时间，前端据此提示是否过期
        "ctx": 50,                  # 那次读了多少条
        "dir": "base",              # 停在哪个方向
        "sel": 2,                   # 选中的是第几条
        "total": 14222,             # 生成时该会话总条数，用来判断之后有没有新消息
        "verdict": "...",
        "need": "...",
        "mood": [{"t": "...", "label": "..."}],
        "subtext": ["..."],
        "to": {"name": "...", "time": "...", "group": true},
        "cands": {"base": [{"text": "..."}], "eq": [...]}
      }
    }
"""
import json
import os
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 生成结果与界面状态是「数据」，和 results.json / collapsed.json 一起放 runtime/data。
# config/ 只放用户设的规则（密钥、模型、群配置、定时任务），参考记录不属于那里。
DATA_DIR = HERE.parent / "runtime" / "data"
DATA_PATH = DATA_DIR / "ref_history.json"

MAX_SESSIONS = 50          # 只留最近 50 个会话，不然 800 多个群会一直涨
KEEP_MS = 7 * 24 * 3600 * 1000   # 超过 7 天的直接淘汰：判断早就没意义了
MAX_CANDS = 30             # 单个方向最多留 30 条候选
TEXT_LEN = 400

# 多个请求可能同时写（用户在两个窗口里各点一次），串行化避免写坏文件
_lock = threading.Lock()


def load_all() -> dict:
    """读全量。文件坏了当空 —— 参考记录丢了不该让页面打不开。"""
    try:
        raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write(data: dict) -> None:
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DATA_PATH)


def _s(v, n=TEXT_LEN) -> str:
    return " ".join(str(v or "").split())[:n]


def _clean_cands(raw) -> dict:
    """候选按方向分组，每组截断到 MAX_CANDS 条。"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, arr in raw.items():
        if not isinstance(k, str) or not k or not isinstance(arr, list):
            continue
        items = []
        for c in arr[:MAX_CANDS]:
            if isinstance(c, dict):
                text = _s(c.get("text"))
                if text:
                    items.append({"text": text})
            elif isinstance(c, str) and c.strip():
                items.append({"text": _s(c)})
        if items:
            out[k[:20]] = items
    return out


def _clean(rec) -> dict | None:
    """只留认识的字段，顺手把长度压住 —— 这个文件是用户数据，会被读进提示词。"""
    if not isinstance(rec, dict):
        return None
    cands = _clean_cands(rec.get("cands"))
    if not cands:
        return None
    try:
        ts = int(rec.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts <= 0:
        return None
    try:
        ctx = max(10, min(100, int(rec.get("ctx") or 50)))
    except (TypeError, ValueError):
        ctx = 50
    try:
        sel = max(0, int(rec.get("sel") or 0))
    except (TypeError, ValueError):
        sel = 0
    try:
        total = max(0, int(rec.get("total") or 0))
    except (TypeError, ValueError):
        total = 0
    mood = []
    for m in (rec.get("mood") or [])[:4]:
        if isinstance(m, dict) and _s(m.get("label"), 12):
            mood.append({"t": _s(m.get("t"), 20), "label": _s(m.get("label"), 12)})
    sub = [_s(x, 120) for x in (rec.get("subtext") or [])[:2] if _s(x, 120)]
    to = rec.get("to") if isinstance(rec.get("to"), dict) else {}
    return {
        "ts": ts,
        "ctx": ctx,
        "dir": _s(rec.get("dir"), 12) or "base",
        "sel": sel,
        "total": total,
        "verdict": _s(rec.get("verdict"), 500),
        "need": _s(rec.get("need"), 200),
        "mood": mood,
        "subtext": sub,
        "to": {"name": _s(to.get("name"), 40),
               "time": _s(to.get("time"), 20),
               "group": bool(to.get("group"))} if to else {},
        "cands": cands,
    }


def get(sid: str) -> dict | None:
    """某个会话上次的参考记录。None = 没生成过，或者已经过期淘汰了。"""
    if not sid:
        return None
    rec = load_all().get(sid)
    rec = _clean(rec) if rec else None
    if not rec:
        return None
    # 太旧的当作没有：一周前的聊天判断拿回来只会误导
    if rec["ts"] < _now_ms() - KEEP_MS:
        return None
    return rec


def save(sid: str, rec) -> dict | None:
    """写一条，并顺手淘汰。返回落盘后的记录（校验失败返回 None）。"""
    if not sid:
        return None
    clean = _clean(rec)
    if not clean:
        return None
    with _lock:
        data = load_all()
        data[sid] = clean
        cutoff = _now_ms() - KEEP_MS
        # 先按时间丢过期，再按数量截断
        alive = {k: v for k, v in data.items()
                 if isinstance(v, dict) and int(v.get("ts") or 0) >= cutoff}
        if len(alive) > MAX_SESSIONS:
            keep = sorted(alive.items(), key=lambda kv: int(kv[1].get("ts") or 0),
                          reverse=True)[:MAX_SESSIONS]
            alive = dict(keep)
        _write(alive)
    return clean


def clear(sid: str) -> None:
    if not sid:
        return
    with _lock:
        data = load_all()
        if data.pop(sid, None) is not None:
            _write(data)


def _now_ms() -> int:
    return int(time.time() * 1000)
