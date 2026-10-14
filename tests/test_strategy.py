import math
from decimal import Decimal

import pytest

from strategy.trend_parity import (
    ASSETS,
    BAND,
    CASH_FUND,
    COV_WINDOW,
    MAX_INVESTED,
    SMA_DAYS,
    AssetSignal,
    Plan,
    daily_returns,
    in_trend,
    needs_rebalance,
    plan_orders,
    target_weights,
)


def _flat(level=100.0, n=SMA_DAYS):
    return [level] * n


def _wiggle(vol_step, n=COV_WINDOW, phase=0):
    """Returns alternating +/- vol_step (a fund whose daily vol we control)."""
    return [vol_step if (i + phase) % 2 else -vol_step for i in range(n)]


def _signals(up):
    """Underlying closes: 100 flat then today's price; up -> clear the band."""
    return {a.signal: _flat()[:-1] + [100 * (1 + 2 * BAND) if a.signal in up else 100 * (1 - 2 * BAND)]
            for a in ASSETS}


def _rets(**steps):
    base = {"TQQQ": 0.02, "UPRO": 0.012, "TMF": 0.015, "UGL": 0.01}
    base.update(steps)
    return {f: _wiggle(v) for f, v in base.items()}   # same phase: positively correlated


def test_in_trend_hysteresis_band():
    just_above = _flat()[:-1] + [100 * (1 + BAND / 2)]
    assert in_trend(just_above, currently_in=False)[0] is False   # not enough to enter
    assert in_trend(just_above, currently_in=True)[0] is True     # but enough to stay
    just_below = _flat()[:-1] + [100 * (1 - BAND / 2)]
    assert in_trend(just_below, currently_in=True)[0] is True     # inside the band: stay in
    assert in_trend(_flat()[:-1] + [100 * (1 - 2 * BAND)], currently_in=True)[0] is False
    assert in_trend([100.0] * 50, currently_in=False) is None


def test_daily_returns_neutralises_split_jumps():
    assert daily_returns([100, 101, 50.5, 51]) == pytest.approx([0.01, 0.0, 51 / 50.5 - 1])


def test_short_history_raises():
    with pytest.raises(ValueError):
        target_weights(_signals({"QQQ"}), {"TQQQ": [0.01] * 5}, set())


def test_only_in_trend_funds_get_weight_and_lower_vol_gets_more():
    plan = target_weights(_signals({"QQQ", "SPY"}), _rets(), set(), target_vol=0.10)
    w = {s.asset.fund: s.weight for s in plan.signals}
    assert w["TMF"] == 0 and w["UGL"] == 0
    assert w["UPRO"] > w["TQQQ"] > 0                     # UPRO is calmer -> bigger risk-parity weight
    assert plan.portfolio_vol == pytest.approx(0.10, rel=1e-6)
    assert plan.cash_weight == pytest.approx(MAX_INVESTED - plan.invested)


def test_total_investment_is_capped_in_a_cash_account():
    plan = target_weights(_signals({"QQQ", "SPY", "TLT", "GLD"}), _rets(), set(), target_vol=5.0)
    assert plan.invested == pytest.approx(MAX_INVESTED)
    assert plan.cash_weight == pytest.approx(0.0)


def test_nothing_in_trend_means_all_cash():
    plan = target_weights(_signals(set()), _rets(), set())
    assert plan.invested == 0 and plan.cash_weight == pytest.approx(MAX_INVESTED)


def test_needs_rebalance_threshold_and_minimum():
    assert needs_rebalance(Decimal("0"), Decimal("50")) is True        # exit
    assert needs_rebalance(Decimal("50"), Decimal("0")) is True        # entry
    assert needs_rebalance(Decimal("20"), Decimal("0")) is False       # below the $25 minimum: not worth a fee
    assert needs_rebalance(Decimal("130"), Decimal("100")) is False    # 30% drift: leave it
    assert needs_rebalance(Decimal("160"), Decimal("100")) is True     # 60% drift: rebalance


def test_small_target_never_forces_an_exit():
    # a held position whose target shrank under the minimum is kept, not
    # sold: selling it caused churn around the minimum (fee analysis)
    assert needs_rebalance(Decimal("10"), Decimal("30")) is False


def _plan(weights, cash):
    sigs = [AssetSignal(a, 110.0, 100.0, weights.get(a.fund, 0) > 0, 0.3, weights.get(a.fund, 0.0)) for a in ASSETS]
    return Plan(sigs, 0.25, sum(weights.values()), cash)


def test_plan_orders_sells_first_then_buys_then_parks_cash():
    orders = plan_orders(Decimal("1000"), {"AAPL": Decimal("200")}, _plan({"TQQQ": 0.3, "UPRO": 0.4}, 0.27))
    assert [(o.ticker, o.side) for o in orders] == [("AAPL", "SELL"), ("TQQQ", "BUY"), ("UPRO", "BUY"), (CASH_FUND, "BUY")]
    assert orders[0].sell_all is True
    assert orders[1].notional == Decimal("300.00") and orders[3].notional == Decimal("270.00")


def test_plan_orders_exits_and_trims():
    holdings = {"TQQQ": Decimal("300"), "UPRO": Decimal("500"), CASH_FUND: Decimal("200")}
    orders = {o.ticker: o for o in plan_orders(Decimal("1000"), holdings, _plan({"UPRO": 0.2}, 0.77))}
    assert orders["TQQQ"].side == "SELL" and orders["TQQQ"].sell_all is True
    assert orders["UPRO"].side == "SELL" and orders["UPRO"].notional == Decimal("300.00")
    assert orders[CASH_FUND].side == "BUY"


def test_vol_math_matches_hand_computation():
    rets = _rets(TQQQ=0.02)
    plan = target_weights(_signals({"QQQ"}), rets, set(), target_vol=0.2)
    tqqq = next(s for s in plan.signals if s.asset.fund == "TQQQ")
    xs = rets["TQQQ"][-20:]
    m = sum(xs) / 20
    assert tqqq.fund_vol == pytest.approx(math.sqrt(sum((x - m) ** 2 for x in xs) / 19) * math.sqrt(252))
