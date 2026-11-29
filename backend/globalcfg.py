# -*- coding: utf-8 -*-
"""全局配置：所有群默认套用的设置。

为什么搬到后端：定时任务在服务端跑，它需要知道用户设的过滤条件、
用哪套提示词、用哪个模型。原来这些只存在浏览器 localStorage 里，
后端根本读不到 —— 结果就是「定时任务用的是写死的默认值，
用户在前端改的东西对定时任务无效」。

数据结构（config/global_config.json）：
    {
      "sys": true, "noise": true, "words": true, "non": false,
      "wordList": ["限时", "扫码"],
      "promptId": "filter",      # 用哪套提示词（存 id 不存正文）
      "modelId": "m_1",          # 用哪个模型
      "schedTime": "23:30",
      "schedRange": "当天 00:00 至今",
      "noisePattern": "^(收到|好的|…)$"
    }
"""
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE.parent / "config" / "global_config.json"

DEFAULT = {
    "sys": True,
    "noise": True,
    "words": True,
    "non": False,
    "wordList": ["限时", "扫码", "领券", "加微信", "招聘", "拼团", "转发", "砍价"],
    "promptId": "filter",
    "modelId": "",
    "schedTime": "23:30",
    "schedRange": "当天 00:00 至今",
    "noisePattern": "^(收到|好的|好|嗯+|哦+|在吗|ok|okay|1)$",
}

BOOL_KEYS = ("sys", "noise", "words", "non")
STR_KEYS = ("promptId", "modelId", "schedTime", "schedRange", "noisePattern")


def load() -> dict:
    cfg = dict(DEFAULT)
    try:
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(saved, dict):
        return cfg
    for k in DEFAULT:
        if k not in saved:
            continue
        v = saved[k]
        if k in BOOL_KEYS:
            cfg[k] = bool(v)
        elif k == "wordList":
            if isinstance(v, list):
                cfg[k] = [str(x) for x in v if str(x).strip()]
        elif k in STR_KEYS:
            cfg[k] = str(v) if v is not None else ""
    return cfg


def write(cfg: dict) -> dict:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return cfg


def save(patch: dict) -> dict:
    """合并保存。只接受已知字段，避免前端乱传把文件写脏。"""
    cfg = load()
    for k in DEFAULT:
        if k not in patch:
            continue
        v = patch[k]
        if k in BOOL_KEYS:
            cfg[k] = bool(v)
        elif k == "wordList":
            if isinstance(v, str):
                cfg[k] = v.split()
            elif isinstance(v, list):
                cfg[k] = [str(x) for x in v if str(x).strip()]
        elif k in STR_KEYS:
            cfg[k] = str(v) if v is not None else ""
    return write(cfg)
