#!/usr/bin/env bash
# Usage: copy.sh <file>
# ファイルの内容をそのままクリップボードに入れ、pbpaste で読み戻して一致を確かめる。
set -euo pipefail

file="${1:?usage: copy.sh <file>}"

if [[ ! -f "$file" ]]; then
  echo "error: file not found: $file" >&2
  exit 1
fi

if ! command -v pbcopy >/dev/null 2>&1; then
  echo "error: pbcopy が見つかりません（macOS 以外の環境では使えません）" >&2
  exit 1
fi

# ロケールが C/POSIX のままだと pbcopy が UTF-8 を別の文字コードとして扱い、日本語が化ける
export LC_CTYPE=UTF-8

pbcopy < "$file"

if ! cmp -s "$file" <(pbpaste); then
  echo "error: クリップボードの内容がファイルと一致しません" >&2
  exit 1
fi

lines=$(awk 'END { print NR }' "$file")
bytes=$(wc -c < "$file" | tr -d ' ')
echo "copied: ${lines} lines, ${bytes} bytes"
