"""Describe prominent sounds in the gaps between dialogue, in original sample time."""
import csv
from bisect import bisect_left, bisect_right
from itertools import groupby
import re

import numpy as np

from timing import canonical, Cue, RATE


# Google YAMNet v1 AudioSet class indices. Use descriptive groups and abstain on
# broad classes such as "Animal", "Vehicle", "Noise" and inferred settings/moods.
GROUPS = {
    "音乐": (132,), "掌声": (58, 62), "笑声": tuple(range(13, 19)),
    "哭声": (19, 20, 21), "叹气声": (23,), "呼吸声": (36,), "打鼾声": (38,),
    "喘气声": (39, 40), "口哨声": (35,), "欢呼声": (61,),
    "咳嗽声": (42,), "喷嚏声": (44,), "脚步声": (48,),
    "狗叫声": (69, 70, 71, 73), "猫叫声": (78,), "鸟鸣声": (107, 108, 109, 111, 113, 115),
    "雨声": (283, 284, 285), "雷声": (280, 281), "风声": (277, 279), "海浪声": (289,),
    "敲击声": (353,), "门铃声": (349, 350), "电话铃声": (384, 385),
    "警报声": (390, 391, 393, 394), "汽车鸣笛声": (302, 312),
    "引擎声": (337, 342, 343, 345, 346, 347), "键盘声": (378, 380),
}
HOP = 7680       # 0.48 seconds between score rows
PATCH = 15600    # waveform needed for one 96-frame mel patch
BATCH = 32
MIN_GAP = round(.50 * RATE)


def dialogue_gaps(length, dialogue):
    cursor = 0
    for cue in dialogue:
        # Leave a small margin around speech without ever changing its timestamps.
        end = min(length, max(0, round((cue.start - .08) * RATE)))
        if end - cursor >= MIN_GAP:
            yield cursor, end
        cursor = max(cursor, round((cue.end + .08) * RATE))
    if length - cursor >= MIN_GAP:
        yield cursor, length


def classify(scores):
    labels = list(GROUPS)
    levels = np.stack([scores[:, ids].max(axis=1) for ids in GROUPS.values()], axis=1)
    speech = scores[:, [*range(13), 63, 65]].max(axis=1)
    peak = scores.max(axis=1)
    for row, voice, strongest in zip(levels, speech, peak):
        index = int(row.argmax())
        value = float(row[index])
        if voice >= .30 or voice > max(.15, value * .75):
            yield None, 0.  # A possible voice also blocks interpolation.
        elif value >= .20 and value >= strongest * .48:
            yield labels[index], value
        else:
            yield "", 0.


def audible_edges(pcm, left, right):
    # Localize an onset/release against near-silence more finely than the model
    # hop. Only inspect the edges so a long stretch of music stays bounded in RAM.
    def trim(edge):
        samples = np.asarray(edge, dtype=np.float32)
        if not len(samples):
            return 0
        padded = np.pad(samples, (0, (-len(samples)) % 160))
        rms = np.sqrt(np.mean(padded.reshape(-1, 160) ** 2, axis=1))
        active = np.flatnonzero(rms >= max(22., .035 * np.max(rms)))
        return int(active[0]) * 160 if len(active) else len(samples)
    width = min(PATCH, right - left)
    return left + trim(pcm[left:left + width]), right - trim(pcm[right - width:right][::-1])


def confirm(pcm, left, right, tagger, names):
    samples = pcm[left:right].astype(np.float32) / 32768.
    if len(samples) < RATE:
        samples = np.pad(samples, (0, RATE - len(samples)))
    stream = tagger.create_stream()
    stream.accept_waveform(RATE, samples)
    events = tagger.compute(stream)
    strength = max((e.prob for e in events if e.name in names), default=0.)
    voice = max((e.prob for e in events if e.name in ("Speech", "Conversation", "Whispering")), default=0.)
    return strength >= .15 and strength >= .30 * events[0].prob and (voice < .40 or strength > voice)


def describe_gap(pcm, start, end, session, tagger, names, report):
    length = end - start
    frames = 1 + (max(0, length - PATCH) + HOP - 1) // HOP
    ticks = []
    for index in range(0, frames, BATCH):
        count = min(BATCH, frames - index)
        left = start + index * HOP
        block = pcm[left:min(end, left + (count - 1) * HOP + PATCH)]
        if max(int(block.max()), -int(block.min())) < 40:
            ticks.extend([("", 0.)] * count)
        else:
            waveform = block.astype(np.float32) / 32768.
            # This pinned graph can emit an extra padded patch. Keep only rows
            # owned by this batch so overlap never drifts across block boundaries.
            scores = session.run(["output_0"], {"waveform": waveform})[0][:count]
            if len(scores) != count:
                raise ValueError("声音模型的时间分辨率与预期不符。")
            ticks.extend(classify(scores))
        report(min(length, (index + count) * HOP))
    # Bridge one inconclusive hop only if there is audible energy in that cell.
    # Distinct events separated by silence must not become one caption.
    for i in range(1, len(ticks) - 1):
        if ticks[i][0] == "" and ticks[i - 1][0] and ticks[i - 1][0] == ticks[i + 1][0]:
            midpoint = start + i * HOP + PATCH // 2
            cell = pcm[max(start, midpoint - HOP // 2):min(end, midpoint + HOP // 2)]
            if len(cell) and np.mean(cell.astype(np.float32) ** 2) >= 60**2:
                ticks[i] = (ticks[i - 1][0], 0.)
    confirmed = []
    first = 0
    for label, run in groupby(ticks, key=lambda tick: tick[0]):
        values = [value for _, value in run]
        last = first + len(values)
        if label and (max(values) >= .46 or (sum(v > 0 for v in values) >= 2 and max(values) >= .34)):
            left = start if first == 0 else start + first * HOP + (PATCH - HOP) // 2
            right = end if last == frames else min(end, start + last * HOP + (PATCH - HOP) // 2)
            # Recheck locally throughout a sustained event. Limit context to this
            # speech-free gap so an adjacent speaker cannot validate a sound.
            for a in range(left, right, 8 * RATE):
                b = min(right, a + 8 * RATE)
                if confirm(pcm, max(start, a - RATE), min(end, b + RATE), tagger, names[label]):
                    if confirmed and confirmed[-1][1:] == (a, label):
                        confirmed[-1] = (confirmed[-1][0], b, label)
                    else:
                        confirmed.append((a, b, label))
        first = last
    cues = []
    for left, right, label in confirmed:
        left, right = audible_edges(pcm, left, right)
        if right - left >= round(.12 * RATE):
            cues.append(Cue(left / RATE, right / RATE, "", f"（{label}）"))
    return cues


def sound_cues(pcm, dialogue, models, progress):
    import onnxruntime as ort
    import sherpa_onnx as sherpa

    gaps = list(dialogue_gaps(len(pcm), dialogue))
    total = sum(end - start for start, end in gaps)
    if not total:
        return []
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(models / "sound/yamnet.onnx"), options, providers=["CPUExecutionProvider"])
    check = models / "sound-check"
    tagger = sherpa.AudioTagging(sherpa.AudioTaggingConfig(
        model=sherpa.AudioTaggingModelConfig(
            zipformer=sherpa.OfflineZipformerAudioTaggingModelConfig(model=str(check / "model.int8.onnx")),
            num_threads=2), labels=str(check / "class_labels_indices.csv"), top_k=10))
    with (models / "sound/yamnet_class_map.csv").open(encoding="utf-8-sig", newline="") as csv_file:
        class_names = {int(row["index"]): row["display_name"] for row in csv.DictReader(csv_file)}
    names = {label: {class_names[i] for i in ids} for label, ids in GROUPS.items()}
    result = []
    done = 0
    last_report = -1.
    def report(n):
        nonlocal last_report
        fraction = (done + n) / total
        if fraction - last_report >= .01:
            last_report = fraction
            progress(fraction)
    for start, end in gaps:
        result.extend(describe_gap(pcm, start, end, session, tagger, names, report))
        done += end - start
    return result


def annotate_sounds(pcm, dialogue, models, progress):
    # ASR sometimes spells out laughter as ハハハ. Keep a word or even
    # a short verbal interjection protected unless the entire cue is written laughter
    # and both acoustic models identify overlapping laughter in the original audio.
    pending = {i for i, cue in enumerate(dialogue)
               if re.fullmatch(r"ハ{3,}|は{3,}|フ{3,}|ふ{3,}|(?:アハ){2,}|(?:あは){2,}|(?:ha){2,}|哈{2,}",
                               canonical(cue.source).translate(str.maketrans("", "", "ーっッ")))}
    protected = [cue for i, cue in enumerate(dialogue) if i not in pending]
    events = sound_cues(pcm, protected, models, progress)
    if not pending or not events:
        return dialogue, events
    starts, ends = [c.start for c in events], [c.end for c in events]
    confirmed = set()
    blockers = []
    for i in sorted(pending):
        cue = dialogue[i]
        nearby = events[bisect_right(ends, cue.start):bisect_left(starts, cue.end)]
        if any(e.chinese == "（笑声）" and min(e.end, cue.end) - max(e.start, cue.start) >=
               .5 * min(e.end - e.start, cue.end - cue.start) for e in nearby):
            confirmed.add(i)
        else:
            blockers.append(cue)
    if blockers:
        safe = []
        for start, end in dialogue_gaps(len(pcm), blockers):
            a, b = start / RATE, end / RATE
            for event in events[bisect_right(ends, a):bisect_left(starts, b)]:
                left, right = max(a, event.start), min(b, event.end)
                if right - left >= .12:
                    safe.append(Cue(left, right, "", event.chinese))
        events = safe
    return [cue for i, cue in enumerate(dialogue) if i not in confirmed], events
