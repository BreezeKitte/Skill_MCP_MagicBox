#!/usr/bin/env sh
# Jlink-MCP launcher (POSIX). No username / absolute path hardcoded.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if command -v python3 >/dev/null 2>&1; then
  exec python3 "$DIR/jlink_mcp.py"
elif command -v python >/dev/null 2>&1; then
  exec python "$DIR/jlink_mcp.py"
fi
echo "[Jlink-MCP] ERROR: Python 3 not found." >&2
exit 1
