import math
from decimal import Decimal

from strategy.regime_vol import (
    BAND,
    SLEEVES,
    Sleeve,
    needs_rebalance,
    plan_orders,
    realized_vol,
    sleeve_signal,
)

QQQ = Sleeve(signal="QQQ", asset="TQQQ", leverage=3, allocation=0.5)


def _series(level_before: float, last: float, n: int = 220, wiggle: float = 0.0) -> list[float]:
    """n-1 closes alternating +/- wiggle around level_before, then `last`."""
    closes = [level_before * (1 + (wiggle if i % 2 else -wiggle)) for i in range(n - 1)]
    return closes + [last]


def test_realized_vol_matches_hand_computation():
    closes = [100, 101, 100, 101, 100, 101]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, 6)]
    mean = sum(rets) / 5
    expected = math.sqrt(sum((r - mean) ** 2 for r in rets) / 4) * math.sqrt(252)
    assert math.isclose(realized_vol(closes, window=5), expected)
    assert realized_vol(closes[:3], window=5) is None


def test_not_enough_history_returns_none():
    assert sleeve_signal(QQQ, [100.0] * 150, currently_in=False) is None


def test_enters_only_above_upper_band():
    sma_ish = 100.0
    just_above_sma = _series(sma_ish, sma_ish * (1 + BAND / 2), wiggle=0.005)
    clearly_above = _series(sma_ish, sma_ish * (1 + BAND * 2), wiggle=0.005)
    assert sleeve_signal(QQQ, just_above_sma, currently_in=False).in_market is False
    assert sleeve_signal(QQQ, clearly_above, currently_in=False).in_market is True


def test_stays_in_until_below_lower_band():
    dipped_inside_band = _series(100.0, 100.0 * (1 - BAND / 2), wiggle=0.005)
    broke_band = _series(100.0, 100.0 * (1 - BAND * 2), wiggle=0.005)
    assert sleeve_signal(QQQ, dipped_inside_band, currently_in=True).in_market is True
    sig = sleeve_signal(QQQ, broke_band, currently_in=True)
    assert sig.in_market is False and sig.weight == 0.0


def _trend(n=221, daily=0.001, wiggle=0.0):
    return [100 * (1 + daily) ** i * (1 + (wiggle if i % 2 else -wiggle)) for i in range(n)]


def test_weight_shrinks_as_volatility_rises_and_caps_at_one():
    calm = sleeve_signal(QQQ, _trend(), currently_in=True, target_vol=0.25)
    wild = sleeve_signal(QQQ, _trend(wiggle=0.02), currently_in=True, target_vol=0.25)
    assert calm.weight == 1.0
    assert 0 < wild.weight < calm.weight
    assert math.isclose(wild.weight, 0.25 / (3 * wild.vol))


def test_needs_rebalance_threshold_and_minimum():
    assert needs_rebalance(Decimal("0"), Decimal("50")) is True           # exit
    assert needs_rebalance(Decimal("50"), Decimal("0")) is True           # entry
    assert needs_rebalance(Decimal("4"), Decimal("0")) is False           # below $5 minimum
    assert needs_rebalance(Decimal("110"), Decimal("100")) is False       # 10% drift: leave it
    assert needs_rebalance(Decimal("130"), Decimal("100")) is True        # 30% drift: rebalance


def _sig(sleeve, weight, in_market=True):
    from strategy.regime_vol import SleeveSignal
    return SleeveSignal(sleeve, 110.0, 100.0, 0.15, in_market, weight, "test")


def test_plan_orders_sells_foreign_holdings_first_then_buys():
    tqqq, upro = SLEEVES
    orders = plan_orders(Decimal("1000"), {"AAPL": Decimal("200")}, [_sig(tqqq, 0.5), _sig(upro, 1.0)])
    assert [(o.ticker, o.side) for o in orders] == [("AAPL", "SELL"), ("TQQQ", "BUY"), ("UPRO", "BUY")]
    assert orders[0].sell_all is True
    assert orders[1].notional == Decimal("250.00")   # 1000 * 0.5 allocation * 0.5 weight
    assert orders[2].notional == Decimal("500.00")


def test_plan_orders_exits_whole_position_when_regime_turns():
    tqqq, upro = SLEEVES
    orders = plan_orders(Decimal("1000"), {"TQQQ": Decimal("300")}, [_sig(tqqq, 0.0, in_market=False)])
    assert len(orders) == 1
    assert (orders[0].ticker, orders[0].side, orders[0].sell_all) == ("TQQQ", "SELL", True)


def test_plan_orders_trims_partially_when_target_drops_past_threshold():
    tqqq, _ = SLEEVES
    orders = plan_orders(Decimal("1000"), {"TQQQ": Decimal("500")}, [_sig(tqqq, 0.6)])  # target 300
    assert (orders[0].side, orders[0].notional, orders[0].sell_all) == ("SELL", Decimal("200.00"), False)


def test_plan_orders_leaves_a_sleeve_alone_when_its_signal_is_missing():
    tqqq, _ = SLEEVES
    # UPRO held but no UPRO signal (data problem) -> not sold, not treated as foreign
    orders = plan_orders(Decimal("1000"), {"UPRO": Decimal("400")}, [_sig(tqqq, 0.5)])
    assert [o.ticker for o in orders] == ["TQQQ"]
