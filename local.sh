#!/bin/bash
set -e
trap 'kill $(jobs -p) 2>/dev/null || true' EXIT
python -m uvicorn gateway:app --port 8100 &
python -m uvicorn agent:app --port 8200 &
python worker.py trace &
python worker.py eval &
python -m uvicorn console:app --port 8000 --no-proxy-headers --no-access-log &
wait -n
