"""Unit tests for db/queries.py write paths, against a fake cursor (no live
Postgres in this environment) — verifies the Python-side logic (accounting,
param wiring, result shaping), not the SQL syntax itself.
"""
from decimal import Decimal

from db.queries import (
    apply_fill_to_position,
    get_daily_realized_pnl,
    get_day_equity_baseline,
    get_latest_equity_snapshot,
    get_position_snapshot,
    insert_decision,
    insert_equity_snapshot,
    insert_trade,
    mark_decision_executed,
    mark_decision_failed,
    rebalance_done_today,
    save_webull_token,
    update_settings,
)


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


def test_insert_decision_returns_new_id():
    cur = _FakeCursor(fetchone_results=[{"id": 42}])
    decision_id = insert_decision(
        cur, env="test", model="gemini-3.1-flash-lite", ticker="AAPL", action="BUY",
        proposed_size=Decimal("10"), confidence=Decimal("0.8"), reasoning="looks good",
        risk_flags=["low_liquidity"], raw_response={"action": "BUY"}, status="approved",
    )
    assert decision_id == 42
    sql, params = cur.executed[0]
    assert "INSERT INTO decisions" in sql
    assert params[2] == "AAPL"


def test_mark_decision_executed_sets_status_and_trade_id():
    cur = _FakeCursor()
    mark_decision_executed(cur, decision_id=1, trade_id=99)
    sql, params = cur.executed[0]
    assert "status = 'executed'" in sql
    assert params == (99, 1)


def test_mark_decision_failed_sets_status():
    cur = _FakeCursor()
    mark_decision_failed(cur, decision_id=1)
    sql, params = cur.executed[0]
    assert "status = 'failed'" in sql
    assert params == (1,)


def test_insert_trade_returns_new_id():
    cur = _FakeCursor(fetchone_results=[{"id": 7}])
    trade_id = insert_trade(
        cur, decision_id=1, env="test", ticker="AAPL", side="BUY", quantity=Decimal("10"),
        price=Decimal("150"), order_id="ord-1", status="filled", raw_order_response={"status": "ACCEPTED"},
        realized_pnl=None,
    )
    assert trade_id == 7


def test_apply_fill_to_position_on_flat_position_inserts_new_row():
    cur = _FakeCursor(fetchone_results=[None])  # no existing position row
    realized_pnl = apply_fill_to_position(cur, "test", "AAPL", "BUY", Decimal("10"), Decimal("150"))

    assert realized_pnl == Decimal(0)
    insert_sql, insert_params = cur.executed[1]
    assert "ON CONFLICT" in insert_sql
    env, ticker, new_qty, new_avg_cost, realized_pnl_delta = insert_params
    assert new_qty == Decimal("10")
    assert new_avg_cost == Decimal("150")


def test_apply_fill_to_position_sell_realizes_pnl_against_existing_row():
    cur = _FakeCursor(fetchone_results=[{"quantity": Decimal("10"), "avg_cost": Decimal("100")}])
    realized_pnl = apply_fill_to_position(cur, "test", "AAPL", "SELL", Decimal("4"), Decimal("150"))

    assert realized_pnl == Decimal(200)  # 4 * (150 - 100)
    _, insert_params = cur.executed[1]
    _, _, new_qty, new_avg_cost, realized_pnl_delta = insert_params
    assert new_qty == Decimal("6")
    assert realized_pnl_delta == Decimal(200)


def test_get_position_snapshot_shapes_rows_into_dict():
    cur = _FakeCursor(
        fetchall_results=[[{"ticker": "AAPL", "quantity": Decimal("5"), "avg_cost": Decimal("120")}]]
    )
    snapshot = get_position_snapshot(cur, "test")
    assert snapshot == {"AAPL": {"quantity": Decimal("5"), "avg_cost": Decimal("120")}}


def test_get_daily_realized_pnl_returns_total():
    cur = _FakeCursor(fetchone_results=[{"total": Decimal("-42.50")}])
    assert get_daily_realized_pnl(cur, "test") == Decimal("-42.50")


def test_insert_equity_snapshot_is_throttled_in_sql():
    cur = _FakeCursor()
    insert_equity_snapshot(cur, "my", Decimal("305.71"))
    sql, params = cur.executed[0]
    assert "WHERE NOT EXISTS" in sql  # the 5-minute throttle
    assert params == ("my", Decimal("305.71"), "my")


def test_get_day_equity_baseline_queries_current_utc_day():
    cur = _FakeCursor(fetchone_results=[{"equity": Decimal("300"), "created_at": None}])
    row = get_day_equity_baseline(cur, "my")
    assert row["equity"] == Decimal("300")
    sql, _ = cur.executed[0]
    assert "date_trunc('day'" in sql
    assert "ORDER BY created_at ASC" in sql


def test_get_latest_equity_snapshot_orders_desc():
    cur = _FakeCursor(fetchone_results=[{"equity": Decimal("310"), "created_at": None}])
    row = get_latest_equity_snapshot(cur, "my")
    assert row["equity"] == Decimal("310")
    sql, _ = cur.executed[0]
    assert "ORDER BY created_at DESC" in sql


def test_request_live_confirmation_inserts_row():
    from db.queries import request_live_confirmation

    cur = _FakeCursor()
    request_live_confirmation(cur, "nonce-1", "acct-1", "305.71")
    sql, params = cur.executed[0]
    assert "INSERT INTO live_confirmations" in sql
    assert params == ("nonce-1", "acct-1", "305.71")


def test_is_session_confirmed_true_only_with_confirmed_at():
    from db.queries import is_session_confirmed

    cur = _FakeCursor(fetchone_results=[{"confirmed_at": None}])
    assert is_session_confirmed(cur, "nonce-1") is False

    cur = _FakeCursor(fetchone_results=[{"confirmed_at": "2026-07-08"}])
    assert is_session_confirmed(cur, "nonce-1") is True

    cur = _FakeCursor(fetchone_results=[None])  # unknown nonce
    assert is_session_confirmed(cur, "nonce-x") is False


def test_confirm_live_session_only_updates_unconfirmed():
    from db.queries import confirm_live_session

    cur = _FakeCursor()
    confirm_live_session(cur, "nonce-1")
    sql, params = cur.executed[0]
    assert "confirmed_at = now()" in sql
    assert "confirmed_at IS NULL" in sql  # can't re-confirm a consumed nonce
    assert params == ("nonce-1",)


def test_get_pending_confirmation_ignores_old_requests():
    from db.queries import get_pending_confirmation

    cur = _FakeCursor(fetchone_results=[None])
    assert get_pending_confirmation(cur) is None
    sql, _ = cur.executed[0]
    assert "confirmed_at IS NULL" in sql
    assert "24 hours" in sql


def test_update_settings_accepts_watchlist_max_size():
    from db.queries import update_settings

    cur = _FakeCursor()
    update_settings(cur, watchlist_max_size=6)
    sql, params = cur.executed[0]
    assert "watchlist_max_size = %s" in sql
    assert params == (6,)


def test_update_settings_rejects_unknown_field():
    from db.queries import update_settings
    import pytest

    cur = _FakeCursor()
    with pytest.raises(ValueError):
        update_settings(cur, not_a_real_field=1)


def test_get_decisions_for_day_defaults_to_today_when_day_is_none():
    from db.queries import get_decisions_for_day

    cur = _FakeCursor(fetchall_results=[[]])
    get_decisions_for_day(cur, "my", day=None)
    sql, params = cur.executed[0]
    assert "date_trunc('day', created_at AT TIME ZONE 'UTC')" in sql
    assert "ORDER BY created_at ASC" in sql
    assert params == ("my", None)


def test_get_decisions_for_day_accepts_explicit_backfill_date():
    from db.queries import get_decisions_for_day
    import datetime as dt

    cur = _FakeCursor(fetchall_results=[[{"ticker": "AAPL", "action": "HOLD"}]])
    day = dt.date(2026, 7, 20)
    rows = get_decisions_for_day(cur, "my", day=day)
    assert rows == [{"ticker": "AAPL", "action": "HOLD"}]
    _, params = cur.executed[0]
    assert params == ("my", day)


def test_get_trades_for_day_scopes_by_created_at_not_filled_at():
    from db.queries import get_trades_for_day

    cur = _FakeCursor(fetchall_results=[[]])
    get_trades_for_day(cur, "my", day=None)
    sql, params = cur.executed[0]
    assert "date_trunc('day', created_at AT TIME ZONE 'UTC')" in sql
    assert "filled_at" not in sql.split("WHERE")[1].split("ORDER BY")[0]  # not in the scoping clause
    assert params == ("my", None)


def test_get_trades_for_day_returns_rows_oldest_first():
    from db.queries import get_trades_for_day
    import datetime as dt

    cur = _FakeCursor(fetchall_results=[[{"ticker": "TQQQ", "status": "rejected"}]])
    rows = get_trades_for_day(cur, "my", day=dt.date(2026, 7, 21))
    assert rows == [{"ticker": "TQQQ", "status": "rejected"}]


def test_update_settings_accepts_strategy_fields():
    cur = _FakeCursor()
    update_settings(cur, target_vol=Decimal("0.2"), equity_floor=Decimal("150"))
    sql, params = cur.executed[0]
    assert "target_vol = %s" in sql and "equity_floor = %s" in sql
    assert params == (Decimal("0.2"), Decimal("150"))


def test_rebalance_done_today_scopes_to_env_model_and_ny_date():
    cur = _FakeCursor(fetchone_results=[{"?column?": 1}, None])
    assert rebalance_done_today(cur, "my", "rules:trend_parity_v1", "2026-10-13") is True
    assert rebalance_done_today(cur, "my", "rules:trend_parity_v1", "2026-10-14") is False
    sql, params = cur.executed[0]
    assert "America/New_York" in sql
    assert params == ("my", "rules:trend_parity_v1", "2026-10-13")


def test_save_webull_token_only_rewrites_when_changed():
    cur = _FakeCursor()
    save_webull_token(cur, "tok\n123\nNORMAL\n")
    sql, params = cur.executed[0]
    assert "IS DISTINCT FROM" in sql
    assert params == ("tok\n123\nNORMAL\n",)
