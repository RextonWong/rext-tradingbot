@echo off
title Rext TradingBot - Autopilot
cd /d C:\Users\Rexton\Rext_TradingBot

echo [1/4] Waiting for Docker (starting it if needed)...
:dockerwait
docker info >nul 2>&1
if errorlevel 1 (
    tasklist /FI "IMAGENAME eq Docker Desktop.exe" 2>nul | find /I "Docker Desktop.exe" >nul || start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    timeout /t 5 /nobreak >nul
    goto dockerwait
)

echo [2/4] Starting database...
docker start rext-tradingbot-db >nul 2>&1
:pgwait
docker exec rext-tradingbot-db pg_isready -U user -d rext_tradingbot >nul 2>&1
if errorlevel 1 (
    timeout /t 2 /nobreak >nul
    goto pgwait
)

echo [3/4] Starting dashboard at http://localhost:8501 ...
curl -sf http://localhost:8501/_stcore/health >nul 2>&1
if errorlevel 1 (
    start "Rext TradingBot - Dashboard" /min cmd /c ".venv\Scripts\python.exe -m streamlit run ui/dashboard.py --server.headless true --server.port 8501"
)

echo [4/4] Starting autopilot...
.venv\Scripts\python.exe autopilot.py

echo.
echo Autopilot exited.
pause
