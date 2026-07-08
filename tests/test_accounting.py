from decimal import Decimal

import pytest

from accounting import apply_fill


def test_buy_into_flat_position():
    new_qty, new_avg_cost, realized_pnl = apply_fill(Decimal(0), Decimal(0), "BUY", Decimal(10), Decimal(100))
    assert new_qty == Decimal(10)
    assert new_avg_cost == Decimal(100)
    assert realized_pnl == Decimal(0)


def test_buy_averages_up_existing_position():
    new_qty, new_avg_cost, realized_pnl = apply_fill(Decimal(10), Decimal(100), "BUY", Decimal(10), Decimal(120))
    assert new_qty == Decimal(20)
    assert new_avg_cost == Decimal(110)
    assert realized_pnl == Decimal(0)


def test_sell_realizes_gain_against_avg_cost():
    new_qty, new_avg_cost, realized_pnl = apply_fill(Decimal(10), Decimal(100), "SELL", Decimal(4), Decimal(150))
    assert new_qty == Decimal(6)
    assert new_avg_cost == Decimal(100)
    assert realized_pnl == Decimal(200)  # 4 * (150 - 100)


def test_sell_realizes_loss():
    new_qty, new_avg_cost, realized_pnl = apply_fill(Decimal(10), Decimal(100), "SELL", Decimal(4), Decimal(80))
    assert realized_pnl == Decimal(-80)  # 4 * (80 - 100)


def test_sell_clamps_to_existing_quantity():
    new_qty, new_avg_cost, realized_pnl = apply_fill(Decimal(5), Decimal(100), "SELL", Decimal(999), Decimal(120))
    assert new_qty == Decimal(0)
    assert realized_pnl == Decimal(100)  # only 5 sold: 5 * (120 - 100)


def test_sell_to_flat_resets_avg_cost():
    new_qty, new_avg_cost, _ = apply_fill(Decimal(5), Decimal(100), "SELL", Decimal(5), Decimal(120))
    assert new_qty == Decimal(0)
    assert new_avg_cost == Decimal(0)


def test_invalid_side_raises():
    with pytest.raises(ValueError):
        apply_fill(Decimal(0), Decimal(0), "HOLD", Decimal(1), Decimal(1))
