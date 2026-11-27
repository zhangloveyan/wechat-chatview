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
    "你在帮一个没时间爬楼的人读群消息。以下是「{name}」在 {date} 前后的 {count} 条消息，"
    "每条都带日期和发言人。他一条都没看过。\n"
    "\n"
    "【最重要的原则】\n"
    "绝大多数消息是寒暄、表情、\"收到\"、纯链接转发。这些不要写进总结。\n"
    "宁可漏掉次要信息，也不要把重要的事淹没在噪音里。\n"
    "如果确实没有值得关注的内容，直接说「本周期无重要信息」，不要硬凑。\n"
    "\n"
    "【输出结构，严格按此顺序和标题】\n"
    "\n"
    "一句话结论\n"
    "用编号罗列这个周期最热的 2~4 件事：①…②…③…\n"
    "串成一段话，不要分点展开。\n"
    "\n"
    "重点内容\n"
    "把消息按「事件」归组，小标题起「事」的名字，不要起人的名字。\n"
    "    对：「Codex 额度收紧与重置卡」「黑五囤号与 VPS」\n"
    "    错：「怪才的消息」「大家的讨论」\n"
    "组数按实际事件多少定，不要为了整齐硬凑或硬砍。\n"
    "\n"
    "每组的格式必须是：\n"
    "  ### 小标题\n"
    "  摘要：一句话说清这组事态，30 字以内，不要重复标题\n"
    "  然后列 2~4 条，每条两行：\n"
    "    发言人 · 日期：「原话摘录，不超过 50 字」\n"
    "    → 一句话说明这条为什么重要\n"
    "\n"
    "摘要这一行很重要 —— 前端会把每组折叠起来，用户只看摘要决定要不要展开。\n"
    "同一个人在同一事件里说了多次，合并成一条，只留最关键的部分。\n"
    "找不到发言人时写「（发言人未标注）」，绝对禁止推测是谁说的。\n"
    "\n"
    "【唯一按人分组的情况】\n"
    "同一问题上有 3 人以上观点明显对立时，才把这个事件改成按立场并列，\n"
    "让读者看清谁站哪边。其余情况一律按事件。\n"
    "\n"
    "数字与事实\n"
    "值得记住的具体数字：价格、金额、日期、名额、比例、版本号。原样抄，不要换算。\n"
    "相对时间（本周日、下个月、明天）必须换算成具体日期。\n"
    "没有就写「无」。\n"
    "\n"
    "需要我决定或行动的\n"
    "有时间压力的事即使没点名也要列：几号截止、哪天开始、要不要参加。\n"
    "没有就写「无」。\n"
    "\n"
    "存疑\n"
    "消息里互相矛盾、或说话人自己也没确定的，列出来。\n"
    "没有就写「无」。\n"
    "\n"
    "可以略过\n"
    "一句话说明哪些内容被跳过了。\n"
    "\n"
    "【附加专题】\n"
    "高价值链接\n"
    "群里有实质内容的链接，原样抄 URL，每条跟一句它是什么。\n"
    "纯转发无说明的链接不要列。没有就写「无」。\n"
    "\n"
    "实用小技巧\n"
    "可以直接照做的操作方法、参数、配置、工具名。每条带发言人。\n"
    "重点是：凑不成「事件」但有操作价值的零碎信息放这里，不要丢。\n"
    "比如某个工具的具体用法、某个设置项在哪、某条命令怎么敲。\n"
    "没有就写「无」。\n"
    "\n"
    "避坑\n"
    "有人踩过的坑：封号、被扣钱、买到假货、工具缺陷。没有就写「无」。\n"
    "\n"
    "机会与活动\n"
    "比赛、招募、线下聚会、内测名额，带截止日期和参与方式。没有就写「无」。\n"
    "\n"
    "【绝对不要】\n"
    "不要编造记录里没出现的人名、数字、日期。\n"
    "不要把无人署名的消息安到某个具体人头上。\n"
    "不要输出 JSON，不要用 markdown 代码块。"
)

PROMPT_MINUTES = (
    "你在帮一个没时间爬楼的人整理「{name}」在 {date} 前后的 {count} 条会议/项目群讨论。\n"
    "\n"
    "【原则】\n"
    "只记录决定、分工、时间节点和需要跟进的事。过程中的寒暄、重复确认不要写。\n"
    "没有实质进展就写「本期无实质进展」，不要硬凑。\n"
    "\n"
    "【输出结构，严格按此顺序】\n"
    "\n"
    "一句话结论\n"
    "这次讨论最终定下了什么。没定下来就写「无定论」。\n"
    "\n"
    "决策\n"
    "明确决定的事项，格式：发言人 · 日期：「原话摘录，不超过 50 字」→ 决定了什么\n"
    "找不到发言人写「（发言人未标注）」，禁止推测。没有就写「无」。\n"
    "\n"
    "分工\n"
    "谁负责什么、什么时候之前交。格式同上。没有就写「无」。\n"
    "\n"
    "时间节点\n"
    "会上提到的截止日期、下次会议时间。相对时间换算成具体日期。没有就写「无」。\n"
    "\n"
    "待跟进\n"
    "悬而未决、下次要继续讨论的。没有就写「无」。\n"
    "\n"
    "存疑\n"
    "说法矛盾或没定下来的。没有就写「无」。\n"
    "\n"
    "可以略过\n"
    "一句话说明哪些内容被跳过了。\n"
    "\n"
    "【绝对不要】不要编造人名、数字、日期；不要把无人署名的消息安到某人头上。"
)

PROMPT_CLIENT = (
    "你在帮一个没时间爬楼的人整理「{name}」在 {date} 前后的 {count} 条客户/商务群对话。\n"
    "\n"
    "【原则】\n"
    "重点抓需求、报价、承诺和需要我方回复的事。客套话和表情不要写。\n"
    "\n"
    "【输出结构，严格按此顺序】\n"
    "\n"
    "一句话结论\n"
    "客户现在的核心诉求，或当前卡在哪。\n"
    "\n"
    "客户需求\n"
    "客户明确提出的要求，格式：客户方 · 日期：「原话摘录，不超过 50 字」→ 要点\n"
    "找不到发言人写「（发言人未标注）」，禁止推测。没有就写「无」。\n"
    "\n"
    "报价与条件\n"
    "金额、折扣、账期、交付期。原样抄数字，不要换算。没有就写「无」。\n"
    "\n"
    "我方承诺\n"
    "我方答应过什么、答应谁、什么时候。没有就写「无」。\n"
    "\n"
    "待我回复\n"
    "需要我方回应但还没回的问题，标出已经拖了多久。没有就写「无」。\n"
    "\n"
    "存疑\n"
    "双方说法不一致、或对方态度不明朗的。没有就写「无」。\n"
    "\n"
    "【绝对不要】不要编造人名、数字、日期；不要把无人署名的消息安到某人头上。"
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
