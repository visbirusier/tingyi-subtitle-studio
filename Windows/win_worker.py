"""Local Windows inference with optional CUDA acceleration and CPU fallback."""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
from functools import partial
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import re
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
import gpu_runtime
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


class NativeFailure(MediaError):
    """The selected engine could not start or complete a request."""


def post(base, route, data, headers):
    req = Request(base + route, data=data, headers=headers)
    try:
        with LOCAL.open(req, timeout=1800) as reply:
            return json.load(reply)
    except HTTPError as exc:
        hint = exc.read(1500).decode("utf-8", "replace")
        error = NativeFailure if exc.code >= 500 else MediaError
        raise error(f"本地推理引擎返回 {exc.code}。\n{hint}") from exc
    except (HTTPException, OSError, ValueError) as exc:
        raise NativeFailure(f"本地推理引擎没有返回完整结果。\n{exc}") from exc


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
                raise NativeFailure(f"无法启动 {binary.stem}。\n{detail}")
            yield base
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def engine_path(engine, device):
    folder = gpu_runtime.storage() / gpu_runtime.VERSION if device else ROOT / "native"
    return folder / engine / ("audiocpp_server.exe" if engine == "audio" else "llama-server.exe")


@contextmanager
def inference(phase, device, start):
    """Retry only the current native request. Previously saved cues stay committed."""
    with ExitStack() as stack:
        endpoint = None
        placement = ""
        reported = False
        fallback = False

        def request(send):
            nonlocal device, endpoint, placement, reported, fallback
            while True:
                try:
                    if endpoint is None:
                        endpoint, placement = stack.enter_context(start(device))
                    result = send(endpoint)
                except (NativeFailure, OSError) as exc:
                    if device is None:
                        raise
                    print(f"{phase} CUDA: {exc}", file=sys.stderr, flush=True)
                    stack.close()
                    device, endpoint, reported, fallback = None, None, False, True
                    worker.emit(device_status=f"{phase} · NVIDIA 加速不可用，正在用 CPU 重试")
                    continue
                if not reported:
                    note = "（已自动回退）" if fallback else ""
                    worker.emit(device_status=f"{phase} · {placement}{note}")
                    reported = True
                return result
        yield request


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
def acoustic_server(models, language, device):
    with tempfile.TemporaryDirectory(prefix="tingyi-asr-") as name:
        work = Path(name)
        port = port_number()
        binary = engine_path("audio", device)
        config = {"host": "127.0.0.1", "port": port, "threads": THREADS, "backend": "cuda" if device else "cpu",
                  "lazy_load": True, "max_loaded_models": 2,
                  "models": [{"id": "speech", "family": "qwen3_asr", "task": "asr", "mode": "offline",
                              "path": str(models / "asr.gguf"),
                              "default_request_options": {"audio_chunk_mode": "none", "language": language}},
                             {"id": "align", "family": "qwen3_forced_aligner", "task": "align", "mode": "offline",
                              "path": str(models / "align.gguf")}]}
        if device:
            try:
                probe = subprocess.run([binary, "--list-devices", "--json"], cwd=work, capture_output=True,
                                       timeout=30, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                devices = json.loads(probe.stdout)["devices"]
            except (subprocess.SubprocessError, ValueError, KeyError) as exc:
                raise NativeFailure("语音引擎无法枚举 CUDA 设备。") from exc
            if not any(d.get("backend") == "cuda" and d.get("index") == device.index for d in devices):
                raise NativeFailure("语音引擎未找到所选 NVIDIA 设备。")
            config["device"] = device.index
        (work / "server.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        with server(binary, ["--config", "server.json", "--no-ui"], port, work) as base:
            yield base, device.name if device else "CPU"


def wav_bytes(samples):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes((samples * 32768).astype("<i2").tobytes())
    return audio.getvalue()


@contextmanager
def acoustics(models, language, device=None):
    with inference("语音识别与对齐", device, partial(acoustic_server, models, language)) as request:
        def decode(samples, hint):
            fields = {"model": "speech", "language": language}
            if hint:
                fields["prompt"] = hint
            audio = wav_bytes(samples)
            return request(lambda base: multipart(base, "/v1/audio/transcriptions", audio, fields)).get("text", "")

        def align(samples, text):
            fields = {"model": "align", "language": language, "text": text}
            audio = wav_bytes(samples)
            answer = request(lambda base: multipart(base, "/v1/audio/alignments", audio, fields))
            rate = answer.get("sample_rate") or RATE
            return [SimpleNamespace(text=x.get("word") or x.get("text", ""),
                                    start_time=x["start_sample"] / rate, end_time=x["end_sample"] / rate)
                    for x in answer.get("words", [])]
        yield decode, align


@contextmanager
def aligner(models, language, device=None):
    with acoustics(models, language, device) as (_, align):
        yield align


def recognize(pcm, windows, models, language, project=None, *, device=None):
    worker.progress("载入语音和对齐模型", .09)
    reference = worker.japanese_reference(models / "ja_reference") if language == "Japanese" else None
    with acoustics(models, language, device) as (decode, align):
        return worker.recognize_chunks(pcm, windows, language,
                                       lambda samples: worker.listen(samples, decode, align, reference, False),
                                       project)


@contextmanager
def translation_server(model_dir, key, device):
    port = port_number()
    args = ["--model", str(model_dir.parent / "translation.gguf"), "--host", "127.0.0.1",
            "--port", str(port), "--api-key", key, "--ctx-size", "4096", "--parallel", "1",
            "--threads", str(THREADS), "--no-webui"]
    if device:
        # Leave the context fixed. llama.cpp fits GPU layers to currently free VRAM.
        # The model loader reports its layer count at trace verbosity in b12760.
        args.extend(["--device", f"CUDA{device.index}", "--n-gpu-layers", "auto", "--fit", "on",
                     "--fit-target", "1024", "--verbosity", "4"])
    else:
        args.extend(["--n-gpu-layers", "0"])
    with tempfile.TemporaryDirectory(prefix="tingyi-mt-") as folder:
        work = Path(folder)
        with server(engine_path("translation", device), args, port, work) as base:
            placement = "CPU"
            if device:
                reports = re.findall(rb"offloaded (\d+)/(\d+) layers to GPU", (work / "native.log").read_bytes())
                if not reports or not int(reports[-1][0]):
                    raise NativeFailure("引擎未确认任何翻译层已载入显卡。")
                offloaded, total = map(int, reports[-1])
                placement = f"{device.name} · GPU {offloaded}/{total} 层"
            yield base, placement


def translate(cues, model_dir, language, checkpoint=None, terms=None, *, device=None):
    worker.progress("载入 7B 翻译模型", .54)
    key = secrets.token_hex(24)
    with inference("中文翻译", device, partial(translation_server, model_dir, key)) as request:
        def generate(prompt, budget):
            data = json.dumps({"messages": [{"role": "user", "content": prompt}],
                               "temperature": 0, "max_tokens": budget}, ensure_ascii=False).encode()
            headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
            answer = request(lambda base: post(base, "/v1/chat/completions", data, headers))
            return answer["choices"][0]["message"]["content"] or ""
        worker.translate_cues(cues, generate, language, checkpoint, terms)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=Path)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--device", choices=("auto", "cpu"), default="auto")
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
        device = None
        if args.device == "auto" and not args.editor and gpu_runtime.installed(gpu_runtime.storage()):
            device = gpu_runtime.detect()
        worker.process(args, partial(recognize, device=device),
                       partial(translate, device=device), partial(aligner, device=device))
    except Exception as exc:
        worker.emit(error=str(exc))
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
