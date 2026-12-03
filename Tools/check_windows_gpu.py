"""Regression checks for device placement and a native failure during a long job."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Windows"), str(ROOT / "Engine")]
import gpu_runtime
import win_worker as win

GPU = gpu_runtime.Adapter(0, "test NVIDIA")


def check_retry():
    calls, lifetime, notices = [], [], []

    @contextmanager
    def start(device):
        name = "gpu" if device else "cpu"
        lifetime.append(("start", name))
        try:
            yield name, name
        finally:
            lifetime.append(("stop", name))

    def translate(server, cue):
        calls.append((server, cue))
        if server == "gpu" and cue == 2:
            raise win.NativeFailure("simulated out of GPU memory")
        return str(cue)

    with patch.object(win.worker, "emit", side_effect=lambda **item: notices.append(item["device_status"])):
        with win.inference("翻译", GPU, start) as request:
            result = [request(lambda server: translate(server, cue)) for cue in (1, 2, 3)]
    assert result == ["1", "2", "3"]
    assert calls == [("gpu", 1), ("gpu", 2), ("cpu", 2), ("cpu", 3)]
    assert lifetime == [("start", "gpu"), ("stop", "gpu"), ("start", "cpu"), ("stop", "cpu")]
    assert "回退" in notices[-1]

    def fail_cpu(server):
        assert server == "cpu"
        raise win.NativeFailure("simulated CPU failure")

    with win.inference("翻译", None, start) as request:
        try:
            request(fail_cpu)
        except win.NativeFailure:
            pass
        else:
            raise AssertionError("CPU failure must propagate")


def check_placement():
    launches = []
    gpu_layers = 19

    @contextmanager
    def native(binary, args, _port, directory):
        if binary.name == "llama-server.exe":
            # b12760 hides model-loader INFO at its default verbosity of 3.
            verbose = "--verbosity" in args and int(args[args.index("--verbosity") + 1]) >= 4
            logs = f"offloaded 33/33 layers to GPU\noffloaded {gpu_layers}/33 layers to GPU\n" if verbose else ""
            (directory / "native.log").write_text(logs)
            launches.append((binary, args))
        else:
            launches.append((binary, json.loads((directory / "server.json").read_text(encoding="utf-8"))))
        yield "localhost"

    with patch.object(win, "server", native):
        for device in (GPU, None):
            with win.translation_server(Path("models/translation"), "test", device) as (_, label):
                assert label == ("test NVIDIA · GPU 19/33 层" if device else "CPU")
        gpu_args, cpu_args = (args for _, args in launches)
        assert gpu_args[gpu_args.index("--model") + 1] == cpu_args[cpu_args.index("--model") + 1]
        assert gpu_args[gpu_args.index("--ctx-size") + 1] == cpu_args[cpu_args.index("--ctx-size") + 1] == "4096"
        assert gpu_args[gpu_args.index("--n-gpu-layers") + 1] == "auto"
        assert gpu_args[gpu_args.index("--fit-target") + 1] == "1024"
        assert cpu_args[cpu_args.index("--n-gpu-layers") + 1] == "0"
        gpu_layers = 0
        try:
            with win.translation_server(Path("models/translation"), "test", GPU):
                raise AssertionError("zero GPU layers must trigger fallback")
        except win.NativeFailure:
            pass
        probe = SimpleNamespace(stdout=b'{"devices":[{"backend":"cuda","index":0}]}')
        with patch.object(win.subprocess, "run", return_value=probe):
            with win.acoustic_server(Path("models"), "Japanese", GPU):
                config = launches[-1][1]
                assert config["backend"] == "cuda" and config["device"] == 0
                assert [m["task"] for m in config["models"]] == ["asr", "align"]
        with win.acoustic_server(Path("models"), "Japanese", None):
            assert launches[-1][1]["backend"] == "cpu"


if __name__ == "__main__":
    check_retry()
    check_placement()
    print("Verified CUDA placement, unchanged Q8/context, GPU-layer reporting and retrying only the failed request.")
