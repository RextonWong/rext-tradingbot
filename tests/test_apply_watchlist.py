"""apply_watchlist.py is the deterministic gate between the weekly research
agent's candidate tickers and the real bot_settings.watchlist — nothing the
agent proposes is trusted as tradable until re-verified here against live
quote/liquidity/data-sanity checks. This is the safety-critical piece of
the "fully unrestricted universe" feature (see the plan doc / CLAUDE.md):
an open position must never be silently orphaned, and a hallucinated,
delisted, or illiquid ticker must never reach the live watchlist.
"""
import json
from decimal import Decimal

import pytest

from research.apply_watchlist import apply_watchlist


@pytest.fixture(autouse=True)
def _no_real_sleeps(monkeypatch):
    # apply_watchlist paces/retries against the real Webull API with real
    # time.sleep() calls -- stub it out so tests stay fast.
    monkeypatch.setattr("research.apply_watchlist.time.sleep", lambda seconds: None)


class _FakeCursor:
    def __init__(self, fetchone_results=None, fetchall_results=None):
        self.executed = []
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._fetchone_results.pop(0)

    def fetchall(self):
        return self._fetchall_results.pop(0)


def _cursor(watchlist="TQQQ,SOXL", cap=8, positions_my=None, positions_test=None):
    """get_settings does 2 executes + 1 fetchone; get_position_snapshot
    ('my' then 'test') does 1 execute + 1 fetchall each.
    """
    settings_row = {"watchlist": watchlist, "watchlist_max_size": cap}
    return _FakeCursor(
        fetchone_results=[settings_row],
        fetchall_results=[positions_my or [], positions_test or []],
    )


def _write_candidates(tmp_path, candidates):
    path = tmp_path / "watchlist_candidates.json"
    path.write_text(json.dumps({"candidates": candidates}), encoding="utf-8")
    return str(path)


def _bar(close, volume):
    return {"time": "2026-07-01", "open": str(close), "high": str(close), "low": str(close),
            "close": str(close), "volume": str(volume)}


def _liquid_bars(close=100.0, volume=20000, n=30):
    return [_bar(close, volume) for _ in range(n)]  # flat, no gap, $2M/day


def _illiquid_bars(close=10.0, volume=50, n=30):
    return [_bar(close, volume) for _ in range(n)]  # $500/day, well under the floor


def _gapped_bars(n=30):
    flat = [_bar(10, 20000) for _ in range(n - 1)]
    return [_bar(25, 20000)] + flat  # newest-first: 150% jump


def _quotes_fn(bad_tickers=frozenset()):
    def fn(tickers):
        for t in tickers:
            if t in bad_tickers:
                raise RuntimeError(f"no quote for {t}")
        return {t: {} for t in tickers}
    return fn


def _bars_fn(bars_by_ticker):
    def fn(tickers, count=30):
        return {t: bars_by_ticker.get(t, []) for t in tickers}
    return fn


def test_tradable_candidate_is_included(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "NVDA", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="TQQQ", cap=8)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"NVDA": _liquid_bars()}), dry_run=True,
    )

    assert diff["skipped"] is False
    assert "NVDA" in diff["watchlist"]
    assert "NVDA" in diff["added"]


def test_failing_quote_candidate_is_excluded_without_crashing(tmp_path):
    path = _write_candidates(tmp_path, [
        {"ticker": "GOOD", "rationale": "x", "confidence": 0.9},
        {"ticker": "FAKE", "rationale": "hallucinated ticker", "confidence": 0.9},
    ])
    cur = _cursor(watchlist="", cap=8)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(bad_tickers={"FAKE"}),
        bars_fn=_bars_fn({"GOOD": _liquid_bars(), "FAKE": _liquid_bars()}), dry_run=True,
    )

    assert "GOOD" in diff["watchlist"]
    assert "FAKE" not in diff["watchlist"]


def test_illiquid_candidate_is_excluded(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "THIN", "rationale": "x", "confidence": 0.9}])
    cur = _cursor(watchlist="", cap=8)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"THIN": _illiquid_bars()}), dry_run=True,
    )

    assert diff["skipped"] is True  # the only candidate was rejected, nothing left


def test_gap_guard_candidate_is_excluded(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "SPLIT", "rationale": "x", "confidence": 0.9}])
    cur = _cursor(watchlist="", cap=8)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"SPLIT": _gapped_bars()}), dry_run=True,
    )

    assert diff["skipped"] is True


def test_cap_truncates_by_confidence_order(tmp_path):
    candidates = [
        {"ticker": "LOW", "rationale": "x", "confidence": 0.3},
        {"ticker": "HIGH", "rationale": "x", "confidence": 0.9},
        {"ticker": "MID", "rationale": "x", "confidence": 0.6},
    ]
    path = _write_candidates(tmp_path, candidates)
    cur = _cursor(watchlist="", cap=2)  # only room for 2 of the 3
    bars = {t: _liquid_bars() for t in ("LOW", "HIGH", "MID")}

    diff = apply_watchlist(cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn(bars), dry_run=True)

    assert set(diff["watchlist"]) == {"HIGH", "MID"}
    assert "LOW" not in diff["watchlist"]


def test_held_position_retained_and_not_counted_against_cap(tmp_path):
    # cap=1, one fresh candidate fills it; a held ticker not re-picked must
    # still survive, and the effective watchlist can exceed the cap.
    path = _write_candidates(tmp_path, [{"ticker": "NEWPICK", "rationale": "x", "confidence": 0.9}])
    held_position = [{"ticker": "OLDHOLD", "quantity": Decimal("2"), "avg_cost": Decimal("50")}]
    cur = _cursor(watchlist="OLDHOLD", cap=1, positions_my=held_position)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"NEWPICK": _liquid_bars()}), dry_run=True,
    )

    assert diff["skipped"] is False
    assert set(diff["watchlist"]) == {"NEWPICK", "OLDHOLD"}  # exceeds cap=1, intentionally
    assert diff["kept_for_open_position"] == ["OLDHOLD"]
    assert "OLDHOLD" not in diff["added"]  # already in the prior watchlist, not a new add


def test_zero_candidates_with_no_held_positions_leaves_watchlist_unchanged(tmp_path):
    path = _write_candidates(tmp_path, [])
    cur = _cursor(watchlist="TQQQ,SOXL", cap=8)

    diff = apply_watchlist(cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({}), dry_run=True)

    assert diff["skipped"] is True
    assert diff["watchlist"] == ["SOXL", "TQQQ"]
    # no UPDATE statement was ever issued
    assert not [sql for sql, _ in cur.executed if sql.startswith("UPDATE")]


def test_zero_candidates_with_held_positions_still_applies_held_only(tmp_path):
    path = _write_candidates(tmp_path, [])
    held_position = [{"ticker": "TQQQ", "quantity": Decimal("1"), "avg_cost": Decimal("60")}]
    cur = _cursor(watchlist="TQQQ,SOXL", cap=8, positions_my=held_position)

    diff = apply_watchlist(cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({}), dry_run=True)

    # No tradable NEW candidates -> "skipped" branch leaves the watchlist
    # untouched entirely (it already contains the held ticker); this is
    # the documented "leave watchlist alone" behavior, not a held-only trim.
    assert diff["skipped"] is True
    assert diff["watchlist"] == ["SOXL", "TQQQ"]


def test_malformed_single_candidate_skipped_without_dropping_the_rest(tmp_path):
    path = tmp_path / "watchlist_candidates.json"
    path.write_text(json.dumps({"candidates": [
        {"rationale": "missing ticker field", "confidence": 0.9},
        {"ticker": "GOOD", "rationale": "x", "confidence": 0.5},
    ]}), encoding="utf-8")
    cur = _cursor(watchlist="", cap=8)

    diff = apply_watchlist(
        cur, str(path), quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"GOOD": _liquid_bars()}), dry_run=True,
    )

    assert diff["watchlist"] == ["GOOD"]


def test_diff_categorization_added_removed_kept(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "NEW", "rationale": "x", "confidence": 0.9}])
    held_position = [{"ticker": "HELD", "quantity": Decimal("1"), "avg_cost": Decimal("10")}]
    cur = _cursor(watchlist="HELD,DROPPED", cap=8, positions_my=held_position)

    diff = apply_watchlist(
        cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"NEW": _liquid_bars()}), dry_run=True,
    )

    assert diff["added"] == ["NEW"]
    assert diff["removed"] == ["DROPPED"]
    assert diff["kept_for_open_position"] == ["HELD"]


def test_dry_run_never_writes_to_db(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "NVDA", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="", cap=8)

    apply_watchlist(cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"NVDA": _liquid_bars()}), dry_run=True)

    assert not [sql for sql, _ in cur.executed if sql.startswith("UPDATE")]


def test_live_run_updates_watchlist(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "NVDA", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="", cap=8)

    apply_watchlist(cur, path, quotes_fn=_quotes_fn(), bars_fn=_bars_fn({"NVDA": _liquid_bars()}), dry_run=False)

    updates = [(sql, params) for sql, params in cur.executed if sql.startswith("UPDATE")]
    assert len(updates) == 1
    assert updates[0][1] == ("NVDA",)


def test_rate_limited_candidate_is_retried_not_rejected(tmp_path):
    # Regression: the first real run (2026-07-19) wrongly rejected 3 of 8
    # candidates as "not tradable" when Webull was just rate-limiting rapid
    # back-to-back per-candidate calls (HTTP 429). A throttled call must
    # eventually succeed via retry, not be scored like a bad ticker.
    path = _write_candidates(tmp_path, [{"ticker": "NVDA", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="", cap=8)
    calls = {"n": 0}

    def flaky_quotes(tickers):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("HTTP Status: 429, Code: TOO_MANY_REQUESTS, Msg: Too many requests")
        return {t: {} for t in tickers}

    diff = apply_watchlist(
        cur, path, quotes_fn=flaky_quotes, bars_fn=_bars_fn({"NVDA": _liquid_bars()}), dry_run=True,
    )

    assert "NVDA" in diff["watchlist"]
    assert calls["n"] == 3  # failed twice, succeeded on the third attempt


def test_non_rate_limit_error_is_not_retried(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "FAKE", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="", cap=8)
    calls = {"n": 0}

    def always_invalid_symbol(tickers):
        calls["n"] += 1
        raise RuntimeError("HTTP Status: 417, Code: INVALID_SYMBOL, Msg: The symbol does not exist.")

    diff = apply_watchlist(cur, path, quotes_fn=always_invalid_symbol, bars_fn=_bars_fn({}), dry_run=True)

    assert diff["skipped"] is True
    assert calls["n"] == 1  # no retry for a genuine rejection


def test_exhausted_retries_on_persistent_rate_limit_drops_candidate(tmp_path):
    path = _write_candidates(tmp_path, [{"ticker": "NVDA", "rationale": "x", "confidence": 0.8}])
    cur = _cursor(watchlist="", cap=8)

    def always_rate_limited(tickers):
        raise RuntimeError("HTTP Status: 429, Code: TOO_MANY_REQUESTS, Msg: Too many requests")

    diff = apply_watchlist(cur, path, quotes_fn=always_rate_limited, bars_fn=_bars_fn({}), dry_run=True)

    assert diff["skipped"] is True  # persistent 429s still end up dropping the candidate, just after retrying
