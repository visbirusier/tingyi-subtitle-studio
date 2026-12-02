"""Offline worker used by the macOS application."""
import argparse
from contextlib import contextmanager
from dataclasses import asdict
from difflib import SequenceMatcher
import gc
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import traceback
import xml.etree.ElementTree as ET

for key in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "TRANSFORMERS_OFFLINE"):
    os.environ[key] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

import numpy as np

from currency import JAPANESE, REVIEW, amounts, replace_amounts, verify_yen
from media import LANGUAGES, MediaError, ffmpeg, mux_subtitles, probe, publish, render, staging, write_ass
from project import Project, exclusive, project_path
from quality import nearby, quality_check
from sounds import annotate_sounds
from timing import Cue, RATE, aligned_cues, canonical, refine_outer_edges, set_display_bounds, speech_windows


def emit(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


def progress(stage, value, detail=""):
    emit(stage=stage, fraction=round(max(0., min(1., value)), 4), detail=detail)


def japanese_reference(directory):
    from sherpa_onnx import OfflineRecognizer

    return OfflineRecognizer.from_transducer(
        tokens=str(directory / "tokens.txt"),
        encoder=str(directory / "encoder-epoch-99-avg-1.int8.onnx"),
        decoder=str(directory / "decoder-epoch-99-avg-1.int8.onnx"),
        joiner=str(directory / "joiner-epoch-99-avg-1.int8.onnx"),
        num_threads=3, decoding_method="modified_beam_search")


def read_reference(recognizer, samples):
    stream = recognizer.create_stream()
    stream.accept_waveform(RATE, samples)
    recognizer.decode_stream(stream)
    return stream.result.text.strip()


def japanese_hint(primary, recognizer, samples, use_tagger=True, reference=None):
    """Use an independent reading only if both decoders heard the same passage."""
    if reference is None:
        reference = read_reference(recognizer, samples)
    a, b = canonical(primary), canonical(reference)
    if a == b or not a or not b or min(len(a), len(b)) / max(len(a), len(b)) < .76:
        return ""
    comparison = SequenceMatcher(None, a, b, autojunk=False)
    if comparison.ratio() < .65:
        return ""
    differences = [op for op in comparison.get_opcodes() if op[0] != "equal"]
    if len(differences) > 1:
        # A second acoustic framing can resolve incidental kana/kanji variation.
        # Keep whichever independent reading agrees on more of the utterance.
        alternate = read_reference(recognizer, np.pad(samples, (round(RATE * .16), round(RATE * .12))))
        other = SequenceMatcher(None, a, canonical(alternate), autojunk=False)
        if other.ratio() > comparison.ratio():
            reference = alternate
            differences = [op for op in other.get_opcodes() if op[0] != "equal"]
            if not differences:
                return ""
    if len(differences) == 1:
        return reference
    # With several disagreements, give the acoustic model vocabulary options
    # without prescribing an entire alternative sentence.
    if not use_tagger:
        # On Windows the alignment model carries its own tokenizer. Preserve kana
        # spellings from both acoustic readings without another tagger download.
        terms = dict.fromkeys(term for transcript in (reference, primary)
                              for term in re.findall(r"[ァ-ヺー]{2,}|[一-龯々]{2,}", transcript))
        return "、".join(terms)
    import nagisa
    terms = {}
    for transcript in (reference, primary):
        analysis = nagisa.tagging(transcript)
        for word, category in zip(analysis.words, analysis.postags):
            if category in ("名詞", "固有名詞", "接尾辞", "形状詞"):
                terms[word] = None
    return "、".join(terms)


def listen(samples, decode, align, reference, use_tagger=True):
    first = decode(samples, "").strip()
    other = read_reference(reference, samples) if reference else ""
    a, b = canonical(first), canonical(other)
    final = first
    note = ""
    if not a or (reference and a != b):
        # Different frame boundaries give the recognizer another chance at clipped phones.
        hint = japanese_hint(first, reference, samples, use_tagger, other) if a and b else ""
        padded = np.pad(samples, (round(RATE * .08), round(RATE * .12)))
        checked = decode(padded, hint).strip()
        if canonical(checked) and (not a or hint or canonical(checked) == b):
            final = checked
        if reference and canonical(final) != b:
            note = "两路听写有分歧" if b else "独立听写未辨清这段原声"
        if not a and canonical(final) and not b:
            note = "首次未识别到对白，请试听"
    if not canonical(final):
        return "", [], "检测到疑似人声，两次听写仍未确认", other
    return final, align(samples, final), note, other if note else ""


@contextmanager
def mac_aligner(models, language):
    from mlx_audio.stt import load
    import mlx.core as mx
    model = load(str(models / "align"))
    try:
        yield lambda samples, text: model.generate(samples, text=text, language=language).items
    finally:
        del model
        gc.collect()
        mx.clear_cache()


def recognize(pcm, windows, models, language, project=None):
    from mlx_audio.stt import load
    import mlx.core as mx

    progress("载入语音模型", .09)
    recognizer = load(str(models / "asr"))
    reference = japanese_reference(models / "ja_reference") if language == "Japanese" else None
    def decode(samples, hint):
        options = {"system_prompt": hint} if hint else {}
        return recognizer.generate(samples, language=language, temperature=0., max_tokens=512, **options).text
    with mac_aligner(models, language) as align:
        cues = recognize_chunks(pcm, windows, language,
                                lambda samples: listen(samples, decode, align, reference), project)
    del recognizer, reference, align
    gc.collect()
    mx.clear_cache()
    return cues


def recognize_chunks(pcm, windows, language, transcribe, project=None):
    total = sum(end - start for start, end in windows)
    completed = 0
    cues = []
    for i, (start, end) in enumerate(windows):
        progress("识别对白并校准时间", .12 + .41 * completed / total, f"第 {i + 1} / {len(windows)} 段")
        saved = project.chunk(i) if project else None
        if saved is not None:
            cues.extend(Cue(**item) for item in saved)
            completed += end - start
            continue
        # At a forced split inside continuous speech, the recognizer hears both
        # sides of the cut. Acoustic word midpoints decide which chunk owns a word.
        left_overlap = i > 0 and windows[i - 1][1] == start
        right_overlap = i + 1 < len(windows) and windows[i + 1][0] == end
        left = max(0, start - RATE // 2) if left_overlap else start
        right = min(len(pcm), end + RATE // 2) if right_overlap else end
        samples = pcm[left:right].astype(np.float32) / 32768.
        text, items, note, alternative = transcribe(samples)
        group = []
        owned = None
        if text and any(c.isalnum() for c in text):
            owned = (start / RATE, end / RATE) if (left_overlap or right_overlap) else None
            group = aligned_cues(text, items, left / RATE, len(samples) / RATE, language, owned)
            if not group and not (owned and items):
                note, alternative = "听写未能对齐原声，请试听", text
            refine_outer_edges(group, samples, left / RATE, not left_overlap, not right_overlap)
        if not group and (not items or not owned):
            group = [Cue(start / RATE, end / RATE, "")]
        for cue in group:
            cue.acoustic, cue.alternative = note, alternative
        if project:
            project.checkpoint(i, [asdict(cue) for cue in group])
        cues.extend(group)
        completed += end - start
    return set_display_bounds(cues, len(pcm) / RATE)


def translate(cues, model_path, language="Japanese", checkpoint=None, terms=None):
    from mlx_lm import generate, load
    progress("载入翻译模型", .54)
    model, tokenizer = load(str(model_path))

    def generate_text(instruction, budget):
        prompt = tokenizer.apply_chat_template([{"role": "user", "content": instruction}],
                                               tokenize=True, add_generation_prompt=True)
        return generate(model, tokenizer, prompt=prompt, max_tokens=budget, verbose=False)

    translate_cues(cues, generate_text, language, checkpoint, terms)
    del model, tokenizer
    import mlx.core as mx
    gc.collect()
    mx.clear_cache()


def translate_cues(cues, generate_text, language, checkpoint=None, terms=None):
    from opencc import OpenCC

    simplified = OpenCC("t2s")
    yen = [amounts(JAPANESE, c.source) if language == "Japanese" else [] for c in cues]
    sources = [replace_amounts(c.source, spans, [f"{n}円" for _, n in spans])
               for c, spans in zip(cues, yen)]

    def ask(instruction, budget):
        return simplified.convert(" ".join(generate_text(instruction, budget).strip().split())).strip()

    def translate_one(i):
        cue = cues[i]
        context = []
        if i and cue.start - cues[i - 1].end < 3:
            context.append("前一句：" + sources[i - 1])
        if i + 1 < len(cues) and cues[i + 1].start - cue.end < 3:
            context.append("后一句：" + sources[i + 1])
        basic = "将以下文本翻译为简体中文，只输出译文，不要额外解释：\n" + sources[i]
        instruction = ("\n".join(context) + "\n参考上面的信息，把下面的文本翻译成简体中文，"
                       "注意不需要翻译上文，也不要额外解释：\n" + sources[i]) if context else basic
        value = ask(instruction, max(80, min(280, len(cue.source) * 5)))
        if not value or "前一句：" in value or "后一句：" in value or re.search(r"[ぁ-ゖァ-ヺ]{3,}", value):
            value = ask(basic, 256)
        if not value:
            raise MediaError(f"第 {i + 1} 条对白的翻译为空，请重试。")
        return value

    i = 0
    while i < len(cues):
        if cues[i].chinese or not cues[i].source:
            i += 1
            continue
        progress("翻译为简体中文", .55 + .24 * i / len(cues), f"第 {i + 1} / {len(cues)} 条")
        end = i + 1
        while (end < len(cues) and not cues[end].chinese and cues[end].source and end - i < 4 and cues[end].start - cues[end - 1].end < 1.3
               and cues[end].end - cues[i].start <= 22):
            end += 1
        batch = cues[i:end]
        translated = None
        if len(batch) > 1:
            # Neighbouring questions, replies and unfinished clauses share context.
            # A validated tag per cue keeps every translation on its acoustic span.
            keys = [f"s{n + 1}" for n in range(len(batch))]
            tagged = "".join(f"<{key}>{escape(value)}</{key}>" for key, value in zip(keys, sources[i:end]))
            context_hint = ("请将以下日语字幕准确翻译为简体中文。请根据整句话出现的地点、人物关系和话题判断片假名的含义，"
                            if language == "Japanese" else "请将以下字幕准确翻译为简体中文。请结合上下文判断人物关系和专名，")
            instruction = (context_hint + "地名用当地通行的中文名称。必须保留原有 XML 标签，逐条翻译对应原文。"
                           f"\n<target>{tagged}</target>")
            reply = ask(instruction, min(600, 80 + sum(len(c.source) for c in batch) * 4))
            try:
                root = ET.fromstring(reply)
                children = list(root)
                if (root.tag == "target" and [el.tag for el in children] == keys
                        and not (root.text or "").strip()
                        and all(not len(el) and (el.text or "").strip() and not (el.tail or "").strip() for el in children)):
                    values = [el.text.strip() for el in children]
                    if not any(re.search(r"[ぁ-ゖァ-ヺ]{3,}", value) for value in values):
                        translated = values
            except ET.ParseError:
                pass
        for j, cue in enumerate(batch):
            value = translated[j] if translated else translate_one(i + j)
            if language == "Japanese":
                value, cue.risk = quality_check(cues, i + j, value, ask, terms or {}, simplified.convert)
            elif terms:
                required = {k: v for k, v in terms.items() if k in cue.source}
                if any(v not in value for v in required.values()):
                    glossary = "、".join(f"{k}＝{v}" for k, v in required.items())
                    checked = ask("结合上句「" + nearby(cues, i + j, -1) + "」，将本句译成简体中文。"
                                  "使用指定译名：" + glossary + "。只输出本句译文。\\n" + cue.source, 256)
                    if checked and all(v in checked for v in required.values()):
                        value = checked
                    else:
                        cue.risk = "请核对已确认的译名"
            expected = yen[i + j]
            cue.chinese = verify_yen(cue.source, expected, value, ask) if expected else value
            if cue.chinese.startswith(REVIEW):
                cue.risk = "请核对原文金额"
            if checkpoint:
                checkpoint(cue)
        i = end


def realign_edits(project, pcm, models, language, aligner):
    rows = project.rows()
    if not any(row["align_pending"] for row in rows):
        return
    progress("校准修改过的对白", .49)
    with aligner(models, language) as align:
        for i, row in enumerate(rows):
            if not row["align_pending"]:
                continue
            cue = Cue(**{k: row[k] for k in Cue.__dataclass_fields__})
            left = max(0., cue.start - .35, rows[i - 1]["end"] if i else 0.)
            right = min(len(pcm) / RATE, cue.end + .35, rows[i + 1]["start"] if i + 1 < len(rows) else len(pcm) / RATE)
            a, b = round(left * RATE), round(right * RATE)
            group = []
            if b > a:
                samples = pcm[a:b].astype(np.float32) / 32768.
                items = align(samples, cue.source)
                group = aligned_cues(cue.source, items, a / RATE, len(samples) / RATE, language)
                refine_outer_edges(group, samples, a / RATE, True, True)
            ok = bool(group and group[-1].end - group[0].start >= .04)
            start, end = (max(left, group[0].start), min(right, group[-1].end)) if ok else (cue.start, cue.end)
            project.aligned(cue, start, end, ok)
            row["start"], row["end"] = start, end


def project_sounds(project, pcm, cues, models):
    from dataclasses import replace
    saved = project.meta("sounds")
    changed = set(project.meta("sound_edits", []))
    if saved is not None and not changed:
        hidden, events = saved
        return set(hidden), [Cue(**event) for event in events]
    hidden, events = (set(), []) if saved is None else (set(saved[0]), [Cue(**e) for e in saved[1]])
    spans = [(0., len(pcm) / RATE)] if saved is None else []
    for cue in cues:
        if saved is not None and cue.id in changed:
            left, right = max(0., cue.start - 3), min(len(pcm) / RATE, cue.end + 3)
            if spans and left <= spans[-1][1]:
                spans[-1] = spans[-1][0], max(spans[-1][1], right)
            else:
                spans.append((left, right))
    for left, right in spans:
        a, b = round(left * RATE), round(right * RATE)
        local = [replace(c, start=max(0., c.start-left), end=min(right, c.end)-left)
                 for c in cues if c.source and c.end > left and c.start < right]
        kept, found = annotate_sounds(pcm[a:b], local, models,
                                      lambda part: progress("辨认无对白处的声音", .53 + .01 * part))
        # Only decide whether to hide written laughter when its entire cue was evaluated.
        owned = {c.id for c in cues if c.start >= left and c.end <= right}
        hidden -= owned
        hidden.update(({c.id for c in local} - {c.id for c in kept}) & owned)
        outside = []
        for e in events:
            if e.end <= left or e.start >= right:
                outside.append(e)
            else:
                if e.start < left:
                    outside.append(replace(e, end=left))
                if e.end > right:
                    outside.append(replace(e, start=right))
        events = sorted(outside + [replace(e, start=e.start+left, end=e.end+left) for e in found],
                        key=lambda e: e.start)
    merged = []
    for e in events:
        if merged and abs(e.start - merged[-1].end) < .001 and merged[-1].chinese == e.chinese:
            merged[-1].end = e.end
        elif e.end - e.start >= .01:
            merged.append(e)
    # A verified sound covering an empty VAD candidate needs no dialogue review.
    for c in cues:
        if not c.source and any(min(c.end,e.end) - max(c.start,e.start) >= .65*(c.end-c.start) for e in merged):
            hidden.add(c.id)
    with project.db:
        project.put("sounds", [sorted(hidden), [asdict(e) for e in merged]])
        project.put("sound_edits", [])
    return hidden, merged


def process(args, recognize_fn=recognize, translate_fn=translate, aligner=mac_aligner):
    source = args.video.expanduser().resolve(strict=True)
    if not source.is_file():
        raise MediaError("请选择一个视频文件。")
    progress("读取视频", .01)
    info = probe(source, args.language)
    folder = project_path(source, args.language, info.audio)
    if getattr(args, "from_project", None) and args.from_project != folder.name:
        raise MediaError("原片或音轨已经变更。请在主窗口重新添加该文件。")
    if getattr(args, "editor", False):
        from review import serve
        return serve(folder, source, info)
    duration = max(1., info.duration)
    with exclusive(folder), Project(folder) as project, tempfile.TemporaryDirectory(prefix="tingyi-") as name:
        work = Path(name)
        if not project.pcm.is_file() or project.pcm.stat().st_size != project.meta("pcm_bytes"):
            progress("提取原声", .02)
            part = folder / "speech.partial"
            ffmpeg(args.ffmpeg, ["-copyts", "-start_at_zero", "-i", str(source), "-map", f"0:{info.audio}",
                                "-vn", "-af", "aresample=16000:async=1:first_pts=0",
                                "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", "-f", "s16le", str(part)],
                   work, lambda t: progress("提取原声", .02 + .045 * min(1., t / duration)))
            size = part.stat().st_size
            if size < 2 or size % 2:
                raise MediaError("音轨中没有可解码的声音。")
            os.replace(part, project.pcm)
            project.save("pcm_bytes", size)
        pcm = np.memmap(project.pcm, mode="r", dtype="<i2")
        try:
            if not project.meta("lines_ready"):
                windows = project.meta("windows")
                if windows is None:
                    progress("定位对白", .07)
                    windows = speech_windows(pcm, args.detector, lambda part: progress("定位对白", .07 + .02 * part))
                    project.save("windows", windows)
                count = project.db.execute("SELECT count(*) FROM chunks").fetchone()[0]
                if count:
                    progress("恢复上次识别进度", .10, f"已保存 {count} / {len(windows)} 段")
                if count == len(windows):
                    raw = recognize_chunks(pcm, windows, args.language, None, project)
                else:
                    raw = recognize_fn(pcm, windows, args.models, args.language, project)
                project.init_lines(raw)
            else:
                progress("已恢复对白和时间轴", .48)
            realign_edits(project, pcm, args.models, args.language, aligner)
            cues = project.cues()
            with_sounds = getattr(args, "sound_labels", False)
            hidden, sounds = project_sounds(project, pcm, cues, args.models) if with_sounds else (set(), [])
        finally:
            pcm._mmap.close()
        if not cues and not with_sounds:
            raise MediaError("所选音轨中没有检测到对白。请检查视频的声音和原声语言。")
        dialogue = [c for c in cues if c.source and c.id not in hidden]
        if any(not c.chinese for c in dialogue):
            translation_model = args.models / "translate-hymt3-7b"
            translate_fn(dialogue, translation_model if translation_model.is_dir() else args.models / "translate",
                         args.language, project.translated, project.glossary())
        rows = project.rows()
        review_count = sum(not row["confirmed"] and bool(row["acoustic"] or row["risk"])
                           for row in rows if row["id"] not in hidden)
        captions = sorted(dialogue + sounds, key=lambda c: c.start)
        if args.audit:
            args.audit.write_text(json.dumps([{k: getattr(c, k) for k in ("start","end","source","chinese")}
                                              for c in captions], ensure_ascii=False, indent=2), encoding="utf-8")
        # Reopening an unchanged completed job can reuse its existing output.
        dest = str(args.output_dir.resolve()) if args.output_dir else ""
        content = json.dumps([(c.start, c.end, c.chinese) for c in captions], ensure_ascii=False).encode()
        signature = [args.subtitle_mode, with_sounds, dest, sha256(content).hexdigest()]
        last = project.meta("export")
        output = source
        if captions:
            cached = Path(last["output"]) if last else None
            if (last and last["signature"] == signature and cached.is_file()
                    and [cached.stat().st_size, cached.stat().st_mtime_ns] == last["stat"]):
                output = cached
            else:
                font = getattr(args, "font", None)
                if font:
                    import shutil
                    (work / "fonts").mkdir()
                    try:
                        os.link(font, work / "fonts/subtitle.otf")
                    except OSError:
                        shutil.copyfile(font, work / "fonts/subtitle.otf")
                write_ass(work / "captions.ass", captions, info.ratio, "Noto Sans CJK SC" if font else "PingFang SC")
                with staging(source, args.output_dir) as output_stage:
                    if getattr(args, "report_staging", False):
                        emit(staging_dir=output_stage)
                    selectable = args.subtitle_mode == "selectable"
                    target = Path(output_stage) / ("render" + (info.selectable_suffix if selectable else ".mp4"))
                    stage = "封装中文字幕轨" if selectable else "写入中文字幕"
                    export = mux_subtitles if selectable else render
                    progress(stage, .80)
                    export(args.ffmpeg, source, work, target, info,
                           lambda t: progress(stage, .80 + .19 * min(1., t / duration)))
                    if not target.stat().st_size:
                        raise MediaError("导出文件为空，请检查磁盘空间后重试。")
                    output = publish(target, source.stem)
        stat = output.stat()
        project.save("export", {"output": str(output), "signature": signature,
                                "stat": [stat.st_size, stat.st_mtime_ns]})
    emit(output=str(output), project=str(folder), count=len(captions), sounds=len(sounds),
         reviews=review_count, fraction=1)


if __name__ == "__main__":
    resources = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=Path)
    parser.add_argument("--language", choices=LANGUAGES, default="Japanese")
    parser.add_argument("--subtitle-mode", choices=("burned", "selectable"), default="selectable")
    parser.add_argument("--no-sound-labels", dest="sound_labels", action="store_false")
    parser.add_argument("--models", type=Path, default=resources / "Models")
    parser.add_argument("--ffmpeg", type=Path, default=resources / "Media" / "ffmpeg")
    parser.add_argument("--detector", type=Path, default=resources / "VoiceDetector.onnx")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--audit", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--from-project", help=argparse.SUPPRESS)
    parser.add_argument("--editor", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.ffmpeg = args.ffmpeg.resolve()
    args.models = args.models.resolve()
    if args.output_dir:
        args.output_dir = args.output_dir.resolve()
    def cancel(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, cancel)
    try:
        if os.getpgrp() != os.getpid():
            os.setpgid(0, 0)
        process(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        emit(error=str(exc) if isinstance(exc, (MediaError, OSError)) else "处理失败。\n" + str(exc))
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
