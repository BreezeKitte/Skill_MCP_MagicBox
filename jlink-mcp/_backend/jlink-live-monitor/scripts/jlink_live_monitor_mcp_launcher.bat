@echo off
setlocal EnableDelayedExpansion
REM ---------------------------------------------------------------------------
REM Jlink-Live-Monitor MCP launcher (Windows)
REM Auto-locates Python (prefer WorkBuddy bundled, then system PATH) and starts
REM the MCP server. MCP script path is derived from %~dp0, so this skill can be
REM shared without hardcoding any username / Python version path.
REM Usage: set the connector "command" to the absolute path of THIS file.
REM ---------------------------------------------------------------------------
set "WB=%USERPROFILE%\.workbuddy\binaries\python\versions"
set "PY="
if exist "%WB%" (
  for /f "delims=" %%d in ('dir /b /ad /o-n "%WB%" 2^>nul') do (
    if not defined PY if exist "%WB%\%%d\python.exe" set "PY=%WB%\%%d\python.exe"
  )
)
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY ( where py      >nul 2>nul && set "PY=py" )
if not defined PY (
  echo [Jlink-Live-Monitor] ERROR: no Python interpreter found. Install Python 3.10+ or use WorkBuddy. 1>&2
  exit /b 1
)
"%PY%" "%~dp0jlink_live_monitor_mcp.py"
