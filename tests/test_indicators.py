"""Indicator math is deterministic and feeds every trading decision — test
it against hand-computed values.
"""
from data.indicators import atr, classify_regime, regime_line, sma, ticker_indicators


def _bar(close, high=None, low=None, time="2026-07-01T04:00:00.000+0000"):
    return {
        "time": time,
        "open": str(close),
        "high": str(high if high is not None else close),
        "low": str(low if low is not None else close),
        "close": str(close),
        "volume": "1000",
    }


def test_sma_basic_and_insufficient_data():
    assert sma([1, 2, 3, 4], 2) == 3.5   # mean of last two
    assert sma([1, 2, 3], 3) == 2.0
    assert sma([1, 2], 3) is None


def test_atr_hand_computed():
    # newest first; oldest-first sequence: closes 100 -> 102 -> 101
    bars = [
        _bar(101, high=103, low=100),  # TR = max(3, |103-102|, |100-102|) = 3
        _bar(102, high=102, low=99),   # TR = max(3, |102-100|, |99-100|) = 3
        _bar(100, high=101, low=99),   # oldest (its TR needs a prior close, unused)
    ]
    assert atr(bars, n=2) == 3.0


def test_atr_insufficient_data():
    assert atr([_bar(100)], n=14) is None


def test_ticker_indicators_shape():
    bars = [_bar(100 + i) for i in range(30)][::-1]  # 30 rising closes, newest first
    ind = ticker_indicators(bars)
    assert ind["close"] == 129
    assert ind["sma20"] is not None
    assert ind["sma200"] is None  # not enough history
    assert ind["atr14"] is not None


def test_classify_regime_uptrend_downtrend_mixed():
    assert classify_regime({"close": 110, "sma50": 105, "sma200": 100}) == "UPTREND"
    assert classify_regime({"close": 90, "sma50": 95, "sma200": 100}) == "DOWNTREND"
    assert classify_regime({"close": 102, "sma50": 105, "sma200": 100}) == "MIXED"


def test_classify_regime_falls_back_to_short_smas():
    assert classify_regime({"close": 110, "sma20": 106, "sma50": 100, "sma200": None}) == "UPTREND"
    assert classify_regime({"close": 90, "sma20": 95, "sma50": 100, "sma200": None}) == "DOWNTREND"


def test_regime_line_contains_label_and_regime():
    bars = [_bar(100 + i) for i in range(60)][::-1]
    line = regime_line("QQQ / Nasdaq-100", bars)
    assert line.startswith("QQQ / Nasdaq-100: close 159.00")
    assert "regime" in line
    assert "5d" in line and "20d" in line


def test_regime_line_no_data():
    assert regime_line("SOXX", []) == "SOXX: no data."
