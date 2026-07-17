@echo off
REM Launched weekly by Windows Task Scheduler ("RextTradingBot-Research"),
REM Sunday evenings before the trading week starts. Runs Claude Code
REM headlessly to research the watchlist on the open web and write
REM market_memory.json. pull_memory.py, called at every autopilot startup,
REM ingests whatever this produces into the market_memory DB table.
REM
REM SAFETY DESIGN (see CLAUDE.md) — two things were found and fixed while
REM building this:
REM 1. This account's global Claude Code settings were found to auto-run
REM    Bash commands not on an --allowedTools allowlist in headless mode.
REM    --tools (the loaded tool SET, not the approval layer) was verified
REM    to be a hard boundary instead: the agent below only ever has
REM    WebSearch/WebFetch/Write loaded — no Bash, no Read, no Edit — with
REM    --strict-mcp-config so none of this account's other MCP connectors
REM    (Gmail/Drive/Sellabot/etc.) load either.
REM 2. --tools restricts WHICH tools exist, not WHICH FILES Write can
REM    touch — so the agent is run with its cwd pointed at a fresh, empty
REM    scratch directory (SANDBOX below), never the real repo. Even in the
REM    worst case it can only ever produce one file in a throwaway folder;
REM    it never has the -ABILITY- to reach .env, autopilot.py, or git,
REM    regardless of what a malicious fetched page tries to inject.
REM --permission-mode auto is required for WebSearch/WebFetch/Write to
REM complete unattended (verified: acceptEdits covers Write but still
REM blocks WebSearch/WebFetch pending an approval nobody is present to
REM give; auto covers all three) — confirmed safe to combine with the
REM sandboxed cwd above since there's nothing there to damage, and the
REM same mode was the one used (implicitly, as the account default) during
REM the escape-attempt testing in CLAUDE.md, which it declined every time.
REM The watchlist lookup and the git add/commit/push are done here, by
REM this deterministic script, not by the agent — same "AI proposes, code
REM disposes" split as risk/checks.py. validate_memory.py is the gate:
REM nothing gets committed unless it passes.
REM No `pause` at the end: nobody is there to dismiss it.
title Rext TradingBot - Weekly Research
cd /d C:\Users\Rexton\Rext_TradingBot

for /f %%i in ('.venv\Scripts\python.exe -c "import datetime;print(datetime.date.today().isoformat())"') do set TODAY=%%i
set LOGFILE=research_run_%TODAY%.log
set SANDBOX=%TEMP%\rext_research_sandbox_%TODAY%

echo [%date% %time%] Starting weekly research pass... >> "%LOGFILE%"

for /f "delims=" %%w in ('.venv\Scripts\python.exe research\get_watchlist.py') do set WATCHLIST=%%w
if "%WATCHLIST%"=="" (
    echo [%date% %time%] Could not read watchlist from the database - aborting. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

if exist "%SANDBOX%" rd /s /q "%SANDBOX%"
mkdir "%SANDBOX%"
copy /y research\research_prompt.md "%SANDBOX%\prompt.md" >nul
echo %WATCHLIST% >> "%SANDBOX%\prompt.md"

pushd "%SANDBOX%"
type "prompt.md" | claude -p --tools "WebSearch,WebFetch,Write" --strict-mcp-config --permission-mode auto --output-format text >> "%~dp0%LOGFILE%" 2>&1
popd

if not exist "%SANDBOX%\market_memory.json" (
    echo [%date% %time%] Agent produced no output file - aborting. >> "%LOGFILE%"
    rd /s /q "%SANDBOX%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

copy /y "%SANDBOX%\market_memory.json" research\market_memory.json >nul
rd /s /q "%SANDBOX%"

.venv\Scripts\python.exe research\validate_memory.py >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] Research output failed validation - NOT committed. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

git add research/market_memory.json >> "%LOGFILE%" 2>&1
git commit -m "Weekly research pull: %TODAY%" >> "%LOGFILE%" 2>&1
git push >> "%LOGFILE%" 2>&1
if errorlevel 1 (
    echo [%date% %time%] git commit/push failed. >> "%LOGFILE%"
    .venv\Scripts\python.exe research\notify_result.py fail
    exit /b 1
)

echo [%date% %time%] Research run finished and pushed. >> "%LOGFILE%"
.venv\Scripts\python.exe research\notify_result.py ok
