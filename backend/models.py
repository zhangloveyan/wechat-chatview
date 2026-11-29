# -*- coding: utf-8 -*-
"""模型库：用户自己新增的多个模型配置，可切换。

为什么不做内置模板：模型千差万别（自建中转、官方、本地 Ollama），
没法预设得准。第一次启动时按现有配置播种一条，之后全靠用户自己加。

数据文件（config/ai_config.json）：
    {
      "selected": "m_1",
      "models": [
        {
          "id": "m_1",
          "name": "deepseek-flash",     # 自己起的好认的名字
          "provider": "custom",          # 只作记录，不参与逻辑
          "baseUrl": "https://…/v1",
          "apiKey": "sk-…",              # 每个模型各存一份
          "model": "deepseek-v4.1-flash",
          "temperature": 0.3,
          "lastTest": {"ok": true, "ms": 2300, "at": "11-29 16:50"}
        }
      ]
    }

保留旧格式兼容：如果文件里还是扁平的 provider/baseUrl/model 那套，
首次读取时自动转成一个模型，不丢配置。
"""
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE.parent / "config" / "ai_config.json"

# 服务商预设：选了自动填好地址和模型名，用户仍可手改
PRESETS = {
    "deepseek": {"baseUrl": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "kimi": {"baseUrl": "https://api.moonshot.cn/v1", "model": "moonshot-v1-32k"},
    "openai": {"baseUrl": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "zhipu": {"baseUrl": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-plus"},
    "ollama": {"baseUrl": "http://127.0.0.1:11434/v1", "model": "qwen2.5:14b"},
    "custom": {"baseUrl": "", "model": ""},
}

DEFAULT_TEMPERATURE = 0.3
DEFAULT_TIMEOUT = 120


def _blank_model(mid: str, name: str = "新模型") -> dict:
    return {
        "id": mid,
        "name": name,
        "provider": "custom",
        "baseUrl": "",
        "apiKey": "",
        "model": "",
        "temperature": DEFAULT_TEMPERATURE,
        "lastTest": None,
    }


def _migrate_legacy(raw: dict) -> dict:
    """把旧的扁平结构转成 models 数组。"""
    mid = "m_1"
    return {
        "selected": mid,
        "models": [{
            "id": mid,
            # 用模型名当显示名，比 "默认模型" 好认
            "name": raw.get("model") or "默认模型",
            "provider": raw.get("provider") or "custom",
            "baseUrl": raw.get("baseUrl") or "",
            "apiKey": raw.get("apiKey") or "",
            "model": raw.get("model") or "",
            "temperature": float(raw.get("temperature") or DEFAULT_TEMPERATURE),
            "lastTest": None,
        }],
        "timeout": raw.get("timeout") or DEFAULT_TIMEOUT,
    }


def load_all() -> dict:
    """读全量配置，任何异常都退回"一个空模型"，不让页面打不开。"""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if not isinstance(raw, dict):
        m = _blank_model("m_1")
        return {"selected": "m_1", "models": [m], "timeout": DEFAULT_TIMEOUT}

    # 旧格式：有 baseUrl 但没有 models → 迁移
    if "models" not in raw and ("baseUrl" in raw or "model" in raw):
        raw = _migrate_legacy(raw)
        write_all(raw)

    models = raw.get("models")
    if not isinstance(models, list) or not models:
        m = _blank_model("m_1")
        return {"selected": "m_1", "models": [m], "timeout": DEFAULT_TIMEOUT}

    # 逐条补默认值，避免旧数据缺字段导致前端崩
    clean = []
    for m in models:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        clean.append({
            "id": m["id"],
            "name": m.get("name") or m.get("model") or "未命名",
            "provider": m.get("provider") or "custom",
            "baseUrl": m.get("baseUrl") or "",
            "apiKey": m.get("apiKey") or "",
            "model": m.get("model") or "",
            "temperature": float(m.get("temperature", DEFAULT_TEMPERATURE)),
            "lastTest": m.get("lastTest"),
        })
    if not clean:
        clean = [_blank_model("m_1")]

    ids = {m["id"] for m in clean}
    selected = raw.get("selected")
    if selected not in ids:
        selected = clean[0]["id"]
    return {
        "selected": selected,
        "models": clean,
        "timeout": raw.get("timeout") or DEFAULT_TIMEOUT,
    }


def write_all(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    # 含密钥，收紧权限：Unix 下有效，Windows 基本是空操作
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def public_view(data: dict | None = None) -> dict:
    """给前端看的版本：密钥只回"有没有"，绝不回明文。"""
    data = data or load_all()
    models = []
    for m in data["models"]:
        models.append({
            "id": m["id"],
            "name": m["name"],
            "provider": m["provider"],
            "baseUrl": m["baseUrl"],
            "model": m["model"],
            "temperature": m["temperature"],
            "hasKey": bool((m.get("apiKey") or "").strip()),
            "lastTest": m.get("lastTest"),
        })
    return {
        "selected": data["selected"],
        "models": models,
        "presets": {k: {"base": v["baseUrl"], "model": v["model"]}
                    for k, v in PRESETS.items()},
    }


def active_model(data: dict | None = None) -> dict:
    """当前选中的完整模型（含明文密钥），只给后端调用链用。"""
    data = data or load_all()
    for m in data["models"]:
        if m["id"] == data["selected"]:
            return m
    return data["models"][0]


def select(mid: str) -> dict:
    data = load_all()
    if mid not in {m["id"] for m in data["models"]}:
        raise ValueError(f"模型不存在：{mid}")
    data["selected"] = mid
    write_all(data)
    return public_view(data)


def create(name: str = "", provider: str = "custom",
           base_url: str = "", api_key: str = "",
           model: str = "", temperature: float = DEFAULT_TEMPERATURE) -> dict:
    """新增模型。名称留空就用模型名，再空就"新模型"。"""
    data = load_all()
    mid = f"m_{int(time.time() * 1000)}"
    existing = {m["id"] for m in data["models"]}
    while mid in existing:
        mid += "x"
    preset = PRESETS.get(provider) or {}
    data["models"].append({
        "id": mid,
        "name": (name or "").strip() or (model or "").strip() or "新模型",
        "provider": provider or "custom",
        "baseUrl": (base_url or "").strip() or preset.get("baseUrl", ""),
        "apiKey": api_key or "",
        "model": (model or "").strip() or preset.get("model", ""),
        "temperature": float(temperature),
        "lastTest": None,
    })
    # 只有一条时自动选中；新增不抢当前选择，避免"加一个就切走了"
    if len(data["models"]) == 1:
        data["selected"] = mid
    write_all(data)
    return public_view(data)


def update(mid: str, patch: dict) -> dict:
    """改某个模型。apiKey 传空字符串表示不修改（前端约定：留空=不动）。"""
    data = load_all()
    hit = None
    for m in data["models"]:
        if m["id"] == mid:
            hit = m
            break
    if hit is None:
        raise ValueError(f"模型不存在：{mid}")
    for key in ("name", "provider", "baseUrl", "model"):
        v = patch.get(key)
        if isinstance(v, str):
            hit[key] = v.strip()
    if isinstance(patch.get("temperature"), (int, float)):
        t = float(patch["temperature"])
        if 0 <= t <= 2:
            hit["temperature"] = t
    # 密钥：None 或空字符串都表示"保持原值"
    k = patch.get("apiKey")
    if isinstance(k, str) and k.strip():
        hit["apiKey"] = k.strip()
    # 名称/模型名空了就补一个，避免列表里出现空白
    if not hit["name"]:
        hit["name"] = hit["model"] or "未命名"
    write_all(data)
    return public_view(data)


def delete(mid: str) -> dict:
    """删除模型。选中的那个不允许删（必须先切走）。"""
    data = load_all()
    if mid == data["selected"]:
        raise ValueError("这是当前正在用的模型，请先切换到别的再删")
    before = len(data["models"])
    data["models"] = [m for m in data["models"] if m["id"] != mid]
    if len(data["models"]) == before:
        raise ValueError(f"模型不存在：{mid}")
    if not data["models"]:
        data["models"] = [_blank_model("m_1")]
        data["selected"] = "m_1"
    write_all(data)
    return public_view(data)


def set_test_result(mid: str, ok: bool, ms: int) -> None:
    """记下测试结果，下次打开能看到上次的状态。"""
    data = load_all()
    for m in data["models"]:
        if m["id"] == mid:
            m["lastTest"] = {"ok": bool(ok), "ms": int(ms),
                             "at": time.strftime("%m-%d %H:%M")}
            write_all(data)
            return
