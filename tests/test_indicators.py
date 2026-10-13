from data.indicators import has_implausible_gap


def _bar(close, high=None, low=None, time="2026-07-01T04:00:00.000+0000", volume="1000"):
    return {
        "time": time,
        "open": str(close),
        "high": str(high if high is not None else close),
        "low": str(low if low is not None else close),
        "close": str(close),
        "volume": str(volume),
    }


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
