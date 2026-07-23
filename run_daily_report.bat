@echo off
REM Launched each morning by Windows Task Scheduler
REM ("RextTradingBot-DailyReport", Tue-Sat 4:30am local - 15 min after
REM "RextTradingBot-Stop" force-kills the prior night's autopilot session,
REM same day-of-week list since Stop always ends the session that started
REM the preceding weekday evening). Sends a Telegram report covering that
REM session's trades and P&L, and writes a self-reflection note into
REM market_memory that future scan cycles read as background context (see
REM autopilot.build_market_data / CLAUDE.md).
REM
REM No dockerwait/pgwait loop here unlike start_autopilot_scheduled.bat -
REM Docker/Postgres/the dashboard stay up between sessions in this
REM project's local-first deployment model, so the DB should already be
REM reachable. daily_report.py's own try/except around the DB connection
REM is the safety net if that assumption is ever wrong (e.g. the laptop
REM restarted overnight) - it sends a distinct "DB unreachable" Telegram
REM message instead of crashing silently.
REM No `pause` at the end: nobody is there to dismiss it.
title Rext TradingBot - Daily Report
cd /d C:\Users\Rexton\Rext_TradingBot

for /f %%i in ('.venv\Scripts\python.exe -c "import datetime;print(datetime.date.today().isoformat())"') do set TODAY=%%i
set LOGFILE=daily_report_run_%TODAY%.log

echo [%date% %time%] Starting daily report... >> "%LOGFILE%"
.venv\Scripts\python.exe daily_report.py >> "%LOGFILE%" 2>&1
echo [%date% %time%] Daily report run finished. >> "%LOGFILE%"
