"""Backtest for strategy/trend_parity.py — replays the exact target_weights()
and plan_orders() the live autopilot uses, day by day, in dollars.

Data: Yahoo Finance daily dividend-adjusted closes, cached in backtest/data/
(Webull's bars API caps at 1,200 days). Before a leveraged fund existed
(TQQQ 2010, UPRO 2009, TMF 2009, UGL 2008) its daily return is simulated as
L x underlying - fee - (L-1) x T-bill rate (^IRX) - a 1.7%/yr spread that
calibrates the simulation to what the real funds actually delivered over
their overlap (within ~0.5%/yr, slightly pessimistic). Idle cash earns the
T-bill rate (it sits in SGOV live). Costs: 0.05% spread/slippage per side
plus Webull MY's fixed fee per order (FEE_PER_ORDER, ~US$0.24 stamp duty
seen on real fills; the US$0.99 commission is currently waived, so try
--fee 1.24 for the no-waiver case). A buy/sell bigger than one share is
two Webull orders (whole-share LIMIT + fractional MARKET), so two fees.
Fixed fees make results depend on account size: default start is US$279.
Decision at the close, using that close — live decides at 15:45 NY.

Run:  python -m backtest.trend_parity_backtest [--target-vol 0.40] [--start 2006-01-03] [--refresh]
"""
import argparse
import datetime as dt
import json
import math
import os
import urllib.request
from decimal import Decimal

from strategy.trend_parity import (
    ASSETS, CASH_FUND, COV_WINDOW, DEFAULT_TARGET_VOL, SMA_DAYS, daily_returns, plan_orders, target_weights,
)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
COST_PER_SIDE = Decimal("0.0005")
FEE_PER_ORDER = Decimal("0.25")
# approximate real share prices (Oct 2026), only used to decide whether an
# order is split into two Webull orders
SHARE_PRICE = {"TQQQ": Decimal(74), "UPRO": Decimal(150), "TMF": Decimal(27), "UGL": Decimal(44), CASH_FUND: Decimal(100)}
LEVERAGE = {"TQQQ": 3, "UPRO": 3, "TMF": 3, "UGL": 2}
FUND_DRAG = 0.0095 + 0.017   # expense ratio + calibrated swap/borrow spread


def _download(symbol: str) -> dict[dt.date, float]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}"
           f"?period1=0&period2={int(dt.datetime.now().timestamp())}&interval=1d&includeAdjustedClose=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.load(resp)["chart"]["result"][0]
    ind = result["indicators"]
    prices = (ind.get("adjclose") or [{}])[0].get("adjclose") or ind["quote"][0]["close"]
    return {dt.datetime.fromtimestamp(ts, dt.timezone.utc).date(): float(p)
            for ts, p in zip(result["timestamp"], prices) if p is not None}


def load_closes(symbol: str, refresh: bool = False) -> dict[dt.date, float]:
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, symbol.replace("^", "_") + ".json")
    if refresh or not os.path.exists(path):
        with open(path, "w") as f:
            json.dump({d.isoformat(): p for d, p in _download(symbol).items()}, f)
    with open(path) as f:
        return {dt.date.fromisoformat(d): p for d, p in json.load(f).items()}


def _fund_prices(days, under: dict, real: dict, lev: int, rf: dict) -> dict[dt.date, float]:
    """Real fund price where it exists, chained onto a simulated history."""
    out, price, prev = {}, 100.0, None
    first_real = min(real)
    for d in days:
        if prev is not None:
            if d > first_real and prev in real and d in real:
                r = real[d] / real[prev] - 1
            else:
                r = lev * (under[d] / under[prev] - 1) - FUND_DRAG / 252 - (lev - 1) * rf.get(d, 0.0)
            price *= 1 + r
        out[d] = price
        prev = d
    return out


def run_backtest(start: dt.date, target_vol: float = DEFAULT_TARGET_VOL, starting_equity: Decimal = Decimal("279"),
                 end: dt.date | None = None, refresh: bool = False, fee: Decimal = FEE_PER_ORDER):
    signals = {a.signal: load_closes(a.signal, refresh) for a in ASSETS}
    irx = load_closes("^IRX", refresh)
    days = sorted(set.intersection(*(set(c) for c in signals.values())))
    rf, last = {}, 0.0
    for d in days:
        last = irx.get(d, last)
        rf[d] = last / 100 / 252
    funds = {a.fund: _fund_prices(days, signals[a.signal], load_closes(a.fund, refresh), LEVERAGE[a.fund], rf)
             for a in ASSETS}

    cash = starting_equity
    units = {a.fund: Decimal(0) for a in ASSETS} | {CASH_FUND: Decimal(0)}
    cash_px, curve, trades = Decimal(100), [], 0
    for i, d in enumerate(days):
        if i:
            cash_px *= Decimal(str(1 + rf[d]))
        if i < SMA_DAYS or d < start or (end and d > end):
            continue
        prices = {f: Decimal(str(funds[f][d])) for f in funds} | {CASH_FUND: cash_px}
        holdings = {f: units[f] * prices[f] for f in units if units[f] > 0}
        equity = cash + sum(holdings.values())
        plan = target_weights(
            {s: [signals[s][x] for x in days[i - SMA_DAYS + 1:i + 1]] for s in signals},
            {f: daily_returns([funds[f][x] for x in days[i - COV_WINDOW:i + 1]]) for f in funds},
            {f for f in holdings if f != CASH_FUND}, target_vol)
        for o in plan_orders(equity, holdings, plan):
            px = prices[o.ticker]
            n_orders = 2 if o.notional > SHARE_PRICE[o.ticker] else 1
            cost = fee * n_orders
            if o.side == "SELL":
                value = holdings[o.ticker] if o.sell_all else min(o.notional, holdings[o.ticker])
                units[o.ticker] -= value / px if not o.sell_all else units[o.ticker]
                cash += value * (1 - COST_PER_SIDE) - cost
            else:
                value = min(o.notional, (cash - cost) / (1 + COST_PER_SIDE))
                if value <= 0:
                    continue
                units[o.ticker] += value / px
                cash -= value * (1 + COST_PER_SIDE) + cost
            holdings = {f: units[f] * prices[f] for f in units if units[f] > 0}
            trades += n_orders
        curve.append((d, float(cash + sum(units[f] * prices[f] for f in units))))
    return curve, trades


def stats(curve, trades):
    years = (curve[-1][0] - curve[0][0]).days / 365.25
    cagr = (curve[-1][1] / curve[0][1]) ** (1 / years) - 1
    peak, max_dd = curve[0][1], 0.0
    for _, v in curve:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1)
    rets = [b[1] / a[1] - 1 for a, b in zip(curve[:-1], curve[1:])]
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    year_end, prev, yearly = {}, curve[0][1], {}
    for d, v in curve:
        year_end[d.year] = v
    for y in sorted(year_end):
        yearly[y] = year_end[y] / prev - 1
        prev = year_end[y]
    return {"cagr": cagr, "max_drawdown": max_dd, "sharpe": m / sd * math.sqrt(252) if sd else 0.0,
            "orders_per_year": trades / years, "yearly": yearly}


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--target-vol", type=float, default=DEFAULT_TARGET_VOL)
    p.add_argument("--start", default="2006-01-03")
    p.add_argument("--equity", type=Decimal, default=Decimal("279"), help="starting account size, US$")
    p.add_argument("--fee", type=Decimal, default=FEE_PER_ORDER, help="fixed fee per Webull order, US$")
    p.add_argument("--refresh", action="store_true", help="re-download price history")
    args = p.parse_args()
    for i, start in enumerate([args.start, "2016-01-04", "2023-01-03"]):
        st = stats(*run_backtest(dt.date.fromisoformat(start), args.target_vol, args.equity,
                                 refresh=args.refresh and i == 0, fee=args.fee))
        losing = sum(1 for r in st["yearly"].values() if r < 0)
        print(f"from {start}: CAGR {st['cagr']:6.1%}  max drawdown {st['max_drawdown']:6.1%}  Sharpe {st['sharpe']:.2f}  "
              f"orders/yr {st['orders_per_year']:3.0f}  losing years {losing}/{len(st['yearly'])}")
    yearly = stats(*run_backtest(dt.date.fromisoformat(args.start), args.target_vol, args.equity, fee=args.fee))["yearly"]
    print("by year: " + ", ".join(f"{y} {r:+.0%}" for y, r in yearly.items()))


if __name__ == "__main__":
    main()
