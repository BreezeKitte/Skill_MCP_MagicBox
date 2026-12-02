#Requires -Version 5.1
<#
.SYNOPSIS
    Regenerates this bundle's cordis.patch.yml for the machine it runs on.

.DESCRIPTION
    cordis.patch.yml holds three machine-specific values: the Python interpreter,
    the MCP server script, and its working directory. This script fills them in from
    the current machine instead of keeping one person's absolute paths in the repo.

    Nothing else in the bundle is machine-specific, and the bundle is model-agnostic:
    it only inserts the stock @deepseek-ai/dsh-mcp-client row.

.PARAMETER Python
    Interpreter to use. Defaults to the `python` found on PATH.

.PARAMETER SkillRoot
    Directory containing scripts\jlink_mcp.py. Defaults to %USERPROFILE%\.dsh\skills\jlink-mcp.

.PARAMETER OutFile
    Where to write. Defaults to the bundle's own cordis.patch.yml. Point it elsewhere
    to diff without touching the live configuration.

.EXAMPLE
    .\install.ps1 -OutFile C:\temp\generated.yml
    Emit for diffing only.

.EXAMPLE
    .\install.ps1
    Rewrite the live cordis.patch.yml. Reload the DSH profile afterwards.
#>
[CmdletBinding()]
param(
    [string]$Python,
    [string]$SkillRoot,
    [string]$OutFile
)

$ErrorActionPreference = 'Stop'

# --- per-bundle constants ---------------------------------------------------
$rowId      = 'jlink-mcp'
$serverName = 'Jlink-MCP'
$skillName  = 'jlink-mcp'
$entryPoint = 'jlink_mcp.py'
$timeoutMs  = 30000
# ---------------------------------------------------------------------------

$bundleDir = $PSScriptRoot
if (-not $OutFile) { $OutFile = Join-Path $bundleDir 'cordis.patch.yml' }

if (-not $Python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { throw 'python not found on PATH. Pass -Python <path-to-python.exe>.' }
    if ($cmd.Source -like '*\WindowsApps\*') {
        throw "Resolved '$($cmd.Source)', which is the Microsoft Store alias stub, not a real interpreter. Pass -Python <path-to-python.exe>."
    }
    $Python = $cmd.Source
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python interpreter not found: $Python" }

if (-not $SkillRoot) { $SkillRoot = Join-Path $env:USERPROFILE ".dsh\skills\$skillName" }
$entry = Join-Path (Join-Path $SkillRoot 'scripts') $entryPoint
if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) {
    throw "Entry point not found: $entry. Install the '$skillName' skill first, or pass -SkillRoot <dir>."
}
$scriptDir = Split-Path -Parent $entry

# Backslashes are literal inside YAML single quotes, so paths are emitted as-is.
$yaml = @"
- insert:
    - id: $rowId
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: $serverName
        transport: stdio
        command: '$Python'
        args:
          - '$entry'
        cwd: '$scriptDir'
        env:
          PYTHONUTF8: '1'
        failOnStartupError: true
        startupTimeoutMs: $timeoutMs
"@

$dir = Split-Path -Parent $OutFile
if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$yaml = $yaml.TrimEnd() + "`n"
[System.IO.File]::WriteAllText($OutFile, $yaml, [System.Text.UTF8Encoding]::new($false))

Write-Host "wrote   $OutFile"
Write-Host "command $Python"
Write-Host "args    $entry"
Write-Host "cwd     $scriptDir"
