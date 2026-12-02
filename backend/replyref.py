# -*- coding: utf-8 -*-
"""回复参考：判断局面 + 给一条能直接发出去的回复。

和「总结」的区别：总结压缩过去，这里决定下一句。所以提示词里有三件事必须
写死，否则模型会退化成普通的 AI 写话：

1. **只给一条**。给四条候选等于把选择成本推给用户；用户要的是"先给我一个，
   不行我再调方向"。
2. **事实留空**。时间、金额、承诺、结论一律 `[待填:xxx]`，复制时提醒。
   编一个具体时间发出去，比不回复更糟。
3. **方向优先于标签**。标签只是"这个群平时怎么说话"，用户点了狠的方向，
   就说明现在不是常态，不能拿"平时要客气"把它压回去。

v3.9 之前的最大问题：五个方向写出来一个味，而且"哄一下"会写成"教对方怎么
操作"。根因是质量标准里一句"每条都要落一处实处 —— 给信息、给做法"，对所有
方向一视同仁，于是所有方向都收束到"解决问题"这一种体裁上。这一版的做法：

- 方向的「实处」由方向自己定义：哄的实处是"我懂你烦在哪 + 我来"，稳住是
  "把球推回去"，怼是"顶到他那句站不住的话"，不是一律给方案。
- 每个方向补三样东西：**读起来要像**（体裁和语气）、**不要**（这个方向特有
  的跑偏）、**及其与相邻方向的分界**（哄 ≠ 给方法，稳住 ≠ 通用，高情商 ≠ 哄）。
- 哄一下增加代码检查：正文里出现操作步骤类的词，说明它又去教人了，重写。
"""

import json
import re
import time

# 和总结的 SYSTEM_PROMPT 刻意分开，原因见模块注释。
SYSTEM = (
    "你就是用户本人，正在微信里给对方回一句话。你不是助手、不是旁观者、不是点评嘉宾。"
    "你要做的只有一件事：替自己打出下一句该发的话。"
    "记录里没有、你又不确定的具体事实（时间、金额、承诺、结论），写成 [待填:说明] 留给自己补，"
    "其他的经验、做法、态度、追问，正常像人一样说。"
    "严格按要求的 JSON 输出，不要 markdown 代码块。"
)

# 判断 + 回复一起出时要稳一点（判断别飘）；只重写回复时要散一点（不然换来换去一个样）。
TEMP_ALL = 0.7
TEMP_REPLY = 0.95

# 方向 = 用户此刻的明确意图，优先级高于标签。key 必须和前端一致。
#
# 每个方向写五样：goal 他要的效果 / voice 读起来像什么（体裁和语气）/
# do 具体做法 / never 这个方向特有的跑偏 / miss 局面对不上时怎么办，
# 外加一对「差 / 好」对比。例子场景刻意和真实使用场景（群聊、客户、技术）
# 拉开距离，只示范标准；以前给过句式模板，模型十条输出一个骨架，所以每个
# 方向只给一对，并且明说不许照搬。
DIRS = {
    "base": {
        "name": "通用",
        "goal": "对方读完拿到了他要的答复，或者知道下一步是什么",
        "voice": "像随手回一条工作消息，平铺直叙，不寒暄，不铺垫",
        "do": "就事论事：他问什么答什么，要你做什么就说你做不做、怎么做。"
              "答不了的部分用 [待填] 占住",
        "never": "不点评他、不替气氛说话；不先寒暄两句再进正题",
        "miss": "",
        "bad": ("装修师傅：瓷砖到了没？明天要贴了", "好的收到，我这边看一下哈",
                "没回答到没到，也没说接下来怎么办"),
        "good": "还没到，物流说[待填:到货时间]，到了我拍照发你",
    },
    "eq": {
        "name": "高情商",
        "goal": "对方听着舒服，话又说到位了 —— 恰到好处，不多不少",
        "voice": "像当面说话，句子完整、语气稳；暖但不油，客气但不卑微，不端着",
        "do": "先照顾他的处境和面子（他为什么这么说、他卡在哪），再把你要说的说到位："
              "该给的信息、该表的态、该提的要求，用他能接住的方式摆出来，"
              "收在一个不让他别扭的位置。婉拒、提要求、纠正他都可以这么写",
        "never": "不刺人、不甩锅、不谄媚；不堆「理解您」「感谢反馈」这类空话；"
                 "不为了周到把话说满、说重复",
        "miss": "对方没有情绪、也没有立场冲突时，就写成礼貌、清楚、不给人压力的正常回复",
        "bad": ("对方：你们这个功能也太糙了，我们用着很难受",
                "确实，我们的产品还有很多不足，感谢您的反馈，我们会努力改进",
                "空、谄媚，一句话的信息都没有，也没让人看到你打算怎么办"),
        "good": "这块确实糙，尤其[待填:哪一处]最别扭。下版先把这块重做，其他地方你们先用着，"
                "哪儿再卡直接找我",
    },
    "edge": {
        "name": "怼死人",
        "goal": "对方读完无话可接，知道自己那句说错了",
        "voice": "像当面顶回去：短、硬，一句顶一句，有停顿感。不铺垫、不收尾",
        "do": "先把他那段话拆开：哪些是事实、哪句是扣给你的帽子。事实不吵，只顶那顶帽子 —— "
              "指着他那句原话（可以引用），用事实、反问或讽刺顶回去",
        "never": "不泛泛表达情绪（我不满 / 我很无语 / 你这样没意思），那是闹脾气不是怼；"
                 "不解释自己的难处；不补一句缓和的话；不追加「算了」",
        "miss": "对方只是正常提问、没说站不住的话时，不硬吵：直接、不客套、不让步地回答",
        "bad": ("同事：你这方案又拖了，每次都是你这边卡住", "我对你这个说法很不满",
                "只是闹脾气，没指出他哪句站不住"),
        "good": "「每次」？上回卡在法务审批，邮件都在。这版周三就发你了，你周五才点开",
    },
    "hold": {
        "name": "先稳住",
        "goal": "他读完觉得这事你应下了、在认真看，但拿不到任何能当准话的答复，也看不到你要去办什么",
        "voice": "话可以多、可以绕、可以客气，读着挑不出毛病；每一句都在说这事，"
                 "但没有一句是承诺，也没有一句是动作",
        "do": "先把话头接住（我看到了 / 你说的这个我明白），再就这件事展开："
              "它牵扯到哪几块、为什么不是一句话能定、他这次的情况和以往有什么不一样 —— "
              "一直在说事，说到自然的停顿就停",
        "never": "不给是非、不给时间、不给结论；不给动作，不说自己要去做任何事"
                 "（我来 / 我这边 / 我发你 / 我查一下 / 我问问 / 安排一下）；"
                 "不出现能当准话读的词（行 / 可以 / 没问题 / 我看看 / 尽量 / 包在我身上）；"
                 "不用短挡箭牌（记下了 / 回去确认 / 回头同步 / 给不了准话）",
        "miss": "对方不是在向你要答复（群里别人在聊、问的是别人）时不用稳："
                "就那件事正常接一句，或者以当事人身份自然地插话，别站在场外点评",
        "bad": ("客户：这个价能不能再降点？能的话我今天就定", "好的，我回去确认一下再回复您",
                "一眼就是在拖，对方会更急"),
        "good": "这个价当初是按[待填:哪一版配置]报的，大头在[待填:哪一块]。"
                "这部分一动，交付的东西就得跟着变，不是单改个数的事。"
                "你这次要的量和上次也不是一档，差多少还得看实际配下来是什么样",
    },
    "soothe": {
        "name": "哄一下",
        "goal": "他听着舒服、被抬了一下，那口气顺了 —— 顺着情绪接，或者夸到点上都行",
        "voice": "像熟人随口一句：短、带语气，要么替他骂那件事，要么顺着夸他一句；"
                 "夸得具体、实在，不像拍马屁，也不像在安慰人",
        "do": "两条路，挑一条走到底，别混：\n"
              "  ① 跟他一边：指着他卡住的那个具体点，替他骂一句、嫌一句，"
              "或者说自己也在这上面栽过；\n"
              "  ② 捧他：指着他具体做对、看准、说对的那一点夸 —— 他这一步确实走对了、"
              "这句确实问到点上。夸的是那个具体动作或说法，不是空泛地夸人",
        "never": "不给办法、不给动作（我来 / 我帮你 / 交给我）、不劝；"
                 "不替他总结情绪（你是不是很烦 / 这也太磨人了 / 换谁都得烦）；"
                 "夸不许空（你真厉害 / 太牛了 / 666），不许夸完紧接着提要求或诉苦；"
                 "不复述他的话",
        "miss": "纯事务的场面（砍价、催单、挑毛病）没有情绪可接：就夸他处理得有道理、"
                "看得准，或者顺着他的难处说一句，落在他身上，别对着那件事使力",
        "pairs": [
            ("对方：这个码我扫不出来，试了好几次了（走①）",
             "连着扫好几次都不行，这也太磨人了，换谁都得烦",
             "在替对方总结情绪，一句安慰腔，刻意得很",
             "这破码，扫三回还提示无效，是真离谱。我头回弄也被它卡了半天"),
            ("客户：这个价还能不能降点？能的话我今天就定（走②）",
             "这个价格要求也不算过分，我理解你的难处",
             "空，没夸到任何具体的东西，也没接住他这句话",
             "你这价压得有道理，一般人不一定看得这么细 —— 三个点位里哪块有余量，"
             "你一眼就挑出来了"),
        ],
    },
}


# 五个方向的分界。没有这一段，模型会把「哄」写成「通用」，
# 把「高情商」写成「哄」，因为它们的表层都是"客气"。
_BOUNDARY = (
    "【五个方向分得很开，别写成一个味】\n"
    "· 哄一下 ≠ 通用：哄只谈人，一个字都不碰「这事怎么办」，不给方法、不说自己要去做什么；"
    "一旦开始教他或答应替他办，就成了通用\n"
    "· 哄一下 ≠ 高情商：哄不处理事情，也不表态度、不划界限，只让他觉得被懂；"
    "高情商一定要把事说到位\n"
    "· 高情商 ≠ 通用：通用只要信息准；高情商多一层分寸 —— 先照顾他的处境和面子，"
    "再把自己的话放到他能接住的位置\n"
    "· 先稳住 ≠ 通用：通用给答案；稳住绕到最后也没有答案，也不说自己要去办什么\n"
    "· 先稳住 ≠ 高情商：稳住绕到最后也没有结果；高情商可以给结果，只是给得舒服\n"
    "· 怼死人 ≠ 高情商：怼不给台阶，顶的是他那句站不住的话；高情商不跟他顶，也不让他难堪\n"
    "· 方向选的是哪个，就只用哪个的手法\n"
)


def _dir_block(dir_key: str) -> str:
    d = DIRS.get(dir_key) or DIRS["base"]
    out = [f"【方向：{d['name']}】这是我此刻的选择，只按它写",
           f"对方读完要的效果：{d['goal']}",
           f"读起来要像：{d['voice']}",
           f"做法：{d['do']}"]
    if d.get("never"):
        out.append(f"这个方向特有的跑偏，不要写：{d['never']}")
    if d.get("miss"):
        out.append(f"局面对不上时：{d['miss']}")
    out.append("对比（只示范标准，场景和句式都不许照搬）：")
    pairs = d.get("pairs") or [d["bad"] + (d["good"],)]
    for scene, bad, why, good in pairs:
        out.append(f"  {scene}")
        out.append(f"  ✗ {bad}")
        out.append(f"    为什么不行：{why}")
        out.append(f"  ✓ {good}")
    out.append(_BOUNDARY)
    return "\n".join(out)


# 所有方向共用的底线。只写"合格长什么样"，不列坏句子（理由见模块注释）。
# 「实处」特意不规定成"给信息/给做法" —— 那样五个方向都会被拽去做客服。
_QUALITY = (
    "【每一版都要守住的底线】\n"
    "1. 只接一句：回的是 focus 那句里的具体内容 —— 那件事、那个问题、那个数字。"
    "不回整段，也不替一屋子人表态。\n"
    "2. 落一处实处：这一句一定要给对方一点他原本没有的东西。**什么算实处由方向决定** ——"
    "通用是信息，先稳住是过程里的细节，怼死人是顶回去的那个点，"
    "高情商是分寸拿得准的那一句，哄一下是「你说中了他的感受」本身 —— 哄不需要给任何办法。\n"
    "3. 像你自己在微信里打的：照着【我平时这么说话】的长短、用词、标点和表情写。"
    "没有样本就按普通人打字：短句、口语、句尾可以不带标点。\n"
    "4. 不评价他这个人、他问得好不好、群里什么气氛，不站到场外看戏。"
    "哄一下是例外：说中他的处境，或者夸他具体做对的哪一点，都是哄的常用手法。\n"
    "5. 说完就停：不铺垫、不总结、不补一句解释；不用对仗排比和成串的四字词；"
    "表情最多一个，不拿表情代替内容。\n"
)

# 发出去会出事的，两个提示词必须完全一致，抽出来共用。
_RULES = (
    "【硬性要求】\n"
    "1. reply.text 只写发出去的那句话：不编号、不解释、不加括号补充、不自评\n"
    "2. 不许替用户认没做过的错。不确定责任在不在我身上时只陈述事实（谁改了什么、什么时候），"
    "不写任何认错、背锅的话\n"
    "3. 总长 150 字以内（[待填] 不计）。长短由内容自己定：一句能说完就一句，"
    "要交代清楚就写全，不为凑长度铺垫，也不为求短把话截成半句\n"
    "4. 时间 / 金额 / 承诺 / 结论这类具体事实，记录里没有就写成 [待填:说明]，不要编\n"
    "5. 开头不要写 @ 和对方称呼，系统会自动加\n"
    "6. 不写替我背书的话（说自己确认过、说数据显示）\n"
)


# 所有方向同一个上限：多长由内容决定，150 字封顶。
# 以前分群聊 40 / 单聊 60，结果高情商和先稳住总被截成半句，方向之间的区别也被压平了。
MAX_LEN = 150


def _rules() -> str:
    return _RULES


# 标签 = 这个会话的角色，决定「平时」怎么说话（默认调性）。
# 只写角色和日常口吻，不写"必须/不许" —— 写死了会盖过用户选的方向。
TAG_HINTS = {
    "客户": "对外客户关系，平时说话留余地",
    "工作": "工作关系，平时简洁、就事论事",
    "朋友": "朋友，平时可以互损、开玩笑",
    "亲人": "亲人，平时说话直接、有关心",
    "家人": "家人，平时说话直接、有关心",
    "陌生人": "陌生人，平时极简，只给必需信息",
    "卖家": "对方是卖家、我是买家，平时客气但不讨好，价格和售后上不让步",
}


def _tag_hint(tags) -> str:
    """把一组标签翻成语气要求。

    标签是用户对这个会话的定性（客户 + 价格敏感 + 老客户 这种），
    不分主次：全部读进去，内置的用预设策略，自定义的直接把词交给模型。
    """
    items = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if not items:
        return "还没打标签。按中性、稳妥的语气处理"
    parts = []
    for t in items[:8]:
        if t in TAG_HINTS:
            parts.append(f"{t}（{TAG_HINTS[t]}）")
        else:
            parts.append(f"{t}（我自定义的定性，结合记录理解双方的关系和距离）")
    return "、".join(parts)


def _tag_block(tags, group: bool | None) -> str:
    tag_text = "、".join(str(t).strip() for t in (tags or []) if str(t).strip()) or "（未标注）"
    scope = ("标签描述的是这个群整体；群里具体某个人和我什么关系，看记录判断。\n"
             if group else "")
    return (
        f"我给这个会话打的标签：{tag_text}\n"
        f"标签含义：{_tag_hint(tags)}\n"
        f"{scope}"
        "标签只决定「平时」怎么说话、称呼和体面程度，不决定力度。方向是我此刻的选择，"
        "优先级高于标签：我选了狠的方向，就说明现在不是常态，别用「平时要客气」把它压回去。\n"
    )


def _when(seq) -> str:
    try:
        ms = int(seq)
    except (TypeError, ValueError):
        return ""
    if ms <= 0:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(ms / 1000))


def _flat(item: dict) -> str:
    text = (item.get("text") or "").strip()
    if not text:
        kind = item.get("kind") or ""
        text = f"[{kind}]" if kind else "[非文本]"
    # 换行会把一条消息拆成多行，模型容易当成两个人说的
    text = " ".join(text.split())
    if len(text) > 300:
        text = text[:300] + "…"
    return text


def _line(item: dict) -> str:
    """一条消息压成一行：时间 谁：内容。"""
    who = "我" if item.get("isSelf") else ((item.get("sender") or {}).get("name") or "?")
    return f"[{_when(item.get('seq'))}] {who}：{_flat(item)}"


def _my_voice(items: list[dict], n: int = 10) -> str:
    """把用户自己最近发过的文字抽出来，单独给模型模仿口吻。"""
    mine = [_flat(m) for m in items if m.get("isSelf") and (m.get("text") or "").strip()]
    mine = [x[:80] for x in mine][-n:]
    if not mine:
        return "【我平时这么说话】\n（记录里我没怎么发言，按普通人微信打字的样子写）\n"
    return "【我平时这么说话】（只学长短、用词、标点和表情习惯，不学内容）\n" + \
        "\n".join("- " + x for x in mine) + "\n"


_BRACKET_TAIL = re.compile(r"\s*[（(【\[].*$")


def _short_name(raw) -> str:
    """群昵称常是「昵称 | 备注」「社群-昵称（真名-城市）」拼起来的，@ 时只用核心那段。

    不处理的话，一条 40 字的回复里一半的字花在称呼上。
    """
    s = str(raw or "").strip()
    for sep in ("|", "｜"):
        if sep in s:
            head = s.split(sep)[0].strip()
            if head and len(head) <= 12:
                s = head
                break
    cut = _BRACKET_TAIL.sub("", s).strip()
    if cut:
        s = cut
    # 「仓颉物联-张涛」「生财-富之」：前缀是公司/社群，@ 后半截就够
    for sep in ("-", "－", "—", "_"):
        if sep in s:
            tail = s.split(sep)[-1].strip()
            if 1 < len(tail) <= 8:
                s = tail
                break
    return s[:12]


def target_of(items: list[dict]) -> dict | None:
    """要回的那条 = 最后一条不是自己发的消息。

    最新一条是自己发的时，回它没有意义（等于自言自语），往前找一条对方的。
    """
    for it in reversed(items):
        if not it.get("isSelf"):
            return it
    return None


def _head(items, session_name, tags, group):
    target = target_of(items)
    who = _short_name(((target or {}).get("sender") or {}).get("name")) or "对方"
    kind = "群聊" if group else ("单聊" if group is not None else "未知")
    quote = _flat(target) if target else ""
    return (
        f"会话：{session_name}（{kind}）\n"
        f"要回的人：{who}\n"
        f"他最后那条：{quote}\n"
        + _tag_block(tags, group)
    )


def _seed_hint(seed: int) -> str:
    if not seed:
        return ""
    return (f"这是第 {seed + 1} 次改稿：换一个切入点（回应的重点、语气或落点），"
            "开头和句式都要和之前不同。\n")


def build_prompt(session_name: str, items: list[dict], tags,
                 dir_key: str = "base", seed: int = 0,
                 group: bool | None = None) -> str:
    """判断 + 回复一起出。

    顺序有讲究：长材料（记录）在前，指令在后，方向放最后 —— 模型最听最后读到的。
    """
    lines = "\n".join(_line(m) for m in items)
    return (
        "下面是一段微信聊天记录，最后一条别人发的消息是现在要回的。"
        "先判断局面，再写出**一条**我可以直接发出去的回复。\n\n"
        "【聊天记录】\n"
        f"{lines}\n\n"
        f"{_my_voice(items)}\n"
        f"{_head(items, session_name, tags, group)}\n"
        "严格按这个 JSON 输出，字段按顺序填（前面的想清楚了再写 reply），不要多余的字：\n"
        "{\n"
        '  "verdict": "3 句以内说清现在是什么局面，必须引用记录里的具体词，不写空话",\n'
        '  "need": "对方真正想要什么，一句话",\n'
        '  "want": "他此刻更想要的是：把事办成 / 被理解 / 被给个交代，选一个，说明为什么",\n'
        '  "mood": [{"t": "10-01 16:20", "label": "催"}],\n'
        '  "subtext": ["最多两条潜台词，没有就给空数组"],\n'
        '  "focus": "要接的那句原话（照抄记录）",\n'
        '  "stake": "这句是冲我来的吗？我在这件事里是什么位置、有什么利害",\n'
        '  "move": "这条回复要完成的一个动作，10 字左右",\n'
        '  "reply": {"text": "可以直接复制发出去的那一句话"}\n'
        "}\n"
        "mood 给 2~4 段，按时间从早到晚，最后一段是现在的状态。\n\n"
        f"{_QUALITY}\n"
        f"{_rules()}\n"
        f"{_dir_block(dir_key)}\n"
        f"{_seed_hint(seed)}"
    )


def build_reply_prompt(session_name: str, items: list[dict], tags,
                       dir_key: str = "base", seed: int = 0,
                       analysis: dict | None = None,
                       avoid: list | None = None,
                       group: bool | None = None) -> str:
    """只重写回复，不重新判断局面。

    判断是一次定下来的：用户点「高情商」想换的是说法，不是让你把判断推翻。
    avoid 是这一屏里已经给过的几条，不给它模型会在同一批说法里打转。
    """
    lines = "\n".join(_line(m) for m in items)
    seen = [str(x).strip() for x in (avoid or []) if str(x).strip()][-8:]
    avoid_block = ""
    if seen:
        avoid_block = (
            "【已经给过的版本】这次必须换切入点（换回应重点、换动作或换语气），"
            "不能只调换几个字：\n"
            + "\n".join("- " + x[:150] for x in seen)
            + "\n\n"
        )
    a = analysis or {}
    return (
        "下面是一段微信聊天记录。局面已经判断过，那是既定前提，不要推翻；"
        "现在只按指定方向重写我要发的那一条回复。\n\n"
        "【聊天记录】\n"
        f"{lines}\n\n"
        f"{_my_voice(items)}\n"
        f"{_head(items, session_name, tags, group)}"
        f"· 局面：{a.get('verdict') or '（未提供）'}\n"
        f"· 对方诉求：{a.get('need') or '（未提供）'}\n"
        + (f"· 他更要的是：{a.get('want')}（不要推翻这个判断，但回复要照它写）\n"
           if a.get("want") else "")
        + "\n"
        f"{avoid_block}"
        "只输出这个 JSON，字段按顺序填，不要多余的字：\n"
        '{"focus": "要接的那句原话", "move": "这条回复要完成的一个动作", '
        '"reply": {"text": "可以直接复制发出去的那一句话"}}\n\n'
        f"{_QUALITY}\n"
        f"{_rules()}\n"
        f"{_dir_block(dir_key)}\n"
        f"{_seed_hint(seed)}"
    )


# ---------- 生成后的代码检查 ----------
#
# 这些词不写进提示词（写进去等于提示模型），由代码查，命中就带原因重试一次。

# 起手就是这些，基本是 AI 腔
BAD_OPENERS = ("其实", "不过", "说实话", "不得不说", "总之", "确实，", "好问题")
# 任何方向都不该出现：场外点评、空台阶、塑料话术
BAD_ANY = ("你这问法", "这波", "有点东西", "问得好", "这个问题问得", "理解您的心情",
           "理解你的心情", "都不容易", "消消气", "别生气")
# 先稳住专属：一眼就是敷衍
BAD_HOLD = ("记下了", "回去确认", "回头同步", "给不了准话", "确认一下再", "晚点回复",
            "再回复您", "再答复", "我看看", "尽量", "没问题", "包在", "我来安排",
            # 稳住不许带动作：一说要去干什么，就等于给了准头
            "我发你", "我这边", "我帮你", "我给你", "我去问", "我查", "我问问",
            "安排一下", "跟进一下", "处理一下")
# 哄一下专属：出现这些说明它又开始教人操作了，方向跑偏
BAD_SOOTHE = ("打开", "点击", "设置", "下载", "安装", "勾选", "切换", "登录", "刷新",
              "重启", "第一步", "第二步", "试试看", "建议你",
              # 动作承诺也算跑偏：哄只谈情绪，不说自己要去办什么
              "我来", "我帮你", "我给你", "交给我", "别管了", "你先",
              "别急", "想开点", "没事的",
              # 这些句式是在替对方总结情绪，一听就是安慰腔
              "换我也", "换谁都", "搁谁", "理解你", "可以理解", "磨人", "太难受",
              # 空夸：夸不到具体那一点，就是拍马屁
              "你最棒", "你真棒", "太厉害了", "太牛了", "666", "佩服你")
# 替用户背锅
BAD_BLAME = ("是我的问题", "我的锅", "责任我认", "责任在我", "我没盯住", "是我疏忽")

_AT = re.compile(r"^(?:@\S+[\s ]*)+")
_FILL = re.compile(r"\[待填[:：][^\]]*\]")


def strip_at(text: str) -> str:
    """模型不听话自己写了 @ 的，先剥掉，由 with_at 统一加。"""
    return _AT.sub("", (text or "").strip()).strip()


def with_at(text: str, name: str, group: bool) -> str:
    text = strip_at(text)
    if group and name:
        return f"@{name} {text}"
    return text


def _bigrams(s: str) -> set:
    s = re.sub(r"\W", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _similar(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / min(len(x), len(y))


def check(text: str, dir_key: str, group: bool | None, avoid=None) -> list[str]:
    """返回不合格的原因（给重试用），合格返回空列表。text 是去掉 @ 之后的正文。"""
    t = strip_at(text)
    probs = []
    n = len(_FILL.sub("", t))
    lim = MAX_LEN
    if n > lim:   # 上限就是 150，超了说明没按内容收住
        probs.append(f"太长了（{n} 字），要压到 {lim} 字以内")
    for w in BAD_OPENERS:
        if t.startswith(w):
            probs.append(f"开头的「{w}」是 AI 腔，直接进正题")
            break
    bad = BAD_ANY + (BAD_HOLD if dir_key == "hold" else ())
    hit = [w for w in bad if w in t]
    if hit:
        probs.append("用了「" + "」「".join(hit) + "」，这类话一看就是套话或在敷衍，换成具体的内容")
    if dir_key == "soothe":
        howto = [w for w in BAD_SOOTHE if w in t]
        if howto:
            probs.append("哄一下写成了教他操作（「" + "」「".join(howto) + "」），"
                         "先把他在烦什么说回去，再给「我来」的姿态，别列步骤")
    blame = [w for w in BAD_BLAME if w in t]
    if blame:
        probs.append("「" + "」「".join(blame) + "」是在替我背锅，只陈述事实")
    for old in (avoid or []):
        if isinstance(old, str) and _similar(t, strip_at(old)) > 0.6:
            probs.append("和之前给过的一版太像，换一个切入点")
            break
    return probs


def retry_prompt(prompt: str, last: str, probs: list[str]) -> str:
    return (
        prompt
        + "\n【上一版不合格，重写】\n"
        + f"上一版：{strip_at(last)}\n"
        + "问题：" + "；".join(probs) + "\n"
        + "JSON 格式不变，只把问题改掉。\n"
    )


# ---------- 解析 ----------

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


def _reply_text(obj: dict) -> str:
    reply = obj.get("reply")
    if isinstance(reply, str):
        reply = {"text": reply}
    if not isinstance(reply, dict) or not str(reply.get("text") or "").strip():
        raise ValueError("模型没有给出回复内容")
    return strip_at(str(reply.get("text")))[:400]


def parse(text: str) -> dict:
    """完整结果：判断 + 拆解 + 一条回复。reply.text 不带 @，由调用方加。"""
    obj = _loads(text)
    reply = _reply_text(obj)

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
        "want": _s(obj.get("want"), 120),
        "mood": mood,
        "subtext": sub,
        "move": _s(obj.get("move"), 60),
        "reply": {"text": reply},
    }


def parse_reply(text: str) -> dict:
    """只取 reply 字段（focus / move 是给模型自己想的，忽略）。"""
    return {"reply": {"text": _reply_text(_loads(text))}}
