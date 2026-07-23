"""Daily Telegram report + self-reflection generator. Runs once each
morning after a live session (RextTradingBot-DailyReport scheduled task,
or run manually) -- never touches money, only reads already-recorded
Postgres data plus one read-only Webull balance call.

"AI proposes, code disposes": every fact the LLM sees (session state,
headline realized P&L) is computed here in Python first; the LLM only
narrates and reflects on what it's handed. A failure anywhere still sends
SOMETHING to Telegram (a deterministic fallback), and the market_memory
feedback write only ever happens after a genuinely successful LLM report.

Usage: python daily_report.py [--env test|my] [--date YYYY-MM-DD] [--dry-run]
"""
import argparse
import datetime as dt
import json
import os
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()

from autopilot import build_trade_client, first_account_id
from db.connection import get_connection
from db.queries import (
    get_autopilot_status,
    get_decisions_for_day,
    get_positions,
    get_settings,
    get_trades_for_day,
    upsert_market_memory,
)
from engine.daily_report import generate_report
from execution.trade_client import get_balance_summary
from notify import notify_telegram

TELEGRAM_HARD_LIMIT = 4000  # Telegram's real cap is 4096; leave a margin
_FILLED_STATUSES = ("filled", "partial")


def classify_session(decisions, status, report_day) -> str:
    """"ran" | "ran_zero_decisions" | "no_session" - computed in code so
    the LLM only ever narrates a fact it's handed, never infers it.
    """
    if decisions:
        return "ran"
    if status and status.get("last_scan_at"):
        last_scan_day = status["last_scan_at"]
        if hasattr(last_scan_day, "date"):
            last_scan_day = last_scan_day.date()
        if last_scan_day == report_day:
            return "ran_zero_decisions"
    return "no_session"


def _ascii_safe(text: str) -> str:
    """Defensive console-print guard: non-ASCII in console output has
    already corrupted this codebase twice this week under Windows' active
    codepage (a .bat REM comment, an apply_watchlist.py print). LLM-
    authored text is more likely than hand-written code to contain
    em-dashes/curly quotes, so sanitize before printing. Telegram and the
    DB write keep full UTF-8 - only this console/log print needs the guard.
    """
    return text.encode("ascii", errors="replace").decode("ascii")


def _to_jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def format_fallback_message(report_day, decisions, trades, realized_pnl_today, session_status) -> str:
    """Pure function: a deterministic, no-LLM report built only from
    whatever raw data was actually fetched - used whenever report
    generation itself fails, so the owner never gets silence instead of a
    report.
    """
    lines = [f"Rext TradingBot daily report for {report_day} (auto-generated, reflection unavailable):"]
    if session_status == "no_session":
        lines.append("No trading session appears to have run that day.")
    elif session_status == "ran_zero_decisions":
        lines.append("Session ran but logged zero decisions (stale quotes all night, or paused).")
    else:
        lines.append(f"{len(decisions)} decision(s) logged.")

    filled = [t for t in trades if t["status"] in _FILLED_STATUSES]
    if filled:
        lines.append(f"{len(filled)} fill(s):")
        for t in filled:
            pnl = f", pnl {t['realized_pnl']:+.2f}" if t.get("realized_pnl") is not None else ""
            lines.append(f"  {t['side']} {t['quantity']} {t['ticker']} @ {t['price']}{pnl}")
    else:
        lines.append("No fills.")
    lines.append(f"Realized P&L: {realized_pnl_today:+.2f}")
    return "\n".join(lines)


def build_context(env, report_day, decisions, trades, positions, settings, status, unrealized_pnl, realized_pnl_today):
    filled = [t for t in trades if t["status"] in _FILLED_STATUSES]
    non_filled = [t for t in trades if t["status"] not in _FILLED_STATUSES]
    session_status = classify_session(decisions, status, report_day)
    context = {
        "env": env,
        "day": str(report_day),
        "session_status": session_status,
        "paused": bool(settings["paused"]) if settings else None,
        "watchlist": settings["watchlist"] if settings else None,
        "last_error": status.get("last_error") if status else None,
        "decisions": decisions,
        "trades_filled": filled,
        "trades_not_filled": non_filled,
        "realized_pnl_today": realized_pnl_today,
        "unrealized_pnl": unrealized_pnl,
        "open_positions": positions,
    }
    return session_status, json.dumps(context, default=_to_jsonable)


def _fetch_unrealized_pnl(env):
    """Best-effort Webull balance read, live env only. Never fatal - the
    report just omits this line if Webull's unreachable at report time."""
    if env != "my":
        return None
    try:
        trade_client = build_trade_client()
        account_id = os.environ.get("WEBULL_ACCOUNT_ID") or first_account_id(trade_client)
        balance = get_balance_summary(account_id, trade_client)
        return float(balance.get("total_unrealized_profit_loss") or 0)
    except Exception as exc:
        print(f"[daily_report] could not fetch unrealized P&L (non-fatal): {exc}")
        return None


def run(env, report_day, dry_run=False):
    try:
        with get_connection() as conn, conn.cursor() as cur:
            decisions = get_decisions_for_day(cur, env, report_day)
            trades = get_trades_for_day(cur, env, report_day)
            positions = get_positions(cur, env)
            settings = get_settings(cur)
            status = get_autopilot_status(cur)
            conn.commit()  # get_settings may insert the default row
    except Exception as exc:
        print(f"[daily_report] DB unreachable, cannot generate a report: {exc}")
        if not dry_run:
            notify_telegram(
                "Rext TradingBot: couldn't generate today's report (DB unreachable) - "
                "check daily_report_run_*.log."
            )
        return

    realized_pnl_today = float(sum((t["realized_pnl"] or Decimal(0)) for t in trades))
    unrealized_pnl = _fetch_unrealized_pnl(env)
    session_status, context_json = build_context(
        env, report_day, decisions, trades, positions, settings, status, unrealized_pnl, realized_pnl_today,
    )

    try:
        result = generate_report(context_json)
    except Exception as exc:
        print(f"[daily_report] report generation failed, sending fallback: {exc}")
        message = format_fallback_message(report_day, decisions, trades, realized_pnl_today, session_status)
        print(_ascii_safe(message))
        if not dry_run:
            notify_telegram(message)
        return

    print(_ascii_safe(result.telegram_message))
    print("--- memory summary ---")
    print(_ascii_safe(result.memory_summary))

    if dry_run:
        print("[daily_report] --dry-run: no Telegram send, no market_memory write")
        return

    notify_telegram(result.telegram_message[:TELEGRAM_HARD_LIMIT])

    try:
        with get_connection() as conn, conn.cursor() as cur:
            upsert_market_memory(
                cur, ticker=None, category="reflection",
                summary=result.memory_summary, detail=result.memory_detail, sentiment=None,
            )
            conn.commit()
    except Exception as exc:
        print(f"[daily_report] could not write reflection to market_memory (non-fatal, Telegram already sent): {exc}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", default=os.environ.get("WEBULL_ENV", "my"), choices=["test", "my"])
    parser.add_argument("--date", help="YYYY-MM-DD (UTC), defaults to today")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    target_day = dt.date.fromisoformat(args.date) if args.date else dt.datetime.now(dt.timezone.utc).date()
    run(args.env, target_day, dry_run=args.dry_run)
