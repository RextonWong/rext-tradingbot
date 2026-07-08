from decimal import Decimal

from risk.checks import AccountState, ProposedOrder, RiskCheckResult, RiskLimits, RiskStatus, check_order

LIMITS = RiskLimits(
    max_position_value=Decimal("10000"),
    max_total_exposure_pct=Decimal("0.5"),
    max_daily_loss=Decimal("1000"),
)


def flat_account(equity=Decimal("100000"), total_exposure=Decimal("0"), daily_pnl=Decimal("0"), positions=None):
    return AccountState(
        equity=equity,
        daily_realized_pnl=daily_pnl,
        position_value_by_ticker=positions or {},
        total_exposure=total_exposure,
    )


def test_hold_is_always_approved_with_zero_size():
    order = ProposedOrder(ticker="AAPL", action="HOLD", size=Decimal("0"), price=Decimal("150"))
    result = check_order(order, flat_account(), LIMITS)
    assert result == RiskCheckResult(RiskStatus.APPROVED, Decimal("0"), None)


def test_buy_within_limits_is_approved_at_full_size():
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("10"), price=Decimal("150"))
    result = check_order(order, flat_account(), LIMITS)
    assert result.status == RiskStatus.APPROVED
    assert result.approved_size == Decimal("10")


def test_sell_is_always_approved_at_full_size():
    order = ProposedOrder(ticker="AAPL", action="SELL", size=Decimal("10"), price=Decimal("150"))
    account = flat_account(positions={"AAPL": Decimal("1500")}, total_exposure=Decimal("1500"))
    result = check_order(order, account, LIMITS)
    assert result == RiskCheckResult(RiskStatus.APPROVED, Decimal("10"), None)


def test_sell_is_approved_even_during_daily_loss_halt():
    order = ProposedOrder(ticker="AAPL", action="SELL", size=Decimal("10"), price=Decimal("150"))
    account = flat_account(daily_pnl=Decimal("-1500"))
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.APPROVED


def test_daily_loss_limit_breach_vetoes_new_buys():
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("1"), price=Decimal("150"))
    account = flat_account(daily_pnl=Decimal("-1000"))
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.VETOED
    assert "daily loss" in result.reason


def test_daily_loss_just_under_threshold_still_allows_buys():
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("1"), price=Decimal("150"))
    account = flat_account(daily_pnl=Decimal("-999.99"))
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.APPROVED


def test_buy_exceeding_max_position_size_is_resized():
    # 100 shares @ $150 = $15,000 notional, exceeds the $10,000 max_position_value
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("100"), price=Decimal("150"))
    result = check_order(order, flat_account(), LIMITS)
    assert result.status == RiskStatus.RESIZED
    assert result.approved_size == Decimal("10000") / Decimal("150")


def test_buy_already_at_max_position_size_is_vetoed():
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("1"), price=Decimal("150"))
    account = flat_account(positions={"AAPL": Decimal("10000")}, total_exposure=Decimal("10000"))
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.VETOED
    assert "max position size" in result.reason


def test_buy_exceeding_total_exposure_is_resized():
    # equity 100,000 * 50% = 50,000 max exposure; already at 45,000 -> only 5,000 of room
    order = ProposedOrder(ticker="MSFT", action="BUY", size=Decimal("100"), price=Decimal("100"))
    account = flat_account(
        equity=Decimal("100000"),
        total_exposure=Decimal("45000"),
        positions={"AAPL": Decimal("45000")},
    )
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.RESIZED
    assert result.approved_size == Decimal("5000") / Decimal("100")


def test_buy_with_total_exposure_already_maxed_is_vetoed():
    order = ProposedOrder(ticker="MSFT", action="BUY", size=Decimal("1"), price=Decimal("100"))
    account = flat_account(
        equity=Decimal("100000"),
        total_exposure=Decimal("50000"),
        positions={"AAPL": Decimal("50000")},
    )
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.VETOED
    assert "exposure" in result.reason


def test_position_limit_binds_tighter_than_exposure_limit():
    # plenty of exposure room, but the per-ticker position cap is the binding constraint
    order = ProposedOrder(ticker="AAPL", action="BUY", size=Decimal("200"), price=Decimal("100"))
    account = flat_account(equity=Decimal("1000000"))
    result = check_order(order, account, LIMITS)
    assert result.status == RiskStatus.RESIZED
    assert result.approved_size == Decimal("10000") / Decimal("100")
