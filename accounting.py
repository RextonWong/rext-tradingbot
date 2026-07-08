"""Average-cost position accounting, shared by the backtest runner and the
live autopilot's DB writes — same math, different place the numbers land.
"""
from decimal import Decimal


def apply_fill(existing_qty: Decimal, existing_avg_cost: Decimal, side: str, fill_qty: Decimal, fill_price: Decimal):
    """Apply one BUY or SELL fill to an existing position.

    Returns (new_qty, new_avg_cost, realized_pnl_delta). realized_pnl_delta
    is always 0 for a BUY — realizing P&L only happens on a SELL, against
    the position's existing average cost.
    """
    if side == "BUY":
        new_qty = existing_qty + fill_qty
        new_value = (existing_qty * existing_avg_cost) + (fill_qty * fill_price)
        new_avg_cost = (new_value / new_qty) if new_qty > 0 else Decimal(0)
        return new_qty, new_avg_cost, Decimal(0)

    if side == "SELL":
        sell_qty = min(fill_qty, existing_qty)
        realized_pnl = sell_qty * (fill_price - existing_avg_cost)
        new_qty = existing_qty - sell_qty
        new_avg_cost = existing_avg_cost if new_qty > 0 else Decimal(0)
        return new_qty, new_avg_cost, realized_pnl

    raise ValueError(f"side must be 'BUY' or 'SELL', got {side!r}")
