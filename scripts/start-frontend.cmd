@echo off
setlocal
cd /d "%~dp0..\frontend"

rem Dev server: http://localhost:5173 with /api proxied to :8000
echo [frontend] cwd=%CD%
call npm run dev
