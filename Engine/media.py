import errno
import os
from pathlib import Path
import subprocess
import tempfile
from typing import NamedTuple

import av

from timing import wrap_chinese


LANGUAGES = {
    "Japanese": {"ja", "jpn"}, "English": {"en", "eng"}, "Korean": {"ko", "kor"},
    "French": {"fr", "fra", "fre"}, "German": {"de", "deu", "ger"},
    "Spanish": {"es", "spa"}, "Italian": {"it", "ita"}, "Portuguese": {"pt", "por"},
    "Russian": {"ru", "rus"},
}


class MediaError(Exception):
    pass


class MediaInfo(NamedTuple):
    video: int
    audio: int
    ratio: float
    duration: float
    hdr: bool
    copy_aac: bool
    audio_position: int
    selectable_suffix: str


def probe(source, language):
    try:
        container = av.open(str(source))
    except (OSError, ValueError) as exc:
        raise MediaError("无法读取这个视频，请确认它能在播放器里打开。") from exc
    with container:
        videos = [v for v in container.streams.video if not (int(v.disposition) & 0x400)]
        tracks = list(container.streams.audio)
        if not videos:
            raise MediaError("这个文件没有可处理的视频画面。")
        if not tracks:
            raise MediaError("视频没有音轨，无法从中识别对白。")
        video = max(videos, key=lambda v: (bool(int(v.disposition) & 1), v.width * v.height))
        def track_rank(a):
            tag = a.metadata.get("language", "").lower().replace("_", "-").split("-")[0]
            return (tag in LANGUAGES[language], not (int(a.disposition) & (0x8 | 0x80)), bool(int(a.disposition) & 1))
        audio = max(tracks, key=track_rank)
        codec = video.codec_context
        width, height = max(codec.width, 1), max(codec.height, 1)
        sar = video.sample_aspect_ratio
        ratio = width / height * (float(sar) if sar and sar > 0 else 1)
        # ffmpeg autorotates the decoded video before applying libass.
        frame = next(container.decode(video), None)
        if frame is None:
            raise MediaError("视频中没有可解码的画面。")
        rotation = getattr(frame, "rotation", 0) or float(video.metadata.get("rotate", 0))
        if round(rotation / 90) % 2:
            ratio = 1 / ratio
        duration = float(container.duration or 0) / av.time_base
        hdr = int(codec.color_trc or 0) in (16, 18)
        if (codec.name in {"h264", "hevc", "mpeg4"}
                and all(a.codec_context.name in {"aac", "mp3", "ac3", "eac3", "alac"} for a in tracks)):
            suffix = ".mp4"
        elif "mov" in container.format.name.split(","):
            suffix = ".mov"
        else:
            suffix = ".mkv"
        return MediaInfo(video.index, audio.index, ratio, duration, hdr, audio.codec_context.name == "aac",
                         tracks.index(audio), suffix)


def ffmpeg(binary, args, work, progress=None):
    log_path = work / "encoding.log"
    base = [str(binary), "-nostdin", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-y"]
    with log_path.open("w") as log:
        process = subprocess.Popen(base + args, cwd=work, stdout=subprocess.PIPE, stderr=log, text=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            for line in process.stdout:
                if progress and line.startswith("out_time_us="):
                    stamp = line.partition("=")[2].strip()
                    if stamp.lstrip("-").isdigit():
                        progress(max(0, int(stamp)) / 1_000_000)
            status = process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdout.close()
    if status:
        tail = log_path.read_text(errors="replace").strip()[-450:]
        raise MediaError("视频解码或导出失败。请检查磁盘空间和文件是否完整。\n" + tail)


def ass_time(seconds):
    value = max(0, round(seconds * 100))
    return f"{value // 360000}:{value // 6000 % 60:02}:{value // 100 % 60:02}.{value % 100:02}"


def write_ass(path, cues, ratio, font_name="PingFang SC"):
    # The type is sized to the shorter edge so portrait subtitles fit the picture.
    width = round(720 * max(ratio, 1))
    height = round(720 / min(ratio, 1))
    size = 39 if ratio >= 1 else 36
    margin = round(min(width, height) * .055)
    line_width = min(26, (width - 2 * margin) // size)
    heading = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Chinese,{font_name},{size},&H00FFFFFF,&H00FFFFFF,&H00101010,&H60000000,-1,0,0,0,100,100,0,0,1,2,1,2,{margin},{margin},{round(height * .065)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with path.open("w", encoding="utf-8") as out:
        out.write(heading)
        for cue in cues:
            safe = cue.chinese.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝"}))
            caption = wrap_chinese(safe, line_width).replace("\n", r"\N")
            out.write(f"Dialogue: 0,{ass_time(cue.start)},{ass_time(cue.end)},Chinese,,0,0,0,,{caption}\n")


def render(binary, source, work, target, info, progress):
    codec_args = (["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1",
                   "-preset", "veryfast", "-crf", "19", "-x265-params", "log-level=error"]
                  if info.hdr else ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "18"])
    font_option = ":fontsdir=fonts" if (work / "fonts").is_dir() else ""
    audio_args = ["-c:a", "copy"] if info.copy_aac else ["-c:a", "aac", "-b:a", "256k"]
    ffmpeg(binary, ["-copyts", "-start_at_zero", "-i", str(source),
                    "-map", f"0:{info.video}", "-map", f"0:{info.audio}",
                    "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2,ass=captions.ass" + font_option,
                    "-fps_mode:v", "passthrough", *codec_args, *audio_args,
                    "-map_chapters", "0", "-movflags", "+faststart", str(target)], work, progress)


def mux_subtitles(binary, source, work, target, info, progress):
    is_mov = target.suffix in {".mov", ".mp4"}
    subtitle_codec = "mov_text" if is_mov else "ass"
    # The QuickTime MOV language table uses the bibliographic code for Chinese.
    language = "chi" if target.suffix == ".mov" else "zho"
    # mov_text defaults to microseconds. A gap of about 36 minutes overflows
    # the muxer's packet duration. Rescale the timestamps as well as the time base.
    container_flags = (["-bsf:s", "setts=time_base=1/1000:pts=round(PTS*TB*1000):"
                        "dts=round(DTS*TB*1000):duration=round(DURATION*TB*1000)",
                        "-movflags", "+faststart"] if is_mov else [])
    ffmpeg(binary, ["-copyts", "-start_at_zero", "-i", str(source), "-i", "captions.ass",
                    "-map", f"0:{info.video}", "-map", "0:a", "-map", "1:s:0",
                    "-c:v", "copy", "-c:a", "copy", "-c:s", subtitle_codec,
                    "-disposition:a", "-default", f"-disposition:a:{info.audio_position}", "+default",
                    "-metadata:s:s:0", f"language={language}", "-metadata:s:s:0", "title=简体中文",
                    "-metadata:s:s:0", "handler_name=简体中文",
                    "-disposition:s:0", "default", "-map_chapters", "0", *container_flags, str(target)],
           work, progress)


def staging(source, requested_folder=None):
    folder = requested_folder or source.parent
    try:
        return tempfile.TemporaryDirectory(prefix=".subtitle-", dir=folder)
    except OSError as exc:
        if requested_folder or exc.errno not in (errno.EPERM, errno.EACCES, errno.EROFS):
            raise
        fallback = Path.home() / ("Videos" if os.name == "nt" else "Movies") / "听译字幕"
        fallback.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix=".subtitle-", dir=fallback)


def publish(rendered, stem):
    # Claim a unique filename even if a second instance completes at the same time.
    folder = rendered.parent.parent
    number = 1
    while True:
        suffix = "" if number == 1 else f" ({number})"
        output = folder / f"{stem}.中文字幕{suffix}{rendered.suffix}"
        try:
            if os.name == "nt":
                os.rename(rendered, output)  # Windows refuses to overwrite, including on exFAT.
            else:
                os.link(rendered, output)
        except FileExistsError:
            number += 1
            continue
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            try:
                output.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                number += 1
                continue
            try:
                os.replace(rendered, output)
            except BaseException:
                output.unlink(missing_ok=True)
                raise
        return output
