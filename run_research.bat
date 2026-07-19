@echo off
REM Launched weekly by Windows Task Scheduler ("RextTradingBot-Research"),
REM Sunday evenings before the trading week starts. Runs Claude Code
REM headlessly (Opus model) to screen the open market for the best current
REM opportunities AND research the tickers that matter this week, writing
REM watchlist_candidates.json and market_memory.json. apply_watchlist.py
REM (trusted code, not the agent) validates candidates against LIVE
REM tradability/liquidity data and updates bot_settings.watchlist directly
REM - takes effect on the autopilot's very next scan cycle, no restart
REM needed. pull_memory.py, called at every autopilot startup, separately
REM ingests market_memory.json into the market_memory DB table.
REM
REM SAFETY DESIGN (see CLAUDE.md) - carried forward from the original
REM research pipeline, same reasoning applies to the now-unrestricted
REM screening step:
REM 1. This account's global Claude Code settings were found to auto-run
REM    Bash commands not on an --allowedTools allowlist in headless mode.
REM    --tools (the loaded tool SET, not the approval layer) was verified
REM    to be a hard boundary instead: the agent below only ever has
REM    WebSearch/WebFetch/Write loaded - no Bash, no Read, no Edit - with
REM    --strict-mcp-config so none of this account's other MCP connectors
REM    (Gmail/Drive/Sellabot/etc.) load either.
REM 2. --tools restricts WHICH tools exist, not WHICH FILES Write can
REM    touch - so the agent runs with its cwd pointed at a fresh, empty
REM    scratch directory (SANDBOX below), never the real repo. Even in the
REM    worst case it can only ever produce files in a throwaway folder; it
REM    never has the -ABILITY- to reach .env, autopilot.py, or git,
REM    regardless of what a malicious fetched page tries to inject.
REM --permission-mode auto is required for WebSearch/WebFetch/Write to
REM complete unattended (acceptEdits covers Write but still blocks
REM WebSearch/WebFetch pending an approval nobody is present to give).
REM The watchlist/cap lookup, both JSON validations, the git commit/push,
REM and the live tradability re-check all happen here, in trusted code the
REM agent never touches - same "AI proposes, code disposes" split as
REM risk/checks.py. Nothing gets committed unless it validates; nothing
REM gets applied to the real watchlist unless it re-validates live.
REM No `pause` at the end: nobody is there to dismiss it.
title Rext TradingBot - Weekly Research
cd /d C:\Users\Rexton\Rext_TradingBot

REM First real run of the new market-screening step stays in dry-run for
REM the apply stage (see the plan's Verification section) -- the owner
REM reviews one real Opus-generated candidate list before it can ever
REM change the live watchlist. Remove this line once that review is done.
set APPLY_DRY_RUN=--dry-run

for /f %%i in ('.venv\Scripts\python.exe -c "import datetime;print(datetime.date.today().isoformat())"') do set TODAY=%%i
set LOGFILE=research_run_%TODAY%.log
set SANDBOX=%TEMP%\rext_research_sandbox_%TODAY%

echo [%date% %time%] Starting weekly research pass... >> "%LOGFILE%"

set WATCHLIST=
set MAXCANDIDATES=
for /f "delims=" %%L in ('.venv\Scripts\python.exe research\get_watchlist.py') do (
    if not defined WATCHLIST (set WATCHLIST=%%L) else if not defined MAXCANDIDATES (set MAXCANDIDATES=%%L)
)
if "%WATCHLIST%"=="" (
    echo [%date% %time%] Could not read watchlist from the database - aborting. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

if exist "%SANDBOX%" rd /s /q "%SANDBOX%"
mkdir "%SANDBOX%"
copy /y research\research_prompt.md "%SANDBOX%\prompt.md" >nul
echo Current watchlist: %WATCHLIST% >> "%SANDBOX%\prompt.md"
echo Maximum NEW picks allowed: %MAXCANDIDATES% >> "%SANDBOX%\prompt.md"

pushd "%SANDBOX%"
type "prompt.md" | claude -p --model opus --tools "WebSearch,WebFetch,Write" --strict-mcp-config --permission-mode auto --output-format text >> "%~dp0%LOGFILE%" 2>&1
popd

if not exist "%SANDBOX%\market_memory.json" (
    echo [%date% %time%] Agent produced no market_memory.json - aborting. >> "%LOGFILE%"
    rd /s /q "%SANDBOX%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)
if not exist "%SANDBOX%\watchlist_candidates.json" (
    echo [%date% %time%] Agent produced no watchlist_candidates.json - aborting. >> "%LOGFILE%"
    rd /s /q "%SANDBOX%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

copy /y "%SANDBOX%\market_memory.json" research\market_memory.json >nul
copy /y "%SANDBOX%\watchlist_candidates.json" research\watchlist_candidates.json >nul
rd /s /q "%SANDBOX%"

.venv\Scripts\python.exe research\validate_memory.py >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] market_memory.json failed validation - NOT committed. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail "Rext TradingBot: weekly research invalid (market_memory.json), nothing committed - check research_run_*.log."
    exit /b 1
)
.venv\Scripts\python.exe research\validate_watchlist.py >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] watchlist_candidates.json failed validation - NOT committed. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail "Rext TradingBot: weekly research invalid (watchlist_candidates.json), nothing committed - check research_run_*.log."
    exit /b 1
)

git add research/market_memory.json research/watchlist_candidates.json >> "%LOGFILE%" 2>&1
git commit -m "Weekly research pull: %TODAY%" >> "%LOGFILE%" 2>&1
git push >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] git commit/push failed. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail "Rext TradingBot: weekly research git commit/push FAILED - check research_run_*.log."
    exit /b 1
)

.venv\Scripts\python.exe research\apply_watchlist.py %APPLY_DRY_RUN% >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] apply_watchlist.py failed - research committed but NOT applied. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail "Rext TradingBot: weekly research committed but NOT applied (apply_watchlist.py failed) - rerun research\apply_watchlist.py once the DB is reachable."
    exit /b 1
)

echo [%date% %time%] Research run finished, committed, and applied. >> "%LOGFILE%"
.venv\Scripts\python.exe research\notify_result.py ok
