# -*- coding: utf-8 -*-
"""大模型接入：配置存储 + 总结调用。

设计取舍（都是有意为之，改之前先读）：
- **不引入 SDK**：DeepSeek / Kimi / OpenAI 都是同一套 `/chat/completions` 协议，
  用标准库 `urllib` 就够。装包会让我们依赖版本、也会让 `pythonw` 启动变慢。
- **配置存 JSON**：`chatview/ai_config.json`，量小、可直接看、可直接改。
  API Key 也在这个文件里，但接口**只回 hasKey 布尔**，绝不回明文。
- **失败一律降级**：前端有 `localFallback()`，所以这里返回明确错误码即可，
  不要抛 500 让整页崩掉。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE.parent / "config" / "ai_config.json"

# 预设只是"选了服务商就自动填好 base/model"，用户仍可手改。
# 全部走 /chat/completions，协议一致。
PRESETS = {
    "deepseek": {"baseUrl": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "kimi": {"baseUrl": "https://api.moonshot.cn/v1", "model": "moonshot-v1-32k"},
    "openai": {"baseUrl": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "zhipu": {"baseUrl": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-plus"},
    "ollama": {"baseUrl": "http://127.0.0.1:11434/v1", "model": "qwen2.5:14b"},
}

DEFAULT = {
    "provider": "deepseek",
    "baseUrl": PRESETS["deepseek"]["baseUrl"],
    "model": PRESETS["deepseek"]["model"],
    "temperature": 0.3,
    "apiKey": "",
    "timeout": 120,
}

# 前端 renderResult() 按"结论 / 关键数据 / 待办 / 待确认"四段解析。
# 提示词模板：改这里 = 改所有没单独配置的群。
# 核心思路是「信息过滤器」而不是「聊天纪要」：
# 用户一天几百条没空看，要的是"哪些必须知道、哪些要我做"，
# 不是"他们在聊什么"。
PROMPT_FILTER = (
    "你在帮一个没时间看群消息的人过滤信息。这个群今天有 {count} 条消息，"
    "他一条都没看，需要你告诉他哪些必须知道、哪些可以略过。\n"
    "\n"
    "【最重要的原则】\n"
    "绝大多数消息是闲聊、刷屏、表情、\"收到\"。这些不要写进总结。\n"
    "宁可漏掉次要信息，也不要把重要的事淹没在噪音里。\n"
    "如果整段对话确实没有值得关注的内容，直接说「今日无重要信息」。\n"
    "\n"
    "【按这个优先级判断】\n"
    "1. 需要我行动的：有人@我、问我问题、要我确认/参加/付款/回复\n"
    "2. 有时间地点的：会议、活动、截止日期、地点变更\n"
    "3. 有结论或决策的：定了什么、否了什么、谁负责\n"
    "4. 有事实变化的：价格、额度、进度、状态更新\n"
    "5. 有争议或风险的：分歧、投诉、异常、需要协调\n"
    "\n"
    "【输出格式】\n"
    "结论：如果只有一句话要说，最该让我知道的是什么。没有就写「无重要信息」。\n"
    "必须知道：3~5 条，每条一句话，带发言人。宁少勿多。\n"
    "需要我做：谁要我做什么、什么时候之前。没有就写「无」。\n"
    "可以略过：一句话带过（如\"其余为日常闲聊和表情\"）。"
)

PROMPT_MINUTES = (
    "你在帮一个没时间看群消息的人整理会议/项目群的讨论。这个群今天有 {count} 条消息。\n"
    "\n"
    "【原则】\n"
    "只记录决定、分工、时间节点和需要跟进的事。过程中的寒暄、重复确认不要写。\n"
    "\n"
    "【输出格式】\n"
    "结论：这次讨论最终定下了什么。没定下来就写「无定论」。\n"
    "决策：明确决定的事项，标出谁提的。\n"
    "分工：谁负责什么、什么时候之前交。没有就写「无」。\n"
    "时间节点：会上提到的截止日期、下次会议时间。没有就写「无」。\n"
    "待跟进：悬而未决、下次要继续讨论的。没有就写「无」。"
)

PROMPT_CLIENT = (
    "你在帮一个没时间看群消息的人整理客户/商务群的对话。这个群今天有 {count} 条消息。\n"
    "\n"
    "【原则】\n"
    "重点抓需求、报价、承诺和需要我方回复的事。客套话和表情不要写。\n"
    "\n"
    "【输出格式】\n"
    "结论：客户现在的核心诉求或当前卡点。\n"
    "客户需求：客户明确提出的要求，带原话要点。\n"
    "报价与条件：涉及金额、折扣、账期、交付期的信息。没有就写「无」。\n"
    "我方承诺：我方答应过什么、答应谁、什么时候。没有就写「无」。\n"
    "待我回复：需要我方回应但还没回的问题。没有就写「无」。"
)

# 浮层里给用户选的预制模板。key 存库，label 显示，desc 是副标题。
PROMPT_PRESETS = [
    {"key": "filter",  "label": "信息过滤（推荐）", "desc": "从几百条里挑出必须知道的和要你做的", "text": PROMPT_FILTER},
    {"key": "minutes", "label": "会议纪要",         "desc": "偏重结论、决策、分工和时间节点",     "text": PROMPT_MINUTES},
    {"key": "client",  "label": "客户对接",         "desc": "偏重需求、报价、承诺和待回复事项",   "text": PROMPT_CLIENT},
]

# 系统提示只做"别输出成一坨"的最低约束，具体判断标准在上面的用户提示里。
SYSTEM_PROMPT = (
    "你是聊天记录整理助手。用户会给你一段聊天记录和整理要求，"
    "请严格按要求的段落结构和顺序输出，每段以标题开头独占一行，段内用短句或列表。\n"
    "不要编造记录里没有的内容。不要输出 JSON、不要用 markdown 代码块。"
)


class AIError(RuntimeError):
    """给上层转成 HTTP 错误码用。code 直接对应语义，不暴露内部细节。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def load_config() -> dict:
    cfg = dict(DEFAULT)
    try:
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            for k in DEFAULT:
                if k in saved:
                    cfg[k] = saved[k]
    except (OSError, ValueError):
        pass
    return cfg


def public_config(cfg: dict | None = None) -> dict:
    """给前端看的版本：绝不回明文 key，只回有没有。"""
    cfg = cfg or load_config()
    return {
        "provider": cfg.get("provider", "deepseek"),
        "baseUrl": cfg.get("baseUrl", ""),
        "model": cfg.get("model", ""),
        "temperature": cfg.get("temperature", 0.3),
        "hasKey": bool((cfg.get("apiKey") or "").strip()),
        "presets": {k: v["model"] for k, v in PRESETS.items()},
    }


def save_config(payload: dict) -> dict:
    """合并保存。apiKey 为空表示"保持原值"，前端就是这么约定的
    （输入框留空 = 不修改）。传空字符串想清空的话，用 apiKey=None 明确表达。"""
    cfg = load_config()
    for key in ("provider", "baseUrl", "model"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            cfg[key] = value.strip()
    temp = payload.get("temperature")
    if isinstance(temp, (int, float)) and 0 <= float(temp) <= 2:
        cfg["temperature"] = float(temp)
    if "apiKey" in payload:
        key = payload.get("apiKey")
        if key is None:
            cfg["apiKey"] = ""
        elif isinstance(key, str) and key.strip():
            cfg["apiKey"] = key.strip()
    # 选了服务商但没给 baseUrl：用预设补上，避免用户漏填
    provider = cfg.get("provider")
    if provider in PRESETS:
        if not (cfg.get("baseUrl") or "").strip():
            cfg["baseUrl"] = PRESETS[provider]["baseUrl"]
        if not (cfg.get("model") or "").strip():
            cfg["model"] = PRESETS[provider]["model"]
    write_config(cfg)
    return public_config(cfg)


def write_config(cfg: dict) -> None:
    # 含密钥，收紧权限：Windows 上 chmod 基本无效，但 Unix 下有用；不额外做加密
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def _endpoint(base: str) -> str:
    base = (base or "").rstrip("/")
    if not base:
        raise AIError("no_base", "未配置 Base URL", 400)
    if base.endswith("/chat/completions"):
        return base
    # 已经带版本段就别再加：/v1、/v4、/api/paas/v4、/api/coding/paas/v4 都算
    tail = base.rsplit("/", 1)[-1]
    has_version = bool(tail) and len(tail) >= 2 and tail[0] in "vV" and tail[1:].isdigit()
    if not has_version and "paas" not in base:
        base += "/v1"
    return base + "/chat/completions"


def call_model(prompt: str, cfg: dict | None = None, timeout: float | None = None) -> dict:
    """调用 /chat/completions，返回 {text, model, usage, ms}。

    只处理这一种协议：DeepSeek / Kimi / OpenAI / 智谱 paas/v4 / Ollama 全部兼容。
    """
    cfg = cfg or load_config()
    key = (cfg.get("apiKey") or "").strip()
    base = cfg.get("baseUrl") or ""
    model = (cfg.get("model") or "").strip()
    if not model:
        raise AIError("no_model", "未配置模型名", 400)
    is_local = "127.0.0.1" in base or "localhost" in base
    if not key and not is_local:
        raise AIError("no_key", "尚未填写 API Key，请在设置页填入后保存", 400)

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": float(cfg.get("temperature", 0.3)),
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    url = _endpoint(base)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout or cfg.get("timeout", 120)) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except OSError:
            pass
        if exc.code in (401, 403):
            raise AIError("bad_key", f"密钥无效或无权限（HTTP {exc.code}）", 400) from None
        if exc.code == 404:
            raise AIError("bad_url", f"接口地址不对（HTTP 404）：{url}", 400) from None
        if exc.code == 429:
            raise AIError("rate_limit", "模型服务限流，请稍后重试", 429) from None
        raise AIError("http_error", f"模型返回 HTTP {exc.code}：{detail}", 502) from None
    except urllib.error.URLError as exc:
        raise AIError("unreachable", f"连不上模型服务：{exc.reason}", 502) from None
    except TimeoutError:
        raise AIError("timeout", "模型响应超时", 504) from None

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
        text = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise AIError("bad_response", "模型返回格式无法解析", 502) from None
    if not isinstance(text, str) or not text.strip():
        raise AIError("empty", "模型返回为空", 502)
    return {
        "text": text.strip(),
        "model": data.get("model") or model,
        "usage": data.get("usage") or {},
        "ms": int((time.time() - t0) * 1000),
    }


def test_connection() -> dict:
    """设置页的「测试连通」：发一句最短的话，确认 key / url / 模型都对。"""
    got = call_model("回复两个字：可用", timeout=30)
    return {"ok": True, "model": got["model"], "ms": got["ms"], "sample": got["text"][:40]}
