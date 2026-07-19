"""Applies the weekly research agent's candidate watchlist
(research/watchlist_candidates.json, already structurally validated by
validate_watchlist.py) to bot_settings.watchlist. This is the deterministic
"code disposes" half of the split — the agent only ever proposes tickers by
name; nothing it writes is trusted as tradable until re-verified here
against live Webull data.

Three gates, any one of which drops a candidate without aborting the rest:
1. Tradability — a real quote fetch succeeds (catches hallucinated/
   delisted/mistyped tickers).
2. Liquidity — average dollar volume over the last ~30 sessions clears
   MIN_AVG_DOLLAR_VOLUME (nothing else in the pipeline stops a thinly-
   traded name from being accepted just because it happened to quote once,
   and the universe here is explicitly unrestricted down to micro-caps).
3. Data sanity — data.indicators.has_implausible_gap, guarding against an
   unadjusted split silently corrupting the liquidity math.

A ticker with an open position (env='my' OR env='test' — bot_settings has
no env column, it's one shared row) is NEVER dropped from the watchlist
and NEVER counts against watchlist_max_size, even if this week's research
doesn't pick it again — otherwise the bot would lose the ability to ever
scan/manage/exit it. This can legitimately make the effective watchlist
bigger than the cap; that is intended, not a bug to "fix" later.

Usage: python research/apply_watchlist.py [--dry-run] [path]
"""
import argparse
import json
import os
import sys
import time
from decimal import Decimal

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv()

from data.bars import get_daily_bars
from data.indicators import has_implausible_gap, ticker_indicators, volume_anomaly
from data.quotes import get_quotes
from db.connection import get_connection
from db.queries import get_position_snapshot, get_settings, update_settings
from notify import notify_telegram

CANDIDATES_PATH = os.path.join(PROJECT_ROOT, "research", "watchlist_candidates.json")
MIN_AVG_DOLLAR_VOLUME = 1_000_000.0  # below this, a name isn't practically tradable on a small account
LIQUIDITY_LOOKBACK_BARS = 30

# A candidate list means several back-to-back per-ticker quote+bars calls,
# unlike the old fixed 5-name watchlist. Webull's real rate limit was hit on
# the first live run (2026-07-19): 3 of 8 candidates came back HTTP 429 and
# were wrongly treated as "doesn't exist" before this existed. A throttled
# request must never be scored the same as a genuinely untradable ticker.
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SECONDS = 3.0
INTER_CANDIDATE_DELAY_SECONDS = 1.0


def _is_rate_limited(exc: Exception) -> bool:
    text = str(exc)
    return "429" in text or "TOO_MANY_REQUESTS" in text


def _call_with_retry(fn, *args, **kwargs):
    last_exc = None
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if not _is_rate_limited(exc):
                raise
            last_exc = exc
            if attempt < RATE_LIMIT_RETRIES:
                print(f"[apply_watchlist] rate-limited, retrying in {RATE_LIMIT_BACKOFF_SECONDS * (attempt + 1):.0f}s...")
                time.sleep(RATE_LIMIT_BACKOFF_SECONDS * (attempt + 1))
    raise last_exc


def _load_candidates(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f).get("candidates", [])


def _is_tradable(ticker: str, quotes_fn, bars_fn) -> bool:
    """Live quote + liquidity + data-sanity gate for one candidate. Any
    failure (network, missing data, thin liquidity, implausible gap) means
    "no", never raises -- except a rate-limit, which retries instead of
    counting against the ticker.
    """
    try:
        _call_with_retry(quotes_fn, [ticker])
    except Exception as exc:
        print(f"[apply_watchlist] {ticker}: not tradable (quote fetch failed: {exc})")
        return False

    try:
        bars = _call_with_retry(bars_fn, [ticker], LIQUIDITY_LOOKBACK_BARS).get(ticker) or []
    except Exception as exc:
        print(f"[apply_watchlist] {ticker}: rejected (bars fetch failed: {exc})")
        return False
    if not bars:
        print(f"[apply_watchlist] {ticker}: rejected (no bar history available to check liquidity)")
        return False

    if has_implausible_gap(bars):
        print(f"[apply_watchlist] {ticker}: rejected (implausible price gap - possible unadjusted split)")
        return False

    vol = volume_anomaly(bars)
    close = ticker_indicators(bars).get("close")
    avg_volume = vol.get("avg_volume")
    if avg_volume is None or close is None:
        print(f"[apply_watchlist] {ticker}: rejected (not enough bar history to compute average volume)")
        return False
    avg_dollar_volume = avg_volume * close
    if avg_dollar_volume < MIN_AVG_DOLLAR_VOLUME:
        print(f"[apply_watchlist] {ticker}: rejected (avg dollar volume ${avg_dollar_volume:,.0f} below ${MIN_AVG_DOLLAR_VOLUME:,.0f} floor)")
        return False

    return True


def _held_tickers(cur) -> set[str]:
    held = set()
    for env in ("my", "test"):
        for ticker, pos in get_position_snapshot(cur, env).items():
            if Decimal(str(pos["quantity"])) > 0:
                held.add(ticker)
    return held


def apply_watchlist(cur, candidates_path=CANDIDATES_PATH, quotes_fn=get_quotes,
                    bars_fn=get_daily_bars, cap=None, dry_run=False) -> dict:
    """Returns a diff dict describing what changed (or why nothing did).
    The caller owns the connection lifecycle (commit) and notification —
    this function only touches bot_settings via update_settings, and only
    when dry_run is False.
    """
    settings = get_settings(cur)
    current_watchlist = {t.strip().upper() for t in (settings["watchlist"] or "").split(",") if t.strip()}
    cap = cap if cap is not None else settings["watchlist_max_size"]
    held = _held_tickers(cur)

    raw_candidates = []
    for c in _load_candidates(candidates_path):
        try:
            ticker = str(c["ticker"]).strip().upper()
            confidence = float(c.get("confidence") or 0)
        except (KeyError, TypeError, ValueError) as exc:
            print(f"[apply_watchlist] skipping malformed candidate {c!r}: {exc}")
            continue
        if ticker:
            raw_candidates.append((ticker, confidence))
    raw_candidates.sort(key=lambda tc: tc[1], reverse=True)

    validated = []
    for i, (ticker, _) in enumerate(raw_candidates):
        if i > 0:
            time.sleep(INTER_CANDIDATE_DELAY_SECONDS)  # spread out the API calls, don't trip the rate limit at all
        if _is_tradable(ticker, quotes_fn, bars_fn):
            validated.append(ticker)
    new_picks = validated[:cap]

    if not new_picks:
        diff = {
            "skipped": True,
            "reason": "no tradable candidates this week",
            "watchlist": sorted(current_watchlist),
        }
        print(f"[apply_watchlist] no tradable candidates - watchlist left unchanged ({len(current_watchlist)} tickers)")
        return diff

    final = sorted(set(new_picks) | held)
    added = sorted(set(final) - current_watchlist)
    removed = sorted(current_watchlist - set(final))
    kept_for_open_position = sorted(held - set(new_picks))

    diff = {
        "skipped": False,
        "added": added,
        "removed": removed,
        "kept_for_open_position": kept_for_open_position,
        "watchlist": final,
    }

    if not dry_run:
        update_settings(cur, watchlist=",".join(final))

    return diff


def format_notification(diff: dict) -> str:
    # Plain ASCII only -- this gets printed to a Windows console (cp1252 by
    # default under the scheduled task) as well as sent to Telegram, and
    # the console print crashes outright on unencodable characters.
    if diff["skipped"]:
        return (
            f"Weekly watchlist: {diff['reason']} - kept the existing "
            f"{len(diff['watchlist'])}-ticker watchlist unchanged."
        )
    lines = ["Weekly watchlist update:"]
    if diff["added"]:
        lines.append("ADDED: " + ", ".join(diff["added"]))
    if diff["removed"]:
        lines.append("REMOVED: " + ", ".join(diff["removed"]))
    if diff["kept_for_open_position"]:
        lines.append("KEPT (open position, doesn't count against the cap): " + ", ".join(diff["kept_for_open_position"]))
    lines.append("New watchlist: " + ", ".join(diff["watchlist"]))
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", default=CANDIDATES_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with get_connection() as conn, conn.cursor() as cur:
        result = apply_watchlist(cur, args.path, dry_run=args.dry_run)
        if not args.dry_run:
            conn.commit()

    message = format_notification(result)
    print(message)
    if not args.dry_run:
        notify_telegram(message)
    else:
        print("[apply_watchlist] --dry-run: no DB write, no Telegram notification sent")
