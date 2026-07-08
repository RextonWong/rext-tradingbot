"""Fetches watchlist quotes via the Webull market data API.

overnight_required is deliberately False/omitted: that flag requests the
overnight extended-trading session, which needs a separate paid quote
subscription. Regular US market hours (9:30am-4pm ET) already fall in the
~9:30pm-4am Malaysia-time window this bot runs in, so overnight data was
never actually needed here — requesting it just added an avoidable 401.
"""
from webull.data.common.category import Category

from data.webull_client import build_data_client


class QuoteFetchError(Exception):
    pass


def get_quotes(tickers: list[str]) -> dict[str, dict]:
    data_client = build_data_client()
    quotes = {}
    for ticker in tickers:
        res = data_client.market_data.get_quotes(ticker, Category.US_STOCK.name, depth=1)
        if res.status_code != 200:
            raise QuoteFetchError(f"get_quotes({ticker}) failed: {res.status_code} {res.text}")
        quotes[ticker] = res.json()
    return quotes


if __name__ == "__main__":
    # Round-trip smoke test: python -m data.quotes AAPL
    import sys

    tickers = sys.argv[1:] or ["AAPL"]
    for ticker, quote in get_quotes(tickers).items():
        print(ticker, quote)
