"""The GUI and headless verifier share the same resumable, pinned model downloads."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

FILES = json.loads(Path(__file__).with_name("models.json").read_text(encoding="utf-8"))
TOTAL = sum(item["size"] for item in FILES)
BLOCK = 8 * 1024 * 1024
THREADS = 6


class Paused(Exception):
    pass


def _signature(path, item):
    st = path.stat()
    return [item["sha256"], st.st_size, st.st_mtime_ns]


def verified(path, item):
    try:
        mark = json.loads(path.with_name(path.name + ".verified").read_text(encoding="utf-8"))
        return path.stat().st_size == item["size"] and mark == _signature(path, item)
    except (OSError, ValueError):
        return False


def required_files(sound_labels=True):
    return [item for item in FILES if sound_labels or item.get("group") != "sounds"]


def ready(root, sound_labels=True):
    return all(verified(root / item["file"], item) for item in required_files(sound_labels))


@contextmanager
def exclusive(root):
    root.mkdir(exist_ok=True, parents=True)
    with (root / ".download.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as exc:
            raise RuntimeError("另一个窗口正在下载到这个目录。") from exc
        yield


def check_pause(stop):
    if stop.is_set():
        raise Paused()


def valid_hash(path, item, stop):
    sha = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(BLOCK), b""):
            check_pause(stop)
            sha.update(block)
    return sha.hexdigest() == item["sha256"]


def ssl_context():
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except ImportError:
        pass
    return context


class NoRanges(Exception):
    pass


def request_range(item, start, stop_at, sslctx, pause):
    size = item["size"]
    targets = [item["url"]]
    if item["url"].startswith("https://huggingface.co/"):
        targets.append(item["url"].replace("https://huggingface.co/", "https://hf-mirror.com/", 1))
    elif item["url"].startswith("https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.1/"):
        targets.append(item["url"].replace("https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.1/",
                                           "https://cdn.jsdelivr.net/gh/snakers4/silero-vad@v6.2.1/", 1))
    last = None
    for attempt in range(5):
        check_pause(pause)
        # A distinct URL prevents HTTP caches from returning another block's signed URL.
        host = targets[1] if len(targets) > 1 and attempt in (2, 4) else targets[0]
        url = host + ("&" if "?" in host else "?") + f"download=true&part={start}-{stop_at}&try={attempt}"
        req = Request(url, headers={"Range": f"bytes={start}-{stop_at}", "Accept-Encoding": "identity",
                                     "User-Agent": "TingyiStudio/1.1"})
        try:
            with urlopen(req, context=sslctx, timeout=30) as reply:
                if reply.status == 206:
                    if reply.headers.get("Content-Range", "").lower() != f"bytes {start}-{stop_at}/{size}":
                        raise OSError("服务器返回了错误的数据范围")
                elif reply.status == 200:
                    if start or stop_at + 1 != size:
                        raise NoRanges(host)
                else:
                    raise OSError(f"HTTP {reply.status}")
                data = reply.read(stop_at - start + 2)
                if len(data) != stop_at - start + 1:
                    raise OSError("连接提前结束")
                return data
        except (OSError, URLError, EOFError) as exc:
            last = exc
            if pause.wait(min(3, attempt + .3)):
                raise Paused()
    raise RuntimeError(f"{item['label']} 下载中断，点击下载模型可续传。\n{last}")


def stream_without_ranges(url, destination, size, ctx, pause, notify):
    # Servers that ignore Range require a fresh full transfer for this file.
    req = Request(url, headers={"Accept-Encoding": "identity", "User-Agent": "TingyiStudio/1.1"})
    with urlopen(req, context=ctx, timeout=45) as response, destination.open("wb") as out:
        position = 0
        while position < size:
            check_pause(pause)
            data = response.read(min(1 << 20, size - position))
            if not data:
                raise OSError("模型传输提前结束，请重试。")
            out.write(data)
            position += len(data)
            notify(position)
        if response.read(1):
            raise OSError("模型大小与清单不符。")


def download(root, stop, on_progress, files=None):
    items = FILES if files is None else files
    total = sum(x["size"] for x in items)
    ctx = ssl_context()
    with exclusive(root):
        remaining = 0
        for item in items:
            target = root / item["file"]
            partial = target.with_name(target.name + ".part")
            if not target.exists() or target.stat().st_size != item["size"]:
                credit = partial.stat().st_size if partial.is_file() else 0
                remaining += item["size"] - (credit if credit <= item["size"] else 0)
        if shutil.disk_usage(root).free < remaining + (64 << 20):
            raise RuntimeError(f"模型盘空间不足，还需约 {remaining / 1e9:.2f} GB。可以更换模型目录。")
        completed = 0
        for item in items:
            check_pause(stop)
            name, size = item["label"], item["size"]
            path = root / item["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(path.name + ".part")
            def show(n):
                on_progress(completed + n, total, name)
            if not verified(path, item):
                use_existing = False
                if path.exists() and path.stat().st_size == size:
                    on_progress(completed + size, total, "正在校验 · " + name)
                    use_existing = valid_hash(path, item, stop)
                if not use_existing:
                    offset = partial.stat().st_size if partial.is_file() else 0
                    if offset > size:
                        partial.unlink()
                        offset = 0
                    show(offset)
                    try:
                        with partial.open("ab") as out, ThreadPoolExecutor(THREADS) as pool:
                            while offset < size:
                                starts = range(offset, min(size, offset + BLOCK * THREADS), BLOCK)
                                jobs = [pool.submit(request_range, item, n, min(n + BLOCK, size) - 1,
                                                    ctx, stop) for n in starts]
                                for job in jobs:
                                    check_pause(stop)
                                    chunk = job.result()
                                    out.write(chunk)
                                    out.flush()
                                    offset += len(chunk)
                                    show(offset)
                    except NoRanges as exc:
                        stream_without_ranges(str(exc), partial, size, ctx, stop, show)
                    on_progress(completed + size, total, "正在校验 · " + name)
                    if not valid_hash(partial, item, stop):
                        partial.unlink()
                        raise RuntimeError(name + "的校验未通过，请点击下载模型重新获取该文件。")
                    os.replace(partial, path)
                marker = path.with_name(path.name + ".verified")
                temp = marker.with_suffix(".verified.tmp")
                temp.write_text(json.dumps(_signature(path, item)), encoding="utf-8")
                os.replace(temp, marker)
            completed += size
            on_progress(completed, total, name)
