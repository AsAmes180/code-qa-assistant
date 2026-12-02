@echo off
setlocal
cd /d "%~dp0..\backend"

rem Local dev: use SQLite demo db instead of default PostgreSQL
set DATABASE_URL=sqlite:///./data/demo.db
set DATA_DIR=./data
set APP_ENV=dev

rem Force UTF-8 as the default codec for Python and child processes.
rem Without this, Chinese Windows falls back to cp936/GBK: subprocess output from
rem git (UTF-8 branch names / messages) fails to decode, the reader thread dies and
rem stdout silently becomes None. See git_service._PROC_TEXT_KW.
set PYTHONUTF8=1

rem Prefer project venv (created by: uv venv .venv --python 3.13)
set PY=python
if exist "%~dp0..\.venv\Scripts\python.exe" set PY=%~dp0..\.venv\Scripts\python.exe

echo [backend] cwd=%CD%
echo [backend] DATABASE_URL=%DATABASE_URL%
echo [backend] python=%PY%

"%PY%" -m uvicorn app.main:app --port 8000 --log-level warning --reload
