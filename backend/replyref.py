# -*- coding: utf-8 -*-
"""回复参考：判断局面 + 给一条能直接发出去的回复。

和「总结」的区别：总结压缩过去，这里决定下一句。所以提示词里有三件事必须
写死，否则模型会退化成普通的 AI 写话：

1. **只给一条**。给四条候选等于把选择成本推给用户；用户要的是"先给我一个，
   不行我再调方向"。
2. **事实留空**。时间、金额、承诺、结论一律 `[待填:xxx]`，复制时提醒。
   编一个具体时间发出去，比不回复更糟。
3. **强度跟着标签走**。"怼一点"对客户是拿事实澄清，对妈妈是亲昵地拆穿，
   对朋友群是互损。方向是意图，强度由关系定。
"""
import json
import re
import time

# 方向 → 追加给模型的一句话。key 必须和前端一致。
#
# 方向 = 用户此刻的明确意图，优先级高于标签（见 build_prompt 里的说明）。
# 所以这里只描述"这一句要多硬、往哪个方向走"，不写"不许骂人"这类红线 ——
# 用户点了就是要那个效果，约束太多又会把它压回安全区。
#
# 五个方向其实是一条梯度：哄一下 → 先稳住 → 高情商 → 通用 → 怼死人。
# 删掉「短一点」（所有回复都被字数限制压着，没有增量）和「客气点」
# （功能被高情商覆盖，且容易滑向卑微）。
DIRS = {
    "base":   "常规回复：把话接住，给个明确态度即可",
    "eq":     "高情商：先接住对方的情绪或立场，再给回应。给足台阶，用他能接住的说法"
              "把自己的界限说完；不反问、不辩解、不说教，收尾别留下让对方必须再回一句的压力",
    # 关键在「分层认责」：对方一段话里通常既有事实也有一顶帽子，
    # 整段认下来就成了背锅，整段顶回去就成了狡辩。必须先拆开。
    # 不设红线：可以难听、可以翻旧账、可以戳痛处，因为用户点它就是要吵。
    "edge":   "怼死人：不留余地。对方哪句站不住就当场顶回去，可以反问、可以讽刺、"
              "可以摆事实，也可以直接表达不满。不要解释自己的难处，不要给对方台阶，"
              "不要收尾缓和 —— 你点的就是这一架",
    # 「稳住」不是「拒」。拒是给了答案（否），稳住是连答案都不给。
    # 对方越逼，越要停在"还在走"上 —— 这是它的全部价值。
    # 关键是「态度极好，内容为零」：直接说"给不了准话"等于承认在拖，反而激怒对方，
    # 要说得像在认真推进，听完却一个字的信息都没拿到。
    "hold":   "先稳住：态度极好，内容为零。对方逼你表态也不能给，连「否」都不能给 ——"
              "给否也是给了答案。至少用下面两种手法："
              "① 换成流程词：我先了解一下、回去核对一下、内部对一下口径；"
              "② 给条件不给时间：在排期排得开的前提下、看两边怎么咬合；"
              "③ 模糊时间：最近、这两天、回头，绝不落到具体日期；"
              "④ 转移主体：不说「我定」，说「要等那边确认」「得看流程」；"
              "⑤ 复述不接结论：你说的这点我记下了 —— 共情，但不表态。"
              "禁止：说「给不了你准话」（等于承认在拖），禁止出现任何是/否、任何时间点",
    "soothe": "哄一下：对方在气头上，先降温。先接住情绪再给动作，不辩解、不讲道理、"
              "不急着证明自己",
}

# 标签 = 这个会话的角色，决定「平时」怎么说话（默认调性）。
# 这里只写角色和日常口吻，不写"必须/不许" —— 写死了会盖过用户选的方向。
# 真正定力度的是 DIRS，标签只管边界（跟客户再硬也不失礼，跟朋友可以放开）。
TAG_HINTS = {
    "客户": "对外客户关系，平时说话留余地",
    "工作": "工作关系，平时简洁、就事论事",
    "朋友": "朋友，平时可以互损、开玩笑",
    "亲人": "亲人，平时说话直接、有关心",
    "家人": "家人，平时说话直接、有关心",
    "陌生人": "陌生人，平时极简，只给必需信息",
}


def _tag_hint(tags) -> str:
    """把一组标签翻成语气要求。

    标签是用户对这个会话的定性（客户 + 价格敏感 + 老客户 这种），
    不分主次：全部读进去，内置的用预设策略，自定义的直接把词交给模型。
    """
    items = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if not items:
        return "还没打标签。按中性、稳妥的职场语气处理"
    parts = []
    for t in items[:8]:
        if t in TAG_HINTS:
            parts.append(f"{t}（{TAG_HINTS[t]}）")
        else:
            parts.append(f"{t}（用户自定义的定性，按这个词理解双方距离和背景）")
    return "、".join(parts)


def _when(seq) -> str:
    try:
        ms = int(seq)
    except (TypeError, ValueError):
        return ""
    if ms <= 0:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(ms / 1000))


def _line(item: dict) -> str:
    """一条消息压成一行：时间 谁：内容。"""
    when = _when(item.get("seq"))
    who = "我" if item.get("isSelf") else ((item.get("sender") or {}).get("name") or "?")
    text = (item.get("text") or "").strip()
    if not text:
        kind = item.get("kind") or ""
        text = f"[{kind}]" if kind else "[非文本]"
    # 换行会把一条消息拆成多行，模型容易当成两个人说的
    text = " ".join(text.split())
    if len(text) > 300:
        text = text[:300] + "…"
    return f"[{when}] {who}：{text}"


def _short_name(raw) -> str:
    """群昵称常是「昵称 | 备注」拼起来的，@ 的时候只该用前半截。

    不处理的话，一条 40 字的回复里 20 个字全花在称呼上。
    """
    s = str(raw or "").strip()
    for sep in ("|", "｜"):
        if sep in s:
            head = s.split(sep)[0].strip()
            if head and len(head) <= 12:
                return head
    return s


def target_of(items: list[dict]) -> dict | None:
    """要回的那条 = 最后一条不是自己发的消息。

    最新一条是自己发的时，回它没有意义（等于自言自语），往前找一条对方的。
    """
    for it in reversed(items):
        if not it.get("isSelf"):
            return it
    return None


def build_prompt(session_name: str, items: list[dict], tags,
                 dir_key: str = "base", seed: int = 0) -> str:
    """拼提示词。结构固定，方便模型对齐，也方便出问题时逐段排查。"""
    target = target_of(items)
    who = _short_name(((target or {}).get("sender") or {}).get("name")) or "对方"
    lines = "\n".join(_line(m) for m in items)
    hint = DIRS.get(dir_key) or DIRS["base"]
    seed_hint = ""
    if seed:
        seed_hint = ("\n这是第 " + str(seed + 1) + " 次改稿：换一种说法，"
                     "开头和句式都要和上一版不同，别套同一个模板。\n")
    tag_text = "、".join(str(t).strip() for t in (tags or []) if str(t).strip()) or "（未标注）"

    return (
        "你是微信聊天里的措辞助手。下面是一段聊天记录，最后一条是对方刚发来、需要回的那条。\n"
        "你的任务：判断现在是什么局面，然后给出**一条**可以直接发出去的回复。\n\n"
        f"会话：{session_name}\n"
        f"要回的人是：{who}\n"
        f"我给这个会话打的标签：{tag_text}\n"
        f"标签含义：{_tag_hint(tags)}\n"
        f"{seed_hint}\n"
        "标签只决定「平时」怎么说话。方向是我此刻的选择，优先级高于标签："
        "我选了狠的方向，就说明现在不是常态，别用「平时要正式/客气」把它压回去。"
        "标签只定称呼和体面程度，不定力度。\n\n"
        "【聊天记录】\n"
        f"{lines}\n\n"
        "严格按这个 JSON 输出，不要 markdown 代码块，不要多余的字：\n"
        "{\n"
        '  "verdict": "3 句以内说清现在是什么局面。必须引用记录里的具体词，'
        '不要写「对方可能在表达某种情绪」这种空话",\n'
        '  "need": "对方真正想要什么，一句话",\n'
        '  "mood": [{"t": "10-01 16:20", "label": "催"}],\n'
        '  "subtext": ["最多两条潜台词，没有就给空数组"],\n'
        '  "reply": {"text": "可以直接复制发出去的那一句话"}\n'
        "}\n\n"
        "硬性要求：\n"
        "1. reply 只写发出去的那句话：不要编号、不要解释理由、不要写「这样既…又能…」、"
        "不要加括号补充，也不要自评\n"
        "2. 不许替用户认没做过的错。不确定责任在不在用户身上时，只陈述事实"
        "（谁改了什么、什么时候），不要写「是我的问题」「我没盯住」「责任我认」这类话 ——"
        "发出去就是背锅\n"
        "3. 群聊 40 字以内，单聊 60 字以内。宁短不长，别为了客气凑字数\n"
        "4. 时间 / 金额 / 承诺 / 结论这类具体事实，一律写成 [待填:说明]，不要编\n"
        f"5. 方向：{hint}\n"
        "6. 群聊里 reply 开头带 @对方名字；单聊不用带\n"
        "7. 不写「我确认过」「数据显示」这类替用户背书的话\n"
        "8. mood 给 2~4 段，按时间从早到晚，最后一段是现在的状态\n"
    )


def build_reply_prompt(session_name: str, items: list[dict], tags,
                       dir_key: str = "base", seed: int = 0,
                       analysis: dict | None = None,
                       avoid: list | None = None) -> str:
    """只重写回复，不重新判断局面。

    判断和拆解是一次定下来的：用户点「高情商」想换的是说法，不是让你
    把刚才那个判断推翻。所以这里把已经给出的判断当既定前提喂回去。

    avoid 是这一屏里已经给过的几条。不给它，模型每次都在同一批说法里
    打转 —— 用户看到的就是「点了五次，来回就那两个答案」。
    """
    target = target_of(items)
    who = _short_name(((target or {}).get("sender") or {}).get("name")) or "对方"
    lines = "\n".join(_line(m) for m in items)
    hint = DIRS.get(dir_key) or DIRS["base"]
    seed_hint = ""
    if seed:
        seed_hint = ("\n这是第 " + str(seed + 1) + " 次改稿：换一种说法，"
                     "开头和句式都要和上一版不同，别套同一个模板。\n")
    seen = [str(x).strip() for x in (avoid or []) if str(x).strip()][-8:]
    avoid_block = ""
    if seen:
        avoid_block = (
            "下面这些是已经给过的版本。这次必须换一个切入角度（换回应重点、换语气、"
            "换句子的落点），不能只改几个字的顺序：\n"
            + "\n".join("- " + x[:150] for x in seen)
            + "\n\n"
        )
    tag_text = "、".join(str(t).strip() for t in (tags or []) if str(t).strip()) or "（未标注）"
    a = analysis or {}

    return (
        "你已经看过下面这段聊天记录，判断如下。这是既定前提，不要推翻，也不要重新解释：\n"
        f"· 局面：{a.get('verdict') or '（未提供）'}\n"
        f"· 对方诉求：{a.get('need') or '（未提供）'}\n\n"
        "现在只重写那条回复。\n\n"
        f"会话：{session_name}\n"
        f"要回的人是：{who}\n"
        f"我给这个会话打的标签：{tag_text}\n"
        f"标签含义：{_tag_hint(tags)}\n"
        f"方向：{hint}\n"
        "标签只决定「平时」怎么说话。方向是我此刻的选择，优先级高于标签："
        "我选了狠的方向，就说明现在不是常态，别用「平时要正式/客气」把它压回去。"
        "标签只定平时的体面程度，不定力度；真吵起来不用再顾忌敬语。\n"
        f"{seed_hint}\n"
        f"{avoid_block}"
        "【聊天记录】\n"
        f"{lines}\n\n"
        "只输出这个 JSON，不要 markdown 代码块，不要多余的字：\n"
        '{"reply": {"text": "可以直接复制发出去的那一句话"}}\n\n'
        "硬性要求：\n"
        "1. reply 只写发出去的那句话：不要编号、不要解释理由、不要写「这样既…又能…」、"
        "不要加括号补充，也不要自评\n"
        "2. 不许替用户认没做过的错。不确定责任在不在用户身上时，只陈述事实"
        "（谁改了什么、什么时候），不要写「是我的问题」「我没盯住」「责任我认」这类话 ——"
        "发出去就是背锅\n"
        "3. 群聊 40 字以内，单聊 60 字以内。宁短不长，别为了客气凑字数\n"
        "4. 时间 / 金额 / 承诺 / 结论这类具体事实，一律写成 [待填:说明]，不要编\n"
        "5. 群聊里 reply 开头带 @对方名字；单聊不用带\n"
        "6. 不写「我确认过」「数据显示」这类替用户背书的话\n"
    )


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def _loads(text: str) -> dict:
    """从模型返回里抠出 JSON。

    不开 response_format（那家服务商开了会把参数当内容返回，见 ai.call_model
    的注释），所以这里得容忍几种走形：代码块包裹、前后多一句客套话。
    """
    raw = (text or "").strip()
    raw = _FENCE.sub("", raw).strip()
    if not raw.startswith("{"):
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            raise ValueError("模型没有返回 JSON")
        raw = raw[i:j + 1]
    try:
        obj = json.loads(raw)
    except ValueError:
        raise ValueError("模型返回的 JSON 解析失败") from None
    if not isinstance(obj, dict):
        raise ValueError("模型返回的不是对象")
    return obj


def parse(text: str) -> dict:
    """完整结果：判断 + 拆解 + 一条回复。"""
    obj = _loads(text)

    reply = obj.get("reply")
    if isinstance(reply, str):
        reply = {"text": reply}
    if not isinstance(reply, dict) or not str(reply.get("text") or "").strip():
        raise ValueError("模型没有给出回复内容")

    def _s(v, n=400):
        return str(v or "").strip()[:n]

    mood = []
    for m in (obj.get("mood") or [])[:4]:
        if isinstance(m, dict) and str(m.get("label") or "").strip():
            mood.append({"t": _s(m.get("t"), 20), "label": _s(m.get("label"), 12)})
    sub = [_s(x, 120) for x in (obj.get("subtext") or [])[:2] if str(x or "").strip()]

    return {
        "verdict": _s(obj.get("verdict"), 500),
        "need": _s(obj.get("need"), 200),
        "mood": mood,
        "subtext": sub,
        "reply": {"text": _s(reply.get("text"), 400)},
    }


def parse_reply(text: str) -> dict:
    """只取 reply 字段。模型多给了别的字段就忽略。"""
    obj = _loads(text)
    reply = obj.get("reply")
    if isinstance(reply, str):
        reply = {"text": reply}
    if not isinstance(reply, dict) or not str(reply.get("text") or "").strip():
        raise ValueError("模型没有给出回复内容")
    return {"reply": {"text": str(reply.get("text")).strip()[:400]}}
