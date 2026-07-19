"""Autopilot: the automated scan -> decide -> risk-check -> execute loop.

Runs continuously. Watchlist, scan interval, risk limits, system prompt, and
the paused flag all live in the bot_settings DB row (edited from the
dashboard) and are re-read at the top of every cycle — changes take effect
without a restart. The AUTOPILOT_*/RISK_* env vars remain only as fallbacks
for when the settings row can't be read.

No per-trade human confirmation — the deterministic risk layer
(risk/checks.py) is what protects every individual order, same as backtest
mode. The only human step is a one-time confirm_live_trading() call at
startup when WEBULL_ENV=my, confirming the *session*, not each trade (see
CLAUDE.md).

ASSUMPTIONS TO VERIFY once Webull's sandbox is reliably reachable (it's been
intermittently down — see CLAUDE.md "Current phase"): the exact field names
used to pull a price out of get_quotes()'s response, an account ID out of
get_account_list()'s response, and an equity figure out of
get_account_balance()'s response. The SDK doesn't statically document these
JSON shapes (they're plain dicts from the API); the _extract_* helpers below
try several plausible keys and raise clearly if none match, rather than
silently computing risk off a wrong number. Run this once sandbox is up,
inspect the printed raw responses, and narrow the key lists to the real ones.
"""
import datetime as dt
import os
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from dotenv import load_dotenv

load_dotenv()

from data.bars import get_daily_bars, get_intraday_bars
from data.indicators import (
    classify_regime,
    has_implausible_gap,
    macro_stance_line,
    regime_line,
    ticker_indicators,
    vixy_line,
    volume_anomaly,
)
from data.quotes import get_quotes
from db.connection import get_connection
from notify import notify_telegram
from research.pull_memory import sync_market_memory
from db.queries import (
    apply_fill_to_position,
    clear_autopilot_error,
    is_session_confirmed,
    request_live_confirmation,
    get_daily_realized_pnl,
    get_latest_macro_memory,
    get_latest_memory_for_ticker,
    get_position_snapshot,
    get_recent_fills_for_ticker,
    get_settings,
    set_position_quantity,
    insert_decision,
    insert_equity_snapshot,
    insert_trade,
    mark_decision_executed,
    mark_decision_failed,
    record_autopilot_error,
    touch_autopilot_heartbeat,
)
from engine.decision_engine import MODEL as DECISION_MODEL, QuotaExhaustedError, get_decision
from execution.trade_client import (
    OrderRejectedError,
    build_trade_client,
    confirm_live_trading,
    get_balance_summary,
    place_order,
    wait_for_fill,
)
from risk.checks import AccountState, ProposedOrder, RiskLimits, RiskStatus, check_order

STARTING_EQUITY_FALLBACK = Decimal(os.environ.get("AUTOPILOT_STARTING_EQUITY", "10000"))
PAUSED_POLL_SECONDS = 15  # how often to re-check the paused flag while paused
MIN_FRACTIONAL_ORDER_VALUE = Decimal("5")  # Webull's minimum $ value for a fractional order

# Guards added after the first live sessions (2026-07-10 performance review):
# churny same-session reversals and stale-quote decisions were the main
# losers. These are deterministic — the strategy prompt states them too, but
# the code is what enforces them.
STALE_QUOTE_MAX_AGE_SECONDS = 600      # skip a ticker (no Gemini call) when its quote is this old — market closed/halted
MAX_BUY_SPREAD_PCT = Decimal("0.01")   # skip BUYs when bid-ask spread exceeds 1% of mid (bad market-order economics)
TRADE_COOLDOWN_HOURS = 3               # no rebuy after a sell, and no exit after a buy, within this window...
COOLDOWN_LOSS_OVERRIDE_PCT = Decimal("-0.03")  # ...unless the position is down more than 3% (cut real losers anytime)

# Market-regime context (2026-07-13 strategy overhaul): each underlying
# index proxy's daily trend is computed in code and shown with EVERY ticker
# decision, so the model can apply the regime-filter rules (the one
# leveraged-ETF approach with robust public backtest evidence) instead of
# judging each ticker blind to the overall tape.
REGIME_PROXIES = {"QQQ": "QQQ / Nasdaq-100 (drives TQQQ & SQQQ)",
                  "SPY": "SPY / S&P 500 (drives UPRO)",
                  "SOXX": "SOXX / semiconductors (drives SOXL & SOXS)"}
VIXY_TICKER = "VIXY"  # free VIX-fear-gauge proxy — raw VIX isn't quotable via Webull (INVALID_SYMBOL)
DAILY_BARS_COUNT = 210  # enough history for SMA200; context only displays the last 30

DEFAULT_SYSTEM_PROMPT = (
    "You are a conservative equity trading decision engine for a small retail "
    "account. Only propose BUY when there is a clear, low-risk setup. Prefer "
    "HOLD when signal is ambiguous. Be concise in your reasoning."
)

# Confirmed against the live Webull MY API 2026-07-05/06: account list rows
# use "account_id"; balance has "total_market_value" + "total_cash_balance"
# (equity = the sum); a depth quote is {"symbol", "bids": [{"price","size"}],
# "asks": [...], "instrument_id", "quote_time"} — no flat last/close field.
_ACCOUNT_ID_KEYS = ("account_id", "accountId", "id")
_LEGACY_PRICE_KEYS = ("close", "last_price", "lastPrice", "last", "close_price", "price", "trade_price")


class AutopilotConfigError(Exception):
    pass


@dataclass(frozen=True)
class CycleConfig:
    watchlist: list[str]
    interval_seconds: int
    limits: RiskLimits
    system_prompt: str
    paused: bool


def _env_fallback_config() -> CycleConfig:
    return CycleConfig(
        watchlist=[t.strip() for t in os.environ.get("AUTOPILOT_WATCHLIST", "AAPL").split(",") if t.strip()],
        interval_seconds=int(os.environ.get("AUTOPILOT_INTERVAL_SECONDS", "600")),
        limits=RiskLimits(
            max_position_value=Decimal(os.environ.get("RISK_MAX_POSITION_VALUE", "1000")),
            max_total_exposure_pct=Decimal(os.environ.get("RISK_MAX_EXPOSURE_PCT", "0.5")),
            max_daily_loss=Decimal(os.environ.get("RISK_MAX_DAILY_LOSS", "300")),
        ),
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        paused=False,
    )


def load_cycle_config(cur) -> CycleConfig:
    """Read the bot_settings row into a CycleConfig. Falls back to env-var
    defaults if the row can't be read (e.g. schema not applied yet) so a
    settings problem degrades to old behavior instead of crashing the loop.
    """
    try:
        row = get_settings(cur)
    except Exception as exc:
        print(f"[autopilot] WARNING: could not read bot_settings ({exc}); using env fallbacks")
        return _env_fallback_config()
    return CycleConfig(
        watchlist=[t.strip().upper() for t in (row["watchlist"] or "").split(",") if t.strip()],
        interval_seconds=int(row["scan_interval_seconds"]),
        limits=RiskLimits(
            max_position_value=Decimal(row["max_position_value"]),
            max_total_exposure_pct=Decimal(row["max_exposure_pct"]),
            max_daily_loss=Decimal(row["max_daily_loss"]),
        ),
        system_prompt=row["system_prompt"] or DEFAULT_SYSTEM_PROMPT,
        paused=bool(row["paused"]),
    )


@dataclass(frozen=True)
class QuotePrices:
    bid: Decimal | None
    ask: Decimal | None
    mid: Decimal  # sizing/risk price; also the limit-price fallback when one side is missing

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
    for key in _LEGACY_PRICE_KEYS:  # flat-shape fallback (backtests, other endpoints)
        if key in quote and quote[key] not in (None, ""):
            try:
                price = Decimal(str(quote[key]))
                return QuotePrices(None, None, price)
            except InvalidOperation:
                continue
    raise AutopilotConfigError(f"no usable price in quote response: {quote!r}")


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


def _fetch_equity(trade_client, account_id: str, env: str = "test") -> Decimal | None:
    """Account equity = total_market_value + total_cash_balance (confirmed
    live response shape). In test, a failed fetch falls back to
    AUTOPILOT_STARTING_EQUITY so development can proceed without Webull; in
    live ("my") it returns None — the caller skips the cycle, because sizing
    real orders off a made-up equity number is worse than not trading.
    """
    try:
        res = trade_client.account_v2.get_account_balance(account_id)
        if res.status_code != 200:
            raise AutopilotConfigError(f"balance fetch failed: {res.status_code} {res.text}")
        balance = res.json()
        if "total_cash_balance" in balance:
            return Decimal(str(balance.get("total_market_value") or 0)) + Decimal(str(balance["total_cash_balance"]))
        raise AutopilotConfigError(f"unrecognized balance response shape: {balance!r}")
    except Exception as exc:
        if env == "my":
            print(f"[autopilot] could not fetch account equity ({exc}); skipping cycle — will not size live orders blind")
            return None
        print(
            f"[autopilot] WARNING: could not fetch equity ({exc}); "
            f"test env, falling back to AUTOPILOT_STARTING_EQUITY={STARTING_EQUITY_FALLBACK}"
        )
        return STARTING_EQUITY_FALLBACK


def _account_state(cur, env, equity: Decimal) -> AccountState:
    snapshot = get_position_snapshot(cur, env)
    position_value_by_ticker = {t: v["quantity"] * v["avg_cost"] for t, v in snapshot.items()}
    total_exposure = sum(position_value_by_ticker.values(), Decimal(0))
    daily_realized_pnl = get_daily_realized_pnl(cur, env)
    return AccountState(
        equity=equity,
        daily_realized_pnl=daily_realized_pnl,
        position_value_by_ticker=position_value_by_ticker,
        total_exposure=total_exposure,
    )


def _format_memory_lines(rows: list[dict]) -> list[str]:
    out = []
    for row in rows:
        sentiment = f" [{row['sentiment']}]" if row.get("sentiment") else ""
        age_days = (dt.datetime.now(dt.timezone.utc) - row["created_at"]).days
        out.append(f"- ({row['category']}{sentiment}, {age_days}d old) {row['summary']}")
    return out


def build_market_data(ticker, prices: QuotePrices, bars: list[dict] | None, position: dict | None,
                      intraday_bars: list[dict] | None = None, recent_fills: list[dict] | None = None,
                      regime_text: str | None = None, ticker_memory: list[dict] | None = None,
                      macro_memory: list[dict] | None = None) -> str:
    """The full decision context for one ticker: market regime, live quote,
    computed indicators, daily + 15-min OHLCV history, the bot's own
    position, its recent trades in this ticker, and any research notes.
    """
    lines = [f"Ticker: {ticker}."]
    if regime_text:
        lines.append("MARKET REGIME (computed, daily bars):")
        lines.append(regime_text)
    bid = f"{prices.bid}" if prices.bid is not None else "n/a"
    ask = f"{prices.ask}" if prices.ask is not None else "n/a"
    lines.append(f"Current quote: bid {bid}, ask {ask}, mid {prices.mid:.4f}.")

    if bars:
        ind = ticker_indicators(bars)
        ind_parts = []
        for key, label in (("sma20", "SMA20"), ("sma50", "SMA50"), ("sma200", "SMA200")):
            if ind.get(key):
                ind_parts.append(f"{label} {ind[key]:.2f}")
        if ind.get("atr14"):
            ind_parts.append(f"ATR14 {ind['atr14']:.2f} ({ind['atr_pct']:.1f}% of price — one normal day's range)")
        vol = volume_anomaly(bars)
        if vol.get("ratio") is not None:
            ind_parts.append(f"volume {vol['ratio']:.1f}x 20d avg" + (" (unusual)" if vol["ratio"] >= 2 else ""))
        if ind_parts:
            lines.append(f"{ticker} indicators: " + ", ".join(ind_parts) + ".")
        if has_implausible_gap(bars):
            lines.append(f"{ticker} regime: UNKNOWN (data gap — possibly an unadjusted split, skipped).")
        else:
            lines.append(f"{ticker} regime (from its own price/SMA trend): {classify_regime(ind)}.")
        lines.append("Recent daily bars, newest first (date O/H/L/C, volume):")
        for b in bars[:30]:
            date = str(b.get("time", ""))[:10]
            lines.append(
                f"{date} O{b.get('open')} H{b.get('high')} L{b.get('low')} C{b.get('close')} V{b.get('volume')}"
            )
    else:
        lines.append("No historical bars available for this scan.")

    if intraday_bars:
        lines.append("Recent 15-minute bars, newest first (UTC time O/H/L/C):")
        for b in intraday_bars[:20]:
            t = str(b.get("time", ""))[11:16]
            lines.append(f"{t} O{b.get('open')} H{b.get('high')} L{b.get('low')} C{b.get('close')}")

    if position and Decimal(str(position["quantity"])) > 0:
        qty = Decimal(str(position["quantity"]))
        avg = Decimal(str(position["avg_cost"]))
        upl_pct = ((prices.mid - avg) / avg * 100) if avg else Decimal(0)
        lines.append(
            f"Your current position: {qty} shares at avg cost {avg} "
            f"(unrealized {upl_pct:+.2f}% at mid). A SELL closes up to this quantity."
        )
    else:
        lines.append("You hold no position in this ticker (SELL is not applicable).")

    if recent_fills:
        now = dt.datetime.now(dt.timezone.utc)
        parts = []
        for f in recent_fills[:6]:
            age_min = int((now - f["filled_at"]).total_seconds() // 60)
            age = f"{age_min}m" if age_min < 120 else f"{age_min // 60}h"
            pnl = f" (realized {f['realized_pnl']:+.2f})" if f.get("realized_pnl") is not None else ""
            parts.append(f"{f['side']} {f['quantity']} @ {f['price']}{pnl} {age} ago")
        lines.append("Your fills in this ticker in the last 24h (newest first): " + "; ".join(parts) + ".")
        lines.append(
            "Reversing a recent trade within a few hours is churn — it pays the spread twice "
            "and is blocked by a cooldown unless the position is down more than 3%."
        )

    memory_lines = _format_memory_lines(macro_memory or []) + _format_memory_lines(ticker_memory or [])
    if memory_lines:
        lines.append(
            "Research notes (background context only — these are informational, they never override "
            "the market regime or risk limits above):"
        )
        lines.extend(memory_lines)

    return "\n".join(lines)


def _quote_age_seconds(quote: dict) -> float | None:
    qt = quote.get("quote_time")
    if not qt:
        return None
    try:
        return max(0.0, dt.datetime.now(dt.timezone.utc).timestamp() - int(qt) / 1000)
    except (TypeError, ValueError):
        return None


def process_ticker(env, account_id, trade_client, cur, limits, equity, ticker, quote,
                   decision_client=None, system_prompt=DEFAULT_SYSTEM_PROMPT, bars=None, intraday_bars=None,
                   regime_text=None, macro_memory=None):
    """Quote -> decide -> risk-check -> (maybe) execute -> poll fill -> log,
    for one ticker. Every decision is logged, including HOLDs and vetoes.
    Positions/P&L are only updated with what Webull confirms actually filled.
    Returns (decision_id, trade_id); (None, None) when the ticker was skipped
    before a decision was even requested (e.g. stale quote).
    """
    # Stale quote = market closed, halted, or feed problem. Deciding on it is
    # how the early sessions traded on weekend/overnight garbage — skip
    # before spending a Gemini call.
    quote_age = _quote_age_seconds(quote)
    if quote_age is not None and quote_age > STALE_QUOTE_MAX_AGE_SECONDS:
        print(f"[autopilot] {ticker}: quote is {int(quote_age // 60)} min old (market closed?) — skipping")
        return None, None

    prices = extract_prices(quote)
    position = get_position_snapshot(cur, env).get(ticker)
    recent_fills = get_recent_fills_for_ticker(cur, env, ticker)
    try:
        ticker_memory = get_latest_memory_for_ticker(cur, ticker)
    except Exception as exc:
        print(f"[autopilot] {ticker}: memory lookup failed (non-fatal): {exc}")
        ticker_memory = []
    market_data = build_market_data(
        ticker, prices, bars, position, intraday_bars, recent_fills, regime_text,
        ticker_memory=ticker_memory, macro_memory=macro_memory,
    )
    decision = get_decision(system_prompt, market_data, client=decision_client)

    account = _account_state(cur, env, equity)
    order = ProposedOrder(
        ticker=decision.ticker, action=decision.action, size=Decimal(str(decision.size)), price=prices.mid
    )
    result = check_order(order, account, limits)

    decision_id = insert_decision(
        cur, env=env, model=DECISION_MODEL, ticker=ticker, action=decision.action,
        proposed_size=Decimal(str(decision.size)), confidence=Decimal(str(decision.confidence)),
        reasoning=decision.reasoning, risk_flags=decision.risk_flags,
        raw_response=decision.model_dump(), status=result.status.value, risk_veto_reason=result.reason,
        approved_size=result.approved_size,
    )
    print(
        f"[autopilot] {ticker}: {decision.action} -> {result.status.value}"
        + (f" ({result.reason})" if result.reason else "")
    )

    if result.status == RiskStatus.VETOED or decision.action == "HOLD" or not result.approved_size:
        return decision_id, None

    # Anti-churn cooldowns (2026-07-10 review: same-session reversals — sell
    # then rebuy, buy then scalp-sell minutes later — were a top loss source;
    # every reversal pays the spread twice for no edge).
    now = dt.datetime.now(dt.timezone.utc)
    cooldown = dt.timedelta(hours=TRADE_COOLDOWN_HOURS)
    if decision.action == "BUY":
        last_sell = next((f for f in recent_fills if f["side"] == "SELL"), None)
        if last_sell and now - last_sell["filled_at"] < cooldown:
            print(f"[autopilot] {ticker}: BUY blocked — sold this {int((now - last_sell['filled_at']).total_seconds() // 60)} min ago (cooldown)")
            return decision_id, None
        if prices.bid is not None and prices.ask is not None and prices.mid > 0:
            spread_pct = (prices.ask - prices.bid) / prices.mid
            if spread_pct > MAX_BUY_SPREAD_PCT:
                print(f"[autopilot] {ticker}: BUY blocked — spread {spread_pct:.2%} too wide for market-order economics")
                return decision_id, None

    # SELLs are clamped to what we actually hold — this is a long-only cash
    # account; a SELL beyond the position (or with none) would be a short
    # attempt Webull rejects anyway. Skip early instead of burning an order.
    effective_size = result.approved_size
    if decision.action == "SELL":
        held = Decimal(str(position["quantity"])) if position else Decimal(0)
        if held <= 0:
            print(f"[autopilot] {ticker}: SELL proposed but nothing held — skipping")
            return decision_id, None
        effective_size = min(effective_size, held)

        last_buy = next((f for f in recent_fills if f["side"] == "BUY"), None)
        if last_buy and now - last_buy["filled_at"] < cooldown:
            avg = Decimal(str(position["avg_cost"]))
            upl_pct = ((prices.mid - avg) / avg) if avg else Decimal(0)
            if upl_pct > COOLDOWN_LOSS_OVERRIDE_PCT:
                print(
                    f"[autopilot] {ticker}: SELL blocked — bought this "
                    f"{int((now - last_buy['filled_at']).total_seconds() // 60)} min ago and P/L is "
                    f"{upl_pct:+.2%} (cooldown; only losses beyond {COOLDOWN_LOSS_OVERRIDE_PCT:.0%} may exit early)"
                )
                return decision_id, None

    # Webull sizing rules (confirmed live 2026-07-06): whole shares go as LIMIT
    # orders; sub-share quantities are allowed but only as MARKET orders, with
    # at most 4 decimal places (FRACT_QTY_SCALE_LESS_5 rejection otherwise) and
    # at least $5 of order value. risk.checks resizes by dollar amount and can
    # land anywhere — shape the quantity here at the execution boundary, not in
    # risk/checks.py (shared with the backtest, where fractions are fine).
    # A mixed size like 2.5 shares is floored to 2 whole shares rather than
    # split into two orders — one order per decision keeps fills/audit simple.
    share_qty = effective_size.to_integral_value(rounding=ROUND_DOWN)
    ref_price = prices.buy_limit() if decision.action == "BUY" else prices.sell_limit()
    if share_qty >= 1:
        order_qty, order_type, exec_price = share_qty, "LIMIT", ref_price
    else:
        frac_qty = effective_size.quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
        if frac_qty <= 0:
            print(f"[autopilot] {ticker}: size {effective_size:.6f} rounds to nothing tradeable — skipping")
            return decision_id, None
        if frac_qty * ref_price < MIN_FRACTIONAL_ORDER_VALUE:
            print(
                f"[autopilot] {ticker}: fractional order ~${frac_qty * ref_price:.2f} is under Webull's "
                f"${MIN_FRACTIONAL_ORDER_VALUE} minimum — skipping"
            )
            return decision_id, None
        # Fractional orders are MARKET-only per Webull: no price control, fills
        # at the prevailing price. ref_price is kept for logging/estimates; the
        # recorded fill uses the actual avg fill price from wait_for_fill.
        order_qty, order_type, exec_price = frac_qty, "MARKET", ref_price

    try:
        order_result = place_order(
            account_id, ticker, decision.action, order_qty, exec_price if order_type == "LIMIT" else None,
            trade_client=trade_client, order_type=order_type,
        )
    except OrderRejectedError as exc:
        print(f"[autopilot] {ticker}: order rejected: {exc}")
        insert_trade(
            cur, decision_id=decision_id, env=env, ticker=ticker, side=decision.action,
            quantity=order_qty, price=exec_price, order_id=None, status="rejected",
            raw_order_response={"error": str(exc)},
        )
        mark_decision_failed(cur, decision_id)
        return decision_id, None

    outcome = wait_for_fill(account_id, order_result.client_order_id, trade_client=trade_client)
    raw_combined = {"placed": order_result.raw_response, "detail": outcome.raw}

    if outcome.status in ("filled", "partial"):
        # status 'filled' with an unparseable qty means fully filled — use the order size
        fill_qty = outcome.filled_quantity if outcome.filled_quantity > 0 else (
            order_qty if outcome.status == "filled" else Decimal(0)
        )
        if fill_qty > 0:
            fill_price = outcome.avg_fill_price or exec_price
            realized_pnl = apply_fill_to_position(cur, env, ticker, decision.action, fill_qty, fill_price)
            trade_id = insert_trade(
                cur, decision_id=decision_id, env=env, ticker=ticker, side=decision.action,
                quantity=fill_qty, price=fill_price, order_id=order_result.client_order_id,
                status=outcome.status, raw_order_response=raw_combined,
                realized_pnl=realized_pnl if decision.action == "SELL" else None,
            )
            mark_decision_executed(cur, decision_id, trade_id)
            print(f"[autopilot] {ticker}: {outcome.status} {fill_qty} @ {outcome.avg_fill_price or exec_price}, trade_id={trade_id}")
            return decision_id, trade_id

    if outcome.status == "cancelled":
        insert_trade(
            cur, decision_id=decision_id, env=env, ticker=ticker, side=decision.action,
            quantity=order_qty, price=exec_price, order_id=order_result.client_order_id,
            status="cancelled", raw_order_response=raw_combined,
        )
        mark_decision_failed(cur, decision_id)
        print(f"[autopilot] {ticker}: order did not fill and was cancelled")
        return decision_id, None

    # 'submitted' (cancel failed) or 'unknown' (couldn't parse status): record
    # without touching positions and shout — the operator should check Webull.
    insert_trade(
        cur, decision_id=decision_id, env=env, ticker=ticker, side=decision.action,
        quantity=order_qty, price=exec_price, order_id=order_result.client_order_id,
        status="submitted", raw_order_response=raw_combined,
    )
    print(
        f"[autopilot] {ticker}: WARNING — order {order_result.client_order_id} state is "
        f"'{outcome.status}'; positions NOT updated. Check the order in Webull."
    )
    return decision_id, None


def _build_regime_text(bars_fn) -> str | None:
    """Compute the market-regime block: each index proxy's daily trend, plus
    VIXY (free fear-gauge proxy) and a code-computed risk-on/risk-off
    summary line. None (with a loud print) when the data can't be fetched —
    the model is told the regime is unavailable rather than shown something
    stale.
    """
    symbols = list(REGIME_PROXIES) + [VIXY_TICKER]
    try:
        proxy_bars = bars_fn(symbols, DAILY_BARS_COUNT)
    except TypeError:
        proxy_bars = bars_fn(symbols)  # test fakes without a count param
    except Exception as exc:
        print(f"[autopilot] regime bars fetch failed (non-fatal): {exc}")
        return None
    lines = [regime_line(label, proxy_bars.get(sym) or []) for sym, label in REGIME_PROXIES.items()]
    vixy_bars = proxy_bars.get(VIXY_TICKER) or []
    lines.append(vixy_line(vixy_bars))
    index_regimes = [classify_regime(ticker_indicators(proxy_bars.get(sym) or [])) for sym in REGIME_PROXIES]
    lines.append(macro_stance_line(index_regimes, vixy_bars))
    return "\n".join(lines)


def scan_once(env, account_id, trade_client, cur, config: CycleConfig, quotes_fn=get_quotes,
              decision_client=None, bars_fn=get_daily_bars, intraday_fn=get_intraday_bars):
    """One full pass over the watchlist. Never lets one bad ticker, or a
    failed quote fetch, kill the whole cycle.
    """
    try:
        quotes = quotes_fn(config.watchlist)
    except Exception as exc:
        print(f"[autopilot] quote fetch failed, skipping this cycle: {exc}")
        return

    # Skip the bars fetches entirely when every quote is stale (market
    # closed) — the per-ticker guard would skip them all anyway.
    ages = [_quote_age_seconds(q) for q in quotes.values()]
    known_ages = [a for a in ages if a is not None]
    if known_ages and min(known_ages) > STALE_QUOTE_MAX_AGE_SECONDS:
        print(f"[autopilot] all quotes are stale (oldest-freshest {int(min(known_ages) // 60)} min) — market closed; idle cycle")
        return

    try:
        all_bars = bars_fn(config.watchlist, DAILY_BARS_COUNT)
    except TypeError:
        all_bars = bars_fn(config.watchlist)  # test fakes without a count param
    except Exception as exc:
        print(f"[autopilot] bars fetch failed, decisions will be quote-only this cycle: {exc}")
        all_bars = {}
    try:
        all_intraday = intraday_fn(config.watchlist)
    except Exception as exc:
        print(f"[autopilot] intraday bars fetch failed (non-fatal): {exc}")
        all_intraday = {}

    regime_text = _build_regime_text(bars_fn)
    try:
        macro_memory = get_latest_macro_memory(cur)
    except Exception as exc:
        print(f"[autopilot] macro memory lookup failed (non-fatal): {exc}")
        macro_memory = []

    equity = _fetch_equity(trade_client, account_id, env)
    if equity is None:
        return
    try:
        insert_equity_snapshot(cur, env, equity)
    except Exception as exc:
        print(f"[autopilot] equity snapshot failed (non-fatal): {exc}")

    any_decision_succeeded = False
    any_error_this_cycle = False
    for ticker, quote in quotes.items():
        try:
            decision_id, _ = process_ticker(
                env, account_id, trade_client, cur, config.limits, equity, ticker, quote,
                decision_client, system_prompt=config.system_prompt, bars=all_bars.get(ticker),
                intraday_bars=all_intraday.get(ticker), regime_text=regime_text, macro_memory=macro_memory,
            )
            if decision_id is not None:
                any_decision_succeeded = True
        except QuotaExhaustedError as exc:
            # Quota is global — abandon the rest of this scan instead of
            # burning a failed call per remaining ticker. Surfaced on the
            # dashboard via autopilot_status.last_error.
            print(f"[autopilot] GEMINI QUOTA EXHAUSTED — skipping the rest of this cycle: {exc}")
            try:
                record_autopilot_error(cur, f"Gemini API quota exhausted: {exc}")
            except Exception as db_exc:
                print(f"[autopilot] could not record quota error: {db_exc}")
            return
        except Exception as exc:
            # 2026-07-10 incident: a silent per-ticker exception (never
            # identified — nothing captured it) meant an "approved" SELL
            # never reached place_order for 4+ hours, with no trace anywhere.
            # Full traceback now goes to the persistent log AND the
            # dashboard, so a repeat is diagnosable instead of invisible.
            tb = traceback.format_exc()
            print(f"[autopilot] {ticker}: unexpected error, skipping this ticker this cycle:\n{tb}")
            any_error_this_cycle = True
            try:
                record_autopilot_error(cur, f"{ticker}: {type(exc).__name__}: {exc}")
            except Exception as db_exc:
                print(f"[autopilot] could not record ticker error: {db_exc}")

    if any_decision_succeeded and not any_error_this_cycle:
        # A fully clean cycle — take down any stale dashboard alert. Don't
        # clear if this cycle itself had an error: a mix of "AAPL fine,
        # SOXL blew up" must stay visible, not get wiped by AAPL's success.
        try:
            clear_autopilot_error(cur)
        except Exception as db_exc:
            print(f"[autopilot] could not clear error state: {db_exc}")


def reconcile_positions(trade_client, account_id, env) -> None:
    """Sync our positions table to Webull's authoritative position API at
    session start. Added after the 2026-07-13 incident: a cancel-fill race
    left the DB believing in a TQQQ share Webull had already sold, and the
    bot spent days trying to sell phantom stock (SELL_SHORT rejections).
    The broker's statement is the source of truth; our table is a cache.
    """
    try:
        res = trade_client.account_v2.get_account_position(account_id)
        if res.status_code != 200:
            print(f"[autopilot] position reconciliation skipped: HTTP {res.status_code}")
            return
        body = res.json()
        webull = {p["symbol"]: p for p in body if isinstance(p, dict) and p.get("symbol")} if isinstance(body, list) else {}
    except Exception as exc:
        print(f"[autopilot] position reconciliation skipped ({exc})")
        return

    drift = []
    try:
        with get_connection() as conn, conn.cursor() as cur:
            db_positions = get_position_snapshot(cur, env)
            for ticker, pos in db_positions.items():
                db_qty = Decimal(str(pos["quantity"]))
                wb = webull.get(ticker)
                wb_qty = Decimal(str(wb["quantity"])) if wb else Decimal(0)
                if wb_qty != db_qty:
                    drift.append(f"{ticker}: db={db_qty} -> webull={wb_qty}")
                    cost = Decimal(str(wb["cost_price"])) if wb and wb.get("cost_price") else Decimal(str(pos["avg_cost"]))
                    set_position_quantity(cur, env, ticker, wb_qty, cost)
            for ticker, wb in webull.items():
                if ticker not in db_positions and Decimal(str(wb["quantity"])) > 0:
                    drift.append(f"{ticker}: db=0 -> webull={wb['quantity']}")
                    set_position_quantity(cur, env, ticker, Decimal(str(wb["quantity"])), Decimal(str(wb.get("cost_price") or 0)))
            conn.commit()
    except Exception as exc:
        print(f"[autopilot] position reconciliation failed ({exc})")
        return

    if drift:
        summary = "; ".join(drift)
        print(f"[autopilot] POSITION DRIFT corrected from Webull's records: {summary}")
        notify_telegram(f"⚠️ Rext TradingBot: position drift corrected at startup — {summary}")
    else:
        print("[autopilot] positions reconciled with Webull: no drift")


def _connect_webull(pid, env):
    """Build the trade client and resolve the account id, retrying forever
    while Webull is unreachable (its sandbox has real outages) — even
    TradeClient's constructor makes an HTTP call, so it's inside the retry
    too. Heartbeats during retries so the dashboard shows the process as
    alive-but-degraded instead of dead.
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
    """Headless live-confirmation (cloud deployments have no terminal to type
    "yes" into): publish the real account id + buying power to the
    live_confirmations table and block until the operator confirms from the
    dashboard. A fresh confirmation is required per process start, same as
    the typed prompt. Heartbeats while waiting so the dashboard shows the
    process as alive.
    """
    import uuid

    balance = get_balance_summary(account_id, trade_client)
    usd = next(
        (a for a in balance.get("account_currency_assets", []) if a.get("currency") == "USD"),
        {},
    )
    buying_power = usd.get("buying_power") or balance.get("total_cash_balance")
    nonce = uuid.uuid4().hex

    with get_connection() as conn, conn.cursor() as cur:
        request_live_confirmation(cur, nonce, account_id, str(buying_power))
        touch_autopilot_heartbeat(cur, pid, env, started=True)
        conn.commit()

    print(
        f"[autopilot] WEBULL_ENV=my, no terminal attached — waiting for live-trading "
        f"confirmation from the dashboard (account {account_id}, buying power {buying_power})."
    )
    while True:
        with get_connection() as conn, conn.cursor() as cur:
            confirmed = is_session_confirmed(cur, nonce)
            touch_autopilot_heartbeat(cur, pid, env)
            conn.commit()
        if confirmed:
            print("[autopilot] live session confirmed from the dashboard.")
            return
        time.sleep(10)


_LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autopilot.lock")


def _pid_is_running(pid: int) -> bool:
    """Windows-only check that a PID belongs to a live process (any process,
    not necessarily python — good enough to detect a stale vs live lock).
    """
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        return str(pid) in out
    except Exception:
        return False  # can't tell — treat as not running, don't block startup forever


def _acquire_single_instance_lock() -> None:
    """Refuse to start a second autopilot: two live-trading loops racing on
    the same account with no coordination between them caused a real
    incident (2026-07-10 — a stop-loss SELL silently never executed for 4+
    hours, most likely from two processes stepping on each other). One
    lock file with our PID; a second launch sees a live PID in it and exits.
    """
    if os.path.exists(_LOCK_PATH):
        try:
            existing_pid = int(open(_LOCK_PATH).read().strip())
        except (ValueError, OSError):
            existing_pid = None
        if existing_pid and _pid_is_running(existing_pid):
            print(
                f"[autopilot] ANOTHER AUTOPILOT IS ALREADY RUNNING (pid {existing_pid}). "
                f"Refusing to start a second instance — two live-trading loops on the same "
                f"account is how the 2026-07-10 stuck-SELL incident happened. Stop the other "
                f"process first (or delete {_LOCK_PATH} if you're certain it's stale)."
            )
            sys.exit(1)
        # stale lock (process is gone) — safe to take over
    with open(_LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))


def _release_single_instance_lock() -> None:
    try:
        if os.path.exists(_LOCK_PATH):
            os.remove(_LOCK_PATH)
    except OSError:
        pass


class _Tee:
    """Duplicates writes to multiple streams — lets the console stay
    interactive (for the typed "yes" prompt) while every run is also
    captured to a persistent log file for post-mortem debugging. The
    2026-07-10 incident was undiagnosable partly because nothing captured
    that session's output anywhere.
    """

    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)
            s.flush()

    def flush(self):
        for s in self._streams:
            s.flush()


def _enable_persistent_logging():
    log_dir = os.path.dirname(os.path.abspath(__file__))
    log_path = os.path.join(log_dir, f"autopilot_run_{dt.datetime.now(dt.timezone.utc):%Y-%m-%d}.log")
    log_file = open(log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.stdout, log_file)
    sys.stderr = _Tee(sys.stderr, log_file)
    print(f"[autopilot] session output also logging to {log_path}")


def _notify_windows(title: str, message: str) -> None:
    """Best-effort desktop balloon notification via .NET WinForms (built
    into Windows, no extra install). Never raises — a notification failing
    must not stop the bot from trading.
    """
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        f"$n.BalloonTipTitle = '{title}'; "
        f"$n.BalloonTipText = '{message}'; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(15000); "
        "Start-Sleep -Seconds 1"
    )
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        print(f"[autopilot] desktop notification failed (non-fatal): {exc}")


def _auto_confirm_live_trading(account_id: str, trade_client) -> None:
    """Unattended live-session start for the scheduled/automatic launch —
    the owner explicitly asked to remove the typed "yes" for this path only
    (2026-07-11). Still fetches and logs the real account id + buying power
    for the audit trail, and fires a desktop notification, but does not
    block on any human action. The typed prompt (confirm_live_trading) and
    the dashboard button (_wait_for_dashboard_confirmation) are untouched
    for manual/headless-but-attended launches — this is a separate, opt-in
    third path, gated by AUTOPILOT_AUTO_CONFIRM_LIVE, not a replacement.
    """
    balance = get_balance_summary(account_id, trade_client)
    print("=" * 60)
    print("WEBULL_ENV=my — LIVE TRADING MODE (scheduled, unattended start)")
    print(f"Account ID: {account_id}")
    print(f"Account balance/buying power: {balance}")
    print("AUTOPILOT_AUTO_CONFIRM_LIVE is set — proceeding without a typed confirmation.")
    print("=" * 60)
    cash = balance.get("total_cash_balance", "?")
    _notify_windows("Rext TradingBot", f"Live trading started automatically. Cash: ${cash}")
    sent = notify_telegram(f"\U0001F7E2 Rext TradingBot: live session started. Cash available: ${cash}")
    print(f"[autopilot] Telegram notification {'sent' if sent else 'not sent (check TELEGRAM_* env vars)'}")


def main():
    _enable_persistent_logging()
    _acquire_single_instance_lock()
    try:
        _main_inner()
    finally:
        _release_single_instance_lock()


def _main_inner():
    env = os.environ.get("WEBULL_ENV", "test")
    pid = os.getpid()
    trade_client, account_id = _connect_webull(pid, env)

    if env == "my":
        if os.environ.get("AUTOPILOT_AUTO_CONFIRM_LIVE") == "1":
            _auto_confirm_live_trading(account_id, trade_client)
        elif sys.stdin is not None and sys.stdin.isatty():
            if not confirm_live_trading(account_id, trade_client=trade_client):
                print("Live trading not confirmed — exiting without starting the autopilot.")
                return
        else:
            _wait_for_dashboard_confirmation(trade_client, account_id, pid, env)
        print("Live trading confirmed for this session. The autopilot will now place real orders automatically.")
        reconcile_positions(trade_client, account_id, env)

    sync_market_memory()  # best-effort weekly research pull — never blocks startup

    print(f"[autopilot] starting: env={env} pid={pid} account={account_id} (settings live in bot_settings)")
    first_cycle = True
    try:
        while True:
            with get_connection() as conn, conn.cursor() as cur:
                config = load_cycle_config(cur)
                touch_autopilot_heartbeat(cur, pid, env, started=first_cycle)
                first_cycle = False
                if config.paused:
                    conn.commit()
                    time.sleep(PAUSED_POLL_SECONDS)
                    continue
                if not config.watchlist:
                    print("[autopilot] watchlist is empty — nothing to scan; pausing this cycle")
                    conn.commit()
                    time.sleep(PAUSED_POLL_SECONDS)
                    continue
                scan_once(env, account_id, trade_client, cur, config)
                conn.commit()
            time.sleep(config.interval_seconds)
    except KeyboardInterrupt:
        print("\n[autopilot] stopped.")


if __name__ == "__main__":
    main()
