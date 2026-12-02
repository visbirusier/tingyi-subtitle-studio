"""Regression checks for checkpoints, single-cue corrections and targeted review."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import sys
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Engine"))
from project import Busy, Project, exclusive, project_path
from quality import quality_check
from timing import Cue, RATE
from worker import listen, realign_edits, recognize_chunks, translate_cues


def word(text, start, end):
    return SimpleNamespace(text=text, start_time=start, end_time=end)


def check_storage(folder):
    source = folder / "a.mp4"
    source.write_bytes(b"sample a")
    key = project_path(source, "Japanese", 1)
    assert key != project_path(source, "English", 1) and key != project_path(source, "Japanese", 2)
    source.write_bytes(b"sample b")
    assert key != project_path(source, "Japanese", 1)
    pcm = np.zeros(RATE * 6, dtype="<i2")
    windows = [(0, RATE), (2 * RATE, 3 * RATE), (4 * RATE, 5 * RATE)]
    calls = []
    def transcribe(_):
        calls.append(1)
        if len(calls) == 2:
            raise InterruptedError
        text = {1: "春です。", 3: "夏です。", 4: "秋です。"}[len(calls)]
        return text, [word(text, .1, .8)], "", ""

    with exclusive(folder), Project(folder) as project:
        try:
            with exclusive(folder):
                raise AssertionError("double writer")
        except Busy:
            pass
        try:
            recognize_chunks(pcm, windows, "Japanese", transcribe, project)
        except InterruptedError:
            pass
        assert project.chunk(0) and project.chunk(1) is None

    def fail(*_):
        raise AssertionError("unexpected model call")

    with exclusive(folder), Project(folder) as project:
        cues = recognize_chunks(pcm, windows, "Japanese", transcribe, project)
        assert len(calls) == 4 and len(cues) == 3
        project.init_lines(cues)
        def stop(cue):
            project.translated(cue)
            raise InterruptedError
        try:
            translate_cues(project.cues(), lambda *_: "春天。", "Japanese", stop)
        except InterruptedError:
            pass
        assert [r["chinese"] for r in project.rows()] == ["春天。", "", ""]
        translate_cues(project.cues(), lambda *_: "<target><s1>夏天。</s1><s2>秋天。</s2></target>",
                       "Japanese", project.translated)
        original = project.rows()
        row = original[0]
        project.edit(row["id"], row["revision"], row["source"], "春天到了。", False)
        realign_edits(project, pcm, None, "Japanese", fail)
        translate_cues(project.cues(), fail, "Japanese", project.translated)
        rows = project.rows()
        assert rows[1:] == original[1:] and rows[0]["start"] == row["start"] and rows[0]["end"] == row["end"]
        try:
            project.edit(row["id"], row["revision"], "旧版本", "", True)
            raise AssertionError("stale page")
        except Busy:
            pass
        middle = rows[1]
        project.edit(middle["id"], middle["revision"], "夏ですね。", middle["chinese"], False)
        @contextmanager
        def aligner(*_):
            def align(samples, text):
                assert len(samples) < 2 * RATE and text == "夏ですね。"
                return [word(text, .35, .80)]
            yield align
        realign_edits(project, pcm, None, "Japanese", aligner)
        translate_cues(project.cues(), lambda *_: "是夏天啊。", "Japanese", project.translated)
        changed = project.rows()
        assert changed[0] == rows[0] and changed[2] == rows[2] and changed[1]["chinese"] == "是夏天啊。"
        assert not changed[1]["align_pending"] and changed[1]["end"] != middle["end"]
        project.set_term("春", "春季")
        project.set_term("夏", "夏季")
        assert [r["chinese"] for r in project.rows()] == ["春天到了。", "", "秋天。"]
        assert project.glossary() == {"春": "春季", "夏": "夏季"}


def check_readings():
    audio = np.zeros(RATE, dtype=np.float32)
    with patch("worker.read_reference", return_value="切符です"):
        reads = iter(["チップです", "チップです"])
        result = listen(audio, lambda *_: next(reads), lambda data, text: [word(text, 0, len(data)/RATE)], object(), False)
        assert result[1][0].end_time == 1 and result[2] and result[3] == "切符です"
    with patch("worker.read_reference", return_value=""):
        calls = []
        result = listen(audio, lambda data, _: calls.append(len(data)) or "", None, object(), False)
        assert len(calls) == 2 and calls[1] > calls[0] and not result[0] and result[2]
        rows = recognize_chunks(audio, [(0, RATE)], "Japanese", lambda _: result)
        assert len(rows) == 1 and not rows[0].source and rows[0].acoustic
    for obj, actor, other in (("鍵", "木村", "小林"), ("封筒", "山本", "井上")):
        cues = [Cue(0, 1, f"この{obj}は誰が{other}さんに渡したの？"), Cue(2, 3, f"{actor}さんが渡してくれたよ。")]
        value, why = quality_check(cues, 1, "他给了我。", lambda *_: "他递给我了。", {actor: "晓明"})
        assert "晓明" in value and other in value and "给我" not in value and not why
    cues = [Cue(0, 1, "二人とも欠席したわけではありません。")]
    value, why = quality_check(cues, 0, "两人都没有缺席。", lambda *_: "两人都并非缺席。", {})
    assert value == "两人并非都缺席。" and not why
    value, why = quality_check([Cue(0, 1, "三人が来ます。")], 0, "两人会来。", lambda *_: "四人会来。", {})
    assert "数字" in why
    value, why = quality_check([Cue(0, 1, "あおいさんです。")], 0, "是小葵。", lambda *_: "是阿葵。", {"あおい":"葵子"})
    assert "译名" in why
    value, why = quality_check([Cue(0, 1, "春です。")], 0, "春天。", lambda *_: 1/0, {})
    assert (value, why) == ("春天。", "")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        check_storage(Path(temp))
    check_readings()
    print("Verified speech/translation recovery, edit scope, locks, glossary, evidence and semantic reviews.")
