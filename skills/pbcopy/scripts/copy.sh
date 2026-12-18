#!/usr/bin/env bash
# Usage: copy.sh <file>
# Put the file's contents on the clipboard as-is, then read it back with pbpaste to verify it matches.
set -euo pipefail

file="${1:?usage: copy.sh <file>}"

if [[ ! -f "$file" ]]; then
  echo "error: file not found: $file" >&2
  exit 1
fi

if ! command -v pbcopy >/dev/null 2>&1; then
  echo "error: pbcopy not found (not available outside macOS)" >&2
  exit 1
fi

# If the locale stays C/POSIX, pbcopy treats UTF-8 as another encoding and garbles Japanese text
export LC_CTYPE=UTF-8

pbcopy < "$file"

if ! cmp -s "$file" <(pbpaste); then
  echo "error: clipboard contents do not match the file" >&2
  exit 1
fi

lines=$(awk 'END { print NR }' "$file")
bytes=$(wc -c < "$file" | tr -d ' ')
echo "copied: ${lines} lines, ${bytes} bytes"
