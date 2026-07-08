"""Fetches recent daily OHLCV bars — the price-history context that lets the
decision engine judge trend/momentum instead of a single blind quote.

Response shape confirmed live 2026-07-07: a list of dicts, newest first, with
keys symbol/time/open/high/low/close/volume (strings). Timespan must be "D"
(the API rejects "D1" with UNSUPPORTED_TIMESPAN listing the valid values).
"""
from webull.data.common.category import Category

from data.webull_client import build_data_client


def get_daily_bars(tickers: list[str], count: int = 30) -> dict[str, list[dict]]:
    """{ticker: [bar, ...]} newest first. A ticker whose fetch fails maps to
    [] — the caller degrades to quote-only context rather than skipping the
    ticker entirely.
    """
    data_client = build_data_client()
    bars: dict[str, list[dict]] = {}
    for ticker in tickers:
        try:
            res = data_client.market_data.get_history_bar(ticker, Category.US_STOCK.name, "D", count=str(count))
            body = res.json() if res.status_code == 200 else []
            bars[ticker] = body if isinstance(body, list) else []
        except Exception as exc:  # noqa: BLE001 — per-ticker degradation, never fatal
            print(f"[bars] {ticker}: history fetch failed ({exc}); continuing without bars")
            bars[ticker] = []
    return bars
