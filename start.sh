#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# Auto-create local venv and install yt-dlp if missing
if ! command -v yt-dlp >/dev/null 2>&1 && [ ! -x "$DIR/.venv/bin/yt-dlp" ]; then
  echo "正在首次初始化本地下载引擎 (yt-dlp)..."
  python3 -m venv "$DIR/.venv"
  "$DIR/.venv/bin/pip" install --upgrade pip >/dev/null
  "$DIR/.venv/bin/pip" install yt-dlp
fi

PORT="${CLIPDOCK_PORT:-8765}"
URL="http://127.0.0.1:${PORT}"

echo "启动 ClipDock: ${URL}"
(sleep 1 && open "${URL}" 2>/dev/null || true) &

exec python3 "$DIR/server.py"
