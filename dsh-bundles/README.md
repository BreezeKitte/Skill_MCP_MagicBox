# dsh-bundles

Configuration-only DSH bundles that connect two local stdio MCP servers to DeepSeek Harness.
A bundle here does nothing but insert one `@deepseek-ai/dsh-mcp-client` row; all real logic lives
in the MCP servers themselves (`../jlink-mcp`, `../it6721-control`).

| Bundle | Server | Tools |
|---|---|---|
| `jlink-mcp/` | `Jlink-MCP` | 16 - `cmd_*` flash / CPU / DWARF, `hss_*` high-speed sampling, `rtt`, `sv` |
| `it6721-control-mcp/` | `it6721-control` | 20 - IT6721 bench supply: setpoints, output, sequences, CSV |

## Not model-specific

Nothing in these bundles names a model, provider, routing rule, or prompt. Any agent running
inside DSH gets the same tools, whichever model drives it.

They are, however, **DSH-specific**: `dsh.bundle.patch` and the Cordis patch dialect have no
equivalent in Claude Code, Cursor, or Cline. The portable layer is the MCP server itself - plain
stdio JSON-RPC over the Python standard library - so any MCP client can drive it. Each bundle
README shows the five-line configuration.

## Machine-specific values

`cordis.patch.yml` pins three absolute paths: the interpreter, the server script, and the working
directory. That file therefore describes exactly one machine. Do not hand-edit it - run the
bundle's `install.ps1`, which fills the values in from the machine it runs on and validates that
the interpreter and entry point exist first.

    .\jlink-mcp\install.ps1 -OutFile C:\temp\check.yml    # emit for diffing only
    .\jlink-mcp\install.ps1                               # rewrite the live patch

## How they are installed

The desktop profile links these directories with junctions, so **editing a file here edits the
live configuration**; reload the profile to apply it:

    breeze-jlink-mcp          -> dsh-bundles/jlink-mcp
    breeze-it6721-control-mcp -> dsh-bundles/it6721-control-mcp

## Retired

`_retired/` keeps the former `breeze-jlink-commander-mcp` bundle for reference. Its server was
merged into `Jlink-MCP` v1.2.0, so the bundle is no longer installed, linked, or loaded.
