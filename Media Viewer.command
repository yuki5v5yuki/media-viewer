#!/bin/bash
# ダブルクリックでメディアビューアを開く（ターミナルの窓は閉じて大丈夫）
cd "$(dirname "$0")"
for PY in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  [ -x "$PY" ] && break
done
"$PY" mediaviewer/server.py "$@"
