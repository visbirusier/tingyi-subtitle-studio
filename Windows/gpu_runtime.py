"""Discover the NVIDIA driver and install the pinned optional Windows engines."""
import ctypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from zipfile import ZipFile

import model_store

MANIFEST = Path(__file__).with_name("cuda-packages.json").read_bytes()
PACKAGES = json.loads(MANIFEST)
VERSION = "cuda12-" + hashlib.sha256(MANIFEST).hexdigest()[:16]
TOTAL = sum(item["size"] for item in PACKAGES)
REQUIRED = {"audio/audiocpp_server.exe", "audio/ggml-cuda.dll", "audio/cufft64_11.dll",
            "translation/llama-server.exe", "translation/llama-server-impl.dll", "translation/ggml-cuda.dll"}
REQUIRED.update(f"{engine}/{dll}" for engine in ("audio", "translation")
                for dll in ("cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll"))


@dataclass(frozen=True)
class Adapter:
    index: int
    name: str


def detect():
    if os.name != "nt":
        return None
    try:
        driver = ctypes.WinDLL("nvcuda.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        version, count, device = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        if driver.cuInit(0) or driver.cuDriverGetVersion(ctypes.byref(version)) or version.value < 12000:
            return None
        if driver.cuDeviceGetCount(ctypes.byref(count)):
            return None
        best, largest = None, 0
        for index in range(count.value):
            size, name = ctypes.c_size_t(), ctypes.create_string_buffer(256)
            if (driver.cuDeviceGet(ctypes.byref(device), index)
                    or driver.cuDeviceTotalMem_v2(ctypes.byref(size), device)
                    or driver.cuDeviceGetName(name, len(name), device)):
                continue
            if size.value > largest:
                best = Adapter(index, name.value.decode("utf-8", "replace"))
                largest = size.value
        return best
    except (AttributeError, OSError):
        return None


def storage():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TingyiStudio" / "Acceleration"


def installed(root):
    folder = root / VERSION
    try:
        files = json.loads((folder / "installed.json").read_text(encoding="utf-8"))
        if REQUIRED.issubset(files) and all((folder / name).stat().st_size == size for name, size in files.items()):
            return folder
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def selected_file(engine, name):
    if "/" in name or "\\" in name or ":" in name:
        return False
    if engine == "cuda":
        return name.lower().endswith(".dll")
    if engine == "audio":
        return name.endswith(".dll") or name == "audiocpp_server.exe"
    return name == "llama-server.exe" or (name.endswith(".dll") and
           ("-impl" not in name or name == "llama-server-impl.dll"))


def unpack(archive, engine, stage, sizes, stop):
    # Keep the two upstream ggml builds private to their respective executables.
    folder = stage / ("audio" if engine == "cuda" else engine)
    folder.mkdir(exist_ok=True)
    with ZipFile(archive) as package:
        members = [item for item in package.infolist() if selected_file(engine, item.filename)]
        if shutil.disk_usage(stage).free < sum(item.file_size for item in members) + (64 << 20):
            raise OSError("加速组件的安装磁盘空间不足。")
        for item in members:
            target = folder / item.filename
            with package.open(item) as src, target.open("xb") as dest:
                while block := src.read(4 << 20):
                    model_store.check_pause(stop)
                    dest.write(block)
            sizes[target.relative_to(stage).as_posix()] = item.file_size


def install(root, stop, progress):
    cache = root / "downloads"
    with model_store.exclusive(root):
        if installed(root):
            return
        model_store.download(cache, stop, progress, PACKAGES)
        with tempfile.TemporaryDirectory(dir=root, prefix="install-") as tmp:
            work = Path(tmp)
            stage = work / "new"
            stage.mkdir()
            sizes = {}
            for item in PACKAGES:
                archive = cache / item["file"]
                progress(TOTAL, TOTAL, "正在校验和安装 · " + item["label"])
                if not model_store.valid_hash(archive, item, stop):
                    archive.unlink()
                    raise ValueError(item["label"] + "校验失败，请重新下载。")
                unpack(archive, item["engine"], stage, sizes, stop)
            for src in (stage / "audio").glob("*.dll"):
                if not src.name.lower().startswith(("cudart", "cublas", "msvcp", "vcruntime", "vcomp")):
                    continue
                dest = stage / "translation" / src.name
                if not dest.exists():
                    try:
                        os.link(src, dest)
                    except OSError:
                        shutil.copyfile(src, dest)
                    sizes[dest.relative_to(stage).as_posix()] = src.stat().st_size
            if not REQUIRED.issubset(sizes):
                raise ValueError("加速组件缺少文件：" + ", ".join(sorted(REQUIRED.difference(sizes))))
            (stage / "installed.json").write_text(json.dumps(sizes), encoding="utf-8")
            model_store.check_pause(stop)
            dest = root / VERSION
            old = work / "old"
            if dest.exists():
                dest.rename(old)
            try:
                stage.rename(dest)
            except OSError:
                if old.exists():
                    old.rename(dest)
                raise
        for item in PACKAGES:
            archive = cache / item["file"]
            archive.unlink(missing_ok=True)
            archive.with_name(archive.name + ".verified").unlink(missing_ok=True)
