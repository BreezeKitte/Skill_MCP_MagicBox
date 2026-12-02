#!/usr/bin/env sh
# HSS-only lightweight launcher: only hss_* tools, no jlink-commander bridge.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if command -v python3 >/dev/null 2>&1; then
  exec python3 "$DIR/jlink_live_monitor_mcp.py" --hss-only
elif command -v python >/dev/null 2>&1; then
  exec python "$DIR/jlink_live_monitor_mcp.py" --hss-only
fi
echo "[Jlink-Live-Monitor/HSS] ERROR: Python 3 not found." >&2
exit 1
