"""Autopilot: once per trading day, near the US close, rebalance the account
to what strategy/trend_parity.py says it should hold.

Replaced the Gemini-per-ticker 10-minute scan loop on 2026-10-13; the
strategy itself was upgraded on 2026-10-14 (see the strategy module
docstring for why). The loop now:

  - wakes every LOOP_SECONDS, heartbeats, re-reads bot_settings;
  - inside the DECISION window (15:45-15:58 America/New_York, weekdays —
    DST-aware, unlike the old fixed Windows Scheduled Task times) and only
    once per NY trading day: fetch equity + broker positions + daily bars,
    compute the target weights, plan orders, risk-check every order
    (risk/checks.py — no bypass), execute or, in dry-run, just log;
  - logs every fund's decision (including HOLDs) to `decisions`, and
    sends one Telegram summary per day.

DRY RUN IS THE DEFAULT. Real orders are placed only when the environment
explicitly says AUTOPILOT_DRY_RUN=0 — going live is a deliberate config
change, never an accident. In dry-run the bot reads the real account and
says exactly what it would have done.

Live-session confirmation (only when it will place real orders): typed
"yes" when a terminal is attached; AUTOPILOT_AUTO_CONFIRM_LIVE=1 skips it
with an audit log + Telegram (owner's explicit choice for Render restarts,
2026-10-13); otherwise the dashboard confirm button.
"""
import datetime as dt
import os
import sys
import time
import traceback
import uuid
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

from data.bars import LAST_ERRORS as BAR_ERRORS, get_daily_bars
from data.indicators import has_implausible_gap
from data.quotes import get_quotes
from db.connection import acquire_autopilot_lock, get_connection, lock_still_held
from db.queries import (
    apply_fill_to_position,
    clear_autopilot_error,
    get_daily_realized_pnl,
    get_position_snapshot,
    get_settings,
    insert_decision,
    insert_equity_snapshot,
    insert_trade,
    is_session_confirmed,
    mark_decision_executed,
    mark_decision_failed,
    rebalance_done_today,
    record_autopilot_error,
    request_live_confirmation,
    set_position_quantity,
    touch_autopilot_heartbeat,
    update_settings,
)
from execution.trade_client import (
    OrderRejectedError,
    build_trade_client,
    confirm_live_trading,
    get_balance_summary,
    place_order,
    wait_for_fill,
)
from notify import notify_telegram
from risk.checks import AccountState, ProposedOrder, RiskLimits, RiskStatus, check_order
from strategy.trend_parity import (
    ASSETS, CASH_FUND, COV_WINDOW, DEFAULT_TARGET_VOL, AssetSignal, OrderIntent, daily_returns, describe,
    plan_orders, target_weights,
)

MODEL_NAME = "rules:trend_parity_v1"   # decisions.model for every strategy decision (was rules:regime_vol_v1)
STARTUP_CHECK_MODEL = MODEL_NAME + ":startup-check"  # never counts as the day's rebalance
NY = ZoneInfo("America/New_York")
DECISION_START = dt.time(15, 45)
DECISION_END = dt.time(15, 58)       # orders must be in before the 16:00 close
LOOP_SECONDS = 60
STALE_QUOTE_MAX_AGE_SECONDS = 600    # older than this = market closed/holiday — don't trade
BARS_COUNT = 260                     # SMA200 + covariance window, with slack for holidays
MIN_FRACTIONAL_ORDER_VALUE = Decimal("5")  # Webull's minimum $ value for a fractional order

# Confirmed against the live Webull MY API 2026-07-05/06: account list rows
# use "account_id"; balance has "total_market_value" + "total_cash_balance"
# (equity = the sum); a depth quote is {"symbol", "bids": [{"price","size"}],
# "asks": [...], "instrument_id", "quote_time"} — no flat last/close field.
_ACCOUNT_ID_KEYS = ("account_id", "accountId", "id")


class AutopilotConfigError(Exception):
    pass


def is_dry_run() -> bool:
    return os.environ.get("AUTOPILOT_DRY_RUN", "1") != "0"


@dataclass(frozen=True)
class Settings:
    target_vol: float
    equity_floor: Decimal | None
    limits: RiskLimits
    paused: bool


def load_settings(cur) -> Settings:
    row = get_settings(cur)
    return Settings(
        target_vol=float(row.get("target_vol") or DEFAULT_TARGET_VOL),
        equity_floor=Decimal(row["equity_floor"]) if row.get("equity_floor") is not None else None,
        limits=RiskLimits(
            max_position_value=Decimal(row["max_position_value"]),
            max_total_exposure_pct=Decimal(row["max_exposure_pct"]),
            max_daily_loss=Decimal(row["max_daily_loss"]),
        ),
        paused=bool(row["paused"]),
    )


@dataclass(frozen=True)
class QuotePrices:
    bid: Decimal | None
    ask: Decimal | None
    mid: Decimal

    def buy_limit(self) -> Decimal:
        return self.ask or self.mid  # cross the spread so the order actually fills

    def sell_limit(self) -> Decimal:
        return self.bid or self.mid


def _top_of_book(levels) -> Decimal | None:
    if levels and isinstance(levels, list) and levels[0].get("price") not in (None, ""):
        try:
            return Decimal(str(levels[0]["price"]))
        except InvalidOperation:
            return None
    return None


def extract_prices(quote: dict) -> QuotePrices:
    bid = _top_of_book(quote.get("bids"))
    ask = _top_of_book(quote.get("asks"))
    if bid is not None and ask is not None:
        return QuotePrices(bid, ask, (bid + ask) / 2)
    if bid is not None or ask is not None:
        return QuotePrices(bid, ask, bid if bid is not None else ask)
    raise AutopilotConfigError(f"no usable price in quote response: {quote!r}")


def quote_age_seconds(quote: dict) -> float | None:
    qt = quote.get("quote_time")
    if not qt:
        return None
    try:
        return max(0.0, dt.datetime.now(dt.timezone.utc).timestamp() - int(qt) / 1000)
    except (TypeError, ValueError):
        return None


def first_account_id(trade_client) -> str:
    res = trade_client.account_v2.get_account_list()
    if res.status_code != 200:
        raise AutopilotConfigError(f"could not fetch account list: {res.status_code} {res.text}")
    accounts = res.json()
    accounts = accounts.get("data", accounts) if isinstance(accounts, dict) else accounts
    if not accounts:
        raise AutopilotConfigError("Webull returned no accounts for this app key")
    first = accounts[0]
    for key in _ACCOUNT_ID_KEYS:
        if key in first:
            return str(first[key])
    raise AutopilotConfigError(f"could not find an account id field (tried {_ACCOUNT_ID_KEYS}): {first!r}")


def fetch_equity(trade_client, account_id: str) -> Decimal:
    res = trade_client.account_v2.get_account_balance(account_id)
    if res.status_code != 200:
        raise AutopilotConfigError(f"balance fetch failed: {res.status_code} {res.text}")
    balance = res.json()
    if "total_cash_balance" not in balance:
        raise AutopilotConfigError(f"unrecognized balance response shape: {balance!r}")
    return Decimal(str(balance.get("total_market_value") or 0)) + Decimal(str(balance["total_cash_balance"]))


def fetch_broker_positions(trade_client, account_id: str) -> dict[str, dict]:
    """{symbol: {"quantity": Decimal, "cost_price": Decimal}} straight from
    Webull — the source of truth. Raises rather than returning {} on
    failure: "no positions" and "couldn't ask" must never look the same.
    """
    res = trade_client.account_v2.get_account_position(account_id)
    if res.status_code != 200:
        raise AutopilotConfigError(f"position fetch failed: {res.status_code} {res.text}")
    body = res.json()
    if not isinstance(body, list):
        raise AutopilotConfigError(f"unrecognized position response shape: {body!r}")
    out = {}
    for p in body:
        if isinstance(p, dict) and p.get("symbol") and Decimal(str(p.get("quantity") or 0)) > 0:
            out[p["symbol"]] = {
                "quantity": Decimal(str(p["quantity"])),
                "cost_price": Decimal(str(p.get("cost_price") or 0)),
            }
    return out


def reconcile_positions(cur, env, broker: dict[str, dict]) -> list[str]:
    """Force the positions table (a cache the dashboard reads) to match
    Webull. Added after the 2026-07-13 cancel-fill race left a phantom TQQQ
    share in the DB for days. Returns human-readable drift lines.
    """
    drift = []
    db_positions = get_position_snapshot(cur, env)
    for ticker, pos in db_positions.items():
        wb_qty = broker[ticker]["quantity"] if ticker in broker else Decimal(0)
        if wb_qty != Decimal(str(pos["quantity"])):
            drift.append(f"{ticker}: db={pos['quantity']} -> webull={wb_qty}")
            cost = broker[ticker]["cost_price"] if ticker in broker else Decimal(str(pos["avg_cost"]))
            set_position_quantity(cur, env, ticker, wb_qty, cost)
    for ticker, wb in broker.items():
        if ticker not in db_positions:
            drift.append(f"{ticker}: db=0 -> webull={wb['quantity']}")
            set_position_quantity(cur, env, ticker, wb["quantity"], wb["cost_price"])
    return drift


def closes_with_live_price(bars: list[dict], live_price: float, today: dt.date) -> list[float]:
    """Completed daily closes (oldest first, today's partial bar dropped if
    the API included it) with today's live price appended as the latest
    close — the decision is made ~15 minutes before the real close.
    Webull bar times look like '2026-10-12T04:00:00.000+0000' (NY midnight).
    """
    done = [b for b in bars if b.get("close") not in (None, "") and str(b.get("time", ""))[:10] < today.isoformat()]
    return [float(b["close"]) for b in reversed(done)] + [live_price]


def aligned_fund_returns(fund_bars: dict[str, list[dict]], live: dict[str, float],
                         today: dt.date) -> dict[str, list[float]]:
    """Each fund's last COV_WINDOW daily returns over the SAME dates (the
    covariance needs aligned rows): completed closes common to every fund,
    plus today's live price as the latest close."""
    series = {
        f: {str(b.get("time", ""))[:10]: float(b["close"]) for b in bars
            if b.get("close") not in (None, "") and str(b.get("time", ""))[:10] < today.isoformat()}
        for f, bars in fund_bars.items()
    }
    common = sorted(set.intersection(*(set(v) for v in series.values())))[-COV_WINDOW:]
    return {f: daily_returns([series[f][d] for d in common] + [live[f]]) for f in series}


def split_order_quantity(qty: Decimal) -> list[tuple[Decimal, str]]:
    """Webull rules (confirmed live 2026-07-06): whole shares can go as a
    LIMIT order; sub-share quantities only as MARKET, max 4 decimals. A
    mixed size like 2.37 becomes 2 (LIMIT) + 0.37 (MARKET).
    """
    whole = qty.to_integral_value(rounding=ROUND_DOWN)
    frac = (qty - whole).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    pieces = []
    if whole >= 1:
        pieces.append((whole, "LIMIT"))
    if frac > 0:
        pieces.append((frac, "MARKET"))
    return pieces


def execute_order(cur, env, account_id, trade_client, decision_id, ticker, side, qty, prices: QuotePrices) -> list[str]:
    """Place one decision's order (possibly as a LIMIT + MARKET pair), wait
    for fills, and record positions/trades only with what Webull confirms.
    Returns one result line per piece for the summary.
    """
    results, any_filled = [], False
    ref_price = prices.buy_limit() if side == "BUY" else prices.sell_limit()
    for piece_qty, order_type in split_order_quantity(qty):
        value = piece_qty * ref_price
        if order_type == "MARKET" and side == "BUY" and value < MIN_FRACTIONAL_ORDER_VALUE:
            results.append(f"{ticker} {side} {piece_qty} skipped (${value:.2f} < ${MIN_FRACTIONAL_ORDER_VALUE} fractional minimum)")
            continue
        try:
            order = place_order(account_id, ticker, side, piece_qty, ref_price if order_type == "LIMIT" else None,
                                trade_client=trade_client, order_type=order_type)
        except OrderRejectedError as exc:
            insert_trade(cur, decision_id=decision_id, env=env, ticker=ticker, side=side, quantity=piece_qty,
                         price=ref_price, order_id=None, status="rejected", raw_order_response={"error": str(exc)})
            results.append(f"{ticker} {side} {piece_qty} REJECTED: {exc}")
            continue

        outcome = wait_for_fill(account_id, order.client_order_id, trade_client=trade_client)
        raw = {"placed": order.raw_response, "detail": outcome.raw}
        fill_qty = outcome.filled_quantity if outcome.filled_quantity > 0 else (
            piece_qty if outcome.status == "filled" else Decimal(0))
        if outcome.status in ("filled", "partial") and fill_qty > 0:
            fill_price = outcome.avg_fill_price or ref_price
            realized = apply_fill_to_position(cur, env, ticker, side, fill_qty, fill_price)
            trade_id = insert_trade(cur, decision_id=decision_id, env=env, ticker=ticker, side=side, quantity=fill_qty,
                                    price=fill_price, order_id=order.client_order_id, status=outcome.status,
                                    raw_order_response=raw, realized_pnl=realized if side == "SELL" else None)
            mark_decision_executed(cur, decision_id, trade_id)
            any_filled = True
            results.append(f"{ticker} {side} {fill_qty} @ {fill_price:.2f} {outcome.status}")
        else:
            # 'cancelled', or 'submitted'/'unknown' — never update positions on a guess.
            status = "cancelled" if outcome.status == "cancelled" else "submitted"
            insert_trade(cur, decision_id=decision_id, env=env, ticker=ticker, side=side, quantity=piece_qty,
                         price=ref_price, order_id=order.client_order_id, status=status, raw_order_response=raw)
            results.append(f"{ticker} {side} {piece_qty} NOT FILLED ({outcome.status}) — check Webull")
    if not any_filled:
        mark_decision_failed(cur, decision_id)
    return results


def _order_quantity(intent: OrderIntent, prices: QuotePrices, broker: dict[str, dict]) -> Decimal:
    held = broker.get(intent.ticker, {}).get("quantity", Decimal(0))
    if intent.side == "SELL":
        if intent.sell_all:
            return held
        return min(held, (intent.notional / prices.sell_limit()).quantize(Decimal("0.0001"), rounding=ROUND_DOWN))
    return (intent.notional / prices.buy_limit()).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)


def run_rebalance(env, account_id, trade_client, cur, settings: Settings, dry_run: bool,
                  quotes_fn=get_quotes, bars_fn=get_daily_bars, today: dt.date | None = None,
                  model: str = MODEL_NAME, title: str = "Rext TradingBot") -> str | None:
    """The once-a-day decision. Returns the summary text, or None when the
    market looks closed (stale quotes) so the caller tries again next loop.
    """
    today = today or dt.datetime.now(NY).date()
    equity = fetch_equity(trade_client, account_id)
    insert_equity_snapshot(cur, env, equity)

    if settings.equity_floor is not None and equity < settings.equity_floor:
        update_settings(cur, paused=True)
        msg = (f"Equity ${equity:.2f} fell below the ${settings.equity_floor} floor. Autopilot PAUSED — "
               f"no orders placed. Investigate, then resume from the dashboard.")
        record_autopilot_error(cur, msg)
        return "🛑 " + msg

    broker = fetch_broker_positions(trade_client, account_id)
    drift = reconcile_positions(cur, env, broker)

    signals_needed = [a.signal for a in ASSETS]
    funds = [a.fund for a in ASSETS]
    tickers = sorted(set(signals_needed) | set(funds) | {CASH_FUND} | set(broker))
    quotes = quotes_fn(tickers)
    ages = [a for s in signals_needed if (a := quote_age_seconds(quotes.get(s, {}))) is not None]
    if not ages or min(ages) > STALE_QUOTE_MAX_AGE_SECONDS:
        print("[autopilot] index quotes are stale — market closed (holiday?); not trading")
        return None
    missing_quotes = [t for t in tickers if t not in quotes]
    if missing_quotes:
        raise AutopilotConfigError(f"no quote for {', '.join(missing_quotes)} — not trading on missing data")
    prices = {t: extract_prices(q) for t, q in quotes.items()}
    holdings = {t: p["quantity"] * prices[t].mid for t, p in broker.items() if t in prices}

    bars = bars_fn(signals_needed + funds, BARS_COUNT)
    missing = [sym for sym in signals_needed + funds if not bars.get(sym)]
    missing += [sym for sym in signals_needed if bars.get(sym) and has_implausible_gap(bars[sym])]
    if missing:
        # Abort the whole day's run BEFORE any order: without the history
        # there is no signal, and selling the leftovers alone would turn the
        # account into cash with nothing bought (what the first Render dry
        # run on 2026-10-13 would have done). Raising makes the loop retry
        # next minute inside the window, with one Telegram alert.
        detail = "; ".join(f"{sym}: {BAR_ERRORS.get(sym, 'empty or split-corrupted bars')}" for sym in missing)
        raise AutopilotConfigError(f"no usable daily bars from Webull ({detail}) — not trading on missing data")
    signal_closes = {s: closes_with_live_price(bars[s], float(prices[s].mid), today) for s in signals_needed}
    fund_rets = aligned_fund_returns({f: bars[f] for f in funds}, {f: float(prices[f].mid) for f in funds}, today)
    held = {f for f in funds if holdings.get(f, Decimal(0)) > 0}
    try:
        plan = target_weights(signal_closes, fund_rets, held, settings.target_vol)
    except ValueError as exc:
        raise AutopilotConfigError(f"{exc} — not trading on missing data") from exc
    lines = [describe(sig) for sig in plan.signals]
    lines.append(f"Invested {plan.invested:.0%} (predicted volatility {plan.portfolio_vol:.0%}), "
                 f"{plan.cash_weight:.0%} parked in {CASH_FUND}")

    intents = plan_orders(equity, holdings, plan)
    acted_on = {i.ticker for i in intents}
    for sig in plan.signals:
        if sig.asset.fund not in acted_on:
            insert_decision(cur, env=env, model=model, ticker=sig.asset.fund, action="HOLD",
                            proposed_size=Decimal(0), confidence=Decimal(1),
                            reasoning=describe(sig) + " — within rebalance threshold, no trade",
                            risk_flags=["dry_run"] if dry_run else [], raw_response=_signal_json(sig),
                            status="approved")

    # Commit the HOLD rows (and each decision below) BEFORE any order goes
    # out: rebalance_done_today() keys off these rows, so a crash after an
    # order was placed can't roll them back and let the retry place it again.
    cur.connection.commit()
    daily_pnl = get_daily_realized_pnl(cur, env)
    position_values = dict(holdings)
    order_lines = []
    for intent in intents:
        p = prices[intent.ticker]
        qty = _order_quantity(intent, p, broker)
        # Rebuilt per order so the sells earlier in this list free up
        # exposure room for the buys after them (sells always come first).
        account = AccountState(
            equity=equity,
            daily_realized_pnl=daily_pnl,
            position_value_by_ticker=dict(position_values),
            total_exposure=sum(position_values.values(), Decimal(0)),
        )
        check = check_order(ProposedOrder(intent.ticker, intent.side, qty, p.mid), account, settings.limits)
        sig = next((s for s in plan.signals if s.asset.fund == intent.ticker), None)
        decision_id = insert_decision(
            cur, env=env, model=model, ticker=intent.ticker, action=intent.side, proposed_size=qty,
            confidence=Decimal(1), reasoning=intent.reason, risk_flags=["dry_run"] if dry_run else [],
            raw_response={"notional": str(intent.notional), "sell_all": intent.sell_all,
                          **(_signal_json(sig) if sig else {})},
            status=check.status.value, risk_veto_reason=check.reason, approved_size=check.approved_size,
        )
        cur.connection.commit()
        if check.status == RiskStatus.VETOED or not check.approved_size:
            order_lines.append(f"{intent.ticker} {intent.side} VETOED by risk layer: {check.reason}")
            continue
        approx = check.approved_size * p.mid
        delta = approx if intent.side == "BUY" else -approx
        position_values[intent.ticker] = max(Decimal(0), position_values.get(intent.ticker, Decimal(0)) + delta)
        if dry_run:
            order_lines.append(f"[dry run] would {intent.side} {check.approved_size} {intent.ticker} (~${approx:.2f})")
            continue
        order_lines += execute_order(cur, env, account_id, trade_client, decision_id, intent.ticker,
                                     intent.side, check.approved_size, p)
        cur.connection.commit()

    header = f"📊 {title} {today}{' — DRY RUN, no orders placed' if dry_run else ''}"
    body = [header, f"Equity: ${equity:.2f}", *lines]
    body += ["Orders:", *order_lines] if order_lines else ["No trades today."]
    if drift:
        body.append("Position drift corrected from Webull: " + "; ".join(drift))
    return "\n".join(body)


def _signal_json(sig: AssetSignal) -> dict:
    return {"signal": sig.asset.signal, "close": sig.close, "sma200": sig.sma, "in_trend": sig.in_trend,
            "fund_vol20": sig.fund_vol, "weight": sig.weight}


def _connect_webull(pid, env):
    """Retry forever while Webull is unreachable, heartbeating so the
    dashboard shows alive-but-degraded rather than dead.
    """
    first_attempt = True
    while True:
        try:
            trade_client = build_trade_client()
            account_id = os.environ.get("WEBULL_ACCOUNT_ID") or first_account_id(trade_client)
            return trade_client, account_id
        except Exception as exc:
            print(f"[autopilot] cannot reach Webull ({exc}); retrying in 60s")
            try:
                with get_connection() as conn, conn.cursor() as cur:
                    touch_autopilot_heartbeat(cur, pid, env, started=first_attempt)
                    conn.commit()
                first_attempt = False
            except Exception as db_exc:
                print(f"[autopilot] heartbeat write failed too: {db_exc}")
            time.sleep(60)


def _wait_for_dashboard_confirmation(trade_client, account_id, pid, env):
    """Headless live confirmation: publish account id + buying power and
    block until the operator confirms from the dashboard.
    """
    balance = get_balance_summary(account_id, trade_client)
    usd = next((a for a in balance.get("account_currency_assets", []) if a.get("currency") == "USD"), {})
    buying_power = usd.get("buying_power") or balance.get("total_cash_balance")
    nonce = uuid.uuid4().hex
    with get_connection() as conn, conn.cursor() as cur:
        request_live_confirmation(cur, nonce, account_id, str(buying_power))
        touch_autopilot_heartbeat(cur, pid, env, started=True)
        conn.commit()
    print(f"[autopilot] waiting for live-trading confirmation from the dashboard "
          f"(account {account_id}, buying power {buying_power}).")
    while True:
        with get_connection() as conn, conn.cursor() as cur:
            confirmed = is_session_confirmed(cur, nonce)
            touch_autopilot_heartbeat(cur, pid, env)
            conn.commit()
        if confirmed:
            print("[autopilot] live session confirmed from the dashboard.")
            return
        time.sleep(10)


def _auto_confirm_live_trading(account_id: str, trade_client) -> None:
    """Unattended live start (AUTOPILOT_AUTO_CONFIRM_LIVE=1): no human step,
    but the real account id + balance still go to the log and Telegram so
    every live session start is on record. Owner's explicit choice for
    Render restarts/deploys (2026-10-13); never set it in .env.
    """
    balance = get_balance_summary(account_id, trade_client)
    print("=" * 60)
    print("WEBULL_ENV=my — LIVE TRADING (auto-confirmed start)")
    print(f"Account ID: {account_id}")
    print(f"Account balance/buying power: {balance}")
    print("=" * 60)
    cash = balance.get("total_cash_balance", "?")
    sent = notify_telegram(f"\U0001F7E2 Rext TradingBot: live session started (auto-confirmed). Cash: ${cash}")
    print(f"[autopilot] Telegram notification {'sent' if sent else 'not sent (check TELEGRAM_* env vars)'}")


def _confirm_session(trade_client, account_id, pid, env) -> bool:
    if env != "my" or is_dry_run():
        return True  # nothing real will be placed
    if os.environ.get("AUTOPILOT_AUTO_CONFIRM_LIVE") == "1":
        _auto_confirm_live_trading(account_id, trade_client)
        return True
    if sys.stdin is not None and sys.stdin.isatty():
        return confirm_live_trading(account_id, trade_client=trade_client)
    _wait_for_dashboard_confirmation(trade_client, account_id, pid, env)
    return True


def in_decision_window(now: dt.datetime) -> bool:
    return now.weekday() < 5 and DECISION_START <= now.time() < DECISION_END


def startup_check(env, account_id, trade_client) -> None:
    """Run the full daily plan once, immediately, as a dry run — whatever
    the live/dry-run setting — and send it to Telegram. Its decision rows
    use STARTUP_CHECK_MODEL, so it never counts as (or blocks) the real
    15:45 rebalance. Added 2026-10-14 after the first Render dry run only
    revealed a data failure at 3:45am; now every deploy proves the whole
    pipeline works within minutes. Skipped quietly when the market is
    closed; never raises.
    """
    try:
        with get_connection() as conn, conn.cursor() as cur:
            summary = run_rebalance(env, account_id, trade_client, cur, load_settings(cur), dry_run=True,
                                    model=STARTUP_CHECK_MODEL, title="Startup check (dry run)")
            conn.commit()
        if summary is None:
            print("[autopilot] startup check skipped: market closed")
            return
        print(summary)
        notify_telegram(summary)
    except Exception as exc:  # noqa: BLE001 — a failed check must alert, not kill the worker
        print(f"[autopilot] startup check FAILED:\n{traceback.format_exc()}")
        notify_telegram(f"⚠️ Rext TradingBot startup check FAILED — the daily run would fail the same way: "
                        f"{type(exc).__name__}: {exc}")


def main():
    lock = acquire_autopilot_lock()
    if lock is None:
        print("[autopilot] ANOTHER AUTOPILOT IS ALREADY RUNNING against this database. Refusing to start a "
              "second instance — two live loops on one account caused the 2026-07-10 stuck-SELL incident.")
        sys.exit(1)

    env = os.environ.get("WEBULL_ENV", "test")
    pid = os.getpid()
    trade_client, account_id = _connect_webull(pid, env)
    if not _confirm_session(trade_client, account_id, pid, env):
        print("Live trading not confirmed — exiting.")
        return

    dry_run = is_dry_run()
    print(f"[autopilot] started: env={env} account={account_id} dry_run={dry_run} "
          f"decision window {DECISION_START:%H:%M}-{DECISION_END:%H:%M} America/New_York")
    notify_telegram(f"Rext TradingBot autopilot up (env={env}, {'DRY RUN' if dry_run else 'LIVE ORDERS'}).")
    startup_check(env, account_id, trade_client)

    first, alerted_on = True, None
    while True:
        if not lock_still_held(lock):
            print("[autopilot] lost the database instance lock — exiting so the platform restarts cleanly")
            sys.exit(1)
        now = dt.datetime.now(NY)
        try:
            with get_connection() as conn, conn.cursor() as cur:
                touch_autopilot_heartbeat(cur, pid, env, started=first)
                first = False
                settings = load_settings(cur)
                due = (not settings.paused and in_decision_window(now)
                       and not rebalance_done_today(cur, env, MODEL_NAME, now.date()))
                conn.commit()
                if due:
                    # Fresh client each day: re-initialises (and so extends + re-saves) the Webull token.
                    trade_client = build_trade_client()
                    summary = run_rebalance(env, account_id, trade_client, cur, settings, dry_run)
                    conn.commit()
                    if summary:
                        clear_autopilot_error(cur)
                        conn.commit()
                        print(summary)
                        notify_telegram(summary)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            tb = traceback.format_exc()
            print(f"[autopilot] cycle failed:\n{tb}")
            try:
                with get_connection() as conn, conn.cursor() as cur:
                    record_autopilot_error(cur, f"{type(exc).__name__}: {exc}")
                    conn.commit()
            except Exception as db_exc:
                print(f"[autopilot] could not record error: {db_exc}")
            if in_decision_window(now) and alerted_on != now.date():
                alerted_on = now.date()  # one alert per day, not one per minute of the window
                notify_telegram(f"⚠️ Rext TradingBot: daily rebalance failed, will retry until "
                                f"{DECISION_END:%H:%M} NY: {type(exc).__name__}: {exc}")
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[autopilot] stopped.")
