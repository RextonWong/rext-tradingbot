"""Trend-filtered, risk-parity, volatility-targeted multi-asset strategy.

Chosen 2026-10-14 after a strategy bake-off (2006-2026 daily backtests,
leveraged funds simulated before inception with T-bill financing and a drag
calibrated to the real funds; in-sample 2006-2015 vs out-of-sample
2016-2026). Replaced strategy/regime_vol.py (TQQQ/UPRO only).

Universe — each fund is held only while its UNDERLYING is in an uptrend:
    QQQ -> TQQQ (3x Nasdaq-100)      SPY -> UPRO (3x S&P 500)
    TLT -> TMF  (3x 20y Treasuries)  GLD -> UGL  (2x gold)
Idle cash sits in SGOV (0-3 month T-bills) instead of earning nothing.

Daily, near the close:
  1. Trend: underlying above its 200-day SMA, +/-2% hysteresis band.
  2. Risk parity: in-trend funds weighted by inverse 20-day volatility of
     the FUND's own returns.
  3. Vol target: scale so the 60-day covariance-predicted volatility of the
     whole portfolio equals target_vol, total capped at MAX_INVESTED
     (cash account, no margin).
  4. Rebalance a fund only on entry/exit or when >50% off target (fixed
     per-order fees, see REBALANCE_THRESHOLD).

Why this one: at a matched worst drawdown (-35%) it returned ~19.7%/yr vs
~15.7% for the old TQQQ/UPRO bot, and was about equally good in-sample
(20.6%) and out-of-sample (19.3%) — the old one leaned on the 2016-26 tech
bull. Stocks, long Treasuries and gold rarely all trend down together, so
diversification is what pays for the extra return. At target_vol 0.40:
~22%/yr, -39% max drawdown, 3 losing years out of 21 (2006-2026). Above
~0.40 the 100% cap binds and returns flatten while drawdowns keep growing.
Rejected in the bake-off: adding small caps / emerging markets (worse),
top-k momentum rotation (decent, less consistent), an RSI(2) dip-buying
overlay (no gain at matched risk), hedgefundie UPRO/TMF (-74% drawdown).

Pure functions, no I/O — shared by autopilot.py and the backtest.
Weights/vol are float analytics; money is Decimal.
"""
import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal


@dataclass(frozen=True)
class Asset:
    signal: str   # underlying whose trend gates the fund
    fund: str     # what gets bought


ASSETS = (
    Asset("QQQ", "TQQQ"),
    Asset("SPY", "UPRO"),
    Asset("TLT", "TMF"),
    Asset("GLD", "UGL"),
)
CASH_FUND = "SGOV"

SMA_DAYS = 200
BAND = 0.02
VOL_WINDOW = 20
COV_WINDOW = 60
MAX_INVESTED = 0.97            # leave a little cash for rounding/fees
CASH_FUND_MIN_ORDER = Decimal("100")  # SGOV only pays once the parked amount covers its order fees
# Webull MY charges a fixed ~US$0.24 "stamp duty" per order (plus a US$0.99
# commission that is currently waived), seen on the first live fills on
# 2026-10-14. On a ~US$280 account a 25% threshold meant ~75 orders/yr and
# ~US$19/yr of fees (~7% of the account). 50% cut that to ~33 orders/yr
# with equal-or-better returns in both halves of the backtest, and keeps
# the strategy profitable even if the commission waiver ends.
REBALANCE_THRESHOLD = 0.50
MIN_ORDER_VALUE = Decimal("25")  # $0.24 fee = ~1% of a $25 order; smaller isn't worth placing
MAX_PLAUSIBLE_DAILY_MOVE = 0.45  # bigger = a split in the bar data, not a real move
DEFAULT_TARGET_VOL = 0.40
FUND_HISTORY_DAYS = COV_WINDOW + 1


def in_trend(closes: list[float], currently_in: bool) -> tuple[bool, float] | None:
    """(in_trend, sma) with hysteresis; closes oldest first, ending today."""
    if len(closes) < SMA_DAYS:
        return None
    sma = sum(closes[-SMA_DAYS:]) / SMA_DAYS
    last = closes[-1]
    return (last >= sma * (1 - BAND) if currently_in else last > sma * (1 + BAND)), sma


def daily_returns(closes: list[float]) -> list[float]:
    """Close-to-close returns; implausible jumps (splits in unadjusted bar
    data) are treated as 0 so one split can't poison 60 days of risk math."""
    out = []
    for a, b in zip(closes[:-1], closes[1:]):
        r = b / a - 1 if a > 0 else 0.0
        out.append(0.0 if abs(r) > MAX_PLAUSIBLE_DAILY_MOVE else r)
    return out


def _std(xs: list[float]) -> float:
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _cov(a: list[float], b: list[float]) -> float:
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (len(a) - 1)


@dataclass(frozen=True)
class AssetSignal:
    asset: Asset
    close: float
    sma: float
    in_trend: bool
    fund_vol: float     # annualized 20-day vol of the fund
    weight: float       # fraction of equity


@dataclass(frozen=True)
class Plan:
    signals: list[AssetSignal]
    portfolio_vol: float   # predicted, after scaling
    invested: float        # sum of fund weights
    cash_weight: float     # target weight of CASH_FUND


def target_weights(signal_closes: dict[str, list[float]], fund_returns: dict[str, list[float]],
                   held: set[str], target_vol: float = DEFAULT_TARGET_VOL) -> Plan:
    """signal_closes: underlying closes (oldest first, ending with today's
    live price), >= SMA_DAYS each. fund_returns: each fund's last
    COV_WINDOW daily returns, aligned on the same dates. held: funds
    currently owned (the hysteresis state). Raises ValueError on short data
    — never trade on a partial picture.
    """
    trends, vols = {}, {}
    for a in ASSETS:
        t = in_trend(signal_closes.get(a.signal, []), a.fund in held)
        rets = fund_returns.get(a.fund, [])
        if t is None or len(rets) < COV_WINDOW:
            raise ValueError(f"not enough history for {a.signal}/{a.fund}")
        trends[a.fund] = t
        vols[a.fund] = _std(rets[-VOL_WINDOW:]) * math.sqrt(252)

    active = [a for a in ASSETS if trends[a.fund][0] and vols[a.fund] > 0]
    weights = {a.fund: 0.0 for a in ASSETS}
    pv = 0.0
    if active:
        inv = {a.fund: 1 / vols[a.fund] for a in active}
        total = sum(inv.values())
        w = {f: v / total for f, v in inv.items()}
        rets = {a.fund: fund_returns[a.fund][-COV_WINDOW:] for a in active}
        var = sum(w[i] * w[j] * _cov(rets[i], rets[j]) * 252 for i in w for j in w)
        pv = math.sqrt(max(var, 1e-12))
        scale = min(MAX_INVESTED / sum(w.values()), target_vol / pv)
        weights.update({f: x * scale for f, x in w.items()})
        pv *= scale

    signals = [AssetSignal(a, signal_closes[a.signal][-1], trends[a.fund][1], trends[a.fund][0],
                           vols[a.fund], weights[a.fund]) for a in ASSETS]
    invested = sum(weights.values())
    return Plan(signals, pv, invested, max(0.0, MAX_INVESTED - invested))


def describe(sig: AssetSignal) -> str:
    a = sig.asset
    if sig.in_trend:
        return (f"{a.signal} {sig.close:.2f} in uptrend (200d avg {sig.sma:.2f}); {a.fund} vol "
                f"{sig.fund_vol:.0%} -> {sig.weight:.0%} of account")
    return f"{a.signal} {sig.close:.2f} not in uptrend (200d avg {sig.sma:.2f}) -> no {a.fund}"


@dataclass(frozen=True)
class OrderIntent:
    ticker: str
    side: str           # BUY | SELL
    notional: Decimal   # positive $ amount
    sell_all: bool      # sell the whole holding (exit) — size from the position, not notional
    reason: str


def needs_rebalance(target_value: Decimal, current_value: Decimal, min_order: Decimal = MIN_ORDER_VALUE) -> bool:
    """Exit only when the target is zero (out of trend / not in the
    strategy) — never because a small target dipped under min_order, which
    made positions near the minimum churn in and out (2026-10-14 fee
    analysis). Enter only when the buy is worth at least min_order."""
    if target_value <= 0:
        return current_value > 0
    if current_value <= 0:
        return target_value >= min_order
    diff = abs(target_value - current_value)
    return diff >= min_order and diff / current_value > Decimal(str(REBALANCE_THRESHOLD))


def plan_orders(equity: Decimal, holdings: dict[str, Decimal], plan: Plan) -> list[OrderIntent]:
    """holdings: {ticker: market value}. Anything held outside the universe
    is sold. Order: all sells first (their proceeds fund the buys), then
    fund buys, then parking leftover cash in CASH_FUND last."""
    reasons = {s.asset.fund: describe(s) for s in plan.signals}
    targets = {s.asset.fund: s.weight for s in plan.signals}
    targets[CASH_FUND] = plan.cash_weight
    reasons[CASH_FUND] = f"idle cash parked in T-bills ({plan.cash_weight:.0%} of account)"

    sells, buys, cash_buy = [], [], []
    for ticker, value in sorted(holdings.items()):
        if ticker not in targets and value > 0:
            sells.append(OrderIntent(ticker, "SELL", value, True, f"{ticker} is not part of the strategy"))
    for ticker, w in targets.items():
        current = holdings.get(ticker, Decimal(0))
        target = (equity * Decimal(str(w))).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if not needs_rebalance(target, current, CASH_FUND_MIN_ORDER if ticker == CASH_FUND else MIN_ORDER_VALUE):
            continue
        if target <= 0:
            sells.append(OrderIntent(ticker, "SELL", current, True, reasons[ticker]))
        elif target > current:
            (cash_buy if ticker == CASH_FUND else buys).append(
                OrderIntent(ticker, "BUY", target - current, False, reasons[ticker]))
        else:
            sells.append(OrderIntent(ticker, "SELL", current - target, False, reasons[ticker]))
    return sells + buys + cash_buy
