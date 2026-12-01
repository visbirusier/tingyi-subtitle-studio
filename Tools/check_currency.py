"""Regression checks for amounts across short neighbouring Japanese subtitles."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Engine"))
from currency import JAPANESE, REVIEW, amounts, verify_yen


def values(text):
    return [n for _, n in amounts(JAPANESE, text)]


def unused(*args):
    raise AssertionError("A second model pass was not needed")


assert values("参加費は一人一万五百円です。一万五千円ではありません。") == [10500, 15000]
assert values("１２，３４０円、1億二千三百四十五万六千七百八十九円") == [12340, 123456789]
assert values("七千円,二千円、翌日には三百円") == [7000, 2000, 300]
assert values("数千円や1.5万円、一円も要らない") == []
source = "一万五千円ではありません。"
assert verify_yen(source, amounts(JAPANESE, source), "不是一万五百日元。", unused) == "不是15,000日元。"
source = "七百円と八百円"
spans = amounts(JAPANESE, source)
assert verify_yen(source, spans, "800日元、700日元", unused) == "800日元、700日元"
def masked(prompt, budget):
    assert "YENVALUE_0_XとYENVALUE_1_X" in prompt
    return "另一个是YENVALUE_1_X，这个是YENVALUE_0_X。"
assert verify_yen(source, spans, "两个都是700日元", masked) == "另一个是800日元，这个是700日元。"
assert verify_yen(source, spans, "金额未知", lambda *_: "金额未知").startswith(REVIEW)
print("Verified normalized yen amounts, reordered clauses, omitted amounts and review markers.")
