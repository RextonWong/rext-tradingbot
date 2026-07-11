@echo off
REM Launched by Windows Task Scheduler ("RextTradingBot-Stop") each morning
REM after the US market closes. Stops the autopilot only -- Docker/Postgres/
REM dashboard are left running so the dashboard stays viewable during the day.
REM
REM Force-kill rather than a graceful signal: Windows has no simple built-in
REM way to send Ctrl+C to a specific background process, and the single-
REM instance lock (autopilot.lock) already tolerates a killed-not-exited
REM process cleanly -- the next start detects the PID is gone and takes over.
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*autopilot.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Autopilot stopped (%date% %time%).
