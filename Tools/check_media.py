"""Regression check for delayed language tracks, VFR, burned frames and output collisions."""
import base64
import hashlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

import av
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Engine"))
from media import MediaError, ffmpeg, mux_subtitles, probe, publish, render, write_ass
from preview import excerpt, poster
from timing import Cue


def packets(path, kind, index):
    with av.open(str(path)) as movie:
        stream = getattr(movie.streams, kind)[index]
        return [(p.pts * p.time_base, hashlib.sha256(bytes(p)).digest()) for p in movie.demux(stream) if p.size]


def main():
    binary = ROOT / ".build/Media/ffmpeg"
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        source = work / "offset & multi track.mkv"
        subprocess.run([str(binary), "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=25:d=4",
                        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=4",
                        "-itsoffset", "1.2", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1",
                        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-vf", r"select=if(lt(t\,2)\,not(mod(n\,2))\,1)",
                        "-fps_mode:v", "vfr", "-c:v", "libx264", "-c:a", "pcm_s16le", "-metadata:s:a:0", "language=eng",
                        "-metadata:s:a:1", "language=jpn", "-disposition:a:0", "default", "-disposition:a:1", "0",
                        str(source)], check=True)
        info = probe(source, "Japanese")
        assert info[1] == 2 and probe(source, "English")[1] == 1
        pcm = work / "sample.pcm"
        ffmpeg(binary, ["-copyts", "-start_at_zero", "-i", str(source), "-map", "0:2",
                        "-af", "aresample=16000:async=1:first_pts=0", "-ar", "16000", "-ac", "1",
                        "-f", "s16le", str(pcm)], work)
        samples = np.fromfile(pcm, "<i2")
        first = np.flatnonzero(abs(samples) > 30)[0] / 16000
        assert abs(first - 1.2) < .002, first
        preview = excerpt(source, info, binary)
        with wave.open(io.BytesIO(base64.b64decode(preview["wav"]))) as snippet:
            assert snippet.getframerate() == 16000
            assert snippet.readframes(snippet.getnframes()) == pcm.read_bytes()
        assert len(preview["peaks"]) == 96 and max(preview["peaks"]) > 0
        assert max(excerpt(source, probe(source, "English"), binary)["peaks"]) == 0
        write_ass(work / "captions.ass", [Cue(1.2, 2.2, "test", "日语音轨")], info[2])
        stage = work / ".stage"
        stage.mkdir()
        rendered = stage / "encoded.mp4"
        render(binary, source, work, rendered, info, lambda _: None)
        with av.open(str(source)) as movie:
            original_pts = [round(f.time, 3) for f in movie.decode(video=0)]
        with av.open(str(rendered)) as movie:
            pts, visible = [], []
            for frame in movie.decode(video=0):
                pts.append(round(frame.time, 3))
                if frame.to_ndarray(format="gray").max() > 100:
                    visible.append(pts[-1])
        assert pts == original_pts and visible == [t for t in pts if 1.2 <= t < 2.2], (pts, visible)
        camera = work / "camera.mov"
        subprocess.run([str(binary), "-v", "error", "-i", str(source), "-map", "0:v:0", "-map", "0:a",
                        "-c:v", "rawvideo", "-pix_fmt", "uyvy422", "-vtag", "2vuy", "-fps_mode:v", "passthrough",
                        "-c:a", "copy", str(camera)], check=True)
        for base in (source, rendered, camera):
            base_info = probe(base, "Japanese")
            target = stage / ("selectable" + base_info.selectable_suffix)
            mux_subtitles(binary, base, work, target, base_info, None)
            assert packets(base, "video", 0) == packets(target, "video", 0)
            with av.open(str(base)) as original, av.open(str(target)) as result:
                assert len(result.streams.audio) == len(original.streams.audio)
                for i, stream in enumerate(result.streams.audio):
                    assert packets(base, "audio", i) == packets(target, "audio", i)
                    assert bool(int(stream.disposition) & 1) == (i == base_info.audio_position)
                track = result.streams.subtitles[0]
                assert track.metadata["language"] in {"chi", "zho"} and int(track.disposition) & 1
            srt = subprocess.check_output([str(binary), "-v", "error", "-i", str(target),
                                           "-map", "0:s:0", "-f", "srt", "-"], text=True)
            assert "00:00:01,200 --> 00:00:02,200" in srt and "日语音轨" in srt, srt
        first_name = publish(rendered, "offset")
        second_name = publish(rendered, "offset")
        assert first_name != second_name and first_name.read_bytes() == second_name.read_bytes()
        try:
            probe(work / "missing video", "Japanese")
        except MediaError:
            pass
        else:
            raise AssertionError("missing file accepted")
        # Inspect timestamps read back from the exported track across two long silences.
        long_source = work / "two hours.mp4"
        subprocess.run([str(binary), "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=1/60:d=7200,drawbox=color=white:t=fill:enable=between(t\\,3540\\,3660)",
                        "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono:d=1",
                        "-c:v", "libx264", "-c:a", "aac", str(long_source)], check=True)
        long_info = probe(long_source, "Japanese")
        sparse = [Cue(t, t + 2.47, "日本語", "中文字幕") for t in (13.50, 3601.50, 7181.50)]
        # Target the frame displayed during a minute-long hold, including near the end of the file.
        for cue, bright in zip(sparse, [False, True, False]):
            with av.open(io.BytesIO(poster(long_source, long_info, cue.start)), format="mjpeg") as jpeg:
                frame = next(jpeg.decode(video=0))
                assert frame.width <= 960 and frame.height <= 540
                assert (frame.to_ndarray(format="gray").mean() > 128) == bright
        write_ass(work / "captions.ass", sparse, 1)
        for ext in (".mp4", ".mov"):
            target = work / ("long-result" + ext)
            mux_subtitles(binary, long_source, work, target, long_info, None)
            with av.open(str(target)) as result:
                track = result.streams.subtitles[0]
                spans = [(round(float(p.pts * p.time_base), 3), round(float(p.duration * p.time_base), 3))
                         for p in result.demux(track) if p.size > 2]
            assert spans == [(c.start, 2.47) for c in sparse], spans
        print(f"{len(pts)} VFR frame timestamps preserved; {len(visible)} caption frames, Japanese track at {first:.4f}s.")
        print("MKV, MOV and MP4 subtitle tracks preserve audio/video packets, timings and language selection; collision safe.")
        print("Two-hour MP4 and MOV exports retain each subtitle position across hour-long gaps.")


if __name__ == "__main__":
    main()
