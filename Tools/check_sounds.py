"""Real-model regression for music, silence, protected speech and chunk boundaries."""
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Engine"))
from sounds import annotate_sounds, sound_cues
from timing import Cue, RATE


def main():
    models = ROOT / ".build" / "models"
    silence = np.zeros(RATE * 3, dtype="<i2")
    # A decaying triad arpeggio, synthesized locally for a repeatable fixture.
    t = np.arange(RATE // 2) / RATE
    notes = (261.63, 329.63, 392., 523.25, 440., 349.23, 293.66, 392.)
    phrase = [np.exp(-3 * t) * sum(gain * np.sin(2 * np.pi * f * h * t)
                                    for h, gain in ((1, 1.), (2, .35), (3, .16))) for f in notes]
    music = (7500 * np.tile(np.concatenate(phrase), 9)).astype("<i2")
    assert sound_cues(silence, [], models, lambda _: None) == []
    pcm = np.concatenate((silence, music, silence))
    cues = sound_cues(pcm, [], models, lambda _: None)
    assert len(cues) == 1 and cues[0].chinese == "（音乐）", cues
    assert abs(cues[0].start - 3.) < .55 and abs(cues[0].end - 39.) < .55, cues
    speech = Cue(18.3, 22.7, "はい。", "好的。")
    split = sound_cues(pcm, [speech], models, lambda _: None)
    assert len(split) == 2 and all(c.chinese == "（音乐）" for c in split), split
    assert split[0].end <= speech.start < speech.end <= split[1].start
    assert (speech.start, speech.end, speech.chinese) == (18.3, 22.7, "好的。")
    laugh = Cue(.3, 1.4, "ハハハハ。")
    words = Cue(2., 2.8, "ハハハ、待って。")
    acoustic_laugh = Cue(.2, 1.5, "", "（笑声）")
    with patch("sounds.sound_cues", return_value=[acoustic_laugh]) as detect:
        dialogue, events = annotate_sounds(silence, [laugh, words], models, lambda _: None)
        assert detect.call_args.args[1] == [words] and (dialogue, events) == ([words], [acoustic_laugh])
    with patch("sounds.sound_cues", return_value=[Cue(.3, 1.4, "", "（音乐）")]):
        dialogue, events = annotate_sounds(silence, [laugh], models, lambda _: None)
        assert dialogue == [laugh] and not events
    print("Silence blank; continuous music detected across batches; speech and its time range preserved.")


if __name__ == "__main__":
    main()
