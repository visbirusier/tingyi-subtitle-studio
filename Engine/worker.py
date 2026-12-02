"""Offline worker used by the macOS application."""
import argparse
from dataclasses import asdict
from difflib import SequenceMatcher
import gc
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
from sounds import annotate_sounds
from timing import RATE, aligned_cues, canonical, refine_outer_edges, set_display_bounds, speech_windows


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


def japanese_hint(primary, recognizer, samples, use_tagger=True):
    """Use an independent reading only if both decoders heard the same passage."""
    def transcribe(audio):
        stream = recognizer.create_stream()
        stream.accept_waveform(RATE, audio)
        recognizer.decode_stream(stream)
        return stream.result.text

    reference = transcribe(samples)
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
        alternate = transcribe(np.pad(samples, (round(RATE * .16), round(RATE * .12))))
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


def recognize(pcm, windows, models, language):
    from mlx_audio.stt import load
    import mlx.core as mx

    progress("载入语音模型", .09)
    recognizer = load(str(models / "asr"))
    aligner = load(str(models / "align"))
    reference = japanese_reference(models / "ja_reference") if language == "Japanese" else None
    def transcribe(samples):
        result = recognizer.generate(samples, language=language, temperature=0., max_tokens=512)
        text = result.text.strip()
        if reference and text:
            hint = japanese_hint(text, reference, samples)
            if hint:
                # Keep the first and last phones clear of the decoder's frame boundaries.
                padded = np.pad(samples, (round(RATE * .08), round(RATE * .12)))
                checked = recognizer.generate(padded, language=language, temperature=0.,
                                              max_tokens=512, system_prompt=hint).text.strip()
                if checked and any(c.isalnum() for c in checked):
                    text = checked
        items = aligner.generate(samples, text=text, language=language).items if text and any(c.isalnum() for c in text) else []
        return text, items

    cues = recognize_chunks(pcm, windows, language, transcribe)
    del transcribe, recognizer, aligner, reference
    gc.collect()
    mx.clear_cache()
    return cues


def recognize_chunks(pcm, windows, language, transcribe):
    total = sum(end - start for start, end in windows)
    completed = 0
    cues = []
    for i, (start, end) in enumerate(windows):
        progress("识别对白并校准时间", .12 + .41 * completed / total, f"第 {i + 1} / {len(windows)} 段")
        # At a forced split inside continuous speech, the recognizer hears both
        # sides of the cut. Acoustic word midpoints decide which chunk owns a word.
        left_overlap = i > 0 and windows[i - 1][1] == start
        right_overlap = i + 1 < len(windows) and windows[i + 1][0] == end
        left = max(0, start - RATE // 2) if left_overlap else start
        right = min(len(pcm), end + RATE // 2) if right_overlap else end
        samples = pcm[left:right].astype(np.float32) / 32768.
        text, items = transcribe(samples)
        if text and any(c.isalnum() for c in text):
            owned = (start / RATE, end / RATE) if (left_overlap or right_overlap) else None
            group = aligned_cues(text, items, left / RATE, len(samples) / RATE, language, owned)
            if not group and not (owned and items):
                raise MediaError(f"约 {start / RATE:.1f} 秒处的对白未能对齐原声。请确认所选语言与这条音轨相符。")
            refine_outer_edges(group, samples, left / RATE, not left_overlap, not right_overlap)
            cues.extend(group)
        completed += end - start
    return set_display_bounds(cues, len(pcm) / RATE)


def translate(cues, model_path, language="Japanese"):
    from mlx_lm import generate, load
    progress("载入翻译模型", .54)
    model, tokenizer = load(str(model_path))

    def generate_text(instruction, budget):
        prompt = tokenizer.apply_chat_template([{"role": "user", "content": instruction}],
                                               tokenize=True, add_generation_prompt=True)
        return generate(model, tokenizer, prompt=prompt, max_tokens=budget, verbose=False)

    translate_cues(cues, generate_text, language)


def translate_cues(cues, generate_text, language):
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
        progress("翻译为简体中文", .55 + .24 * i / len(cues), f"第 {i + 1} / {len(cues)} 条")
        end = i + 1
        while (end < len(cues) and end - i < 4 and cues[end].start - cues[end - 1].end < 1.3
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
            expected = yen[i + j]
            cue.chinese = verify_yen(cue.source, expected, value, ask) if expected else value
        i = end


def process(args, recognize_fn=recognize, translate_fn=translate):
    source = args.video.expanduser().resolve(strict=True)
    if not source.is_file():
        raise MediaError("请选择一个视频文件。")
    progress("读取视频", .01)
    info = probe(source, args.language)
    audio, ratio, duration = info.audio, info.ratio, info.duration
    with tempfile.TemporaryDirectory(prefix="tingyi-") as name:
        work = Path(name)
        pcm_path = work / "speech.pcm"
        progress("提取原声", .02)
        ffmpeg(args.ffmpeg, ["-copyts", "-start_at_zero", "-i", str(source), "-map", f"0:{audio}",
                            "-vn", "-af", "aresample=16000:async=1:first_pts=0",
                            "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", "-f", "s16le", str(pcm_path)],
               work, lambda seconds: progress("提取原声", .02 + .045 * min(1., seconds / max(duration, 1.))))
        if pcm_path.stat().st_size < 2:
            raise MediaError("音轨中没有可解码的声音。")
        pcm = np.memmap(pcm_path, mode="r", dtype="<i2")
        try:
            progress("定位对白", .07)
            windows = speech_windows(pcm, args.detector, lambda part: progress("定位对白", .07 + .02 * part))
            with_sounds = getattr(args, "sound_labels", False)
            if not windows and not with_sounds:
                raise MediaError("所选音轨中没有检测到对白。请检查视频的声音和原声语言。")
            cues = recognize_fn(pcm, windows, args.models, args.language) if windows else []
            if not cues and not with_sounds:
                raise MediaError("没有识别出可翻译的对白。请检查视频的声音和原声语言。")
            sounds = []
            if with_sounds:
                progress("辨认无对白处的声音", .53)
                cues, sounds = annotate_sounds(pcm, cues, args.models,
                                               lambda part: progress("辨认无对白处的声音", .53 + .01 * part))
        finally:
            pcm._mmap.close()
        if cues:
            translation_model = args.models / "translate-hymt3-7b"
            translate_fn(cues, translation_model if translation_model.is_dir() else args.models / "translate", args.language)
        cues = sorted(cues + sounds, key=lambda cue: cue.start)
        if args.audit:
            args.audit.write_text(json.dumps([asdict(c) for c in cues], ensure_ascii=False, indent=2), encoding="utf-8")
        if not cues:
            emit(output=str(source), count=0, sounds=0, reviews=0, fraction=1)
            return
        font = getattr(args, "font", None)
        if font:
            import shutil
            font_dir = work / "fonts"
            font_dir.mkdir()
            try:
                os.link(font, font_dir / "subtitle.otf")
            except OSError:
                shutil.copyfile(font, font_dir / "subtitle.otf")
        write_ass(work / "captions.ass", cues, ratio, "Noto Sans CJK SC" if font else "PingFang SC")
        with staging(source, args.output_dir) as output_stage:
            if getattr(args, "report_staging", False):
                emit(staging_dir=output_stage)
            selectable = args.subtitle_mode == "selectable"
            intermediate = Path(output_stage) / ("render" + (info.selectable_suffix if selectable else ".mp4"))
            stage = "封装中文字幕轨" if selectable else "写入中文字幕"
            progress(stage, .80)
            export = mux_subtitles if selectable else render
            export(args.ffmpeg, source, work, intermediate, info,
                   lambda seconds: progress(stage, .80 + .19 * min(1., seconds / max(duration, 1.))))
            if intermediate.stat().st_size == 0:
                raise MediaError("导出文件为空，请检查磁盘空间后重试。")
            output = publish(intermediate, source.stem)
    emit(output=str(output), count=len(cues), sounds=len(sounds),
         reviews=sum(c.chinese.startswith(REVIEW) for c in cues), fraction=1)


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
