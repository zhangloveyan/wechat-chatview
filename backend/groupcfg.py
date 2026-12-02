# -*- coding: utf-8 -*-
"""群配置：每个群可以有一套独立的设置，没设过的群跟随全局默认。

## 为什么是「整组固化」

打开群配置面板时，所有控件显示全局的当前值 —— 用户看到的就是实际生效的值。
一旦他动了任何一项，整组立刻固化成这个群的快照，之后改全局不影响它。

这样做的理由：用户不需要理解「继承 / 覆盖」这种概念。
他打开看到 4 个开关是什么样，改了就是他要的样子，不需要知道值从哪来。

比三态控件（跟随 / 开 / 关）简单得多 —— 三态是把数据模型暴露给用户，
每一项都要判断"这是继承的还是我设的"，认知负担大。

## 数据结构（config/group_config.json）

    {
      "50554811889@chatroom": {
        "sys": true,              # 过滤条件整组固化，5 个字段一起存
        "noise": true,
        "words": true,
        "non": false,
        "wordList": ["限时", "扫码"],
        "promptId": "filter",     # 提示词：存 id，不存正文
        "modelId": "m_1",         # 模型：存 id
        "tags": ["客户", "价格敏感"],  # 标签：用户对这个群的定性，可多个，回复参考按它定语气
        "schedOn": false,         # 定时开关：每群独立，不参与固化
        "schedTime": "23:30",
        "schedRange": "当天 00:00 至今"
      }
    }

只有在这里出现过的群才算「已固化」。没出现的群 = 全部跟随全局。
"""
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE.parent / "config" / "group_config.json"

# 固化时一起存的过滤条件字段
FILTER_KEYS = ("sys", "noise", "words", "non", "wordList")
# 所有可能出现在群配置里的键（用于校验）
ALL_KEYS = FILTER_KEYS + ("promptId", "modelId", "tags", "schedOn", "schedTime", "schedRange")

MAX_TAGS = 8
TAG_LEN = 12


def clean_tags(value) -> list[str]:
    """标签统一成去重后的字符串数组。一个标签最多 12 字、最多 8 个。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for x in value:
        v = " ".join(str(x or "").split())[:TAG_LEN]
        if v and v not in out:
            out.append(v)
        if len(out) >= MAX_TAGS:
            break
    return out


def load_all() -> dict:
    """读全量。任何异常都当空 —— 配置坏了不该让页面打不开。"""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def get(sid: str) -> dict | None:
    """某个群的配置。None 表示这个群还没固化过（跟随全局）。"""
    cfg = load_all().get(sid)
    if not isinstance(cfg, dict):
        return None
    return cfg


def save(sid: str, patch: dict) -> dict:
    """保存某个群的配置。传进来的字段合并进已有配置。"""
    data = load_all()
    cur = data.get(sid)
    if not isinstance(cur, dict):
        cur = {}
    for k in ALL_KEYS:
        if k not in patch:
            continue
        v = patch[k]
        if k == "tags":
            cur[k] = clean_tags(v)
            # 「tag」是 v3 的单值字段，写了数组就把它清掉，免得两份数据打架
            cur.pop("tag", None)
        elif k == "wordList":
            # 词库统一成字符串数组，前端可能传空格分隔的串
            if isinstance(v, str):
                v = v.split()
            if isinstance(v, list):
                cur[k] = [str(x) for x in v if str(x).strip()]
        elif k in ("sys", "noise", "words", "non", "schedOn"):
            cur[k] = bool(v)
        else:
            cur[k] = str(v) if v is not None else ""
    data[sid] = cur
    _write(data)
    return cur


def reset(sid: str) -> bool:
    """清掉这个群的配置，回到完全跟随全局。"""
    data = load_all()
    if sid not in data:
        return False
    data.pop(sid, None)
    _write(data)
    return True


def effective(sid: str, global_cfg: dict, default_prompt_id: str = "",
              default_model_id: str = "") -> dict:
    """算出这个群实际生效的配置。

    群配置有值就用群的，没有就用全局的。
    promptId / modelId 也都走这条规则。
    """
    g = global_cfg or {}
    own = get(sid)
    out = {
        "sys": g.get("sys", True),
        "noise": g.get("noise", True),
        "words": g.get("words", True),
        "non": g.get("non", False),
        "wordList": list(g.get("wordList") or []),
        "promptId": default_prompt_id,
        "modelId": default_model_id,
        # 标签没有全局默认值：没打就是没打，回复参考按中性语气处理
        "tags": [],
        "schedOn": False,
        "schedTime": g.get("schedTime", "23:30"),
        "schedRange": g.get("schedRange", "当天 00:00 至今"),
    }
    if not own:
        return out
    # 有群配置：过滤条件整组用群的（因为固化是一起写的），
    # promptId / modelId 也是群的；schedOn 天然每群独立
    for k in ALL_KEYS:
        if k in own:
            out[k] = own[k]
    # 词库若群里为空数组，说明用户清空了，也算本群设置（不回落全局）
    if "wordList" in own and isinstance(own["wordList"], list):
        out["wordList"] = own["wordList"]
    # 兼容 v3 的单值 tag：没有 tags 就把它当成一个标签，旧配置不用手动改
    if not out.get("tags"):
        legacy = own.get("tag")
        if isinstance(legacy, str) and legacy.strip():
            out["tags"] = [legacy.strip()]
    out["tags"] = clean_tags(out.get("tags"))
    return out
