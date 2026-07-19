"""Indicator math is deterministic and feeds every trading decision — test
it against hand-computed values.
"""
from data.indicators import (
    atr,
    classify_regime,
    has_implausible_gap,
    macro_stance_line,
    regime_line,
    sma,
    ticker_indicators,
    vixy_line,
    vixy_mood,
    volume_anomaly,
)


def _bar(close, high=None, low=None, time="2026-07-01T04:00:00.000+0000", volume="1000"):
    return {
        "time": time,
        "open": str(close),
        "high": str(high if high is not None else close),
        "low": str(low if low is not None else close),
        "close": str(close),
        "volume": str(volume),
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


def test_volume_anomaly_flags_spike_above_baseline():
    # 20 days at volume 1000, then today at 5000 -> ratio 5x, baseline excludes today
    bars = [_bar(100, volume=5000)] + [_bar(100 - i, volume=1000) for i in range(1, 21)]
    result = volume_anomaly(bars, n=20)
    assert result["volume"] == 5000.0
    assert result["avg_volume"] == 1000.0
    assert result["ratio"] == 5.0


def test_volume_anomaly_insufficient_history():
    bars = [_bar(100, volume=5000), _bar(99, volume=1000)]
    result = volume_anomaly(bars, n=20)
    assert result["ratio"] is None
    assert result["avg_volume"] is None
    assert result["volume"] == 5000.0


def test_vixy_mood_rising_and_falling():
    # oldest-first closes 14 -> 15 (5 flat days then a jump): newest-first bars
    flat = [_bar(14) for _ in range(5)]
    rising = [_bar(15)] + flat  # today 15 vs 6-bars-ago 14 -> +7.1%
    mood, ret5 = vixy_mood(rising)
    assert ret5 > 5
    assert "rising sharply" in mood

    falling = [_bar(13)] + flat  # today 13 vs 14 -> -7.1%
    mood, ret5 = vixy_mood(falling)
    assert ret5 < -5
    assert "falling sharply" in mood


def test_vixy_mood_insufficient_history():
    assert vixy_mood([_bar(14), _bar(14)]) == (None, None)


def test_vixy_line_contains_close_and_mood():
    flat = [_bar(14) for _ in range(5)]
    bars = [_bar(15)] + flat
    line = vixy_line(bars)
    assert line.startswith("VIXY (VIX fear-gauge proxy): close 15.00")
    assert "fear rising sharply" in line


def test_vixy_line_no_data():
    assert vixy_line([]) == "VIXY (VIX fear-gauge proxy): no data."


def test_macro_stance_risk_on_when_broad_uptrend_and_fear_calm():
    flat = [_bar(14) for _ in range(5)]
    calm_vixy = [_bar(14)] + flat  # 0% 5d change
    line = macro_stance_line(["UPTREND", "UPTREND", "MIXED"], calm_vixy)
    assert "RISK-ON" in line


def test_macro_stance_risk_off_when_broad_downtrend():
    flat = [_bar(14) for _ in range(5)]
    calm_vixy = [_bar(14)] + flat
    line = macro_stance_line(["DOWNTREND", "DOWNTREND", "MIXED"], calm_vixy)
    assert "RISK-OFF" in line


def test_macro_stance_risk_off_when_fear_spikes_with_no_uptrends():
    flat = [_bar(14) for _ in range(5)]
    spiking_vixy = [_bar(16)] + flat  # +14% 5d
    line = macro_stance_line(["MIXED", "MIXED", "MIXED"], spiking_vixy)
    assert "RISK-OFF" in line


def test_macro_stance_mixed_otherwise():
    line = macro_stance_line(["UPTREND", "DOWNTREND", "MIXED"], [])
    assert "MIXED" in line


def test_has_implausible_gap_flags_large_single_day_move():
    # oldest-first closes: 10, 10, 10, ... then a >45% jump to 25 (newest)
    bars = [_bar(25)] + [_bar(10) for _ in range(10)]
    assert has_implausible_gap(bars) is True


def test_has_implausible_gap_false_for_normal_moves():
    bars = [_bar(100 + i) for i in range(10)][::-1]  # gentle 1-unit steps
    assert has_implausible_gap(bars) is False


def test_has_implausible_gap_respects_custom_threshold():
    # a 20% jump: flagged at a tighter threshold, not at the default 0.45
    bars = [_bar(12)] + [_bar(10) for _ in range(5)]
    assert has_implausible_gap(bars, threshold=0.15) is True
    assert has_implausible_gap(bars, threshold=0.45) is False


def test_has_implausible_gap_empty_or_single_bar():
    assert has_implausible_gap([]) is False
    assert has_implausible_gap([_bar(10)]) is False
