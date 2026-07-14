"""Deterministic indicators computed in code — the decision engine gets
these as pre-computed facts instead of being asked to do arithmetic over raw
bars (LLMs are unreliable at that). Floats are fine here: these are
analytics for context, never order sizes or money amounts.

Bars arrive NEWEST-FIRST (the Webull API's order — confirmed live).
"""


def _closes_oldest_first(bars: list[dict]) -> list[float]:
    return [float(b["close"]) for b in reversed(bars) if b.get("close") not in (None, "")]


def sma(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def atr(bars: list[dict], n: int = 14) -> float | None:
    """Average True Range (simple mean of TR) over the last n bars."""
    ordered = list(reversed(bars))
    if len(ordered) < n + 1:
        return None
    trs = []
    for prev, cur in zip(ordered[:-1], ordered[1:]):
        try:
            high, low, prev_close = float(cur["high"]), float(cur["low"]), float(prev["close"])
        except (KeyError, TypeError, ValueError):
            return None
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(trs[-n:]) / n


def ticker_indicators(bars: list[dict]) -> dict:
    """{close, sma20, sma50, sma200, atr14, atr_pct} — any value None when
    there isn't enough history.
    """
    closes = _closes_oldest_first(bars)
    close = closes[-1] if closes else None
    atr14 = atr(bars)
    return {
        "close": close,
        "sma20": sma(closes, 20),
        "sma50": sma(closes, 50),
        "sma200": sma(closes, 200),
        "atr14": atr14,
        "atr_pct": (atr14 / close * 100) if (atr14 and close) else None,
    }


def classify_regime(ind: dict) -> str:
    """UPTREND / DOWNTREND / MIXED from close vs SMA50 vs SMA200. Falls back
    to SMA20/SMA50 when 200 days of history aren't available.
    """
    close, s50, s200 = ind.get("close"), ind.get("sma50"), ind.get("sma200")
    if close and s50 and s200:
        if close > s50 > s200:
            return "UPTREND"
        if close < s50 < s200:
            return "DOWNTREND"
        return "MIXED"
    s20 = ind.get("sma20")
    if close and s20 and s50:
        if close > s20 > s50:
            return "UPTREND"
        if close < s20 < s50:
            return "DOWNTREND"
    return "MIXED"


def regime_line(label: str, bars: list[dict]) -> str:
    """One human-readable line summarizing an index proxy's trend regime."""
    if not bars:
        return f"{label}: no data."
    ind = ticker_indicators(bars)
    closes = _closes_oldest_first(bars)
    ret5 = ((closes[-1] / closes[-6]) - 1) * 100 if len(closes) >= 6 else None
    ret20 = ((closes[-1] / closes[-21]) - 1) * 100 if len(closes) >= 21 else None
    parts = [f"{label}: close {ind['close']:.2f}"]
    if ret5 is not None:
        parts.append(f"{ret5:+.1f}% 5d")
    if ret20 is not None:
        parts.append(f"{ret20:+.1f}% 20d")
    if ind["sma50"]:
        parts.append(f"SMA50 {ind['sma50']:.2f}")
    if ind["sma200"]:
        parts.append(f"SMA200 {ind['sma200']:.2f}")
    parts.append(f"regime {classify_regime(ind)}")
    return ", ".join(parts) + "."
