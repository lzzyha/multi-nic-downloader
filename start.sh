#!/usr/bin/env bash
# start the engine on Linux / macOS, then open http://127.0.0.1:8777/
cd "$(dirname "$0")" || exit 1
PORT="${MND_PORT:-8777}"
PY=$(command -v python3 || command -v python)
if [ -z "$PY" ]; then echo "Python 3 not found"; exit 1; fi
( sleep 1; (xdg-open "http://127.0.0.1:$PORT/" >/dev/null 2>&1 || open "http://127.0.0.1:$PORT/" >/dev/null 2>&1) & ) &
exec "$PY" server.py
