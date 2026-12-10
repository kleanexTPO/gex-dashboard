@echo off
rem Starts the GEX dashboard and opens it in your browser.
rem Uses Schwab real-time data if you have run "schwab.py setup", otherwise CBOE delayed data.
cd /d "%~dp0"
set PY=python
where py >nul 2>nul && set PY=py -3
rem already running? just open the page
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8050/api/meta | Out-Null; exit 0 } catch { exit 1 }" && (start "" http://localhost:8050 & exit /b)
start "" cmd /c "timeout /t 4 >nul & start http://localhost:8050"
%PY% server.py --refresh 30
