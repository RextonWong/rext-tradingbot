"""Backtest for strategy/regime_vol.py — runs the exact same sleeve_signal()
and plan_orders() the live autopilot uses, day by day, in dollars.

Data: Yahoo Finance daily history (dividend-adjusted closes), cached in
backtest/data/. Webull's bars API caps at 1,200 days (~4.7 years), which
would miss 2000-02 and 2008 — exactly the periods that destroy 3x funds.
Before a 3x fund existed (TQQQ 2010, UPRO 2009) its daily return is
simulated as 3x the index minus a financing/fee drag; the drag is the
larger of what the real fund showed over the overlap and 8.95%/yr
(0.95% fee + 2x a ~4% borrow rate), so pre-2010 is if anything pessimistic.

Run:  python -m backtest.regime_vol_backtest [--target-vol 0.25] [--start 1999-03-10]
"""
import argparse
import datetime as dt
import json
import math
import os
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal

from strategy.regime_vol import DEFAULT_TARGET_VOL, SLEEVES, plan_orders, sleeve_signal

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
COST_PER_SIDE = Decimal("0.0015")   # spread + slippage on a fractional market order
MIN_PRE_INCEPTION_DRAG = 0.0895


def _download(symbol: str) -> dict[dt.date, float]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?period1=0&period2={int(dt.datetime.now().timestamp())}&interval=1d&includeAdjustedClose=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.load(resp)["chart"]["result"][0]
    adj = result["indicators"]["adjclose"][0]["adjclose"]
    out = {}
    for ts, px in zip(result["timestamp"], adj):
        if px is not None:
            out[dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()] = float(px)
    return out


def load_closes(symbol: str, refresh: bool = False) -> dict[dt.date, float]:
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"{symbol}.json")
    if refresh or not os.path.exists(path):
        data = _download(symbol)
        with open(path, "w") as f:
            json.dump({d.isoformat(): p for d, p in data.items()}, f)
    with open(path) as f:
        return {dt.date.fromisoformat(d): p for d, p in json.load(f).items()}


def leveraged_returns(index: dict[dt.date, float], fund: dict[dt.date, float], leverage: int) -> dict[dt.date, float]:
    """Daily returns of the 3x fund: real where it existed, simulated before."""
    days = sorted(index)
    idx_ret = {d: index[d] / index[p] - 1 for p, d in zip(days[:-1], days[1:])}
    fdays = sorted(fund)
    fund_ret = {d: fund[d] / fund[p] - 1 for p, d in zip(fdays[:-1], fdays[1:])}
    overlap = [d for d in fund_ret if d in idx_ret]
    real_drag = sum(leverage * idx_ret[d] - fund_ret[d] for d in overlap) / max(len(overlap), 1) * 252
    drag = max(real_drag, MIN_PRE_INCEPTION_DRAG)
    return {d: fund_ret.get(d, leverage * r - drag / 252) for d, r in idx_ret.items()}


@dataclass
class BacktestResult:
    equity_curve: list[tuple[dt.date, float]] = field(default_factory=list)
    trades: int = 0

    def stats(self) -> dict:
        eq = self.equity_curve
        years = (eq[-1][0] - eq[0][0]).days / 365.25
        cagr = (eq[-1][1] / eq[0][1]) ** (1 / years) - 1
        peak, max_dd = eq[0][1], 0.0
        for _, v in eq:
            peak = max(peak, v)
            max_dd = min(max_dd, v / peak - 1)
        rets = [b[1] / a[1] - 1 for a, b in zip(eq[:-1], eq[1:])]
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        by_year: dict[int, list[float]] = {}
        for d, v in eq:
            by_year.setdefault(d.year, []).append(v)
        yearly, prev_end = {}, eq[0][1]
        for y in sorted(by_year):
            yearly[y] = by_year[y][-1] / prev_end - 1
            prev_end = by_year[y][-1]
        return {"cagr": cagr, "max_drawdown": max_dd, "sharpe": mean / sd * math.sqrt(252) if sd else 0.0,
                "trades": self.trades, "yearly": yearly}


def run_backtest(start: dt.date, target_vol: float = DEFAULT_TARGET_VOL, starting_equity: Decimal = Decimal("1000"),
                 refresh: bool = False) -> BacktestResult:
    closes = {s.signal: load_closes(s.signal, refresh) for s in SLEEVES}
    fund_rets = {s.asset: leveraged_returns(closes[s.signal], load_closes(s.asset, refresh), s.leverage)
                 for s in SLEEVES}
    days = sorted(set.intersection(*(set(c) for c in closes.values())))
    history = {s.signal: [] for s in SLEEVES}

    cash, holdings = starting_equity, {s.asset: Decimal(0) for s in SLEEVES}
    result = BacktestResult()
    for day in days:
        for asset, value in holdings.items():  # mark to market
            holdings[asset] = value * Decimal(str(1 + fund_rets[asset].get(day, 0.0)))
        for s in SLEEVES:
            history[s.signal].append(closes[s.signal][day])
        if day < start:
            continue
        equity = cash + sum(holdings.values())
        signals = [sig for s in SLEEVES
                   if (sig := sleeve_signal(s, history[s.signal], holdings[s.asset] > 0, target_vol))]
        for order in plan_orders(equity, {a: v for a, v in holdings.items() if v > 0}, signals):
            amount = holdings[order.ticker] if order.sell_all else min(order.notional, holdings.get(order.ticker, order.notional))
            if order.side == "BUY":
                amount = min(order.notional, cash / (1 + COST_PER_SIDE))
                cash -= amount * (1 + COST_PER_SIDE)
                holdings[order.ticker] += amount
            else:
                holdings[order.ticker] -= amount
                cash += amount * (1 - COST_PER_SIDE)
            result.trades += 1
        result.equity_curve.append((day, float(cash + sum(holdings.values()))))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target-vol", type=float, default=DEFAULT_TARGET_VOL)
    parser.add_argument("--start", default="1999-03-10")
    parser.add_argument("--refresh", action="store_true", help="re-download price history")
    args = parser.parse_args()
    for start in [args.start, "2010-03-01", "2018-01-01", "2022-01-01"]:
        st = run_backtest(dt.date.fromisoformat(start), args.target_vol, refresh=args.refresh).stats()
        args.refresh = False
        losing = sum(1 for r in st["yearly"].values() if r < 0)
        print(f"from {start}: CAGR {st['cagr']:6.1%}  max drawdown {st['max_drawdown']:6.1%}  "
              f"Sharpe {st['sharpe']:.2f}  trades {st['trades']:4d}  losing years {losing}/{len(st['yearly'])}")
    worst = sorted(st_full := run_backtest(dt.date.fromisoformat(args.start), args.target_vol).stats()["yearly"].items(),
                   key=lambda kv: kv[1])[:4]
    print("worst calendar years: " + ", ".join(f"{y} {r:.0%}" for y, r in worst))


if __name__ == "__main__":
    main()
