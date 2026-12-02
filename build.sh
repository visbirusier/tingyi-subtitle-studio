#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
project="$PWD"
build="$project/.build"
runtime="$build/runtime"
target="$project/dist/听译字幕.app"
mkdir -p "$build" "$project/dist"
export UV_CACHE_DIR="$build/uv-cache"
export CLANG_MODULE_CACHE_PATH="$build/swift-cache"
if [[ ! -x "$runtime/bin/python3.12" ]]; then
    UV_PYTHON_BIN_DIR="$build/pybin" uv python install 3.12.10 --install-dir "$build/python"
    cp -R "$build/python/cpython-3.12.10-macos-aarch64-none" "$runtime"
fi
uv --native-tls pip install --python "$runtime/bin/python3.12" \
    --target "$runtime/lib/python3.12/site-packages" -r requirements.lock
if [[ ! -x "$build/Media/ffmpeg" ]]; then
    mkdir -p "$build/Media"
    uv --native-tls pip install --python "$runtime/bin/python3.12" --target "$build/codec" imageio-ffmpeg==0.6.0
    cp "$build/codec/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v7.1" "$build/Media/ffmpeg"
fi
model_revision="$(shasum -a 256 Tools/fetch_models.py | cut -d ' ' -f 1)"
if [[ ! -f "$build/models/.verified" || "$(cat "$build/models/.verified")" != "$model_revision" ]]; then
    "$runtime/bin/python3.12" Tools/fetch_models.py "$build/models"
    echo "$model_revision" > "$build/models/.verified"
fi
xcrun swiftc -swift-version 5 -parse-as-library -O -target arm64-apple-macosx15.0 \
    -module-cache-path "$build/swift-cache" Sources/Studio.swift Sources/NightMonitor.swift Sources/ReviewPane.swift -o "$build/SubtitleStudio"
stage="$(mktemp -d "$build/bundle.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
app="$stage/听译字幕.app"
resources="$app/Contents/Resources"
mkdir -p "$resources/Engine" "$app/Contents/MacOS"
cp Info.plist "$app/Contents/"
cp "$build/SubtitleStudio" "$app/Contents/MacOS/"
cp Engine/*.py Engine/review.html Engine/review.js "$resources/Engine/"
cp -R Resources/Icon.icns Resources/Licenses "$resources/"
detector="$resources/VoiceDetector.onnx"
if [[ -f Resources/VoiceDetector.onnx ]]; then
    cp Resources/VoiceDetector.onnx "$detector"
else
    curl -q -fsSL --retry 3 --connect-timeout 15 -o "$detector" \
        "https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.1/src/silero_vad/data/silero_vad_16k_op15.onnx"
fi
printf '%s  %s\n' '7ed98ddbad84ccac4cd0aeb3099049280713df825c610a8ed34543318f1b2c49' "$detector" | shasum -a 256 --check
cp -cR "$runtime" "$resources/Runtime"
mkdir -p "$resources/Models"
for model in asr align ja_reference translate-hymt3-7b sound sound-check; do
    cp -cR "$build/models/$model" "$resources/Models/$model"
done
cp -cR "$build/Media" "$resources/Media"
/usr/bin/codesign --force --sign - "$app"
/usr/bin/codesign --verify --strict "$app"
/usr/bin/plutil -lint "$app/Contents/Info.plist"
if [[ -d "$target" ]]; then mv "$target" "$stage/previous.app"; fi
if ! mv "$app" "$target"; then
    if [[ -d "$stage/previous.app" ]]; then mv "$stage/previous.app" "$target"; fi
    exit 1
fi
echo "$target"
