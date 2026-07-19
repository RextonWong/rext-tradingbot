"""Telegram ping for the weekly research run's outcome — called from
run_research.bat so a silent failure on an unattended laptop doesn't go
unnoticed for a week. Best-effort, same as every other notify_telegram
caller in this project.

Usage: python research/notify_result.py <ok|fail> ["custom message"]
An optional second argument overrides the default message — used to
distinguish different failure points (e.g. "research invalid, nothing
committed" vs. "committed but not applied") whose recovery actions differ.
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv()

from notify import notify_telegram

if __name__ == "__main__":
    status = sys.argv[1] if len(sys.argv) > 1 else "ok"
    reason = sys.argv[2] if len(sys.argv) > 2 else None
    if status == "fail":
        notify_telegram(reason or "Rext TradingBot: weekly research run FAILED - check research_run_*.log on the laptop.")
    else:
        notify_telegram(reason or "Rext TradingBot: weekly research pass completed.")
