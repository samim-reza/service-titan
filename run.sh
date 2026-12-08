#!/usr/bin/env bash
# Start the lead-call agent locally: http://localhost:8010
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] || { echo "Copy .env.example to .env and add your keys first."; exit 1; }
uv sync --quiet
exec uv run uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8010}"
