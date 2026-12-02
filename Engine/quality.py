"""Conservative second readings for context-sensitive Japanese dialogue."""
from difflib import SequenceMatcher
import re
import unicodedata

from currency import integer, NUM
from timing import canonical


NAME = r"([一-龯々ァ-ヺー]{1,12})(?:さん|くん|君|様|氏|ちゃん|先生)"
NEGATION = re.compile(r"ない|なく|なかった|ません|じゃな|ではな|わけ|ずには|ぬまま|禁止")
ROLES = re.compile(r"くれ[たる]|もら[うっ]|あげ[たる]|渡し|渡す|渡した|頼まれ|させられ")
UNIT = {"人": "人位名", "個": "个件", "枚": "张枚片", "年": "年", "月": "月", "日": "日号天",
        "時": "点时", "分": "分", "秒": "秒", "回": "次回", "歳": "岁", "円": "日元圆币"}
NUMBER = re.compile(rf"(?<![{NUM}.,．，])([{NUM}]+)\s*([人個枚年月日時分秒回歳円])")
KATAKANA = re.compile(r"[ァ-ヺー]{4,}")
SELF = re.compile(r"(?:给|交予|递予|交到|送到|递到|交由|转交|转给)(?:了)?我|我收到了|递到我手")


def nearby(cues, i, delta):
    index = i + delta
    if index < 0 or index >= len(cues):
        return ""
    a, b = sorted((cues[i], cues[index]), key=lambda cue: cue.start)
    return cues[index].source if b.start - a.end <= 8 else ""


def quality_check(cues, i, base, ask, terms, simplify=lambda text: text):
    cue = cues[i]
    source = cue.source
    previous, following = nearby(cues, i, -1), nearby(cues, i, 1)
    glossary = {k: v for k, v in terms.items() if k in source}
    numbers = list(NUMBER.finditer(unicodedata.normalize("NFKC", source)))
    negative, roles = bool(NEGATION.search(source)), bool(ROLES.search(source))
    names = bool(re.search(NAME, source) or KATAKANA.search(source))
    risks = [label for present, label in ((roles, "人物关系"), (negative, "否定"), (numbers, "数字"),
                                          (names or glossary, "专名")) if present]
    if not risks:
        return base, ""
    recipient = re.search(NAME + r"に(?:も|は)?(?:[、\s]*)渡", previous)
    transfer = recipient and re.search(r"渡し(?:て)?くれ", source) and not re.search(r"私|僕|わたし|俺", source)
    scope = bool(re.search(r"(とも|全員|すべて|みんな|全て).{0,30}わけ(?:では|じゃ)(?:ない|ありません)", source))
    glossary_text = "、".join(f"{k}＝{v}" for k, v in glossary.items())
    context = "\n".join(part for part in ("上句：" + previous if previous else "",
                                            "下句：" + following if following else "",
                                            "本片已确认译名：" + glossary_text if glossary else "",
                                            "上句已明确接收者为" + recipient[1] + "。くれた表示帮忙，不代表交给说话人。"
                                            if transfer else "",
                                            "这里否定的是“全部”，即“并非都……”。" if scope else "") if part)
    prompt = (f"结合上下文将【本句】译成简体中文字幕。重点核对{'、'.join(risks)}。"
              "分清施事、受事和受益人，保留否定与数值，使用已确认译名。只输出本句的译文。\n"
              + context + "\n【本句】" + source)
    candidate = ask(prompt, max(100, min(340, 6 * len(source))))
    if (not candidate or len(candidate) > max(70, len(source) * 4) or "\n" in candidate
            or re.search(r"[ぁ-ゖァ-ヺ]{3,}|【本句】|上句[：:]|下句[：:]|<[^>]+>|译文[：:]", candidate)):
        return base, "请核对" + "、".join(risks)

    # In this specific question/answer construction both roles are explicit. Preserve a bare
    # affirmative answer with no invented gender, recipient or extra object. For longer or
    # qualified answers retain the model reading and validate it below.
    actor = re.fullmatch(NAME + r"が渡してくれた(?:んだ|の|よ|んだよ)?[。！!]*", source.strip())
    if (transfer and actor and re.search(r"誰が[、\s]*" + NAME + r"に渡した(?:の|んですか|んだ|か)?[？?。]*$", previous)
            and not NEGATION.search(previous)
            and all(re.fullmatch(r"[一-龯々]+", name) or name in terms for name in (actor[1], recipient[1]))):
        def render_name(name):
            return terms.get(name) or simplify(name)
        return "是" + render_name(actor[1]) + "帮忙转交给" + render_name(recipient[1]) + "的。", ""

    def problems(text):
        issues = set()
        if transfer and SELF.search(text):
            issues.add("接收人")
        if scope and not re.search(r"(?:不全|不都|未必都|并非全|不是全|不一定都|(?:并非|不是|并不是).{0,8}(?:都|全|每))", text):
            issues.add("否定的范围")
        if negative and not re.search(r"不|没|无|未|别|非|休想|勿|莫|禁止|免|无需|甭|否则", text):
            issues.add("否定含义")
        for k, v in glossary.items():
            if v not in text:
                issues.add("译名「" + v + "」")
        for match in numbers:
            number, unit = integer(match[1]), match[2]
            if number is None or unit == "円":
                continue
            if unit == "人" and number == 1 and re.search(r"每人|每位|每个?人|人均|每名", text):
                continue
            possible = re.findall(rf"([{NUM},，]+)\s*(?:个)?[{UNIT[unit]}]", unicodedata.normalize("NFKC", text))
            if not any(integer(value) == number for value in possible):
                issues.add("数字及单位")
        return issues

    first, second = problems(base), problems(candidate)
    value = candidate if second < first or (not second and (glossary or roles or negative)) else base
    # Divergent unverified readings stay visible, even when one is fluent.
    remaining = problems(value)
    if "否定的范围" in remaining and not NEGATION.search(source.split("わけ")[0]):
        # For an affirmative predicate under partial negation, 都没 and 并非都 invert
        # the scope. Repair only an unqualified, single-clause rendering.
        match = re.fullmatch(r"((?:[两二三四五六七八九十几]个?[人位]|他们|她们|大家))都(?:并非|没有|没|未)([^，。；！？不没未非]{1,12})[。.]?", value)
        if match:
            value = match[1] + "并非都" + match[2] + "。"
            remaining = problems(value)
    if remaining:
        return value, "请核对" + "、".join(sorted(remaining))
    similarity = SequenceMatcher(None, canonical(base), canonical(candidate), autojunk=False).ratio()
    if similarity < .57 and not (first != second and (first or second)):
        return value, "两次译法差异较大，请核对" + "、".join(risks)
    return value, ""
