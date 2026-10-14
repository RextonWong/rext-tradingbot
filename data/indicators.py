"""Data sanity checks on raw Webull bars. The strategy math itself lives in
strategy/trend_parity.py (shared with the backtest).

Bars arrive NEWEST-FIRST (the Webull API's order — confirmed live).
"""


def _closes_oldest_first(bars: list[dict]) -> list[float]:
    return [float(b["close"]) for b in reversed(bars) if b.get("close") not in (None, "")]


def has_implausible_gap(bars: list[dict], threshold: float = 0.45) -> bool:
    """True if any close-to-close move in the lookback exceeds threshold —
    a plausible signature of an unadjusted split rather than a real price
    move. Nothing in data/bars.py confirms Webull's history is split-
    adjusted; a split inside the 200-day window would silently corrupt the
    SMA/vol math into a confidently-wrong signal, so the autopilot leaves
    that sleeve untouched for the day instead.
    """
    closes = _closes_oldest_first(bars)
    for prev, cur in zip(closes[:-1], closes[1:]):
        if prev <= 0:
            continue
        if abs(cur - prev) / prev > threshold:
            return True
    return False
