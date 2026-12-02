#!/bin/bash
# Fluidificator (Linux)
cd "$(dirname "$0")" || exit 1
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3 est introuvable : sudo apt install python3 python3-pip ffmpeg   (ou dnf / pacman)"; exit 1
fi
command -v ffmpeg >/dev/null 2>&1 || echo "FFmpeg est introuvable : sudo apt install ffmpeg"
exec "$PY" fluidificator.py
