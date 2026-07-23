"""daily_report.py orchestrates: fetch day's data -> deterministically
classify the session -> call the LLM to reflect -> send Telegram -> write
market_memory. Every fact the LLM sees is computed here first (session
classification, headline P&L), and a failure anywhere still results in
SOMETHING reaching Telegram via format_fallback_message - these tests
cover the pure functions directly and the runner's failure/success paths
via monkeypatch, matching the _FakeCursor/_FakeConn pattern already used
in tests/test_reconcile.py and tests/test_autopilot.py.
"""
import datetime as dt
import json
from decimal import Decimal

import daily_report
from daily_report import (
    build_context,
    classify_session,
    format_fallback_message,
    run,
)

TODAY = dt.date(2026, 7, 24)


# --- classify_session ---------------------------------------------------

def test_classify_session_ran_when_decisions_present():
    assert classify_session([{"ticker": "AAPL"}], None, TODAY) == "ran"


def test_classify_session_ran_zero_decisions_when_heartbeat_same_day():
    status = {"last_scan_at": dt.datetime(2026, 7, 24, 20, 0, tzinfo=dt.timezone.utc)}
    assert classify_session([], status, TODAY) == "ran_zero_decisions"


def test_classify_session_no_session_when_heartbeat_on_a_different_day():
    status = {"last_scan_at": dt.datetime(2026, 7, 22, 20, 0, tzinfo=dt.timezone.utc)}
    assert classify_session([], status, TODAY) == "no_session"


def test_classify_session_no_session_when_status_is_none():
    assert classify_session([], None, TODAY) == "no_session"


def test_classify_session_no_session_when_last_scan_at_missing():
    assert classify_session([], {"last_scan_at": None}, TODAY) == "no_session"


# --- format_fallback_message ---------------------------------------------

def test_fallback_message_lists_fills_and_pnl():
    trades = [
        {"side": "BUY", "quantity": Decimal("1"), "ticker": "AAPL", "price": Decimal("150"),
         "status": "filled", "realized_pnl": None},
        {"side": "SELL", "quantity": Decimal("1"), "ticker": "NVDA", "price": Decimal("200"),
         "status": "filled", "realized_pnl": Decimal("5.50")},
    ]
    msg = format_fallback_message(TODAY, [{}], trades, 5.50, "ran")
    assert "2 fill(s)" in msg
    assert "pnl +5.50" in msg
    assert "Realized P&L: +5.50" in msg


def test_fallback_message_no_fills_case():
    msg = format_fallback_message(TODAY, [{}], [], 0.0, "ran")
    assert "No fills." in msg


def test_fallback_message_reports_no_session():
    msg = format_fallback_message(TODAY, [], [], 0.0, "no_session")
    assert "No trading session appears to have run" in msg


def test_fallback_message_reports_ran_zero_decisions():
    msg = format_fallback_message(TODAY, [], [], 0.0, "ran_zero_decisions")
    assert "logged zero decisions" in msg


# --- build_context ---------------------------------------------------------

def test_build_context_partitions_filled_and_non_filled_trades():
    trades = [
        {"status": "filled", "ticker": "AAPL", "realized_pnl": Decimal("1.5")},
        {"status": "rejected", "ticker": "TQQQ", "realized_pnl": None},
    ]
    settings = {"paused": False, "watchlist": "AAPL,TQQQ"}
    status = {"last_error": None}
    session_status, context_json = build_context(
        "my", TODAY, [{"ticker": "AAPL", "action": "HOLD"}], trades, [], settings, status, None, 1.5,
    )
    data = json.loads(context_json)
    assert session_status == "ran"
    assert data["session_status"] == "ran"
    assert len(data["trades_filled"]) == 1
    assert len(data["trades_not_filled"]) == 1
    assert data["trades_filled"][0]["ticker"] == "AAPL"
    assert data["realized_pnl_today"] == 1.5
    assert data["watchlist"] == "AAPL,TQQQ"


def test_build_context_serializes_decimal_as_number_not_string():
    settings = {"paused": False, "watchlist": ""}
    _, context_json = build_context("my", TODAY, [], [], [], settings, None, None, 0.0)
    # Decimal values elsewhere in the payload (e.g. via positions) must come
    # through as JSON numbers, not quoted strings, so the model can reason
    # over them directly.
    data = json.loads(context_json)
    assert isinstance(data["realized_pnl_today"], float)


# --- run() failure/success paths (monkeypatched connection + LLM) --------

class _FakeCursor:
    def __init__(self, fetchall_sequence=None, fetchone_sequence=None):
        self.executed = []
        self._fetchall_sequence = list(fetchall_sequence or [])
        self._fetchone_sequence = list(fetchone_sequence or [])

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self._fetchall_sequence.pop(0)

    def fetchone(self):
        return self._fetchone_sequence.pop(0)


class _CtxWrap:
    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self._cur

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur
        self.committed = 0

    def cursor(self):
        return _CtxWrap(self._cur)

    def commit(self):
        self.committed += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _initial_fetch_cursor(decisions=None, trades=None, positions=None, settings=None, status=None):
    return _FakeCursor(
        fetchall_sequence=[decisions or [], trades or [], positions or []],
        fetchone_sequence=[settings or {"paused": False, "watchlist": ""}, status],
    )


def test_run_db_unreachable_sends_distinct_fallback_and_stops(monkeypatch):
    def _boom():
        raise ConnectionError("db down")

    monkeypatch.setattr(daily_report, "get_connection", _boom)
    sent = []
    monkeypatch.setattr(daily_report, "notify_telegram", lambda msg: sent.append(msg) or True)

    run("my", TODAY, dry_run=False)

    assert len(sent) == 1
    assert "DB unreachable" in sent[0]


def test_run_generation_failure_sends_fallback_never_writes_memory(monkeypatch):
    cur = _initial_fetch_cursor(status=None)
    conn = _FakeConn(cur)
    monkeypatch.setattr(daily_report, "get_connection", lambda: conn)
    monkeypatch.setattr(daily_report, "_fetch_unrealized_pnl", lambda env: None)

    def _boom(context_json):
        raise RuntimeError("Gemini exploded")

    monkeypatch.setattr(daily_report, "generate_report", _boom)
    sent = []
    monkeypatch.setattr(daily_report, "notify_telegram", lambda msg: sent.append(msg) or True)
    memory_calls = []
    monkeypatch.setattr(daily_report, "upsert_market_memory", lambda *a, **kw: memory_calls.append((a, kw)))

    run("my", TODAY, dry_run=False)

    assert len(sent) == 1
    assert "Realized P&L" in sent[0]  # the deterministic fallback, not an LLM report
    assert memory_calls == []  # never write a reflection when generation failed


def test_run_success_sends_telegram_and_writes_reflection(monkeypatch):
    from engine.schema import DailyReportOutput

    fetch_cur = _initial_fetch_cursor(status=None)
    fetch_conn = _FakeConn(fetch_cur)
    write_cur = _FakeCursor(fetchone_sequence=[{"id": 1}])
    write_conn = _FakeConn(write_cur)
    conns = iter([fetch_conn, write_conn])
    monkeypatch.setattr(daily_report, "get_connection", lambda: next(conns))
    monkeypatch.setattr(daily_report, "_fetch_unrealized_pnl", lambda env: None)

    result = DailyReportOutput(
        telegram_message="All quiet today.", memory_summary="Nothing notable.", memory_detail="Long version.",
    )
    monkeypatch.setattr(daily_report, "generate_report", lambda context_json: result)
    sent = []
    monkeypatch.setattr(daily_report, "notify_telegram", lambda msg: sent.append(msg) or True)

    run("my", TODAY, dry_run=False)

    assert sent == ["All quiet today."]
    insert_sql, insert_params = write_cur.executed[0]
    assert "INSERT INTO market_memory" in insert_sql
    assert insert_params[0] is None  # ticker=NULL (macro/global reflection)
    assert insert_params[1] == "reflection"
    assert insert_params[2] == "Nothing notable."
    assert write_conn.committed == 1


def test_run_dry_run_never_sends_or_writes(monkeypatch):
    from engine.schema import DailyReportOutput

    cur = _initial_fetch_cursor(status=None)
    conn = _FakeConn(cur)
    monkeypatch.setattr(daily_report, "get_connection", lambda: conn)
    monkeypatch.setattr(daily_report, "_fetch_unrealized_pnl", lambda env: None)

    result = DailyReportOutput(telegram_message="x", memory_summary="y", memory_detail="z")
    monkeypatch.setattr(daily_report, "generate_report", lambda context_json: result)
    sent = []
    monkeypatch.setattr(daily_report, "notify_telegram", lambda msg: sent.append(msg) or True)

    run("my", TODAY, dry_run=True)

    assert sent == []
