from decimal import Decimal
from types import SimpleNamespace

import pytest
from webull.trade.trade_client import OrderOperationV3

from execution.trade_client import (
    InvalidEnvError,
    OrderRejectedError,
    build_trade_client,
    confirm_live_trading,
    place_order,
    wait_for_fill,
)


class _FakeOrderV3:
    def __init__(self, status_code=200, json_body=None):
        self.status_code = status_code
        self._json_body = json_body or {"status": "ACCEPTED"}
        self.calls = []

    def place_order(self, account_id, orders):
        self.calls.append((account_id, orders))
        return SimpleNamespace(status_code=self.status_code, json=lambda: self._json_body, text="")


class _FakeAccountV2:
    def __init__(self, status_code=200, balance=None):
        self.status_code = status_code
        self._balance = balance if balance is not None else {"buying_power": "1000.00"}
        self.calls = []

    def get_account_balance(self, account_id):
        self.calls.append(account_id)
        return SimpleNamespace(status_code=self.status_code, json=lambda: self._balance, text="")


class _FakeTradeClient:
    def __init__(self, order_status_code=200, balance_status_code=200, balance=None):
        self.order_v3 = _FakeOrderV3(status_code=order_status_code)
        self.account_v2 = _FakeAccountV2(status_code=balance_status_code, balance=balance)


def test_place_order_sends_expected_order_shape():
    trade_client = _FakeTradeClient()
    result = place_order("acct-1", "AAPL", "BUY", Decimal("10"), Decimal("150.25"), trade_client=trade_client)

    account_id, orders = trade_client.order_v3.calls[0]
    assert account_id == "acct-1"
    order = orders[0]
    assert order["symbol"] == "AAPL"
    assert order["side"] == "BUY"
    assert order["quantity"] == "10"
    assert order["limit_price"] == "150.25"
    assert order["client_order_id"] == result.client_order_id


def test_place_order_raises_on_rejection():
    trade_client = _FakeTradeClient(order_status_code=400)
    with pytest.raises(OrderRejectedError):
        place_order("acct-1", "AAPL", "BUY", Decimal("10"), Decimal("150"), trade_client=trade_client)


def test_webull_sdk_serializes_order_without_network():
    requests = []

    def get_response(request):
        requests.append(request)
        return SimpleNamespace(status_code=200, json=lambda: {"status": "ACCEPTED"})

    sdk = SimpleNamespace(order_v3=OrderOperationV3(SimpleNamespace(get_response=get_response)))
    result = place_order("test-account", "AAPL", "BUY", Decimal("10"), Decimal("150.25"), trade_client=sdk)

    request, = requests
    assert request.get_url() == "/trading/orders/place"
    assert request.get_version() == "v3"
    assert request.get_method() == "POST"
    body = request.get_body_params()
    assert body["account_id"] == "test-account"
    order, = body["new_orders"]
    assert order["client_order_id"] == result.client_order_id
    assert order["symbol"] == "AAPL"
    assert order["quantity"] == "10"
    assert order["limit_price"] == "150.25"


def test_place_order_works_in_live_env_without_per_order_confirmation(monkeypatch):
    # Confirmation happens once at process startup (confirm_live_trading, see
    # below) — not per order. place_order() itself never blocks on it.
    monkeypatch.setenv("WEBULL_ENV", "my")
    trade_client = _FakeTradeClient()
    result = place_order("acct-1", "AAPL", "BUY", Decimal("10"), Decimal("150"), trade_client=trade_client)
    assert trade_client.order_v3.calls
    assert result.client_order_id


def test_build_trade_client_rejects_unknown_env(monkeypatch):
    monkeypatch.setenv("WEBULL_ENV", "prod")
    with pytest.raises(InvalidEnvError):
        build_trade_client()


def test_confirm_live_trading_only_applies_in_live_env(monkeypatch):
    monkeypatch.setenv("WEBULL_ENV", "test")
    with pytest.raises(InvalidEnvError):
        confirm_live_trading("acct-1", trade_client=_FakeTradeClient())


def test_confirm_live_trading_prints_account_and_requires_typed_yes(monkeypatch):
    monkeypatch.setenv("WEBULL_ENV", "my")
    trade_client = _FakeTradeClient(balance={"buying_power": "4200.00"})
    monkeypatch.setattr("builtins.input", lambda _: "yes")

    confirmed = confirm_live_trading("acct-1", trade_client=trade_client)

    assert confirmed is True
    assert trade_client.account_v2.calls == ["acct-1"]


def test_confirm_live_trading_declines_on_anything_but_yes(monkeypatch):
    monkeypatch.setenv("WEBULL_ENV", "my")
    trade_client = _FakeTradeClient()
    monkeypatch.setattr("builtins.input", lambda _: "no")

    confirmed = confirm_live_trading("acct-1", trade_client=trade_client)

    assert confirmed is False


class _FakeDetailOrderV3:
    def __init__(self, detail_body, cancel_ok=True, post_cancel_body=None):
        self._detail_body = detail_body
        self._cancel_ok = cancel_ok
        # simulates the order's real state changing (e.g. it fills) between
        # our last poll and the post-cancel verification check
        self._post_cancel_body = post_cancel_body
        self.cancel_calls = []

    def get_order_detail(self, account_id, client_order_id):
        body = self._post_cancel_body if (self._post_cancel_body and self.cancel_calls) else self._detail_body
        return SimpleNamespace(status_code=200, json=lambda: body, text="")

    def cancel_order(self, account_id, client_order_id):
        self.cancel_calls.append(client_order_id)
        return SimpleNamespace(status_code=200 if self._cancel_ok else 500, json=lambda: {}, text="")


def _detail_client(body, cancel_ok=True, post_cancel_body=None):
    client = SimpleNamespace()
    client.order_v3 = _FakeDetailOrderV3(body, cancel_ok, post_cancel_body)
    return client


def test_wait_for_fill_returns_filled_with_qty_and_price():
    client = _detail_client({"order_status": "FILLED", "filled_quantity": "5", "avg_filled_price": "101.50"})
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "filled"
    assert outcome.filled_quantity == Decimal("5")
    assert outcome.avg_fill_price == Decimal("101.50")


def test_wait_for_fill_cancels_unfilled_order_at_timeout():
    client = _detail_client({"order_status": "PENDING", "filled_quantity": "0"})
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "cancelled"
    assert client.order_v3.cancel_calls == ["ord-1"]


def test_wait_for_fill_partial_at_timeout_cancels_remainder_and_reports_partial():
    client = _detail_client({"order_status": "PENDING", "filled_quantity": "3", "avg_filled_price": "99.00"})
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "partial"
    assert outcome.filled_quantity == Decimal("3")
    assert client.order_v3.cancel_calls == ["ord-1"]


def test_wait_for_fill_unknown_shape_does_not_cancel_blind():
    client = _detail_client({"unexpected": "shape"})
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "unknown"
    assert client.order_v3.cancel_calls == []  # never cancel when state is unreadable


def test_wait_for_fill_dead_order_reports_cancelled():
    client = _detail_client({"order_status": "CANCELLED", "filled_quantity": "0"})
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "cancelled"
    assert client.order_v3.cancel_calls == []  # already dead, nothing to cancel


def test_wait_for_fill_unwraps_data_and_orders_wrappers():
    body = {"data": {"orders": [{"order_status": "FILLED", "filled_quantity": "2", "avg_filled_price": "50"}]}}
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=_detail_client(body), timeout_seconds=0)
    assert outcome.status == "filled"
    assert outcome.filled_quantity == Decimal("2")


def test_wait_for_fill_catches_a_fill_that_races_the_cancel():
    # Reproduces the 2026-07-13 incident: still unfilled at timeout, we
    # cancel, but the order actually filled moments later. The post-cancel
    # verification check must catch this instead of reporting "cancelled".
    client = _detail_client(
        {"order_status": "PENDING", "filled_quantity": "0"},
        post_cancel_body={"order_status": "FILLED", "filled_quantity": "1", "avg_filled_price": "74.59"},
    )
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "filled"
    assert outcome.filled_quantity == Decimal("1")
    assert outcome.avg_fill_price == Decimal("74.59")
    assert client.order_v3.cancel_calls == ["ord-1"]  # cancel was still attempted


def test_wait_for_fill_catches_a_partial_fill_that_races_the_cancel():
    client = _detail_client(
        {"order_status": "PENDING", "filled_quantity": "0"},
        post_cancel_body={"order_status": "PARTIAL_FILLED", "filled_quantity": "0.5", "avg_filled_price": "74.59"},
    )
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "partial"
    assert outcome.filled_quantity == Decimal("0.5")


def test_wait_for_fill_confirms_genuine_cancellation_when_no_race_occurs():
    # The common case: cancel succeeds and the order really is dead — must
    # still report "cancelled", not regress to always claiming a fill.
    client = _detail_client(
        {"order_status": "PENDING", "filled_quantity": "0"},
        post_cancel_body={"order_status": "CANCELLED", "filled_quantity": "0"},
    )
    outcome = wait_for_fill("acct-1", "ord-1", trade_client=client, timeout_seconds=0)
    assert outcome.status == "cancelled"
