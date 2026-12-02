# J-Link MCP

Connects the unified local `Jlink-MCP` server (stdio, Python 3.12) to DSH. It replaces the two
narrower servers (`Jlink-Commander`, `jlink-live-monitor`) as the *wired* MCP endpoint.

- Tools: exposed as `mcp__Jlink-MCP__*` - `cmd_*` (flash / CPU control / core registers / DWARF),
  `hss_*` (high-speed waveform sampling), `jlink_route` (auto-pick channel), `rtt` / `sv`
  (text logs and RTOS events; firmware instrumentation required).
- Engineering skill: `jlink-mcp`.

## Self-contained since v1.2.0

`jlink-mcp` now ships its own back ends at `scripts/_backend/jlink-commander/` and
`scripts/_backend/jlink-live-monitor/`, kept as siblings so their internal relative paths
(`bootstrap` `.deps`/`vendor`, `live_monitor/bridge.py` -> `../jlink-commander/scripts`) stay valid.

Resolution order inside `jlink_mcp.py`: environment override (only if that directory exists) ->
`_backend/<skill>/scripts` -> a sibling skill installed next to this one (legacy layout).

Consequences:

- `Jlink-Commander` and `jlink-live-monitor` are **no longer required** and can be deleted;
  they are retired as standalone MCP servers in this profile.
- No `JLINK_COMMANDER_SKILL_DIR` / `JLINK_LIVE_MONITOR_SKILL_DIR` env vars are needed; the server
  pins both process-wide to what it resolved, so a stale value cannot misroute a back end.

Power belongs to the IT6721 skill, not here. No J-Link GDB anywhere.
## Install on another machine

`cordis.patch.yml` embeds three absolute paths, so the committed file describes one machine only.
Regenerate it rather than editing by hand:

    .\install.ps1 -OutFile C:\temp\check.yml    # emit for diffing only
    .\install.ps1                               # rewrite the patch in place

It resolves `python` from PATH (rejecting the Microsoft Store alias stub) and the skill from
`%USERPROFILE%\.dsh\skills\<skill>`; override with `-Python` / `-SkillRoot`. On the machine this
was committed from, the generated file is byte-identical to the committed one.

## Using it outside DSH

The bundle is only an adapter: `cordis.patch.yml` is Cordis-specific and no other client parses
it. The server below is plain stdio JSON-RPC with no third-party imports, so any MCP client can
drive it:

```json
{
  "mcpServers": {
    "Jlink-MCP": {
      "command": "python",
      "args": ["C:/path/to/jlink-mcp/scripts/jlink_mcp.py"],
      "cwd": "C:/path/to/jlink-mcp/scripts",
      "env": { "PYTHONUTF8": "1" }
    }
  }
}
```

Neither layer names a model or provider: the same tools reach whichever model the host runs.
