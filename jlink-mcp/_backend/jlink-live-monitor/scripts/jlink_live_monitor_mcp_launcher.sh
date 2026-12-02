#!/usr/bin/env bash
# Jlink-Live-Monitor MCP launcher (POSIX)
# Locates a Python 3.10+ interpreter and starts the MCP server.
# Usage: set the connector "command" to the absolute path of THIS file.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -n "${JLINK_LIVE_PY:-}" ] && command -v "$JLINK_LIVE_PY" >/dev/null 2>&1; then
  PY="$JLINK_LIVE_PY"
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "[Jlink-Live-Monitor] ERROR: no Python interpreter found. Install Python 3.10+." >&2
  exit 1
fi

exec "$PY" "$DIR/jlink_live_monitor_mcp.py"
