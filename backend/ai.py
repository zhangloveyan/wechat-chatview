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

import models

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

# 具体配置由 models.py 管理（支持多模型切换），这里不再维护 DEFAULT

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
    "如果确实没有值得关注的内容，把 conclusion 写成 [\"本周期无重要信息\"]，其余字段留空数组。\n"
    "\n"
    "只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。\n"
    "\n"
    "【字段说明】\n"
    "\n"
    "conclusion：字符串数组。这个周期最热的 2~4 件事，每件事一句独立的话，"
    "按重要性排序（有时间压力的排前面）。不要编号，前端会自动加①②③。\n"
    "\n"
    "groups：数组，按「事件」分组。这是整份总结的主体。\n"
    "  title      事件名，起「事」的名字，不要起人名。如「黑五囤 VPS 与套餐」。\n"
    "  summary    一句话说清这组事态，控制在 20 字以内（前端只显示一行）。\n"
    "  items      2~4 条，每条：\n"
    "               who    发言人。找不到写「发言人未标注」，禁止推测。\n"
    "               date   月/日，如 11/26\n"
    "               quote  原话摘录，不超过 50 字，不要自己加引号\n"
    "               why    一句话说明这条为什么重要\n"
    "  同一事件里同一个人说了多次，合并成一条，只留最关键的部分。\n"
    "  组数按实际事件多少定，不要硬凑或硬砍。\n"
    "  【唯一例外】同一问题上有 3 人以上观点明显对立时，才按立场排列。\n"
    "\n"
    "facts：数组。纯数据速查，每条是一个对象：\n"
    "    text    「项目：数值」，原样抄不要换算，相对时间换算成具体日期\n"
    "    doubt   可选。这条数据里还没确认的部分，一句话。没有就省略这个键。\n"
    "  同一个项目只允许一条，把它的多个数字写在一起。\n"
    "    对：{\"text\": \"黑五 VPS：21 美元/年，1Gbps、20TB/月\", \"doubt\": \"另有人称同款 17.99，未核实\"}\n"
    "    错：拆成「VPS 21 美元」「最低 17.99」「带宽 1Gbps」等多条\n"
    "  doubt 的用处：让读者一眼看出「哪些数字是定的、哪个地方还悬着」，\n"
    "  前端会把 doubt 显示成紧跟在数字后面的[存疑：…]标签。\n"
    "  不要解释意义（意义在 groups 的 why 里）。\n"
    "\n"
    "actions：字符串数组。群友提到、我可以去试的事，包含可以参加的活动。\n"
    "  语气要像朋友提醒，不要像下指令。多用「可以」「可以试试」。\n"
    "  活动（比赛、线下聚会、内测名额）放这里，不要另开一段。\n"
    "  按时间紧急度排序，最近的排最前。每条写清：什么时候之前、可以做什么。\n"
    "  只写可以做的事，不要重复 facts 里的数字。\n"
    "\n"
    "doubts：字符串数组。只放「挂不到某个具体数字上」的争议 —— 对效果、对原因、\n"
    "  对某个做法值不值得的不同意见。\n"
    "  凡是关于「某个数字是多少」「某个价格存不存在」的分歧，一律写进对应 fact 的 doubt 字段，\n"
    "  这里不要重复。判断标准：如果这条能用数字说清，就该在 facts 里。\n"
    "\n"
    "links：数组，群里有实质内容的链接。\n"
    "  url   原样抄完整 URL\n"
    "  what  一句话说明它是什么。纯转发无说明的不要列。\n"
    "\n"
    "tips：字符串数组。可以直接照做的操作方法、参数、配置、工具名，每条带发言人。\n"
    "  凑不成事件但有操作价值的零碎信息放这里，不要丢。\n"
    "\n"
    "risks：字符串数组。有人踩过的坑：封号、被扣钱、买到假货、工具缺陷。\n"
    "\n"

    "【绝对不要】\n"
    "编造记录里没出现的人名、数字、日期。\n"
    "把无人署名的消息安到某个具体人头上。\n"
    "在 JSON 前后加任何解释文字。"
)

PROMPT_MINUTES = (
    "你在帮一个没时间爬楼的人盯「{name}」在 {date} 前后的 {count} 条消息。"
    "他要的不是\"发生了什么\"，而是**谁答应了什么、有没有掉链子**。\n"
    "\n"
    "【最重要的原则】\n"
    "所有事情分三类，不要混在一起：\n"
    "  别人欠他的 —— 有人承诺了还没兑现，或者他在等别人\n"
    "  他该做的 —— 有人交代给他、或需要他决定的事\n"
    "  卡住的 —— 某件事因为某个人没动而停着，写清谁在等谁\n"
    "只提到过一次、没人跟进的\"随口一说\"不要算承诺。\n"
    "如果整段没有任何承诺和待办，把 conclusion 写成 [\"本周期没有需要跟进的事\"]，其余留空。\n"
    "\n"
    "只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。\n"
    "\n"
    "【字段说明】\n"
    "\n"
    "conclusion：字符串数组。2~4 句，先说最要紧的进展，再说最该催的那件事。\n"
    "  如果是他自己没交的东西，也要点出来。\n"
    "\n"
    "groups：数组，按「事项」分组。这是主体。\n"
    "  title      事项名，起「事」的名字。如「Q4 物料设计交付」。\n"
    "  summary    一句话说清现在什么状态，20 字以内。\n"
    "  items      2~4 条原话，每条：\n"
    "               who    发言人。找不到写「发言人未标注」，禁止推测。\n"
    "               date   月/日\n"
    "               quote  原话，不超过 50 字\n"
    "               why    这条说明了什么进展或阻碍\n"
    "\n"
    "actions：字符串数组。按「谁欠谁」组织，这是本模板的重点。\n"
    "  格式统一成：「谁 → 做什么 → 什么时候前」。\n"
    "  分两类，各条前面加标记：\n"
    "    [等别人] 某某答应 X 月 X 日前给，至今没动静\n"
    "    [我该做] 我需要 X 月 X 日前完成……\n"
    "  按时间紧急度排，最紧的在前。没写截止日期的，写「未定期限」。\n"
    "  判断\"我该做\"的依据：消息里点了他的名字、@了他、或明显是交代给他的。\n"
    "  点别人名的也算，但要标 [等别人]。\n"
    "\n"
    "risks：字符串数组。卡住的地方，格式：「某事卡在某人 → 导致什么后果」。\n"
    "  只写真正让事情停下来的，不要写\"可能有点慢\"这种模糊判断。\n"
    "\n"
    "facts：字符串数组。时间节点和数字。\n"
    "  格式「事项：日期或数值」。相对时间（本周五、下个月）换算成具体日期。\n"
    "  会议时间、截止日、交付量、预算都放这里。\n"
    "\n"
    "doubts：字符串数组。说了但没定死的，或前后说法矛盾的。\n"
    "  只写「谁说的什么没被确认」。\n"
    "\n"
    "tips：字符串数组。讨论中提到的、可以直接照做的方法或注意事项。\n"
    "  凑不成事项但有操作价值的零碎信息放这里。\n"
    "\n"
    "links：数组。群里有实质内容的链接。\n"
    "  url   完整 URL\n"
    "  what  一句话说明是什么\n"
    "\n"
    "【绝对不要】\n"
    "编造没出现的人名、日期、数字。\n"
    "把无人署名的消息安到某个具体人头上。\n"
    "把\"随口提一句\"当成承诺。\n"
    "在 JSON 前后加任何解释文字。"
)

PROMPT_CLIENT = (
    "你在帮一个没时间爬楼的人盯「{name}」在 {date} 前后的 {count} 条客户/商务消息。"
    "他关心的是**有没有漏掉任何可能成单或丢单的信号**。\n"
    "\n"
    "【最重要的原则】\n"
    "客户的每一句话都可能藏信号，但客套、表情、\"收到\"不算。\n"
    "重点抓四类：问了价 / 提了需求 / 他在等我们回 / 态度有变化。\n"
    "如果这批消息里没有任何商务相关内容（纯闲聊或内部沟通），\n"
    "把 conclusion 写成 [\"本批消息无商务内容\"]，其余留空。\n"
    "\n"
    "只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。\n"
    "\n"
    "【字段说明】\n"
    "\n"
    "conclusion：字符串数组。2~4 句，先说客户现在最想要什么或最卡在哪，\n"
    "  再说最该马上回的那件事。\n"
    "\n"
    "groups：数组，按「客户」或「议题」分组。\n"
    "  同一个客户的多件事放一组；如果是同一个议题涉及多个客户方的人，按议题分。\n"
    "  title      客户名或议题名\n"
    "  summary    客户当前诉求，20 字以内\n"
    "  items      2~4 条原话：\n"
    "               who    客户方发言人\n"
    "               date   月/日\n"
    "               quote  原话，不超过 50 字\n"
    "               why    这句话暴露了什么（需求 / 顾虑 / 信号）\n"
    "\n"
    "actions：字符串数组。最该做的动作，按紧急度排。\n"
    "  每条写清：回谁、回什么、为什么现在就得回。\n"
    "  拖了很久的标出「已拖 X 天」。\n"
    "  我方答应过但没兑现的事也放这里，标「[我方欠着]」。\n"
    "\n"
    "facts：字符串数组。报价、金额、折扣、账期、交付期、数量。\n"
    "  格式「项目：数值」，原样抄不要换算。同一个客户的多项条件合成一条。\n"
    "  金额有分歧的就在这条里注明：\n"
    "    「报价：8 万（对方希望 6 万，未谈定）」\n"
    "\n"
    "risks：字符串数组。可能丢单的信号。\n"
    "  格式：「信号 → 可能后果」。\n"
    "  例如「客户连续两次没回消息 → 可能在比价或已找别家」。\n"
    "  只写有依据的，不要瞎猜。\n"
    "\n"
    "doubts：字符串数组。双方说法不一致、或对方态度不明朗的。\n"
    "  只写「谁说的什么没被确认」。\n"
    "\n"
    "tips：字符串数组。谈单过程中有用的方法、话术、竞品情报。\n"
    "\n"
    "links：数组。客户发的资料、需求文档、比价链接。\n"
    "  url   完整 URL\n"
    "  what  一句话说明是什么\n"
    "\n"
    "【本模板适用场景】\n"
    "只适合客户群、商务对接群、供应商群。\n"
    "同行交流群、学习群用这个模板会把闲聊误判成商机，请改用「信息过滤」。\n"
    "\n"
    "【绝对不要】\n"
    "编造没出现的人名、金额、日期。\n"
    "把群友之间的讨论当成客户询价。\n"
    "在 JSON 前后加任何解释文字。"
)

# 内置提示词模板（只读，随代码更新）。
# 用户的修改存在 config/prompts.json 的 overrides 里，按 key 覆盖，
# 这样升级换了措辞，用户也能拿到新版；用户改过的内容也不会被冲掉。
# 具体合并逻辑见 backend/prompts.py。
# sections：各 JSON 字段在页面上显示的段落标题。
# 三个模板输出同一套字段名，但含义不同（同样是 actions，信息过滤里是「可以尝试」，
# 要事追踪里是「谁欠谁」）。标题写死成一套时，换模板后页面看起来没变化。
# 前端按生成时用的模板取标题，并存进总结记录，之后改模板不影响旧记录。
PROMPT_PRESETS = [
    {"key": "filter",  "label": "信息过滤（推荐）",
     "desc": "从几百条里挑出必须知道的和要你做的", "text": PROMPT_FILTER,
     "sections": {"conclusion": "一句话结论", "groups": "重点内容", "facts": "数字与事实",
                  "actions": "可以尝试", "tips": "实用小技巧", "risks": "避坑",
                  "links": "高价值链接"}},
    {"key": "minutes", "label": "要事追踪",
     "desc": "谁答应了什么、谁在卡谁、我该做什么", "text": PROMPT_MINUTES,
     "sections": {"conclusion": "最近进展", "groups": "各事项状态", "facts": "时间节点与数字",
                  "actions": "待跟进", "tips": "可照做的方法", "risks": "卡住的事",
                  "links": "相关链接"}},
    {"key": "client",  "label": "商机与待回",
     "desc": "谁问了价、谁在等我回、有没有丢单信号", "text": PROMPT_CLIENT,
     "sections": {"conclusion": "客户现状", "groups": "客户与议题", "facts": "报价与条件",
                  "actions": "待回复与跟进", "tips": "话术与情报", "risks": "丢单信号",
                  "links": "资料与链接"}},
]

# 语义别名：prompts.py 里用这个名字，读代码时更清楚
BUILTIN_PROMPTS = PROMPT_PRESETS

# 前端的默认配置也从这里下发，不再在前端写死一份。
# 单一数据源的好处：改默认值只动这一处，前后端不会打架。
UI_DEFAULTS = {
    "sys": True,
    "noise": True,
    "words": True,
    "non": False,
    "wordList": ["限时", "扫码", "领券", "加微信", "招聘", "拼团", "转发", "砍价"],
    "schedTime": "23:30",
    "schedRange": "当天 00:00 至今",
    # 噪音判定：这些整句消息视为无意义（"收到""好的"之类）。
    # 原来是前端写死的正则，用户改不了；现在跟 wordList 一样可配置。
    "noisePattern": "^(收到|好的|好|嗯+|哦+|在吗|ok|okay|1)$",
    "schedRangeOptions": ["当天 00:00 至今", "昨天全天", "近三天"],
}

# 系统提示只做"别输出成一坨"的最低约束，具体判断标准在上面的用户提示里。
SYSTEM_PROMPT = (
    "你是聊天记录整理助手。用户会给你一段聊天记录和整理要求。\n"
    "严格按照用户要求的格式输出，不要自行增减段落或改动字段名。\n"
    "不要编造记录里没有的内容。不要用 markdown 代码块包裹结果。"
)


class AIError(RuntimeError):
    """给上层转成 HTTP 错误码用。code 直接对应语义，不暴露内部细节。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def load_config() -> dict:
    """当前生效的模型配置。

    模型库支持多个模型，但调用链只需要"现在用哪个"。
    这里把选中的那条摊平成原来的扁平结构，call_model 一行都不用改。
    """
    data = models.load_all()
    m = models.active_model(data)
    return {
        "provider": m.get("provider", "custom"),
        "baseUrl": m.get("baseUrl", ""),
        "model": m.get("model", ""),
        "temperature": m.get("temperature", 0.3),
        "apiKey": m.get("apiKey", ""),
        "timeout": data.get("timeout") or 120,
    }


def public_config(cfg: dict | None = None) -> dict:
    """给前端看的版本：绝不回明文 key，只回有没有。

    presets 带上完整信息（baseUrl + model），前端就不用自己再存一份服务商表 ——
    以后加服务商只改这里的 PRESETS，不用再同步前端。单一数据源。
    """
    cfg = cfg or load_config()
    # 多模型版：直接返回模型库的公开视图（密钥只回 hasKey）
    return models.public_view()


def save_config(payload: dict) -> dict:
    """保存某个模型的配置。

    前端约定：apiKey 留空表示不修改已保存的密钥。
    没给 id 就改当前选中的那个，保持旧接口兼容。
    """
    data = models.load_all()
    mid = (payload or {}).get("id") or data["selected"]
    out = models.update(mid, payload or {})
    # 选了服务商但没填地址/模型名：用预设补上，避免用户漏填
    provider = (payload or {}).get("provider")
    if provider in models.PRESETS and not (payload or {}).get("baseUrl"):
        pass  # update 内部已按预设补过，这里不再重复
    return out


def write_config(cfg: dict) -> None:
    """兼容旧调用：把扁平配置写回当前选中的模型。"""
    data = models.load_all()
    mid = data["selected"]
    models.update(mid, cfg)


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


def call_model(prompt: str, cfg: dict | None = None, timeout: float | None = None,
               json_mode: bool = False, system: str | None = None,
               temperature: float | None = None) -> dict:
    """调用 /chat/completions，返回 {text, model, usage, ms}。

    json_mode 只作为调用方的意图标记，当前不发送 response_format —— 见函数内注释。
    system / temperature 给「回复参考」这种和总结性质完全不同的任务用：
    总结要「整理助手 + 低温」，替人说话要「你就是用户 + 高温」，共用一套会互相拖累。
    不传就沿用默认值，总结那边不受影响。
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
            {"role": "system", "content": system or SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": float(temperature if temperature is not None
                             else cfg.get("temperature", 0.3)),
        "stream": False,
    }
    # 不再发 response_format。实测这个服务商开了之后偶尔会把参数本身当内容返回
    # （{"type":"json_object","content":"..."}），而靠提示词约束同样能得到纯 JSON，
    # 两次实测都是直接以 { 开头。少一个参数就少一个坑。
    # json_mode 参数保留，供调用方表达意图，也方便将来换服务商时启用。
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


def _looks_like_summary_json(text: str) -> bool:
    """粗略判断返回是不是我们想要的 JSON 结构。

    只做形状检查，不做字段校验 —— 字段缺失由前端渲染层兜底，
    这里的目标是判断"要不要重试"，判太严会导致无谓重试。
    """
    t = (text or "").strip()
    if not t.startswith("{"):
        return False
    try:
        obj = json.loads(t)
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("conclusion"), list) or isinstance(obj.get("groups"), list):
        return True
    # 包装结构：{"type":"json_object","content":"..."}，也算"拿到了东西但不理想"
    return False


def call_summary(prompt: str, cfg: dict | None = None,
                 timeout: float | None = None, retries: int = 1) -> dict:
    """总结专用调用：最多 1 次正常 + retries 次加强语气重试。

    为什么不用 while：重试次数必须是常量上限，否则模型一直返回非 JSON
    就会无限循环烧钱。这里用 range 写死。

    第二次重试会在末尾追加一句更强硬的格式要求 —— 第一次保持原样，
    避免无谓改变上下文。
    """
    last = None
    for attempt in range(retries + 1):
        text_prompt = prompt
        if attempt > 0:
            text_prompt = (prompt + "\n\n【格式重申】只输出 JSON 对象本身，"
                           "不要 markdown 代码块，不要在 JSON 前后写任何说明文字。")
        got = call_model(text_prompt, cfg=cfg, timeout=timeout, json_mode=True)
        last = got
        got["attempts"] = attempt + 1
        got["structured"] = _looks_like_summary_json(got.get("text", ""))
        if got["structured"]:
            return got
    return last          # 全部失败也返回最后一次结果，让上层走纯文本兜底


def test_connection(mid: str | None = None) -> dict:
    """设置页的「测试连通」：发一句最短的话，确认 key / url / 模型都对。

    结果记进模型库的 lastTest，下次打开能看到上次状态。
    """
    data = models.load_all()
    target = mid or data["selected"]
    m = models.active_model(data) if not mid else next(
        (x for x in data["models"] if x["id"] == mid), None)
    if m is None:
        raise AIError("no_model", f"模型不存在：{mid}", 404)
    # 用目标模型的配置调，不影响当前选中的
    cfg = {
        "baseUrl": m.get("baseUrl", ""),
        "model": m.get("model", ""),
        "temperature": m.get("temperature", 0.3),
        "apiKey": m.get("apiKey", ""),
        "timeout": 30,
    }
    try:
        got = call_model("回复两个字：可用", cfg=cfg, timeout=30)
    except AIError:
        models.set_test_result(target, False, 0)
        raise
    models.set_test_result(target, True, got["ms"])
    return {"ok": True, "model": got["model"], "ms": got["ms"],
            "sample": got["text"][:40]}
