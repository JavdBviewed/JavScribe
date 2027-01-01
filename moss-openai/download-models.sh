#!/usr/bin/env bash
# Download the MOSS-Transcribe-Diarize GGUF weights + audio mmproj into ./models.
# Usage: ./download-models.sh [target_dir]
# Set HF_BASE to use a mirror, e.g. HF_BASE=https://hf-mirror.com/.../resolve/main
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${1:-$HERE/models}"
HF_BASE="${HF_BASE:-https://huggingface.co/jaykwok/MOSS-Transcribe-Diarize-JA-NSFW-GGUF/resolve/main}"
mkdir -p "$OUT"

fetch() {
  local name="$1" size="$2" sha="$3"
  local dest="$OUT/$name"
  if [ -f "$dest" ] && [ "$(stat -c%s "$dest" 2>/dev/null || stat -f%z "$dest")" = "$size" ] \
     && echo "$sha  $dest" | sha256sum -c - >/dev/null 2>&1; then
    echo "[skip] $name (already verified)"
    return
  fi
  echo "[get ] $name ($size bytes)"
  curl -fL --retry 5 --retry-delay 3 -C - -o "$dest.part" "$HF_BASE/$name"
  mv "$dest.part" "$dest"
  echo "$sha  $dest" | sha256sum -c -
}

fetch "MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf" "1198182720" "541d07fd47a3cbeab4ffd6c031d6ac0b09bff8031bd868983b7f4e3bd6378bdc"
fetch "mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf" "628667392" "671e91c24e2504016d5261661aa05aab90d2645682e78e3756af134c5affbdfc"
echo "MOSS models ready in $OUT"
