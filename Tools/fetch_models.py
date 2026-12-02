"""Fetch and verify the pinned speech, alignment and translation models."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import time


MODELS = {
    "sound": ("mydubber-org/yamnet-onnx", "fc1697c7001385c7aead5a7411cf0474a4812a5d"),
    "sound-check": ("k2-fsa/sherpa-onnx-zipformer-small-audio-tagging-2024-04-15", "c24f9d0fdf7d0b8c0c4f9733aa0cac51fda10c95"),
    "asr": ("mlx-community/Qwen3-ASR-1.7B-8bit", "a8379a2e2f9e313c9292cdf1af4055ab56d50d55"),
    "align": ("mlx-community/Qwen3-ForcedAligner-0.6B-8bit", "0e1a68e91d815300c7c9754b2a7639378b23db15"),
    "translate-hymt3-7b": ("netprojects/Hy-MT3-7B-MLX-6bit", "2eb89fa10929535dd816c1855c1c883a0325099b"),
    "ja_reference": ("reazon-research/reazonspeech-k2-v2", "291488c8151be24d7da4bf7af26e533fad96e407"),
}


def digest(path, algorithm):
    h = hashlib.new(algorithm)
    if algorithm == "sha1":
        h.update(f"blob {path.stat().st_size}\0".encode())
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_weights(curl, url, partial, size):
    offset = partial.stat().st_size if partial.exists() else 0
    block_size = 8 << 20
    def fetch(start):
        end = min(size, start + block_size) - 1
        block = partial.with_name(f"{partial.name}.{start}")
        if not block.exists() or block.stat().st_size != end - start + 1:
            subprocess.run(curl + ["--http1.1", "--retry-all-errors", "--range", f"{start}-{end}",
                                   "--max-filesize", str(end - start + 1), "--max-time", "90",
                                   "--speed-time", "18", "--speed-limit", "16384", "-o", str(block),
                                   f"{url}&range={start}-{end}"], check=True)
        if block.stat().st_size != end - start + 1:
            raise ValueError(f"Incomplete model block at byte {start}")
        return block
    try:
        with ThreadPoolExecutor(max_workers=8) as pool, partial.open("ab") as writer:
            for block in pool.map(fetch, range(offset, size, block_size)):
                with block.open("rb") as reader:
                    shutil.copyfileobj(reader, writer, 2 << 20)
                writer.flush()
                block.unlink()
    except (subprocess.CalledProcessError, ValueError):
        # Some networks support only sequential/resumed transfers.
        subprocess.run(curl + ["-C", "-", "-o", str(partial), url], check=True)


def fetch_model(root, name):
    repo, revision = MODELS[name]
    target = root / name
    target.mkdir(parents=True, exist_ok=True)
    curl = ["curl", "-q", "-fsSL", "--retry", "3", "--connect-timeout", "15"]
    tree = subprocess.check_output(curl + [f"https://huggingface.co/api/models/{repo}/tree/{revision}"])
    files = [f for f in json.loads(tree) if f["type"] == "file" and not f["path"].startswith(".")]
    if name == "ja_reference":
        files = [f for f in files if f["path"] in ("README.md", "tokens.txt") or f["path"].endswith(".int8.onnx")]
    if name == "sound-check":
        files = [f for f in files if f["path"] in ("README.md", "class_labels_indices.csv", "model.int8.onnx")]
    for info in sorted(files, key=lambda item: -item["size"]):
        leaf = info["path"]
        final = target / leaf
        expected = info.get("lfs", {}).get("oid", info["oid"])
        algorithm = "sha256" if "lfs" in info else "sha1"
        if final.exists() and final.stat().st_size == info["size"] and digest(final, algorithm) == expected:
            continue
        part = final.with_name(final.name + ".part")
        print(f"{name}: {leaf} ({info['size']:,} bytes)", flush=True)
        if not part.exists() or part.stat().st_size != info["size"]:
            url = f"https://huggingface.co/{repo}/resolve/{revision}/{leaf}?download=true&t={int(time.time())}"
            if info["size"] > 128 << 20:
                fetch_weights(curl, url, part, info["size"])
            else:
                subprocess.run(curl + ["--speed-limit", "1024", "--speed-time", "75", "-C", "-", "-o", str(part), url], check=True)
        if part.stat().st_size != info["size"] or digest(part, algorithm) != expected:
            part.unlink()
            raise ValueError(f"Checksum mismatch: {repo}/{leaf}. Run the model download again.")
        part.replace(final)
    print(f"{name} verified", flush=True)


if __name__ == "__main__":
    output = Path(sys.argv[1])
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(lambda key: fetch_model(output, key), MODELS))
