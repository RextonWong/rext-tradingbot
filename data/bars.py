"""Fetches recent daily OHLCV bars — the price-history context that lets the
decision engine judge trend/momentum instead of a single blind quote.

Response shape confirmed live 2026-07-07: a list of dicts, newest first, with
keys symbol/time/open/high/low/close/volume (strings). Timespan must be "D"
(the API rejects "D1" with UNSUPPORTED_TIMESPAN listing the valid values).
"""
import time

from webull.data.common.category import Category

from data.webull_client import build_data_client


FETCH_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 3
LAST_ERRORS: dict[str, str] = {}  # ticker -> last failure reason, so callers can surface it


def _unwrap(body, ticker: str):
    """SDK 2.0.12 returns a bare list of bars; 3.x wraps it as
    {"result": [{"symbol": "QQQ", "result": [bars...]}]}. Accept both."""
    if isinstance(body, dict) and isinstance(body.get("result"), list):
        for entry in body["result"]:
            if isinstance(entry, dict) and entry.get("symbol") == ticker and isinstance(entry.get("result"), list):
                return entry["result"]
    return body


def _get_bars(tickers: list[str], timespan: str, count: int) -> dict[str, list[dict]]:
    """{ticker: [bar, ...]} newest first. Each ticker is retried a few times
    (Webull rate-limits bursts of calls); one that still fails maps to [] and
    the reason is printed — the caller decides whether that's fatal.
    2026-10-13: the first Render dry run got 0 bars for QQQ/SPY with nothing
    in the log, because a non-200 response used to be swallowed silently.
    """
    data_client = build_data_client()
    bars: dict[str, list[dict]] = {}
    for ticker in tickers:
        bars[ticker] = []
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                res = data_client.market_data.get_history_bar(ticker, Category.US_STOCK.name, timespan, count=str(count))
                body = _unwrap(res.json(), ticker) if res.status_code == 200 else None
                if isinstance(body, list) and body:
                    bars[ticker] = body
                    LAST_ERRORS.pop(ticker, None)
                    break
                problem = f"HTTP {res.status_code}: {str(res.text)[:200]}"
            except Exception as exc:  # noqa: BLE001 — retried, then reported to the caller as []
                problem = f"{type(exc).__name__}: {exc}"
            LAST_ERRORS[ticker] = problem
            print(f"[bars] {ticker}: {timespan} history fetch attempt {attempt}/{FETCH_ATTEMPTS} failed ({problem})")
            if attempt < FETCH_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    return bars


def get_daily_bars(tickers: list[str], count: int = 30) -> dict[str, list[dict]]:
    return _get_bars(tickers, "D", count)


def get_intraday_bars(tickers: list[str], count: int = 20) -> dict[str, list[dict]]:
    """15-minute bars — entry-timing context, matching the scan cadence, so
    the model isn't making intraday decisions from daily bars alone.
    """
    return _get_bars(tickers, "M15", count)
