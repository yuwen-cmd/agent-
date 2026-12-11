@echo off
rem Memory workspace-state CLI. Run from a project root.
rem Workspace root is resolved by server.py (ancestor .agent / git root / worktree);
rem pass --here to force the current directory. Override with AGENT_STATE_DB if needed.
python -X utf8 "%~dp0server\server.py" --cli %*
exit /b %ERRORLEVEL%
