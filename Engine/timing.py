from dataclasses import dataclass
import re
import unicodedata

import numpy as np


RATE = 16_000
FRAME = 512  # Silero VAD processes 32 ms blocks at 16 kHz.


@dataclass
class Cue:
    start: float
    end: float
    source: str
    chinese: str = ""
    id: int = 0
    acoustic: str = ""
    alternative: str = ""
    risk: str = ""


def speech_windows(pcm, detector_path, on_progress=None):
    """Return non-overlapping recognition windows in original sample coordinates."""
    import onnxruntime as ort

    settings = ort.SessionOptions()
    settings.inter_op_num_threads = settings.intra_op_num_threads = 1
    detector = ort.InferenceSession(str(detector_path), sess_options=settings, providers=["CPUExecutionProvider"])
    count = (len(pcm) + FRAME - 1) // FRAME
    probabilities = np.zeros(count, dtype=np.float32)
    state = np.zeros((2, 1, 128), dtype=np.float32)
    data = np.zeros((1, FRAME + 64), dtype=np.float32)
    sample_rate = np.array(RATE, dtype=np.int64)
    for i in range(count):
        frame = pcm[i * FRAME:(i + 1) * FRAME]
        data[0, 64:64 + len(frame)] = frame.astype(np.float32) / 32768.
        if len(frame) < FRAME:
            data[0, 64 + len(frame):] = 0
        result, state = detector.run(None, {"input": data, "state": state, "sr": sample_rate})
        probabilities[i] = result.item()
        data[0, :64] = data[0, -64:]
        if on_progress and i % 1024 == 0:
            on_progress(i / count)
    # Join short gaps within an utterance. Keep silence in the excerpt itself.
    voiced = np.flatnonzero(probabilities >= .32)
    if not len(voiced):
        return []
    blocks = np.split(voiced, np.where(np.diff(voiced) > 22)[0] + 1)
    windows = []
    for block in blocks:
        if len(block) < 2 or probabilities[block].max() < .52:
            continue
        first = max(0, int(block[0]) * FRAME - int(.36 * RATE))
        end = min(len(pcm), (int(block[-1]) + 1) * FRAME + int(.24 * RATE))
        while end - first > 24 * RATE:
            # Prefer a real acoustic trough if a speaker continues for a long time.
            candidates = range(first + 16 * RATE, first + 22 * RATE, FRAME)
            split = min(candidates, key=lambda p: np.mean(np.abs(pcm[p:p + 3 * FRAME].astype(np.float32)))) + FRAME
            windows.append((first, split))
            first = split
        windows.append((first, end))
    return windows


def canonical(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def aligned_cues(text, items, offset, limit, language, owned=None):
    """Restore the transcript's punctuation and case around acoustic word spans."""
    if not items:
        return []
    letters, positions = [], []
    for index, char in enumerate(text):
        normalized = canonical(char)
        letters.append(normalized)
        positions.extend([index] * len(normalized))
    searchable = "".join(letters)
    matches, cursor = [], 0
    for item in items:
        word = canonical(item.text)
        if not word:
            continue
        hit = searchable.find(word, cursor)
        if hit < 0:
            continue
        start = max(0., min(limit, float(item.start_time)))
        end = max(start, min(limit, float(item.end_time)))
        matches.append((positions[hit], start, end))
        cursor = hit + len(word)
    if not matches:
        # Preserve unfamiliar written forms. Use the actual aligned outer bounds.
        start = max(0., min(limit, float(items[0].start_time)))
        end = min(limit, float(items[-1].end_time))
        return [Cue(offset + start, offset + end, text)] if end > start else []
    units = []
    for i, (position, start, end) in enumerate(matches):
        left = position if i else 0
        right = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        if owned and not owned[0] <= offset + (start + end) / 2 < owned[1]:
            continue
        units.append((text[left:right], start, end))
    result = []
    lo = 0
    limit_chars = 30 if language in ("Japanese", "Korean") else 70
    while lo < len(units):
        best = None
        for hi in range(lo, len(units)):
            part, _, end = units[hi]
            age = end - units[lo][1]
            length = sum(len(u[0]) for u in units[lo:hi + 1])
            last = hi == len(units) - 1
            gap = 0 if last else units[hi + 1][1] - end
            if last or gap >= .50 or re.search(r"[。！？!?…][」』）”’\"]*\s*$|[a-zA-Z]\.\s+$", part):
                break
            if re.search(r"[,，、;；:：]\s*$", part) or gap >= .14:
                if age >= .8:
                    best = hi
            if age >= 5.5 or length >= limit_chars:
                if best is not None:
                    hi = best
                break
        group = units[lo:hi + 1]
        source = "".join(u[0] for u in group).strip()
        if source:
            result.append(Cue(offset + group[0][1], offset + max(u[2] for u in group), source))
        lo = hi + 1
    return result


def refine_outer_edges(cues, samples, offset, start_free, end_free):
    """Resolve an isolated voice against near-silence within the aligner's tolerance."""
    frame = RATE // 100
    count = len(samples) // frame
    if not cues or count < 35 or not (start_free or end_free):
        return
    rms = np.sqrt(np.mean(samples[:count * frame].reshape(count, frame) ** 2, axis=1))
    voice = float(np.percentile(rms, 90))
    for leading, free in ((True, start_free), (False, end_free)):
        if not free:
            continue
        levels = rms if leading else rms[::-1]
        floor = float(np.median(levels[:8]))
        if floor > .004 or voice < max(.008, 14 * floor):
            continue
        active = levels > max(.0015, floor * 5, voice * .035)
        sustained = np.flatnonzero(np.convolve(active, np.ones(3, dtype=np.int8), "valid") >= 2)
        if not len(sustained) or sustained[0] < 8:
            continue
        # Include fricatives and the short release beneath the voiced energy peak.
        quiet = max(0, int(sustained[0]) - 1) * .01
        cue = cues[0] if leading else cues[-1]
        boundary = offset + (quiet if leading else count * .01 - quiet)
        predicted = cue.start if leading else cue.end
        if abs(boundary - predicted) <= .24:
            if leading and boundary < cue.end:
                cue.start = boundary
            elif not leading and boundary > cue.start:
                cue.end = boundary


def set_display_bounds(cues, duration):
    """Keep starts on the original speech and leave a short reading tail when free."""
    for index, cue in enumerate(cues):
        next_start = cues[index + 1].start if index + 1 < len(cues) else duration
        cue.end = min(next_start, duration, max(cue.end, min(cue.start + .55, cue.end + .12)))
    return [cue for cue in cues if cue.end - cue.start >= .01]


def wrap_chinese(text, width):
    """Prefer a clause boundary near the middle of a long subtitle."""
    text = " ".join(text.split())
    if len(text) <= width:
        return text
    lines = []
    while len(text) > width:
        target = min(width, (len(text) + 1) // 2) if len(text) <= width * 2 else width
        breaks = [i + 1 for i, c in enumerate(text[:width]) if c in "，。！？、；：,!? " and i + 1 >= width // 2]
        split = min(breaks, key=lambda i: abs(i - target)) if breaks else target
        while 1 < split < len(text) and text[split - 1].isascii() and text[split].isascii() and text[split - 1].isalnum() and text[split].isalnum():
            split -= 1
        if split < width // 2:
            split = target
        while split < len(text) and text[split] in "，。！？、；：,.!?）】」』":
            split += 1
        lines.append(text[:split].strip())
        text = text[split:].strip()
    return "\n".join(lines + [text])
