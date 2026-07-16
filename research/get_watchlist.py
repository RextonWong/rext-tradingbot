"""Read-only helper: prints the current bot_settings.watchlist as a
comma-separated line and exits. Used by the weekly research agent
(run_research.bat) so it researches whatever the bot is actually trading
right now, without needing raw SQL access — the research agent's Bash
allowlist only permits running this script, not arbitrary queries.

Usage: python research/get_watchlist.py
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv()

from db.connection import get_connection
from db.queries import get_settings

if __name__ == "__main__":
    with get_connection() as conn, conn.cursor() as cur:
        settings = get_settings(cur)
        conn.commit()  # get_settings may insert the default row
    print(settings["watchlist"])
