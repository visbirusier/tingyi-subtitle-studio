"""Local CPU inference and video export for the Windows desktop application."""
import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler, Request
import wave

ROOT = Path(__file__).resolve().parent.parent
import numpy as np
import worker
from media import LANGUAGES, MediaError
from timing import RATE
from model_store import ready

THREADS = max(1, min(12, (os.cpu_count() or 4) - 1))
LOCAL = build_opener(ProxyHandler({}))


def contain_children():
    """Terminate native encoders and model servers if the worker is killed."""
    if os.name != "nt":
        return
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    class Limits(ctypes.Structure):
        _fields_ = [("per_process", ctypes.c_int64), ("per_job", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min", ctypes.c_size_t), ("max", ctypes.c_size_t),
                    ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD), ("schedule", wintypes.DWORD)]
    class Extended(ctypes.Structure):
        _fields_ = [("basic", Limits), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.CreateJobObjectW(None, None)
    if handle:
        spec = Extended()
        spec.basic.flags = 0x2000
        if not (api.SetInformationJobObject(handle, 9, ctypes.byref(spec), ctypes.sizeof(spec))
                and api.AssignProcessToJobObject(handle, api.GetCurrentProcess())):
            api.CloseHandle(handle)
        # A successfully assigned handle stays open until this process terminates.


def port_number():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def post(base, route, data, headers):
    req = Request(base + route, data=data, headers=headers)
    try:
        with LOCAL.open(req, timeout=1800) as reply:
            return json.load(reply)
    except HTTPError as exc:
        hint = exc.read(1500).decode("utf-8", "replace")
        raise MediaError(f"本地推理引擎返回 {exc.code}。\n{hint}") from exc


@contextmanager
def server(binary, args, port, directory):
    with (directory / "native.log").open("w+b") as log:
        proc = subprocess.Popen([str(binary), *args], cwd=directory, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 360
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with LOCAL.open(base + "/health", timeout=2) as response:
                        if response.status == 200:
                            break
                except (OSError, URLError):
                    pass
                time.sleep(.25)
            else:
                log.seek(0, os.SEEK_END)
                log.seek(max(0, log.tell() - 900))
                detail = log.read().decode("utf-8", "replace")
                raise MediaError(f"无法启动 {binary.stem}。请确认模型所在磁盘可用及内存充足。\n{detail}")
            yield base
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def multipart(base, route, audio, fields):
    token = secrets.token_hex(20)
    data = bytearray()
    for key, value in fields.items():
        data.extend(f'--{token}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    data.extend(f'--{token}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode())
    data.extend(audio)
    data.extend(f'\r\n--{token}--\r\n'.encode())
    return post(base, route, bytes(data), {"Content-Type": "multipart/form-data; boundary=" + token})


@contextmanager
def acoustics(models, language):
    with tempfile.TemporaryDirectory(prefix="tingyi-asr-") as name:
        work = Path(name)
        port = port_number()
        config = {"host": "127.0.0.1", "port": port, "threads": THREADS, "backend": "cpu",
                  "lazy_load": True, "max_loaded_models": 2,
                  "models": [{"id": "speech", "family": "qwen3_asr", "task": "asr", "mode": "offline",
                              "path": str(models / "asr.gguf"),
                              "default_request_options": {"audio_chunk_mode": "none", "language": language}},
                             {"id": "align", "family": "qwen3_forced_aligner", "task": "align", "mode": "offline",
                              "path": str(models / "align.gguf")}]}
        (work / "server.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        with server(ROOT / "native" / "audio" / "audiocpp_server.exe",
                    ["--config", "server.json", "--no-ui"], port, work) as base:
            def wav_bytes(samples):
                audio = io.BytesIO()
                with wave.open(audio, "wb") as wav:
                    wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                    wav.writeframes((samples * 32768).astype("<i2").tobytes())
                return audio.getvalue()

            def decode(samples, hint):
                fields = {"model": "speech", "language": language}
                if hint:
                    fields["prompt"] = hint
                return multipart(base, "/v1/audio/transcriptions", wav_bytes(samples), fields).get("text", "")

            def align(samples, text):
                answer = multipart(base, "/v1/audio/alignments", wav_bytes(samples),
                                   {"model": "align", "language": language, "text": text})
                rate = answer.get("sample_rate") or RATE
                return [SimpleNamespace(text=x.get("word") or x.get("text", ""),
                                        start_time=x["start_sample"] / rate, end_time=x["end_sample"] / rate)
                        for x in answer.get("words", [])]
            yield decode, align


@contextmanager
def aligner(models, language):
    with acoustics(models, language) as (_, align):
        yield align


def recognize(pcm, windows, models, language, project=None):
    worker.progress("载入语音和对齐模型", .09)
    reference = worker.japanese_reference(models / "ja_reference") if language == "Japanese" else None
    with acoustics(models, language) as (decode, align):
        return worker.recognize_chunks(pcm, windows, language,
                                       lambda samples: worker.listen(samples, decode, align, reference, False),
                                       project)


def translate(cues, model_dir, language, checkpoint=None, terms=None):
    worker.progress("载入 7B 翻译模型", .54)
    port, key = port_number(), secrets.token_hex(24)
    args = ["--model", str(model_dir.parent / "translation.gguf"), "--host", "127.0.0.1",
            "--port", str(port), "--api-key", key, "--ctx-size", "4096", "--parallel", "1",
            "--threads", str(THREADS), "--n-gpu-layers", "0", "--no-webui"]
    with tempfile.TemporaryDirectory(prefix="tingyi-mt-") as folder:
        with server(ROOT / "native" / "translation" / "llama-server.exe", args, port, Path(folder)) as base:
            def generate(prompt, budget):
                data = json.dumps({"messages": [{"role": "user", "content": prompt}],
                                   "temperature": 0, "max_tokens": budget}, ensure_ascii=False).encode()
                answer = post(base, "/v1/chat/completions", data,
                              {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
                return answer["choices"][0]["message"]["content"] or ""
            worker.translate_cues(cues, generate, language, checkpoint, terms)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=Path)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--language", choices=LANGUAGES, default="Japanese")
    parser.add_argument("--subtitle-mode", choices=("burned", "selectable"), default="selectable")
    parser.add_argument("--no-sound-labels", dest="sound_labels", action="store_false")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--from-project", help=argparse.SUPPRESS)
    parser.add_argument("--editor", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.models = args.models.resolve()
    args.ffmpeg = ROOT / "native" / "ffmpeg.exe"
    args.detector = args.models / "voice.onnx"
    args.report_staging = True
    args.font = ROOT / "fonts" / "subtitle.otf"
    try:
        contain_children()
        if not (args.editor or args.from_project) and not ready(args.models, args.sound_labels):
            raise MediaError("模型尚未就绪，请先点击「下载模型」。")
        worker.process(args, recognize, translate, aligner)
    except Exception as exc:
        worker.emit(error=str(exc))
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
