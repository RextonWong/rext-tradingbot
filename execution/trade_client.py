"""Places orders via Webull's TradeClient.

Confirmation for WEBULL_ENV=my happens once, at process startup, via
confirm_live_trading() — not per order. Once a session is confirmed, the
autopilot (autopilot.py) calls place_order() directly and automatically for
every trade; the deterministic risk layer (risk/checks.py) is what protects
each individual order, not a human typing "yes" repeatedly.
"""
import os
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal

from webull.trade.trade_client import TradeClient

from data.webull_client import build_api_client, save_token_to_db


class InvalidEnvError(Exception):
    pass


class OrderRejectedError(Exception):
    pass


@dataclass(frozen=True)
class OrderResult:
    client_order_id: str
    raw_response: dict


def _current_env() -> str:
    env = os.environ.get("WEBULL_ENV", "test")
    if env not in ("test", "my"):
        raise InvalidEnvError(f"WEBULL_ENV must be 'test' or 'my', got {env!r}")
    return env


def build_trade_client() -> TradeClient:
    _current_env()
    client = TradeClient(build_api_client())
    save_token_to_db()
    return client


def get_balance_summary(account_id: str, trade_client: TradeClient | None = None) -> dict:
    """Raw balance payload for the live-confirmation displays (typed prompt
    locally, dashboard button on headless deployments).
    """
    trade_client = trade_client or build_trade_client()
    res = trade_client.account_v2.get_account_balance(account_id)
    if res.status_code != 200:
        raise OrderRejectedError(f"could not fetch account balance for confirmation: {res.status_code} {res.text}")
    return res.json()


def confirm_live_trading(account_id: str, trade_client: TradeClient | None = None) -> bool:
    """Interactive live-order gate per CLAUDE.md: print account ID + buying
    power, require the operator to type "yes". Returns whether they did.

    Only meaningful when WEBULL_ENV=my — calling it otherwise is a mistake by
    the caller (it would show real-account data for no reason), so it's
    guarded rather than silently allowed.
    """
    if _current_env() != "my":
        raise InvalidEnvError("confirm_live_trading() only applies when WEBULL_ENV=my")

    balance = get_balance_summary(account_id, trade_client)

    print("=" * 60)
    print("WEBULL_ENV=my — LIVE TRADING MODE")
    print(f"Account ID: {account_id}")
    print(f"Account balance/buying power: {balance}")
    print("=" * 60)
    response = input('Type "yes" to confirm placing a REAL order: ')
    return response.strip().lower() == "yes"


def place_order(
    account_id: str,
    ticker: str,
    side: str,
    quantity: Decimal,
    limit_price: Decimal | None,
    trade_client: TradeClient | None = None,
    order_type: str = "LIMIT",
) -> OrderResult:
    """LIMIT (whole shares, priced) or MARKET (required by Webull for
    fractional sub-share quantities — no limit_price on those).
    """
    _current_env()
    if order_type == "LIMIT" and limit_price is None:
        raise OrderRejectedError(f"place_order({ticker}): LIMIT order requires a limit_price")
    trade_client = trade_client or build_trade_client()

    client_order_id = uuid.uuid4().hex
    order = {
        "combo_type": "NORMAL",
        "client_order_id": client_order_id,
        "symbol": ticker,
        "instrument_type": "EQUITY",
        "market": "US",
        "order_type": order_type,
        "quantity": str(quantity),
        "support_trading_session": "CORE",
        "side": side,
        "time_in_force": "DAY",
        "entrust_type": "QTY",
    }
    if order_type == "LIMIT":
        order["limit_price"] = str(limit_price)

    res = trade_client.order_v3.place_order(account_id, [order])
    if res.status_code != 200:
        raise OrderRejectedError(f"place_order({ticker}) failed: {res.status_code} {res.text}")

    return OrderResult(client_order_id=client_order_id, raw_response=res.json())


@dataclass(frozen=True)
class FillOutcome:
    status: str                     # 'filled' | 'partial' | 'cancelled' | 'submitted' | 'unknown'
    filled_quantity: Decimal        # 0 if nothing filled
    avg_fill_price: Decimal | None  # None when nothing filled or unparseable
    raw: dict | list | None


_FILLED_STATUSES = {"FILLED"}
_PARTIAL_STATUSES = {"PARTIAL_FILLED", "PARTIALLY_FILLED"}
_DEAD_STATUSES = {"CANCELLED", "CANCELED", "FAILED", "REJECTED", "EXPIRED"}
_STATUS_KEYS = ("order_status", "status", "orderStatus")
_FILLED_QTY_KEYS = ("filled_quantity", "filled_qty", "filledQuantity", "filled_amount")
_AVG_PRICE_KEYS = ("avg_filled_price", "filled_price", "avgFilledPrice", "avg_fill_price", "average_price")


def _order_detail_fields(body):
    """Pull (status, filled_qty, avg_price) out of an order-detail response,
    tolerating the wrapper shapes Webull uses ({"data": ...}, a list, or a
    combo order's {"orders": [...]}) . Returns (None, ..) when no status
    field is recognizable — callers must treat that as 'unknown', loudly.
    """
    if isinstance(body, dict) and "data" in body:
        body = body["data"]
    if isinstance(body, list):
        body = body[0] if body else {}
    if isinstance(body, dict) and isinstance(body.get("orders"), list) and body["orders"]:
        merged = dict(body)
        merged.update(body["orders"][0])
        body = merged
    if not isinstance(body, dict):
        return None, Decimal(0), None

    status = next((str(body[k]).upper() for k in _STATUS_KEYS if body.get(k)), None)
    filled_qty = Decimal(0)
    for k in _FILLED_QTY_KEYS:
        if body.get(k) not in (None, ""):
            try:
                filled_qty = Decimal(str(body[k]))
                break
            except Exception:
                pass
    avg_price = None
    for k in _AVG_PRICE_KEYS:
        if body.get(k) not in (None, ""):
            try:
                avg_price = Decimal(str(body[k]))
                break
            except Exception:
                pass
    return status, filled_qty, avg_price


def cancel_order(account_id: str, client_order_id: str, trade_client: TradeClient | None = None) -> bool:
    trade_client = trade_client or build_trade_client()
    res = trade_client.order_v3.cancel_order(account_id, client_order_id)
    return res.status_code == 200


def wait_for_fill(
    account_id: str,
    client_order_id: str,
    trade_client: TradeClient | None = None,
    timeout_seconds: int = 60,
    poll_seconds: int = 5,
    cancel_if_unfilled: bool = True,
) -> FillOutcome:
    """Poll order status until it fills or dies, up to timeout_seconds. If
    still open at timeout and cancel_if_unfilled, cancel the remainder — a
    marketable limit that hasn't filled in a minute usually means the market
    is closed or the price moved; a resting order the bot no longer tracks
    is worse than no order.
    """
    trade_client = trade_client or build_trade_client()
    deadline = time.monotonic() + timeout_seconds
    status, filled_qty, avg_price, raw = None, Decimal(0), None, None

    while True:
        res = trade_client.order_v3.get_order_detail(account_id, client_order_id)
        if res.status_code == 200:
            raw = res.json()
            status, filled_qty, avg_price = _order_detail_fields(raw)
            if status in _FILLED_STATUSES:
                return FillOutcome("filled", filled_qty, avg_price, raw)
            if status in _DEAD_STATUSES:
                return FillOutcome("cancelled", filled_qty, avg_price, raw)
            if status is None:
                print(f"[trade] WARNING: unrecognized order-detail shape for {client_order_id}: {raw!r}")
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_seconds)

    if status is None:
        # Can't tell what happened — do NOT cancel blind; surface it instead.
        return FillOutcome("unknown", filled_qty, avg_price, raw)

    if cancel_if_unfilled:
        cancel_accepted = cancel_order(account_id, client_order_id, trade_client)

        # The cancel API accepting the request (HTTP 200) does not mean the
        # order didn't fill in the race between our last poll and the cancel
        # reaching the matching engine. Confirmed live 2026-07-13: an order
        # timed out here, got marked "cancelled", and actually filled ~2
        # minutes later per Webull's own order history — we'd already
        # stopped watching, so the position record went stale for days
        # until manually reconciled. One final status check closes that gap
        # before committing to "cancelled".
        final_res = trade_client.order_v3.get_order_detail(account_id, client_order_id)
        if final_res.status_code == 200:
            final_status, final_qty, final_price = _order_detail_fields(final_res.json())
            if final_status in _FILLED_STATUSES:
                return FillOutcome("filled", final_qty, final_price, final_res.json())
            if final_qty > 0:
                return FillOutcome("partial", final_qty, final_price, final_res.json())

        if not cancel_accepted:
            print(f"[trade] WARNING: cancel of {client_order_id} did not succeed; order may still be live")
            return FillOutcome("submitted", filled_qty, avg_price, raw)
        return FillOutcome("cancelled", filled_qty, avg_price, raw)

    return FillOutcome("partial" if filled_qty > 0 else "submitted", filled_qty, avg_price, raw)
