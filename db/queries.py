from decimal import Decimal

from psycopg2.extras import Json

from accounting import apply_fill


def get_positions(cur, env):
    cur.execute(
        "SELECT ticker, quantity, avg_cost, realized_pnl, updated_at "
        "FROM positions WHERE env = %s ORDER BY ticker",
        (env,),
    )
    return cur.fetchall()


def get_recent_decisions(cur, env, limit=20):
    cur.execute(
        "SELECT created_at, ticker, action, status, proposed_size, approved_size, "
        "confidence, risk_veto_reason, reasoning FROM decisions WHERE env = %s "
        "ORDER BY created_at DESC LIMIT %s",
        (env, limit),
    )
    return cur.fetchall()


def get_recent_fills_for_ticker(cur, env, ticker, hours=24):
    """This ticker's fills in the last N hours, newest first — drives the
    anti-churn cooldowns and is shown to the decision engine so it knows it
    just traded this instrument.
    """
    cur.execute(
        "SELECT side, quantity, price, realized_pnl, filled_at FROM trades "
        "WHERE env = %s AND ticker = %s AND status IN ('filled', 'partial') "
        "AND filled_at > now() - make_interval(hours => %s) "
        "ORDER BY filled_at DESC",
        (env, ticker, hours),
    )
    return cur.fetchall()


def get_recent_trades(cur, env, limit=20):
    cur.execute(
        "SELECT created_at, filled_at, ticker, side, quantity, price, status, realized_pnl "
        "FROM trades WHERE env = %s ORDER BY created_at DESC LIMIT %s",
        (env, limit),
    )
    return cur.fetchall()


def get_decisions_for_day(cur, env, day=None):
    """All decisions (including HOLD/vetoed/failed) on the given UTC
    calendar day, oldest first — day=None means today (UTC). Unlike
    get_recent_decisions (most-recent-N), this is a full day's audit trail
    for the daily report, so the reflection sees everything that happened,
    not just a tail window.
    """
    cur.execute(
        "SELECT created_at, ticker, action, status, proposed_size, approved_size, "
        "confidence, risk_veto_reason, reasoning FROM decisions WHERE env = %s "
        "AND date_trunc('day', created_at AT TIME ZONE 'UTC') = "
        "COALESCE(%s, date_trunc('day', now() AT TIME ZONE 'UTC')) "
        "ORDER BY created_at ASC",
        (env, day),
    )
    return cur.fetchall()


def get_trades_for_day(cur, env, day=None):
    """All trade attempts (any status - filled, rejected, cancelled) on the
    given UTC calendar day, oldest first. Scoped by created_at (not
    filled_at) so a rejected order still shows up for the report to
    reflect on, even though it never got a filled_at.
    """
    cur.execute(
        "SELECT created_at, filled_at, ticker, side, quantity, price, status, realized_pnl "
        "FROM trades WHERE env = %s "
        "AND date_trunc('day', created_at AT TIME ZONE 'UTC') = "
        "COALESCE(%s, date_trunc('day', now() AT TIME ZONE 'UTC')) "
        "ORDER BY created_at ASC",
        (env, day),
    )
    return cur.fetchall()


def get_realized_pnl(cur, env):
    cur.execute("SELECT COALESCE(SUM(realized_pnl), 0) AS total FROM positions WHERE env = %s", (env,))
    return cur.fetchone()["total"]


def get_cash_flow_history(cur, env):
    """Running cash flow from filled trades: SELL proceeds minus BUY cost,
    cumulative by fill time. A proxy for account trajectory, not equity —
    the schema doesn't store point-in-time equity snapshots.
    """
    cur.execute(
        "SELECT filled_at AS ts, "
        "SUM(CASE WHEN side = 'SELL' THEN quantity * price ELSE -quantity * price END) "
        "OVER (ORDER BY filled_at) AS cumulative_cash_flow "
        "FROM trades WHERE env = %s AND status IN ('filled', 'partial') AND filled_at IS NOT NULL "
        "ORDER BY filled_at",
        (env,),
    )
    return cur.fetchall()


def insert_decision(
    cur,
    *,
    env,
    model,
    ticker,
    action,
    proposed_size,
    confidence,
    reasoning,
    risk_flags,
    raw_response,
    status,
    risk_veto_reason=None,
    approved_size=None,
):
    """Log one AI decision — always, including HOLDs and vetoes. Nothing is
    discarded (see CLAUDE.md conventions).
    """
    cur.execute(
        "INSERT INTO decisions "
        "(env, model, ticker, action, proposed_size, confidence, reasoning, risk_flags, "
        "raw_response, status, risk_veto_reason, approved_size) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            env, model, ticker, action, proposed_size, confidence, reasoning,
            Json(risk_flags), Json(raw_response), status, risk_veto_reason, approved_size,
        ),
    )
    return cur.fetchone()["id"]


def mark_decision_executed(cur, decision_id, trade_id):
    cur.execute("UPDATE decisions SET status = 'executed', trade_id = %s WHERE id = %s", (trade_id, decision_id))


def mark_decision_failed(cur, decision_id):
    cur.execute("UPDATE decisions SET status = 'failed' WHERE id = %s", (decision_id,))


def insert_trade(
    cur, *, decision_id, env, ticker, side, quantity, price, order_id, status, raw_order_response, realized_pnl=None
):
    cur.execute(
        "INSERT INTO trades "
        "(decision_id, env, ticker, side, quantity, price, order_id, status, raw_order_response, "
        "realized_pnl, filled_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "CASE WHEN %s IN ('filled', 'partial') THEN now() ELSE NULL END) "
        "RETURNING id",
        (
            decision_id, env, ticker, side, quantity, price, order_id, status,
            Json(raw_order_response), realized_pnl, status,
        ),
    )
    return cur.fetchone()["id"]


def apply_fill_to_position(cur, env, ticker, side, quantity, price):
    """Update positions for a filled trade using average-cost accounting
    (accounting.apply_fill). Returns the realized_pnl delta from this fill
    (0 for a BUY) so the caller can store it on the trades row.
    """
    cur.execute(
        "SELECT quantity, avg_cost FROM positions WHERE env = %s AND ticker = %s FOR UPDATE", (env, ticker)
    )
    row = cur.fetchone()
    existing_qty = row["quantity"] if row else Decimal(0)
    existing_avg_cost = row["avg_cost"] if row else Decimal(0)

    new_qty, new_avg_cost, realized_pnl_delta = apply_fill(existing_qty, existing_avg_cost, side, quantity, price)

    cur.execute(
        "INSERT INTO positions (env, ticker, quantity, avg_cost, realized_pnl, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, now()) "
        "ON CONFLICT (env, ticker) DO UPDATE SET "
        "quantity = EXCLUDED.quantity, avg_cost = EXCLUDED.avg_cost, "
        "realized_pnl = positions.realized_pnl + EXCLUDED.realized_pnl, updated_at = now()",
        (env, ticker, new_qty, new_avg_cost, realized_pnl_delta),
    )
    return realized_pnl_delta


def set_position_quantity(cur, env, ticker, quantity, avg_cost):
    """Reconciliation write: force a position row to match the broker's
    authoritative statement (Webull's position API). Leaves realized_pnl
    untouched — reconciliation corrects state drift, it doesn't invent P&L.
    """
    cur.execute(
        "INSERT INTO positions (env, ticker, quantity, avg_cost, realized_pnl, updated_at) "
        "VALUES (%s, %s, %s, %s, 0, now()) "
        "ON CONFLICT (env, ticker) DO UPDATE SET "
        "quantity = EXCLUDED.quantity, avg_cost = EXCLUDED.avg_cost, updated_at = now()",
        (env, ticker, quantity, avg_cost),
    )


def get_position_snapshot(cur, env):
    """{ticker: {"quantity": ..., "avg_cost": ...}} for every open position —
    used to build risk.checks.AccountState.position_value_by_ticker.
    """
    cur.execute("SELECT ticker, quantity, avg_cost FROM positions WHERE env = %s", (env,))
    return {row["ticker"]: {"quantity": row["quantity"], "avg_cost": row["avg_cost"]} for row in cur.fetchall()}


def get_daily_realized_pnl(cur, env):
    """Sum of trades.realized_pnl for fills today (UTC) — the input to the
    risk layer's daily-loss halt (risk.checks.AccountState.daily_realized_pnl).
    """
    cur.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) AS total FROM trades "
        "WHERE env = %s AND filled_at >= date_trunc('day', now() AT TIME ZONE 'UTC')",
        (env,),
    )
    return cur.fetchone()["total"]


def get_settings(cur):
    """Fetch the single bot_settings row, creating it with defaults on first
    call so callers never have to handle a missing row.
    """
    cur.execute("INSERT INTO bot_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
    cur.execute("SELECT * FROM bot_settings WHERE id = 1")
    return cur.fetchone()


def update_settings(cur, **fields):
    """Update the named bot_settings columns. Only whitelisted columns are
    accepted — field names are interpolated into SQL, so the whitelist is a
    correctness requirement, not just tidiness.
    """
    allowed = {
        "watchlist", "scan_interval_seconds", "max_position_value",
        "max_exposure_pct", "max_daily_loss", "paused", "system_prompt",
        "watchlist_max_size",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown settings fields: {unknown}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = %s" for name in fields)
    cur.execute(
        f"UPDATE bot_settings SET {assignments}, updated_at = now() WHERE id = 1",
        tuple(fields.values()),
    )


def touch_autopilot_heartbeat(cur, pid, env, started=False):
    """Upsert the autopilot's liveness row. started=True also stamps
    started_at (call it once when the loop begins).
    """
    if started:
        cur.execute(
            "INSERT INTO autopilot_status (id, pid, env, started_at, last_scan_at) "
            "VALUES (1, %s, %s, now(), now()) "
            "ON CONFLICT (id) DO UPDATE SET pid = EXCLUDED.pid, env = EXCLUDED.env, "
            "started_at = now(), last_scan_at = now()",
            (pid, env),
        )
    else:
        cur.execute(
            "UPDATE autopilot_status SET last_scan_at = now(), pid = %s, env = %s WHERE id = 1",
            (pid, env),
        )


def get_autopilot_status(cur):
    cur.execute(
        "SELECT pid, env, started_at, last_scan_at, last_error, last_error_at FROM autopilot_status WHERE id = 1"
    )
    return cur.fetchone()


def record_autopilot_error(cur, message):
    """Surface an operational problem (e.g. Gemini quota exhausted) to the
    dashboard. Overwrites the previous error — only the latest matters.
    """
    cur.execute(
        "UPDATE autopilot_status SET last_error = %s, last_error_at = now() WHERE id = 1",
        (message[:500],),
    )


def clear_autopilot_error(cur):
    """The problem resolved itself (e.g. decisions succeed again after a
    quota top-up) — take the dashboard banner down.
    """
    cur.execute(
        "UPDATE autopilot_status SET last_error = NULL, last_error_at = NULL "
        "WHERE id = 1 AND last_error IS NOT NULL"
    )


def insert_equity_snapshot(cur, env, equity):
    """Record a point-in-time account equity, throttled to one row per 5
    minutes per env so dashboard refreshes don't flood the table.
    """
    cur.execute(
        "INSERT INTO equity_snapshots (env, equity) "
        "SELECT %s, %s WHERE NOT EXISTS ("
        "  SELECT 1 FROM equity_snapshots WHERE env = %s AND created_at > now() - interval '5 minutes'"
        ")",
        (env, equity, env),
    )


def get_day_equity_baseline(cur, env):
    """First equity snapshot of the current UTC day — the reference point for
    'day P/L'. None if today has no snapshots yet.
    """
    cur.execute(
        "SELECT equity, created_at FROM equity_snapshots "
        "WHERE env = %s AND created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') "
        "ORDER BY created_at ASC LIMIT 1",
        (env,),
    )
    return cur.fetchone()


def get_latest_equity_snapshot(cur, env):
    cur.execute(
        "SELECT equity, created_at FROM equity_snapshots WHERE env = %s ORDER BY created_at DESC LIMIT 1",
        (env,),
    )
    return cur.fetchone()


def request_live_confirmation(cur, nonce, account_id, buying_power):
    """A headless autopilot start (no TTY) asking the operator to authorize
    this live session from the dashboard.
    """
    cur.execute(
        "INSERT INTO live_confirmations (nonce, account_id, buying_power) VALUES (%s, %s, %s)",
        (nonce, account_id, buying_power),
    )


def is_session_confirmed(cur, nonce):
    cur.execute("SELECT confirmed_at FROM live_confirmations WHERE nonce = %s", (nonce,))
    row = cur.fetchone()
    return bool(row and row["confirmed_at"])


def get_pending_confirmation(cur):
    """Latest unconfirmed request from the last 24h, for the dashboard's
    confirm button. Older requests are stale processes — ignore them.
    """
    cur.execute(
        "SELECT nonce, account_id, buying_power, requested_at FROM live_confirmations "
        "WHERE confirmed_at IS NULL AND requested_at > now() - interval '24 hours' "
        "ORDER BY requested_at DESC LIMIT 1"
    )
    return cur.fetchone()


def confirm_live_session(cur, nonce):
    cur.execute(
        "UPDATE live_confirmations SET confirmed_at = now() WHERE nonce = %s AND confirmed_at IS NULL",
        (nonce,),
    )


def get_equity_history(cur, env, days=7):
    cur.execute(
        "SELECT created_at AS ts, equity FROM equity_snapshots "
        "WHERE env = %s AND created_at >= now() - make_interval(days => %s) ORDER BY created_at",
        (env, days),
    )
    return cur.fetchall()


def upsert_market_memory(cur, *, ticker, category, summary, detail=None, sentiment=None, sources=None):
    """Insert a fresh research note. Old notes for the same (ticker,
    category) are not deleted — get_latest_memory only reads the newest, but
    history stays queryable (e.g. for a future 'sentiment over time' view).
    """
    cur.execute(
        "INSERT INTO market_memory (ticker, category, summary, detail, sentiment, sources) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (ticker, category, summary, detail, sentiment, Json(sources or [])),
    )
    return cur.fetchone()["id"]


def get_latest_memory_for_ticker(cur, ticker, max_age_days=14):
    """All notes for one ticker within max_age_days, newest first. Not
    collapsed to one-per-category — a single research pass routinely
    produces several distinct notes under the same category (e.g. multiple
    'macro' notes on different topics), and each is independent
    information, not a sequential update superseding the others. Old
    memory isn't shown to the decision engine at all — stale research is
    worse than no research.
    """
    cur.execute(
        "SELECT category, summary, sentiment, created_at "
        "FROM market_memory WHERE ticker = %s AND created_at > now() - make_interval(days => %s) "
        "ORDER BY created_at DESC",
        (ticker, max_age_days),
    )
    return cur.fetchall()


def get_latest_macro_memory(cur, max_age_days=14):
    """All global/macro notes (ticker IS NULL) within max_age_days, newest
    first — see get_latest_memory_for_ticker for why these aren't collapsed
    to one-per-category.
    """
    cur.execute(
        "SELECT category, summary, sentiment, created_at "
        "FROM market_memory WHERE ticker IS NULL AND created_at > now() - make_interval(days => %s) "
        "ORDER BY created_at DESC",
        (max_age_days,),
    )
    return cur.fetchall()


def memory_note_exists(cur, ticker, category, summary):
    """Whether this exact (ticker, category, summary) triple has already
    been stored, any age — used only to dedupe re-ingesting the same
    weekly research JSON on every autopilot restart. Checking exact content
    (rather than "matches the single newest row for this ticker+category")
    matters because a research pass routinely writes several distinct notes
    under the same category — comparing against just the newest one would
    make the others look "changed" every time and reinsert them forever.
    """
    cur.execute(
        "SELECT 1 FROM market_memory WHERE ticker IS NOT DISTINCT FROM %s AND category = %s AND summary = %s LIMIT 1",
        (ticker, category, summary),
    )
    return cur.fetchone() is not None


def get_all_latest_memory(cur, max_age_days=14):
    """Every note within max_age_days, for the dashboard's Market Memory
    section — see get_latest_memory_for_ticker for why these aren't
    collapsed to one-per-(ticker,category).
    """
    cur.execute(
        "SELECT ticker, category, summary, detail, sentiment, sources, created_at "
        "FROM market_memory WHERE created_at > now() - make_interval(days => %s) "
        "ORDER BY ticker NULLS FIRST, created_at DESC",
        (max_age_days,),
    )
    return cur.fetchall()
