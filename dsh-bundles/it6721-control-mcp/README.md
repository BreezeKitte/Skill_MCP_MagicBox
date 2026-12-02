# IT6721 power supply

Connects the local `it6721-control` MCP server (stdio, Python standard library only) to DSH, so the
agent can drive the ITECH IT6721 bench supply: setpoints, output on/off, auto-tune, sequence scans,
CSV logging, and a built-in simulator for hardware-free runs.

- Tools: 20, exposed as `mcp__it6721-control__it6721_*`.
- Engineering skill: `it6721-control` (installed under the DSH user skill root).
- Safety envelope: 0-60 V / 0-8 A / 180 W limits, write frames only after a 20H remote-mode reply,
  global lock that lets only emergency stops through, TTL-level DB9 (never RS-232), port never hard-coded.

Limitation: the serial port is exclusive per process, so only one session should drive the supply at a
time.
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
    "it6721-control": {
      "command": "python",
      "args": ["C:/path/to/it6721-control/scripts/it6721_mcp.py"],
      "cwd": "C:/path/to/it6721-control/scripts",
      "env": { "PYTHONUTF8": "1" }
    }
  }
}
```

Neither layer names a model or provider: the same tools reach whichever model the host runs.
