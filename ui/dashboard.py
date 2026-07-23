"""Streamlit dashboard: positions, decisions, P&L, read-only chat — plus the
bot's control panel: edit settings (watchlist, interval, risk limits, system
prompt) in the bot_settings DB row, pause/resume, and start/stop the
autopilot process.

Run with: streamlit run ui/dashboard.py

The dashboard never places an order itself — it has no path to
place_order(). It controls the autopilot, and every order still flows
through the risk layer. The WEBULL_ENV test/live switch is deliberately NOT
controllable here: going live requires editing .env and answering the typed
confirmation in a terminal (see CLAUDE.md).
"""
import datetime as dt
import json
import os
import subprocess
import sys
from decimal import Decimal

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
load_dotenv()

from db.connection import get_connection
from db.queries import (
    confirm_live_session,
    get_all_latest_memory,
    get_autopilot_status,
    get_cash_flow_history,
    get_day_equity_baseline,
    get_equity_history,
    get_latest_equity_snapshot,
    get_pending_confirmation,
    get_positions,
    get_realized_pnl,
    get_recent_decisions,
    get_recent_trades,
    get_settings,
    insert_equity_snapshot,
    update_settings,
)
from engine.chat import answer_question

# Palette (see dataviz skill references/palette.md) — light mode only for now.
BLUE = "#2a78d6"
GRID = "#e1e0d9"
MUTED = "#898781"
STATUS = {
    "approved": ("good", "#0ca30c", "✓"),
    "executed": ("good", "#0ca30c", "✓"),
    "resized": ("warning", "#c98500", "△"),
    "vetoed": ("critical", "#d03b3b", "✕"),
    "failed": ("critical", "#d03b3b", "✕"),
}
TRADE_STATUS = {
    "filled": ("good", "#0ca30c", "✓"),
    "partial": ("warning", "#c98500", "△"),
    "submitted": ("warning", "#c98500", "…"),
    "cancelled": ("muted", "#898781", "–"),
    "rejected": ("critical", "#d03b3b", "✕"),
}

st.set_page_config(page_title="Rext TradingBot", layout="wide")

# Password gate for hosted deployments (Render etc.), where the dashboard has
# a public URL. Set DASHBOARD_PASSWORD in the environment to enable; unset
# (local laptop use) means no gate, same as before.
_DASH_PASSWORD = os.environ.get("DASHBOARD_PASSWORD")
if _DASH_PASSWORD and not st.session_state.get("authed"):
    st.title("Rext TradingBot")
    entered = st.text_input("Password", type="password")
    if entered:
        if entered == _DASH_PASSWORD:
            st.session_state["authed"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    st.stop()


@st.cache_resource
def _webull_account():
    """Read-only Webull client + account id, built once per dashboard process.
    Only used to READ balance — the dashboard has no order path.
    """
    from autopilot import first_account_id
    from execution.trade_client import build_trade_client

    trade_client = build_trade_client()
    account_id = os.environ.get("WEBULL_ACCOUNT_ID") or first_account_id(trade_client)
    return trade_client, account_id


@st.cache_data(ttl=30)
def fetch_live_balance():
    """Live account value from Webull (30s cache). Returns dict or raises."""
    trade_client, account_id = _webull_account()
    res = trade_client.account_v2.get_account_balance(account_id)
    if res.status_code != 200:
        raise RuntimeError(f"balance fetch failed: HTTP {res.status_code}")
    b = res.json()
    market_value = Decimal(str(b.get("total_market_value") or 0))
    cash = Decimal(str(b.get("total_cash_balance") or 0))
    return {
        "equity": market_value + cash,
        "market_value": market_value,
        "cash": cash,
        "unrealized_pnl": Decimal(str(b.get("total_unrealized_profit_loss") or 0)),
        "fetched_at": dt.datetime.now(dt.timezone.utc),
    }


def load_data(env):
    with get_connection() as conn, conn.cursor() as cur:
        return {
            "positions": get_positions(cur, env),
            "decisions": get_recent_decisions(cur, env, 50),
            "trades": get_recent_trades(cur, env, 50),
            "realized_pnl": get_realized_pnl(cur, env),
            "cash_flow": get_cash_flow_history(cur, env),
            "equity_history": get_equity_history(cur, env, 7),
            "day_baseline": get_day_equity_baseline(cur, env),
            "latest_snapshot": get_latest_equity_snapshot(cur, env),
            "memory": get_all_latest_memory(cur),
        }


def record_equity_snapshot(env, equity):
    with get_connection() as conn, conn.cursor() as cur:
        insert_equity_snapshot(cur, env, equity)  # throttled to 1 row / 5 min
        conn.commit()


def load_controls():
    with get_connection() as conn, conn.cursor() as cur:
        settings = get_settings(cur)
        status = get_autopilot_status(cur)
        conn.commit()  # get_settings may insert the default row
        return settings, status


def save_settings(**fields):
    with get_connection() as conn, conn.cursor() as cur:
        update_settings(cur, **fields)
        conn.commit()


# On Windows the dashboard runs on the same machine as the autopilot and can
# spawn/kill the process directly. Under Docker (Linux) they are separate
# containers: liveness comes from the DB heartbeat alone, and start/stop is
# done with docker compose on the host — the buttons are hidden there.
IS_WINDOWS = sys.platform == "win32"


def _pid_is_python(pid) -> bool:
    """Windows-only: check a PID still belongs to a python process, so a
    stale heartbeat row can't make the Stop button kill an unrelated process
    that reused the PID.
    """
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        return "python" in out.lower()
    except Exception:
        return False


def autopilot_state(status, interval_seconds):
    """('running'|'stopped'|'stale', detail) from the heartbeat row. The
    autopilot heartbeats every cycle, every 15s while paused, and every 60s
    while retrying an unreachable Webull — so a heartbeat older than two scan
    intervals (min 3 minutes) means it's gone.
    """
    if not status or not status["last_scan_at"]:
        return "stopped", "never started"
    age = (dt.datetime.now(dt.timezone.utc) - status["last_scan_at"]).total_seconds()
    if age <= max(interval_seconds * 2, 180):
        return "running", f"pid {status['pid']}, last heartbeat {int(age)}s ago"
    if IS_WINDOWS and status["pid"] and _pid_is_python(status["pid"]):
        return "stale", f"process alive but no heartbeat for {int(age)}s"
    return "stopped", f"last seen {status['last_scan_at']:%Y-%m-%d %H:%M:%S} UTC"


env = st.sidebar.radio("Environment", ["test", "my"], index=0 if os.environ.get("WEBULL_ENV", "test") == "test" else 1)

st.title("Rext TradingBot")

settings = None
status = None
controls_error = None
try:
    settings, status = load_controls()
except Exception as exc:  # noqa: BLE001
    controls_error = str(exc)

# --- Autopilot controls (sidebar) -------------------------------------------
st.sidebar.divider()
st.sidebar.subheader("Autopilot")

process_env = os.environ.get("WEBULL_ENV", "test")  # the env a UI-started process would actually run in
if controls_error:
    st.sidebar.warning("Controls unavailable — database not reachable.")
else:
    state, detail = autopilot_state(status, settings["scan_interval_seconds"])
    state_badge = {"running": "🟢 Running", "paused": "🟢 Running", "stale": "🟡 Stale", "stopped": "⚪ Stopped"}[state]
    if state == "running" and settings["paused"]:
        state_badge = "⏸️ Paused"
    st.sidebar.write(f"**{state_badge}**  \n{detail}")
    if status and status["env"]:
        st.sidebar.caption(f"Process env: {status['env']}")

    # Headless live-session confirmation (cloud deployments): a waiting
    # autopilot published its account + buying power; the operator authorizes
    # the session here — the equivalent of typing "yes" in a terminal.
    pending_confirmation = None
    try:
        with get_connection() as conn, conn.cursor() as cur:
            pending_confirmation = get_pending_confirmation(cur)
    except Exception:  # noqa: BLE001
        pass
    if pending_confirmation:
        st.warning(
            f"🔴 **The autopilot is waiting to start LIVE TRADING** (requested "
            f"{pending_confirmation['requested_at']:%H:%M:%S UTC}).\n\n"
            f"Account: `{pending_confirmation['account_id']}` — Buying power: "
            f"**${pending_confirmation['buying_power']}**\n\n"
            "Once confirmed, it trades real money automatically for the whole session.",
            icon="⚠️",
        )
        if st.button("✅ Confirm live trading session", type="primary"):
            with get_connection() as conn, conn.cursor() as cur:
                confirm_live_session(cur, pending_confirmation["nonce"])
                conn.commit()
            st.success("Confirmed — the autopilot is starting its scan loop.")
            st.rerun()

    # Operational errors the operator must know about (e.g. Gemini quota
    # exhausted) — banner on the main page, not buried in the sidebar.
    if status and status.get("last_error") and status.get("last_error_at"):
        error_age = (dt.datetime.now(dt.timezone.utc) - status["last_error_at"]).total_seconds()
        if error_age < 3600:
            st.error(
                f"⚠️ **Bot problem {int(error_age // 60)} min ago:** {status['last_error']}\n\n"
                "If this is a Gemini quota error: free-tier quotas reset on a per-minute/per-day "
                "schedule — the bot keeps scanning and will resume deciding once the quota clears. "
                "No restart needed.",
                icon="🚦",
            )

    if state in ("stopped", "stale"):
        if not IS_WINDOWS:
            st.sidebar.caption(
                "Autopilot runs as its own Docker container here — start it with "
                "`docker compose up -d autopilot` on the server (and `docker attach "
                "rext-autopilot` to answer the live confirmation when WEBULL_ENV=my)."
            )
        elif process_env == "my":
            st.sidebar.info(
                'WEBULL_ENV=my — start the autopilot from a terminal instead '
                '(`python autopilot.py`) so you can answer the typed live-trading '
                "confirmation. The UI can't do that step for you."
            )
        elif st.sidebar.button("▶ Start autopilot", use_container_width=True):
            log_path = os.path.join(PROJECT_ROOT, "autopilot.log")
            with open(log_path, "ab") as log:
                subprocess.Popen(
                    [os.path.join(PROJECT_ROOT, ".venv", "Scripts", "python.exe"), "autopilot.py"],
                    cwd=PROJECT_ROOT, stdout=log, stderr=log,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
                )
            st.sidebar.success("Autopilot starting — status updates on next refresh.")
    else:
        if settings["paused"]:
            if st.sidebar.button("⏵ Resume trading", use_container_width=True):
                save_settings(paused=False)
                st.rerun()
        else:
            if st.sidebar.button("⏸ Pause trading", use_container_width=True):
                save_settings(paused=True)
                st.rerun()
        if IS_WINDOWS:
            if st.sidebar.button("⏹ Stop autopilot", use_container_width=True):
                if status and status["pid"] and _pid_is_python(status["pid"]):
                    subprocess.run(["taskkill", "/PID", str(status["pid"]), "/F"], capture_output=True)
                    st.sidebar.success("Autopilot stopped.")
                else:
                    st.sidebar.warning("Process not found — it may have already exited.")
                st.rerun()
        else:
            st.sidebar.caption("To stop the process entirely: `docker compose stop autopilot` on the server. Pause halts trading without stopping it.")

    st.sidebar.button("🔄 Refresh status", use_container_width=True)  # any click reruns the script

# --- Bot settings ------------------------------------------------------------
if not controls_error:
    with st.expander("⚙️ Bot settings", expanded=False):
        st.caption(
            "Saved to the database and picked up by the autopilot at the start of its next "
            "scan cycle — no restart needed. The test/live switch is intentionally not here: "
            "that requires a .env change and a typed confirmation in the terminal."
        )
        with st.form("bot_settings"):
            watchlist_input = st.text_input(
                "Watchlist (comma-separated tickers)", value=settings["watchlist"],
                help="US-listed tickers the autopilot scans, e.g. AAPL, MSFT, NVDA",
            )
            st.caption(
                f"Auto-managed by the Sunday research pass (capped at {settings['watchlist_max_size']} new "
                "picks/week — see below) — manual edits here are overwritten at the next run. Tickers with "
                "an open position are always kept regardless of the cap."
            )
            interval_input = st.number_input(
                "Scan interval (seconds)", min_value=60, max_value=86400,
                value=int(settings["scan_interval_seconds"]), step=60,
            )
            c1, c2, c3, c4 = st.columns(4)
            max_pos_input = c1.number_input(
                "Max $ per ticker", min_value=1.0, value=float(settings["max_position_value"]), step=100.0,
            )
            max_exp_input = c2.number_input(
                "Max exposure (fraction of equity)", min_value=0.01, max_value=1.0,
                value=float(settings["max_exposure_pct"]), step=0.05,
            )
            max_loss_input = c3.number_input(
                "Max daily loss ($)", min_value=1.0, value=float(settings["max_daily_loss"]), step=50.0,
            )
            max_watchlist_input = c4.number_input(
                "Watchlist cap (new picks/week)", min_value=1, max_value=20,
                value=int(settings["watchlist_max_size"]), step=1,
            )
            prompt_input = st.text_area(
                "Strategy prompt (sent to Gemini)", value=settings["system_prompt"] or "", height=120,
                placeholder="Leave empty to use the built-in conservative default prompt.",
            )
            if st.form_submit_button("Save settings"):
                save_settings(
                    watchlist=",".join(t.strip().upper() for t in watchlist_input.split(",") if t.strip()),
                    scan_interval_seconds=int(interval_input),
                    max_position_value=max_pos_input,
                    max_exposure_pct=max_exp_input,
                    max_daily_loss=max_loss_input,
                    watchlist_max_size=int(max_watchlist_input),
                    system_prompt=prompt_input.strip() or None,
                )
                st.success("Saved — the autopilot will use these from its next cycle.")

data = None
db_error = None
try:
    data = load_data(env)
except Exception as exc:  # noqa: BLE001 — dashboard should degrade, not crash
    db_error = str(exc)

if db_error:
    st.warning(f"Database not reachable ({env}): {db_error}\n\nShowing an empty dashboard until Postgres is up.")
    data = {"positions": [], "decisions": [], "trades": [], "realized_pnl": 0, "cash_flow": [],
            "equity_history": [], "day_baseline": None, "latest_snapshot": None, "memory": []}

positions = data["positions"]
decisions = data["decisions"]
trades = data["trades"]
cash_flow = data["cash_flow"]

# --- Account value (live) + day P/L ------------------------------------------
# Live balance only exists for the real account; the process env decides
# whether Webull production is reachable from here.
live = None
live_error = None
if env == "my" and process_env == "my":
    try:
        live = fetch_live_balance()
        if not db_error:
            record_equity_snapshot(env, live["equity"])
    except Exception as exc:  # noqa: BLE001
        live_error = str(exc)

equity_now = live["equity"] if live else (data["latest_snapshot"]["equity"] if data["latest_snapshot"] else None)

col1, col2, col3, col4, col5 = st.columns(5)
if equity_now is not None:
    baseline = data["day_baseline"]
    delta_text = None
    if baseline and baseline["equity"]:
        day_pnl = equity_now - baseline["equity"]
        day_pct = (day_pnl / baseline["equity"]) * 100
        delta_text = f"{day_pnl:+.2f} ({day_pct:+.2f}%) today"
    col1.metric("Account value", f"${equity_now:,.2f}", delta=delta_text)
else:
    col1.metric("Account value", "—")
col2.metric("Cash available", f"${live['cash']:,.2f}" if live else "—")
col3.metric("Unrealized P&L", f"${live['unrealized_pnl']:,.2f}" if live else "—")
col4.metric("Realized P&L (total)", f"${data['realized_pnl']:,.2f}")
col5.metric("Open positions", len(positions))

if live:
    st.caption(f"Live from Webull, fetched {live['fetched_at']:%H:%M:%S} UTC (auto-refreshes every 30s on interaction).")
elif env == "my" and live_error:
    fallback_note = ""
    if data["latest_snapshot"]:
        fallback_note = f" Showing last recorded value from {data['latest_snapshot']['created_at']:%Y-%m-%d %H:%M} UTC."
    st.caption(f"Webull unreachable right now ({live_error}).{fallback_note}")

# --- Account value chart ------------------------------------------------------
if data["equity_history"] and len(data["equity_history"]) >= 2:
    st.subheader("Account value (last 7 days)")
    edf = pd.DataFrame(data["equity_history"])
    # Postgres NUMERIC arrives as Decimal; the chart JSON serializer mangles
    # Decimals (drops the decimal point) — cast to float for display only.
    edf["equity"] = edf["equity"].astype(float)
    eq_chart = (
        alt.Chart(edf)
        .mark_line(strokeWidth=2, color=BLUE)
        .encode(
            x=alt.X("ts:T", title=None, axis=alt.Axis(gridColor=GRID, domainColor=GRID, tickColor=GRID, labelColor=MUTED)),
            y=alt.Y("equity:Q", title="Account value ($)", scale=alt.Scale(zero=False),
                    axis=alt.Axis(gridColor=GRID, domainColor=GRID, tickColor=GRID, labelColor=MUTED)),
            tooltip=[alt.Tooltip("ts:T", title="Time"), alt.Tooltip("equity:Q", title="Value", format=",.2f")],
        )
        .properties(height=260)
        .configure_view(strokeWidth=0)
    )
    st.altair_chart(eq_chart, use_container_width=True)

# --- Cash flow chart ---------------------------------------------------------
st.subheader("Cumulative trade cash flow")
st.caption("Running SELL proceeds minus BUY cost from filled trades.")
if cash_flow:
    df = pd.DataFrame(cash_flow)
    df["cumulative_cash_flow"] = df["cumulative_cash_flow"].astype(float)  # Decimal -> float for the chart
    chart = (
        alt.Chart(df)
        .mark_line(strokeWidth=2, color=BLUE, point=alt.OverlayMarkDef(size=64, filled=True, color=BLUE))
        .encode(
            x=alt.X("ts:T", title=None, axis=alt.Axis(gridColor=GRID, domainColor=GRID, tickColor=GRID, labelColor=MUTED)),
            y=alt.Y("cumulative_cash_flow:Q", title="Cumulative cash flow ($)",
                    axis=alt.Axis(gridColor=GRID, domainColor=GRID, tickColor=GRID, labelColor=MUTED)),
            tooltip=[alt.Tooltip("ts:T", title="Filled"), alt.Tooltip("cumulative_cash_flow:Q", title="Cumulative", format=",.2f")],
        )
        .properties(height=300)
        .configure_view(strokeWidth=0)
    )
    st.altair_chart(chart, use_container_width=True)
else:
    st.info("No filled trades yet for this environment.")

# --- Positions table ---------------------------------------------------------
st.subheader("Positions")
if positions:
    st.dataframe(pd.DataFrame(positions), use_container_width=True, hide_index=True)
else:
    st.info(f"No open positions ({env}).")

# --- Trades table --------------------------------------------------------------
st.subheader("Recent trades")
if trades:
    tdf = pd.DataFrame(trades)
    for col in ("quantity", "price", "realized_pnl"):
        tdf[col] = tdf[col].apply(lambda v: float(v) if v is not None else None)  # Decimal -> float for display
    tdf["status"] = tdf["status"].apply(lambda s: f"{TRADE_STATUS.get(s, (None, None, ''))[2]} {s}")

    def _trade_status_color(row):
        raw_status = row["status"].split(" ", 1)[-1]
        _, color, _ = TRADE_STATUS.get(raw_status, (None, MUTED, ""))
        return [f"color: {color}" if col == "status" else "" for col in row.index]

    st.dataframe(
        tdf.style.apply(_trade_status_color, axis=1).format({
            "quantity": "{:.4f}", "price": "${:.2f}",
            "realized_pnl": lambda v: f"${v:+.2f}" if v is not None else "",
        }),
        use_container_width=True, hide_index=True,
    )
else:
    st.info(f"No trades yet ({env}).")

# --- Decisions table ---------------------------------------------------------
st.subheader("Recent decisions")
if decisions:
    ddf = pd.DataFrame(decisions)
    ddf["status"] = ddf["status"].apply(lambda s: f"{STATUS.get(s, (None, None, ''))[2]} {s}")

    def _status_color(row):
        raw_status = row["status"].split(" ", 1)[-1]
        _, color, _ = STATUS.get(raw_status, (None, MUTED, ""))
        return [f"color: {color}" if col == "status" else "" for col in row.index]

    st.dataframe(ddf.style.apply(_status_color, axis=1), use_container_width=True, hide_index=True)
else:
    st.info(f"No decisions logged yet ({env}).")

# --- Market memory -------------------------------------------------------------
st.subheader("Market memory")
st.caption(
    "Research notes shown to the decision engine as background context — never a source of hard "
    "rules. The regime filter and risk layer bind regardless of what memory says."
)
memory_rows = data.get("memory") or []
if memory_rows:
    SENTIMENT_ICON = {"bullish": "🟢", "bearish": "🔴", "neutral": "⚪", "mixed": "🟡"}
    for row in memory_rows:
        icon = SENTIMENT_ICON.get(row.get("sentiment"), "")
        label = row["ticker"] or "Macro / global"
        with st.expander(f"{icon} {label} — {row['category']} ({row['created_at']:%Y-%m-%d})"):
            st.write(row["summary"])
            if row.get("detail"):
                st.caption(row["detail"])
            sources = row.get("sources") or []
            if sources:
                st.write("Sources: " + ", ".join(
                    f"[{s.get('title') or s.get('url')}]({s['url']})" for s in sources if s.get("url")
                ))
else:
    st.info("No research notes yet.")

# --- Chat -------------------------------------------------------------------
st.divider()
st.subheader("Ask about your bot")
st.caption("Answers using the data shown above only. Read-only — this cannot place or modify trades.")

if "chat_history" not in st.session_state:
    st.session_state.chat_history = []

for role, text in st.session_state.chat_history:
    with st.chat_message(role):
        st.write(text)

question = st.chat_input("e.g. why did it HOLD on AAPL yesterday?")
if question:
    st.session_state.chat_history.append(("user", question))
    with st.chat_message("user"):
        st.write(question)

    if not os.environ.get("GOOGLE_API_KEY"):
        answer = "GOOGLE_API_KEY is not set, so I can't reach Gemini to answer this."
    else:
        try:
            with get_connection() as conn, conn.cursor() as cur:
                recent_trades = get_recent_trades(cur, env, 20)
        except Exception:  # noqa: BLE001
            recent_trades = []
        chat_settings = dict(settings) if settings else {}
        autopilot_running = None
        if not controls_error and settings:
            chat_state, chat_detail = autopilot_state(status, settings["scan_interval_seconds"])
            autopilot_running = f"{chat_state} ({chat_detail})"
        context_json = json.dumps(
            {
                "env": env,
                "account": {
                    "equity_now": equity_now,
                    "day_baseline": data["day_baseline"],
                    "cash": live["cash"] if live else None,
                    "unrealized_pnl": live["unrealized_pnl"] if live else None,
                },
                "positions": positions,
                "recent_decisions": decisions,
                "recent_trades": recent_trades,
                "realized_pnl_total": data["realized_pnl"],
                "bot_settings": chat_settings,
                "autopilot_process": autopilot_running,
            },
            default=str,
        )
        with st.spinner("Thinking..."):
            try:
                answer = answer_question(question, context_json)
            except Exception as exc:  # noqa: BLE001
                answer = f"Chat failed: {exc}"

    st.session_state.chat_history.append(("assistant", answer))
    with st.chat_message("assistant"):
        st.write(answer)
