"""Regime-filtered, volatility-targeted leveraged-index strategy.

Replaced the Gemini-per-ticker decision engine (2026-10-13) after a
post-mortem on Webull's own order history: -$26.31 realized across 18
round trips, 15 of them losers, almost all of it on 3x ETFs bought and
sold by the LLM on a 10-minute loop.

The rules, all deterministic, decided once per trading day near the close:

  For each sleeve (QQQ -> TQQQ, SPY -> UPRO), half the account each:
  1. Regime: hold the 3x fund only while its UNDERLYING index closes above
     its 200-day SMA. A +/-2% band around the SMA (enter above SMA*1.02,
     exit below SMA*0.98) stops whipsaw on days the index hugs the line.
  2. Size: weight = target_vol / (leverage * 20-day realized vol of the
     index), capped at 100% of the sleeve. Calm markets -> close to fully
     invested; volatile markets -> mostly cash. This is what keeps the
     drawdowns survivable: a plain 200-SMA rule on TQQQ lost -92% from
     1999 in backtest; with vol targeting at 25% the worst was -33%.
  3. Only rebalance when the target differs from the holding by more than
     REBALANCE_THRESHOLD (relative), so a 3% drift doesn't cost a spread.

Backtest (backtest/regime_vol_backtest.py, real index data back to 1999,
3x funds simulated before they existed): ~11% CAGR / -33% max drawdown
1999-2026 at target_vol 0.25; 12 of 28 calendar years negative. The
evidence is "survives the bad decades", not "always wins".

This module is pure — no I/O. Shared by the live autopilot and the
backtest so the two can never drift apart (same idea as accounting.py).
Weights/vol are float analytics; money amounts are Decimal.
"""
import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal


@dataclass(frozen=True)
class Sleeve:
    signal: str        # index whose trend/vol drives the decision
    asset: str         # what actually gets bought
    leverage: int
    allocation: float  # fraction of account equity this sleeve controls


SLEEVES = (
    Sleeve(signal="QQQ", asset="TQQQ", leverage=3, allocation=0.5),
    Sleeve(signal="SPY", asset="UPRO", leverage=3, allocation=0.5),
)

SMA_DAYS = 200
BAND = 0.02
VOL_WINDOW = 20
MAX_SLEEVE_WEIGHT = 1.0
REBALANCE_THRESHOLD = 0.25
MIN_ORDER_VALUE = Decimal("5")   # Webull's fractional-order minimum; smaller diffs aren't worth an order
DEFAULT_TARGET_VOL = 0.25


@dataclass(frozen=True)
class SleeveSignal:
    sleeve: Sleeve
    close: float
    sma: float
    vol: float              # annualized 20-day realized vol of the signal index
    in_market: bool
    weight: float           # fraction of the sleeve's allocation to hold in the asset
    reason: str


def realized_vol(closes: list[float], window: int = VOL_WINDOW) -> float | None:
    if len(closes) < window + 1:
        return None
    rets = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - window, len(closes))]
    mean = sum(rets) / window
    var = sum((r - mean) ** 2 for r in rets) / (window - 1)
    return math.sqrt(var) * math.sqrt(252)


def sleeve_signal(sleeve: Sleeve, closes: list[float], currently_in: bool,
                  target_vol: float = DEFAULT_TARGET_VOL) -> SleeveSignal | None:
    """closes: the signal index's daily closes, OLDEST first, ending with
    today's (live) price. currently_in: whether the sleeve holds its asset
    now — the hysteresis state. None when there isn't enough history.
    """
    if len(closes) < SMA_DAYS or len(closes) < VOL_WINDOW + 1:
        return None
    close = closes[-1]
    sma = sum(closes[-SMA_DAYS:]) / SMA_DAYS
    vol = realized_vol(closes)
    if vol is None or vol <= 0:
        return None

    if currently_in:
        in_market = close >= sma * (1 - BAND)
        regime = (f"{sleeve.signal} {close:.2f} still above exit line {sma * (1 - BAND):.2f}" if in_market
                  else f"{sleeve.signal} {close:.2f} broke below exit line {sma * (1 - BAND):.2f} (SMA200 -2%)")
    else:
        in_market = close > sma * (1 + BAND)
        regime = (f"{sleeve.signal} {close:.2f} cleared entry line {sma * (1 + BAND):.2f} (SMA200 +2%)" if in_market
                  else f"{sleeve.signal} {close:.2f} below entry line {sma * (1 + BAND):.2f}")

    weight = min(MAX_SLEEVE_WEIGHT, target_vol / (sleeve.leverage * vol)) if in_market else 0.0
    reason = f"{regime}; 20d vol {vol:.1%} -> {sleeve.asset} weight {weight:.0%} of sleeve"
    return SleeveSignal(sleeve, close, sma, vol, in_market, weight, reason)


@dataclass(frozen=True)
class OrderIntent:
    ticker: str
    side: str           # BUY | SELL
    notional: Decimal   # positive $ amount
    sell_all: bool      # SELL of the entire holding (exit) — size from the position, not notional
    reason: str


def needs_rebalance(target_value: Decimal, current_value: Decimal) -> bool:
    if target_value <= 0:
        return current_value > 0
    if current_value <= 0:
        return target_value >= MIN_ORDER_VALUE
    diff = abs(target_value - current_value)
    return diff >= MIN_ORDER_VALUE and diff / current_value > Decimal(str(REBALANCE_THRESHOLD))


def plan_orders(equity: Decimal, holdings: dict[str, Decimal], signals: list[SleeveSignal]) -> list[OrderIntent]:
    """holdings: {ticker: current market value}. Anything held that isn't a
    sleeve asset is sold (leftovers from the old LLM strategy). A sleeve
    with no signal (missing data) is simply left alone — never traded on a
    guess. Sells come first so their proceeds fund the buys.
    """
    sells, buys = [], []
    sleeve_assets = {s.sleeve.asset for s in signals} | {s.asset for s in SLEEVES}

    for ticker, value in sorted(holdings.items()):
        if ticker not in sleeve_assets and value > 0:
            sells.append(OrderIntent(ticker, "SELL", value, True, f"{ticker} is not part of the strategy"))

    for sig in signals:
        asset = sig.sleeve.asset
        current = holdings.get(asset, Decimal(0))
        target = (equity * Decimal(str(sig.sleeve.allocation)) * Decimal(str(sig.weight))).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN)
        if not needs_rebalance(target, current):
            continue
        if target <= 0:
            sells.append(OrderIntent(asset, "SELL", current, True, sig.reason))
        elif target > current:
            buys.append(OrderIntent(asset, "BUY", target - current, False, sig.reason))
        else:
            sells.append(OrderIntent(asset, "SELL", current - target, False, sig.reason))
    return sells + buys
