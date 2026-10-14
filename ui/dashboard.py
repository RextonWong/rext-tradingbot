"""Streamlit dashboard: positions, decisions, P&L, read-only chat — plus the
bot's control panel: edit strategy/risk settings in the bot_settings DB row,
pause/resume, and confirm a waiting live session.

Run with: streamlit run ui/dashboard.py

The dashboard never places an order itself — it has no path to
place_order(). It controls the autopilot, and every order still flows
through the risk layer. The test/live and dry-run switches are deliberately
NOT controllable here: they are environment variables on the Render worker
(WEBULL_ENV, AUTOPILOT_DRY_RUN), changed on purpose, never by a click.
"""
import datetime as dt
import json
import os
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


def autopilot_state(status):
    """('running'|'stopped', detail) from the heartbeat row. The autopilot
    heartbeats every 60s (also while paused or retrying an unreachable
    Webull), so anything older than 3 minutes means it's gone.
    """
    if not status or not status["last_scan_at"]:
        return "stopped", "never started"
    age = (dt.datetime.now(dt.timezone.utc) - status["last_scan_at"]).total_seconds()
    if age <= 180:
        return "running", f"last heartbeat {int(age)}s ago"
    return "stopped", f"last seen {status['last_scan_at']:%Y-%m-%d %H:%M:%S} UTC"


env = st.sidebar.radio("Environment", ["my", "test"], index=0 if os.environ.get("WEBULL_ENV", "my") == "my" else 1)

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
    state, detail = autopilot_state(status)
    state_badge = {"running": "🟢 Running", "stopped": "⚪ Stopped"}[state]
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
            st.success("Confirmed — the autopilot is starting.")
            st.rerun()

    # Operational errors the operator must know about (Webull unreachable, a
    # failed rebalance, the equity-floor kill switch) — on the main page.
    if status and status.get("last_error") and status.get("last_error_at"):
        error_age = (dt.datetime.now(dt.timezone.utc) - status["last_error_at"]).total_seconds()
        if error_age < 3600:
            st.error(
                f"⚠️ **Bot problem {int(error_age // 60)} min ago:** {status['last_error']}",
                icon="🚦",
            )

    if state == "stopped":
        st.sidebar.caption("The autopilot runs as a Render background worker — restart it from the Render dashboard.")
    elif settings["paused"]:
        if st.sidebar.button("⏵ Resume trading", use_container_width=True):
            save_settings(paused=False)
            st.rerun()
    elif st.sidebar.button("⏸ Pause trading", use_container_width=True):
        save_settings(paused=True)
        st.rerun()

    st.sidebar.button("🔄 Refresh status", use_container_width=True)  # any click reruns the script

# --- Bot settings ------------------------------------------------------------
if not controls_error:
    with st.expander("⚙️ Strategy & risk settings", expanded=False):
        st.caption(
            "Saved to the database and used at the next daily rebalance (15:45 New York time) — "
            "no restart needed. Strategy: TQQQ / UPRO / TMF / UGL, each held only while the Nasdaq-100 / "
            "S&P 500 / long Treasuries / gold is above its 200-day average, weighted by risk and scaled to "
            "the risk level below; idle cash sits in SGOV (T-bills)."
        )
        with st.form("bot_settings"):
            tv_input = st.slider(
                "Risk level (target volatility)", min_value=0.10, max_value=0.60,
                value=float(settings["target_vol"]), step=0.05,
                help="Backtest 2006-2026: ~18%/yr with a -33% worst drop at 0.25, ~21%/yr / -39% at 0.40, "
                     "~22%/yr / -43% at 0.50. Above ~0.40 the account is nearly fully invested, so returns "
                     "flatten while drops keep growing.",
            )
            floor_input = st.number_input(
                "Kill switch: pause if account value falls below ($, 0 = off)", min_value=0.0,
                value=float(settings["equity_floor"] or 0), step=10.0,
            )
            c1, c2, c3 = st.columns(3)
            max_pos_input = c1.number_input(
                "Max $ per ticker", min_value=1.0, value=float(settings["max_position_value"]), step=50.0,
            )
            max_exp_input = c2.number_input(
                "Max exposure (fraction of equity)", min_value=0.01, max_value=1.0,
                value=float(settings["max_exposure_pct"]), step=0.05,
            )
            max_loss_input = c3.number_input(
                "Max daily realized loss ($)", min_value=1.0, value=float(settings["max_daily_loss"]), step=10.0,
            )
            if st.form_submit_button("Save settings"):
                save_settings(
                    target_vol=tv_input,
                    equity_floor=floor_input or None,
                    max_position_value=max_pos_input,
                    max_exposure_pct=max_exp_input,
                    max_daily_loss=max_loss_input,
                )
                st.success("Saved — used from the next daily rebalance.")

data = None
db_error = None
try:
    data = load_data(env)
except Exception as exc:  # noqa: BLE001 — dashboard should degrade, not crash
    db_error = str(exc)

if db_error:
    st.warning(f"Database not reachable ({env}): {db_error}\n\nShowing an empty dashboard until Postgres is up.")
    data = {"positions": [], "decisions": [], "trades": [], "realized_pnl": 0, "cash_flow": [],
            "equity_history": [], "day_baseline": None, "latest_snapshot": None}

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

# --- Chat -------------------------------------------------------------------
st.divider()
st.subheader("Ask about your bot")
st.caption("Answers using the data shown above only. Read-only — this cannot place or modify trades.")

if "chat_history" not in st.session_state:
    st.session_state.chat_history = []

for role, text in st.session_state.chat_history:
    with st.chat_message(role):
        st.write(text)

question = st.chat_input("e.g. why did it sell UPRO last week?")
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
            chat_state, chat_detail = autopilot_state(status)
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
