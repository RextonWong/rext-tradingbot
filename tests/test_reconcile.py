"""reconcile_positions: our positions table must converge to Webull's
authoritative statement at session start (2026-07-13 phantom-TQQQ incident).
"""
from decimal import Decimal
from types import SimpleNamespace

import autopilot
from autopilot import reconcile_positions


class _FakeAccountV2:
    def __init__(self, positions):
        self._positions = positions

    def get_account_position(self, account_id):
        return SimpleNamespace(status_code=200, json=lambda: self._positions, text="")


class _FakeCursor:
    def __init__(self, snapshot_rows):
        self.executed = []
        self._snapshot_rows = snapshot_rows

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self._snapshot_rows

    def fetchone(self):
        return None


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur
        self.committed = False

    def cursor(self):
        return _CtxWrap(self._cur)

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _CtxWrap:
    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self._cur

    def __exit__(self, *a):
        return False


def _client(positions):
    c = SimpleNamespace()
    c.account_v2 = _FakeAccountV2(positions)
    return c


def test_reconcile_zeroes_position_missing_at_webull(monkeypatch):
    # DB believes 1 TQQQ; Webull says no TQQQ at all -> forced to 0
    cur = _FakeCursor([{"ticker": "TQQQ", "quantity": Decimal("1"), "avg_cost": Decimal("76.81")}])
    conn = _FakeConn(cur)
    monkeypatch.setattr(autopilot, "get_connection", lambda: conn)
    sent = []
    monkeypatch.setattr(autopilot, "notify_telegram", lambda msg: sent.append(msg) or True)

    reconcile_positions(_client([]), "acct-1", "my")

    updates = [(sql, p) for sql, p in cur.executed if "INSERT INTO positions" in sql]
    assert len(updates) == 1
    _, params = updates[0]
    assert params[1] == "TQQQ" and params[2] == Decimal(0)  # zeroed
    assert conn.committed
    assert sent and "TQQQ" in sent[0]  # drift notified


def test_reconcile_adds_position_present_only_at_webull(monkeypatch):
    cur = _FakeCursor([])
    conn = _FakeConn(cur)
    monkeypatch.setattr(autopilot, "get_connection", lambda: conn)
    monkeypatch.setattr(autopilot, "notify_telegram", lambda msg: True)

    reconcile_positions(
        _client([{"symbol": "AAPL", "quantity": "0.1909", "cost_price": "314.40"}]), "acct-1", "my"
    )

    updates = [(sql, p) for sql, p in cur.executed if "INSERT INTO positions" in sql]
    assert len(updates) == 1
    _, params = updates[0]
    assert params[1] == "AAPL"
    assert params[2] == Decimal("0.1909")
    assert params[3] == Decimal("314.40")


def test_reconcile_no_drift_writes_nothing(monkeypatch):
    cur = _FakeCursor([{"ticker": "AAPL", "quantity": Decimal("0.1909"), "avg_cost": Decimal("314.40")}])
    conn = _FakeConn(cur)
    monkeypatch.setattr(autopilot, "get_connection", lambda: conn)
    sent = []
    monkeypatch.setattr(autopilot, "notify_telegram", lambda msg: sent.append(msg) or True)

    reconcile_positions(
        _client([{"symbol": "AAPL", "quantity": "0.19090", "cost_price": "314.40"}]), "acct-1", "my"
    )

    assert not [s for s, _ in cur.executed if "INSERT INTO positions" in s]
    assert not sent  # no drift, no alarm


def test_reconcile_survives_api_failure(monkeypatch):
    class _Broken:
        def get_account_position(self, account_id):
            raise ConnectionError("down")

    c = SimpleNamespace()
    c.account_v2 = _Broken()
    reconcile_positions(c, "acct-1", "my")  # must not raise
