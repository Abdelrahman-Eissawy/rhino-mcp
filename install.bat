@echo off
rem Double-click me. Installs the Rhino MCP server and adds it to Claude Desktop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
echo.
pause
