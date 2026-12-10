#!/usr/bin/env bash
# Build build/ocr-lambda.zip for the AWS Lambda Python runtime.
#
# Run on Linux, macOS, WSL, Docker or CI. Dependencies are always downloaded as
# Linux (manylinux) wheels, so the zip works on Lambda whatever machine builds it.
#
#   PYTHON_VERSION  Lambda runtime version            (default 3.13)
#   ARCH            x86_64 or aarch64 (Lambda arm64)  (default x86_64)
set -euo pipefail

PYTHON_VERSION="${PYTHON_VERSION:-3.13}"
ARCH="${ARCH:-x86_64}"
PYTHON="${PYTHON:-python3}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT/build/lambda"
ZIP_PATH="$ROOT/build/ocr-lambda.zip"

rm -rf "$BUILD_DIR" "$ZIP_PATH"
mkdir -p "$BUILD_DIR"

# Lambda Python 3.12+ runs on Amazon Linux 2023 (glibc 2.34): accept all compatible manylinux tags.
"$PYTHON" -m pip install \
  --requirement "$ROOT/requirements.txt" \
  --target "$BUILD_DIR" \
  --implementation cp \
  --python-version "$PYTHON_VERSION" \
  --platform "manylinux2014_${ARCH}" \
  --platform "manylinux_2_28_${ARCH}" \
  --platform "manylinux_2_34_${ARCH}" \
  --only-binary=:all: \
  --no-compile \
  --quiet

cp -R "$ROOT/src/." "$BUILD_DIR/"
find "$BUILD_DIR" -type d -name "__pycache__" -prune -exec rm -rf {} +

"$PYTHON" - "$BUILD_DIR" "$ZIP_PATH" <<'PY'
import os
import sys
import zipfile

build_dir, zip_path = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
    for folder, _, files in os.walk(build_dir):
        for name in files:
            path = os.path.join(folder, name)
            archive.write(path, os.path.relpath(path, build_dir))
PY

echo "Built $ZIP_PATH ($(du -h "$ZIP_PATH" | cut -f1)) for Python $PYTHON_VERSION on $ARCH"
