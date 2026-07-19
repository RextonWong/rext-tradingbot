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


def volume_anomaly(bars: list[dict], n: int = 20) -> dict:
    """Today's volume vs the n-day average of the PRIOR days (today excluded
    from its own baseline, or the ratio would be biased toward 1.0). Needs
    n+1 bars of history; returns all-None fields otherwise.
    """
    ordered = list(reversed(bars))  # oldest-first
    volumes = [float(b["volume"]) for b in ordered if b.get("volume") not in (None, "")]
    if len(volumes) < n + 1:
        return {"volume": volumes[-1] if volumes else None, "avg_volume": None, "ratio": None}
    today = volumes[-1]
    baseline = sum(volumes[-(n + 1):-1]) / n
    return {
        "volume": today,
        "avg_volume": baseline,
        "ratio": (today / baseline) if baseline else None,
    }


def has_implausible_gap(bars: list[dict], threshold: float = 0.45) -> bool:
    """True if any close-to-close move in the lookback exceeds threshold —
    a plausible signature of an unadjusted split rather than a real price
    move. Nothing in data/bars.py confirms Webull's history is split-
    adjusted; this only mattered while regime classification ran on 3
    near-split-proof indices (QQQ/SPY/SOXX), but matters for real once it
    runs on arbitrary leveraged/inverse ETFs and micro-caps, where reverse
    splits are common and would otherwise silently corrupt SMA/ATR math
    into a confidently-wrong regime label right when it matters most.
    """
    closes = _closes_oldest_first(bars)
    for prev, cur in zip(closes[:-1], closes[1:]):
        if prev <= 0:
            continue
        if abs(cur - prev) / prev > threshold:
            return True
    return False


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


def vixy_mood(bars: list[dict]) -> tuple[str | None, float | None]:
    """5-day % return on VIXY (a VIX ETF, used as a free fear-gauge proxy —
    VIX itself isn't quotable via Webull) and a short mood label. VIXY
    decays over time from contango roll cost, so unlike the equity index
    proxies its long-run SMA level isn't meaningful — only the short-term
    trend is used. Returns (None, None) when there's not enough history.
    """
    closes = _closes_oldest_first(bars)
    if len(closes) < 6:
        return None, None
    ret5 = ((closes[-1] / closes[-6]) - 1) * 100
    if ret5 > 5:
        mood = "fear rising sharply"
    elif ret5 > 1.5:
        mood = "fear ticking up"
    elif ret5 < -5:
        mood = "fear falling sharply"
    elif ret5 < -1.5:
        mood = "fear easing"
    else:
        mood = "fear roughly flat"
    return mood, ret5


def vixy_line(bars: list[dict]) -> str:
    """One human-readable line summarizing VIXY's short-term trend."""
    if not bars:
        return "VIXY (VIX fear-gauge proxy): no data."
    ind = ticker_indicators(bars)
    if ind["close"] is None:
        return "VIXY (VIX fear-gauge proxy): no data."
    mood, ret5 = vixy_mood(bars)
    parts = [f"VIXY (VIX fear-gauge proxy): close {ind['close']:.2f}"]
    if ret5 is not None:
        parts.append(f"{ret5:+.1f}% 5d")
    if mood:
        parts.append(mood)
    return ", ".join(parts) + "."


def macro_stance_line(index_regimes: list[str], vixy_bars: list[dict]) -> str:
    """One risk-on/risk-off summary combining the equity-index regimes with
    VIXY's short-term trend. Advisory context only, like everything else in
    this module's text output — the per-ticker regime filter is still what
    actually gates trades, this line never overrides it.
    """
    up = index_regimes.count("UPTREND")
    down = index_regimes.count("DOWNTREND")
    _, ret5 = vixy_mood(vixy_bars)
    fear_rising = ret5 is not None and ret5 > 1.5

    if up >= 2 and not fear_rising:
        stance = "RISK-ON (broad uptrend, fear gauge not flagging stress)"
    elif down >= 2 or (up == 0 and fear_rising):
        stance = "RISK-OFF (broad downtrend and/or rising fear gauge)"
    else:
        stance = "MIXED (no clear broad trend)"
    return f"Macro stance: {stance}."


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
