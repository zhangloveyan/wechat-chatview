# -*- coding: utf-8 -*-
"""会话标签库：用户对某个人 / 某个群的定义。

标签不是固定枚举 —— 「客户」「工作」只是内置的起步词汇，用户随时能加
「物业」「供应商」「球友」这种只有他自己懂的说法。所以这里存的是一个
可增长的字符串数组，配置面板里可以给任意会话打任意标签。

数据文件（config/tags.json）：

    {"items": ["客户", "工作", "朋友", "亲人", "家人", "陌生人", "物业"]}

会话身上挂的那个标签**不在这里**，在 group_config.json 的 `tag` 字段 ——
它属于「这个会话的配置」，跟着群配置一起被重置、一起生效。

为什么标签库和会话标签分开存：
  标签库是「我用过哪些词」，跨会话共享，删掉一个词不该把已经打了这个词的
  会话清空（下次打开还能看到那个标签，只是不在候选里了）。
  会话标签是「这个群算哪一类」，是单群配置的一部分。
"""
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_PATH = HERE.parent / "config" / "tags.json"

# 首次打开时的起步词汇。不是白名单 —— 用户可以删掉、也可以加任何词。
DEFAULT_TAGS = ["客户", "工作", "朋友", "亲人", "家人", "陌生人"]

MAX_LEN = 12      # 一个标签最多几个字；再长在 chip 里排不下
MAX_COUNT = 40    # 上限只是防手滑，正常用户用不到


def _clean(name) -> str:
    """标签名统一成去空白的单行字符串。"""
    if not isinstance(name, str):
        return ""
    return " ".join(name.split())[:MAX_LEN]


def load() -> list[str]:
    """读标签库。文件不存在或坏了都回内置起步词 —— 标签库不该挡住整个页面。"""
    try:
        raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return list(DEFAULT_TAGS)
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return list(DEFAULT_TAGS)
    out = []
    for x in items:
        v = _clean(x)
        if v and v not in out:
            out.append(v)
    return out or list(DEFAULT_TAGS)


def _write(items: list[str]) -> None:
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, DATA_PATH)


def add(name: str) -> list[str]:
    """加一个标签。已存在就原样返回，不报错（用户重复点不该弹错误）。"""
    v = _clean(name)
    if not v:
        raise ValueError("标签不能为空")
    items = load()
    if v not in items:
        if len(items) >= MAX_COUNT:
            raise ValueError(f"标签最多 {MAX_COUNT} 个")
        items.append(v)
        _write(items)
    return items


def remove(name: str) -> list[str]:
    """从候选里去掉一个词。已经打了这个词的会话不受影响 —— 它的 tag 还留着。"""
    v = _clean(name)
    items = load()
    if v in items:
        items = [x for x in items if x != v]
        _write(items)
    return items
