#!/usr/bin/env bash
# 独立启动监控后端 —— 与 run_cta.py 完全无关。
# 用法: ./start_backend.sh [--port 8123]
set -euo pipefail
cd "$(dirname "$0")"

export MONITOR_DB_PATH="${MONITOR_DB_PATH:-$HOME/vnpy-data/monitor.db}"
echo "[web_backend] monitor.db = $MONITOR_DB_PATH"
exec "${PYTHON:-python}" -m web_backend --host 127.0.0.1 --port 8000 "$@"
