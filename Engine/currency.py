"""Read explicit whole-yen amounts without changing the timed source transcript."""
import re
import unicodedata


DIGITS = str.maketrans("〇零一二三四五六七八九两壱弐参拾萬億", "001234567892123十万亿")
SMALL = {"十": 10, "百": 100, "千": 1000}
LARGE = {"万": 10**4, "亿": 10**8, "兆": 10**12}
NUM = "0-9０-９〇零一二三四五六七八九两壱弐参十拾百千万萬亿億兆"
# Exclude the tail of a decimal or an approximate amount such as 数千円.
INTEGER = rf"(?<![{NUM}.．点點数數何幾])(?<![{NUM}][,，])([{NUM}](?:[{NUM},，]*[{NUM}])?)\s*"
JAPANESE = re.compile(INTEGER + "円")
CHINESE = re.compile(INTEGER + r"(?:日[元圆币圓幣]|円)")
REVIEW = "【金额待核对】"


def integer(text):
    value = unicodedata.normalize("NFKC", text).translate(DIGITS)
    if "," in value and re.search(r"(?<![0-9]),|,(?![0-9]{3}(?:[^0-9]|$))", value):
        return None
    section = total = 0
    digits = ""
    for char in value.replace(",", ""):
        if char.isdigit():
            digits += char
        elif char in SMALL:
            section += int(digits or "1") * SMALL[char]
            digits = ""
        else:
            total += (section + int(digits or "0") or 1) * LARGE[char]
            section, digits = 0, ""
    return total + section + int(digits or "0")


def amounts(pattern, text):
    return [(m.span(), n) for m in pattern.finditer(text)
            if (n := integer(m.group(1))) is not None and n >= 10]


def replace_amounts(text, spans, replacements):
    for ((start, end), _), replacement in reversed(list(zip(spans, replacements, strict=True))):
        text = text[:start] + replacement + text[end:]
    return text


def verify_yen(source, expected, translated, ask):
    found = amounts(CHINESE, translated)
    numbers = [n for _, n in expected]
    actual = [n for _, n in found]
    if sorted(numbers) == sorted(actual):
        return replace_amounts(translated, found, [f"{n:,}日元" for n in actual])
    if len(expected) == len(found) == 1:
        return replace_amounts(translated, found, [f"{numbers[0]:,}日元"])
    # Unique markers allow the translator to reorder the clause without changing who paid what.
    labels = [f"YENVALUE_{i}_X" for i in range(len(expected))]
    masked = replace_amounts(source, expected, labels)
    reply = ask("将以下台词翻译为简体中文。YENVALUE 开头的占位符表示含币种的金额，原样保留每个占位符，只输出译文。\n" + masked, 320)
    if all(reply.count(key) == 1 for key in labels):
        for key, n in zip(labels, numbers):
            reply = re.sub(re.escape(key) + r"(?:\s*(?:日元|日币|円))?", f"{n:,}日元", reply)
        if sorted(n for _, n in amounts(CHINESE, reply)) == sorted(numbers):
            return reply
    return REVIEW + "原文金额为" + "、".join(f"{n:,}日元" for n in numbers) + "。"
