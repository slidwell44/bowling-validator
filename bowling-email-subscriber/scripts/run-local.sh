#!/usr/bin/env bash
# Run the subscriber locally in local-hosting mode (docs/local-hosting.md).
#
# Single uvicorn worker, bound to localhost only: the Cloudflare Tunnel
# is the only way in, and the in-process worker/warm browser assume one
# process. Do not add --workers.
set -euo pipefail
cd "$(dirname "$0")/.."

export GMAIL_LOCAL_MODE="${GMAIL_LOCAL_MODE:-true}"
# export GMAIL_SQLITE_PATH="${GMAIL_SQLITE_PATH:-$PWD/gmail-history.sqlite3}"

exec uv run uvicorn main:app \
  --host 127.0.0.1 \
  --port "${PORT:-8000}" \
  --workers 1
