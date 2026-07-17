"""Ingests the weekly research JSON (research/market_memory.json, written
and git-pushed by the scheduled run_research.bat agent) into the
market_memory table. Called once at autopilot startup — never raises,
since a broken or missing research file must never block trading.

Usage: python research/pull_memory.py  (or import sync_market_memory)
"""
import json
import os
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv()

from db.connection import get_connection
from db.queries import memory_note_exists, upsert_market_memory

MEMORY_PATH = os.path.join(PROJECT_ROOT, "research", "market_memory.json")
_VALID_SENTIMENTS = (None, "bullish", "bearish", "neutral", "mixed")


def ingest_notes(cur, notes: list[dict]) -> int:
    """Upsert each note, skipping ones whose exact (ticker, category,
    summary) already exists — otherwise every autopilot restart within the
    same research week would re-insert the same rows. Checked per-note by
    exact content, not "matches the newest row for this ticker+category":
    a single research pass routinely writes several distinct notes under
    the same category (e.g. multiple 'macro' notes), so comparing against
    just the newest one would make the others look changed every time.
    Malformed notes are skipped individually so one bad entry doesn't drop
    the rest.
    """
    inserted = 0
    for note in notes:
        try:
            ticker = note.get("ticker") or None
            category = note["category"]
            summary = note["summary"]
        except KeyError as exc:
            print(f"[pull_memory] skipping note missing required field {exc}: {note!r}")
            continue
        if not summary:
            continue

        sentiment = note.get("sentiment")
        if sentiment not in _VALID_SENTIMENTS:
            print(f"[pull_memory] unknown sentiment {sentiment!r} on {ticker}/{category} — storing as null")
            sentiment = None

        if memory_note_exists(cur, ticker, category, summary):
            continue  # this exact note was already ingested

        try:
            upsert_market_memory(
                cur, ticker=ticker, category=category, summary=summary,
                detail=note.get("detail"), sentiment=sentiment, sources=note.get("sources") or [],
            )
            inserted += 1
        except Exception as exc:
            print(f"[pull_memory] failed to insert note for {ticker}/{category} (non-fatal): {exc}")
    return inserted


def sync_market_memory(do_git_pull: bool = True) -> int:
    """Best-effort: pull the latest research/market_memory.json from git,
    parse it, and upsert any new/changed notes. Never raises.
    """
    if do_git_pull:
        try:
            subprocess.run(
                ["git", "pull", "--ff-only"], cwd=PROJECT_ROOT,
                capture_output=True, timeout=30, check=False,
            )
        except Exception as exc:
            print(f"[pull_memory] git pull failed (non-fatal, using local file as-is): {exc}")

    try:
        with open(MEMORY_PATH, "r", encoding="utf-8") as f:
            notes = json.load(f).get("notes", [])
    except Exception as exc:
        print(f"[pull_memory] could not read {MEMORY_PATH} (non-fatal): {exc}")
        return 0

    if not notes:
        return 0

    try:
        with get_connection() as conn, conn.cursor() as cur:
            inserted = ingest_notes(cur, notes)
            conn.commit()
    except Exception as exc:
        print(f"[pull_memory] DB ingest failed (non-fatal): {exc}")
        return 0

    if inserted:
        print(f"[pull_memory] ingested {inserted} new/changed research note(s)")
    return inserted


if __name__ == "__main__":
    sync_market_memory()
