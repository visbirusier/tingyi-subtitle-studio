"""Read a source frame and a short listening excerpt without loading the movie."""
import base64
from fractions import Fraction
import io
import json
import math
import subprocess
import sys
import time
import wave

import av
import numpy as np

from media import MediaError, probe
from timing import RATE


def poster(source, info, seconds):
    with av.open(str(source)) as container:
        stream = container.streams[info.video]
        origin = (container.start_time or 0) / av.time_base
        target = origin + max(0, seconds)
        if seconds > 0:
            container.seek(int(target / stream.time_base), stream=stream, backward=True)
        chosen = None
        deadline = time.monotonic() + 8
        for frame in container.decode(stream):
            if time.monotonic() > deadline:
                raise MediaError("读取这处画面超时。")
            if frame.time is not None and frame.time > target + .00001:
                if chosen is None:
                    chosen = frame
                break
            chosen = frame
            if frame.time is None or abs(frame.time - target) < .00001:
                break
        if chosen is None:
            raise MediaError("这一处画面暂时无法预览。")
        turn = round((getattr(chosen, "rotation", 0) or float(stream.metadata.get("rotate", 0))) / 90)
        # The display ratio from probe includes rotation and non-square source pixels.
        height = min(540, 960 / info.ratio)
        width, height = max(2, round(height * info.ratio / 2) * 2), max(2, round(height / 2) * 2)
        w, h = (height, width) if turn % 2 else (width, height)
        small = chosen.reformat(width=w, height=h, format="yuvj420p")
        if turn % 4:
            rgb = np.rot90(small.to_ndarray(format="rgb24"), turn)
            small = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb), format="rgb24").reformat(format="yuvj420p")
        encoder = av.CodecContext.create("mjpeg", "w")
        encoder.width, encoder.height, encoder.pix_fmt = width, height, "yuvj420p"
        encoder.time_base = Fraction(1, 1)
        encoder.thread_count = 1
        small.pts = 0
        return b"".join(bytes(packet) for packet in encoder.encode(small) + encoder.encode(None))


def excerpt(source, info, binary):
    # Match the worker's audio clock, including initial silence on a delayed track.
    result = subprocess.run([str(binary), "-nostdin", "-v", "error", "-copyts", "-start_at_zero",
                             "-t", "8", "-i", str(source), "-map", f"0:{info.audio}", "-vn", "-ac", "1",
                             "-af", f"aresample={RATE}:async=1:first_pts=0", "-t", "8",
                             "-f", "s16le", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=12, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pcm = result.stdout
    if not pcm:
        return {}
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    peaks = [round(float(np.max(np.abs(b))) / 32768, 4) for b in np.array_split(samples, min(96, len(samples)))]
    audio = io.BytesIO()
    with wave.open(audio, "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        out.writeframes(pcm)
    return {"peaks": peaks, "wav": base64.b64encode(audio.getvalue()).decode("ascii"), "excerpt": len(samples) / RATE}


def overview(source, language, binary):
    info = probe(source, language)
    duration = info.duration if math.isfinite(info.duration) else 0
    result = {"duration": max(0, duration)}
    try:
        result["image"] = base64.b64encode(poster(source, info, 0)).decode("ascii")
    except (OSError, ValueError, MediaError):
        pass
    try:
        result.update(excerpt(source, info, binary))
    except (OSError, subprocess.SubprocessError):
        pass
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(overview(*sys.argv[1:])))
    except (OSError, ValueError, MediaError) as error:
        print(json.dumps({"error": str(error)}))
