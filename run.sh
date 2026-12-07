#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if command -v uv >/dev/null 2>&1; then
    exec uv run uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-5000}"
fi

exec .venv/bin/uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-5000}"
