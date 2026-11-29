# -*- coding: utf-8 -*-
"""提示词库：内置模板 + 用户数据两层。

为什么要分两层：
  内置模板（信息过滤 / 会议纪要 / 客户对接）随代码更新 —— 以后改措辞、
  加字段，用户都能拿到。但如果用户自己调过，那份改动不能丢，也不能被
  新版覆盖。所以内置模板放在代码里只读，用户的修改另存一份 overrides，
  按 id 覆盖。

数据文件（config/prompts.json）：
    {
      "selected": "filter",          # 当前选中哪个，一个字符串
      "overrides": {"minutes": "…"}, # 内置模板改过的内容，键是内置 id
      "custom": [                    # 用户新建的
        {"id": "my_1", "label": "…", "desc": "…", "text": "…"}
      ]
    }

前端拿到的列表 = 内置三个（合过 override）+ custom 全部。
每条都带 builtin 标记，前端据此决定"能不能删""显示恢复按钮"。
"""
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 配置类数据统一放 config/：用户主动设定的规则（提示词、定时任务、模型）。
# runtime/data/ 只留系统产生的内容（生成结果、界面折叠状态）。
DATA_PATH = HERE.parent / "config" / "prompts.json"

DEFAULT_SELECTED = "filter"


def _read() -> dict:
    """读本地数据，任何异常都退回空结构 —— 提示词库坏了不该让页面打不开。"""
    try:
        raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"selected": DEFAULT_SELECTED, "overrides": {}, "custom": []}
    if not isinstance(raw, dict):
        return {"selected": DEFAULT_SELECTED, "overrides": {}, "custom": []}
    overrides = raw.get("overrides")
    custom = raw.get("custom")
    return {
        "selected": raw.get("selected") or DEFAULT_SELECTED,
        "overrides": overrides if isinstance(overrides, dict) else {},
        "custom": custom if isinstance(custom, list) else [],
    }


def _write(data: dict) -> None:
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DATA_PATH)


def list_all(builtin: list[dict]) -> dict:
    """合并内置与用户数据，返回 {items, selected}。

    builtin 由调用方传入（ai.BUILTIN_PROMPTS），这样本模块不依赖 ai.py，
    避免循环引用。
    """
    data = _read()
    overrides = data["overrides"]
    items = []
    for b in builtin:
        bid = b["key"]
        custom_text = overrides.get(bid)
        items.append({
            "id": bid,
            "label": b["label"],
            "desc": b["desc"],
            # 有覆盖用覆盖，没有用代码里的原版
            "text": custom_text if isinstance(custom_text, str) and custom_text.strip() else b["text"],
            "builtin": True,
            # 前端据此决定"恢复"按钮是否可点
            "edited": isinstance(custom_text, str) and custom_text.strip() != "",
            # 段落标题（JSON 字段 → 显示名）；自定义提示词没有，前端用默认标题
            "sections": dict(b.get("sections") or {}),
        })
    for c in data["custom"]:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        items.append({
            "id": c["id"],
            "label": c.get("label") or "未命名",
            "desc": c.get("desc") or "",
            "text": c.get("text") or "",
            "builtin": False,
            "edited": False,
        })
    # selected 指向的模板如果被删了，退回默认，避免前端拿到空内容
    ids = {x["id"] for x in items}
    selected = data["selected"] if data["selected"] in ids else DEFAULT_SELECTED
    if selected not in ids and items:
        selected = items[0]["id"]
    return {"items": items, "selected": selected}


def select(pid: str, builtin: list[dict]) -> dict:
    """切换当前选中的提示词。只改 selected 一个值。"""
    data = _read()
    ids = {b["key"] for b in builtin} | {
        c["id"] for c in data["custom"] if isinstance(c, dict) and c.get("id")
    }
    if pid not in ids:
        raise ValueError(f"提示词不存在：{pid}")
    data["selected"] = pid
    _write(data)
    return list_all(builtin)


def save_text(pid: str, text: str, builtin: list[dict]) -> dict:
    """保存某个提示词的正文。

    内置的写进 overrides（不动代码），自定义的直接改 custom 里那条。
    """
    if not isinstance(text, str):
        raise ValueError("text 必须是字符串")
    data = _read()
    builtin_ids = {b["key"] for b in builtin}

    if pid in builtin_ids:
        data["overrides"][pid] = text
    else:
        hit = None
        for c in data["custom"]:
            if isinstance(c, dict) and c.get("id") == pid:
                hit = c
                break
        if hit is None:
            raise ValueError(f"提示词不存在：{pid}")
        hit["text"] = text
    _write(data)
    return list_all(builtin)


def restore(pid: str, builtin: list[dict]) -> dict:
    """恢复内置模板的出厂内容：删掉 override，回退代码里的原版。"""
    if pid not in {b["key"] for b in builtin}:
        raise ValueError("只有内置模板可以恢复")
    data = _read()
    data["overrides"].pop(pid, None)
    _write(data)
    return list_all(builtin)


def create(label: str, desc: str, text: str, builtin: list[dict]) -> dict:
    """新建自定义提示词。id 用时间戳，避免和内置的 key 冲突。"""
    label = (label or "").strip() or "未命名"
    data = _read()
    # my_<毫秒>，毫秒级够用且可读；万一撞了加后缀
    pid = f"my_{int(time.time() * 1000)}"
    existing = {c.get("id") for c in data["custom"] if isinstance(c, dict)}
    while pid in existing:
        pid += "x"
    data["custom"].append({
        "id": pid,
        "label": label,
        "desc": (desc or "").strip(),
        "text": text if isinstance(text, str) else "",
    })
    # 不自动切过去：新建的往往还要先填内容才能用，
    # 自动切走会让用户离开当前正在看的那个，反而碍事。
    _write(data)
    return list_all(builtin)


def delete(pid: str, builtin: list[dict]) -> dict:
    """删除自定义提示词。内置的不允许删。

    如果删的正好是选中的那个，自动退回默认（调用方不用额外处理）。
    """
    if pid in {b["key"] for b in builtin}:
        raise ValueError("内置模板不能删除，用「恢复」还原内容")
    data = _read()
    before = len(data["custom"])
    data["custom"] = [
        c for c in data["custom"]
        if not (isinstance(c, dict) and c.get("id") == pid)
    ]
    if len(data["custom"]) == before:
        raise ValueError(f"提示词不存在：{pid}")
    if data["selected"] == pid:
        # 删掉的正是选中的：退回默认，否则前端会拿到空内容
        data["selected"] = DEFAULT_SELECTED
    _write(data)
    return list_all(builtin)
