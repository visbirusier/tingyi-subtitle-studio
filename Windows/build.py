"""Build the model-free Windows x64 installer with pinned redistributables."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from urllib.request import urlopen
from zipfile import ZIP_STORED, ZipFile

WIN = Path(__file__).resolve().parent
ROOT = WIN.parent
BUILD = ROOT / ".build" / "win"
CACHE = BUILD / "downloads"
PAYLOAD = BUILD / "payload"
BANNED = {".gguf", ".onnx", ".safetensors", ".pth", ".pt", ".ckpt", ".tflite", ".bin", ".ort"}
QT_MODULES = {"Core", "Gui", "Widgets", "Network", "PrintSupport", "WebChannel", "WebEngineCore", "WebEngineWidgets"}
QT_LIBRARIES = QT_MODULES | {"OpenGL", "Positioning", "Qml", "QmlMeta", "QmlModels", "QmlWorkerScript", "Quick", "QuickWidgets"}
WEB_FILES = {
    "QtWebEngineProcess.exe", "opengl32sw.dll", "resources/icudtl.dat", "resources/qtwebengine_resources.pak",
    "resources/qtwebengine_resources_100p.pak", "resources/qtwebengine_resources_200p.pak",
    "resources/v8_context_snapshot.bin", "translations/qtwebengine_locales/en-US.pak",
    "translations/qtwebengine_locales/zh-CN.pak",
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inputs():
    for name, record in json.loads((WIN / "runtime-lock.json").read_text()).items():
        path = CACHE / name
        if not path.exists():
            with urlopen(record["url"], timeout=120) as src, path.with_suffix(".download").open("wb") as out:
                shutil.copyfileobj(src, out)
            path.with_suffix(".download").replace(path)
        if digest(path) != record["sha256"]:
            raise ValueError("Checksum mismatch: " + name)


def copy_member(z, name, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with z.open(name) as src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)


def unpack(wheel, root):
    with ZipFile(wheel) as z:
        for name in z.namelist():
            path = Path(name)
            if name.endswith("/") or path.is_absolute() or ".." in path.parts:
                continue
            if name.startswith("PySide6/") and name.removeprefix("PySide6/") in WEB_FILES:
                # Includes Chromium's V8 startup data from the pinned Qt runtime.
                copy_member(z, name, root / path)
                continue
            if path.suffix.lower() in BANNED or path.suffix in {".pyi", ".lib", ".h", ".hpp", ".pdb"}:
                continue
            if ".data/" in name or "/tests/" in name or name.endswith("/RECORD"):
                continue
            if name.startswith("onnxruntime/") and name.split("/")[1] not in {"__init__.py", "capi"}:
                continue
            if name.startswith("PySide6/"):
                leaf = name.split("/", 1)[1]
                if leaf.startswith("plugins/"):
                    if leaf not in {"plugins/platforms/qwindows.dll", "plugins/platforms/qoffscreen.dll",
                                    "plugins/imageformats/qjpeg.dll", "plugins/imageformats/qico.dll"}:
                        continue
                elif leaf.startswith("Qt"):
                    if leaf not in {f"Qt{x}.pyd" for x in QT_MODULES} | {f"Qt6{x}.dll" for x in QT_LIBRARIES}:
                        continue
                elif leaf.endswith(".dll"):
                    if not (leaf.startswith(("msvcp140", "vcruntime140")) or leaf in {"pyside6.abi3.dll", "concrt140.dll", "vcomp140.dll"}):
                        continue
                elif not (leaf.endswith(".py") and ("/" not in leaf or leaf.startswith("support/"))):
                    continue
            copy_member(z, name, root / path)


def launcher(zig):
    from PIL import Image
    ico_path = BUILD / "tingyi.ico"
    im = Image.open(ROOT / "Resources" / "Icon.icns").convert("RGBA")
    im.thumbnail((256, 256))
    im.save(ico_path, sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    ico = ico_path.read_bytes()
    _, kind, count = struct.unpack_from("<HHH", ico)
    group = bytearray(struct.pack("<HHH", 0, kind, count))
    def resource(kind, number, data):
        header = struct.pack("<IIHHHHIHHII", len(data), 32, 0xffff, kind, 0xffff, number, 0, 0x1030, 0, 0, 0)
        return header + data + bytes((-len(data)) % 4)
    parts = [resource(0, 0, b"")]
    for i in range(count):
        pos = 6 + 16 * i
        n, off = struct.unpack_from("<II", ico, pos + 8)
        parts.append(resource(3, i + 1, ico[off:off+n]))
        group += ico[pos:pos+12] + struct.pack("<H", i + 1)
    parts.append(resource(14, 1, group))
    res = BUILD / "launcher.res"
    res.write_bytes(b"".join(parts))
    env = os.environ | {"ZIG_GLOBAL_CACHE_DIR": str(BUILD/"zig-cache"), "ZIG_LOCAL_CACHE_DIR": str(BUILD/"zig-local")}
    subprocess.run([zig, "cc", "-target", "x86_64-windows-gnu", "-municode", "-O2", "-s", "-Wl,--subsystem,windows",
                    str(WIN/"launcher.c"), str(res), "-luser32", "-o", str(BUILD/"TingyiStudio.exe")], env=env, check=True)


def prepare():
    inputs()
    if PAYLOAD.exists():
        shutil.rmtree(PAYLOAD)
    runtime, app, native = [PAYLOAD / part for part in ("runtime", "app", "native")]
    site = runtime / "site-packages"
    site.mkdir(parents=True)
    app.mkdir()
    native.mkdir()
    with ZipFile(next(CACHE.glob("python-*-embed-amd64.zip"))) as z:
        z.extractall(runtime)
    (runtime / "python313._pth").write_text("python313.zip\n.\nsite-packages\n..\\app\n", encoding="ascii")
    files = json.loads((WIN / "runtime-lock.json").read_text())
    for filename in files:
        if filename.endswith(".whl") and not filename.startswith("imageio_ffmpeg"):
            unpack(CACHE / filename, site)
    for dll in (site / "PySide6").glob("*.dll"):
        if dll.name.startswith(("msvcp140", "concrt140", "vcomp140", "vcruntime140")):
            shutil.copy2(dll, runtime)
    with ZipFile(next(CACHE.glob("imageio_ffmpeg*.whl"))) as z:
        name = next(x for x in z.namelist() if x.lower().endswith(".exe"))
        copy_member(z, name, native / "ffmpeg.exe")
    with ZipFile(CACHE / next(f for f in files if f.startswith("audio-v") and f.endswith("-cpu-portable.zip"))) as z:
        for name in z.namelist():
            if "/" not in name and (name.endswith(".dll") or name == "audiocpp_server.exe"):
                copy_member(z, name, native / "audio" / name)
    with ZipFile(CACHE / next(f for f in files if f.startswith("llama-b") and f.endswith("-cpu-x64.zip"))) as z:
        for name in z.namelist():
            if name.endswith(".dll") and ("-impl" not in name or name == "llama-server-impl.dll") or name == "llama-server.exe":
                copy_member(z, name, native / "translation" / name)
        copy_member(z, "LICENSE-LLVM-OpenMP", PAYLOAD / "licenses" / "LLVM-OpenMP.txt")
    for dll in (native / "audio").glob("*.dll"):
        if dll.name.startswith(("msvcp", "vcruntime", "vcomp")):
            shutil.copy2(dll, native / "translation")
    for name in ("main.py", "monitor.py", "review_pane.py", "video_queue.py", "model_store.py", "models.json",
                 "gpu_runtime.py", "cuda-packages.json", "win_worker.py"):
        shutil.copy2(WIN / name, app)
    for name in ("worker.py", "media.py", "timing.py", "currency.py", "sounds.py",
                 "project.py", "quality.py", "preview.py", "review.py", "review.html", "review.js"):
        shutil.copy2(ROOT / "Engine" / name, app)
    shutil.copy2(BUILD / "tingyi.ico", app)
    shutil.copy2(BUILD / "TingyiStudio.exe", PAYLOAD)
    (PAYLOAD / "fonts").mkdir()
    shutil.copy2(CACHE / "font.otf", PAYLOAD / "fonts" / "subtitle.otf")
    for name in ("OFL.txt", "audio-license.txt", "llama-license.txt", "LGPL-3.0-only.txt", "GPL-3.0-only.txt", "Chromium-LICENSE.txt"):
        shutil.copy2(CACHE / name, PAYLOAD / "licenses")
    for name in ("FFmpeg-GPL.txt", "HY-MT.txt", "Qwen.txt", "Silero.txt"):
        shutil.copy2(ROOT / "Resources" / "Licenses" / name, PAYLOAD / "licenses")
    shutil.copy2(WIN / "THIRD-PARTY.txt", PAYLOAD / "licenses")
    for name in WEB_FILES:
        if not (site / "PySide6" / name).is_file():
            raise FileNotFoundError("Missing Qt WebEngine runtime file: " + name)
    expected = site / "PySide6" / "resources" / "v8_context_snapshot.bin"
    weights = [x for x in PAYLOAD.rglob("*") if x.suffix.lower() in BANNED and x != expected]
    if weights:
        raise ValueError(f"Unexpected model data: {weights}")


def release(compiler):
    files = sorted(PAYLOAD.rglob("*"))
    commands = []
    for f in sorted(files, key=lambda p: (-len(p.parts), str(p))):
        path = str(f.relative_to(PAYLOAD)).replace("/", "\\")
        commands.append(('RMDir' if f.is_dir() else 'Delete') + ' "$INSTDIR\\' + path + '"')
    (BUILD / "remove-files.nsh").write_text("\n".join(commands) + "\n", encoding="utf-8-sig")
    subprocess.run([compiler, "-V2", "-INPUTCHARSET", "UTF8", "-DBUILD=" + str(BUILD), str(WIN/"installer.nsi")],
                   check=True)
    output = ROOT / "dist" / "听译字幕-1.6.0-Windows-x64-安装包.zip"
    output.parent.mkdir(exist_ok=True)
    temp = output.with_suffix(".tmp")
    with ZipFile(temp, "w", ZIP_STORED) as archive:
        archive.write(BUILD / "安装听译字幕.exe", "安装听译字幕.exe")
        archive.writestr("首次使用.txt", ("\ufeff" + (WIN/"首次使用.txt").read_text(encoding="utf-8")).replace("\n","\r\n").encode())
    with ZipFile(temp) as archive:
        assert archive.testzip() is None
    os.replace(temp, output)
    print(output, output.stat().st_size, digest(output), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["all", "prepare", "installer"], default="all", nargs="?")
    parser.add_argument("--zig", default="zig")
    parser.add_argument("--makensis", default="makensis")
    args = parser.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    if args.action in {"all","prepare"}:
        launcher(args.zig)
        prepare()
    if args.action in {"all","installer"}:
        release(args.makensis)
