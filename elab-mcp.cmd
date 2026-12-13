@echo off
rem elab-mcp.cmd -- elab 驾驶舱的 MCP stdio 服务器入口（Windows）
rem 配置示例（宿主 MCP 配置）：
rem   command: <repo>\elab-mcp.cmd
rem   env:     ELAB_COCKPIT_URL / ELAB_COCKPIT_TOKEN（跨宿主机时必填令牌）
rem 注意：stdout 是协议通道，任何日志都只能走 stderr（本脚本与 server.py 已遵守）。
setlocal
set HERE=%~dp0
if "%ELAB_PYTHON%"=="" (set PY=python) else (set PY=%ELAB_PYTHON%)
set PYTHONPATH=%HERE%services;%PYTHONPATH%
if "%ELAB_ROOT%"=="" set ELAB_ROOT=%HERE:~0,-1%
"%PY%" -m elab_mcp.server %*
exit /b %ERRORLEVEL%
