"""Read-only helper: prints the current bot_settings.watchlist (line 1) and
watchlist_max_size (line 2), then exits. run_research.bat (trusted code,
not the sandboxed agent) calls this to know what the bot is currently
trading and how many new picks it can add, before composing the weekly
research prompt.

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
    print(settings["watchlist_max_size"])
