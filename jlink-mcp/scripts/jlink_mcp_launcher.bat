@echo off
setlocal EnableDelayedExpansion
REM Jlink-MCP launcher (Windows). No username / absolute Python path hardcoded.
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
  echo [Jlink-MCP] ERROR: no Python interpreter found. Install Python 3.10+. 1>&2
  exit /b 1
)
"%PY%" "%~dp0jlink_mcp.py"
