"""Deterministic risk checks — the only path allowed to approve a decision
for execution. Never raises on a risk violation; always returns a
RiskCheckResult so vetoed/resized decisions still get logged to the audit
trail (see CLAUDE.md: vetoed decisions are not discarded).
"""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class RiskStatus(str, Enum):
    APPROVED = "approved"
    VETOED = "vetoed"
    RESIZED = "resized"


@dataclass(frozen=True)
class RiskLimits:
    max_position_value: Decimal      # max notional $ held in a single ticker
    max_total_exposure_pct: Decimal  # max total exposure as a fraction of equity, e.g. Decimal("0.5")
    max_daily_loss: Decimal          # positive $ threshold; breach halts new entries for the day


@dataclass(frozen=True)
class AccountState:
    equity: Decimal
    daily_realized_pnl: Decimal                    # negative means a loss
    position_value_by_ticker: dict[str, Decimal]   # current notional $ held per ticker
    total_exposure: Decimal                        # sum of all position notional values


@dataclass(frozen=True)
class ProposedOrder:
    ticker: str
    action: str     # "BUY", "SELL", or "HOLD"
    size: Decimal   # proposed share quantity
    price: Decimal  # current market price, used to compute notional


@dataclass(frozen=True)
class RiskCheckResult:
    status: RiskStatus
    approved_size: Decimal | None
    reason: str | None


def check_order(order: ProposedOrder, account: AccountState, limits: RiskLimits) -> RiskCheckResult:
    if order.action == "HOLD":
        return RiskCheckResult(RiskStatus.APPROVED, Decimal(0), None)

    if order.action == "SELL":
        return RiskCheckResult(RiskStatus.APPROVED, order.size, None)

    if account.daily_realized_pnl <= -limits.max_daily_loss:
        return RiskCheckResult(RiskStatus.VETOED, None, "daily loss limit breached, halting new entries")

    notional = order.size * order.price
    existing_position_value = account.position_value_by_ticker.get(order.ticker, Decimal(0))

    room_in_position = limits.max_position_value - existing_position_value
    if room_in_position <= 0:
        return RiskCheckResult(RiskStatus.VETOED, None, f"{order.ticker} already at max position size")

    room_in_exposure = (account.equity * limits.max_total_exposure_pct) - account.total_exposure
    if room_in_exposure <= 0:
        return RiskCheckResult(RiskStatus.VETOED, None, "max total exposure already reached")

    allowed_notional = min(notional, room_in_position, room_in_exposure)
    if allowed_notional <= 0:
        return RiskCheckResult(RiskStatus.VETOED, None, "no room within risk limits")

    if allowed_notional < notional:
        return RiskCheckResult(
            RiskStatus.RESIZED, allowed_notional / order.price, "resized to fit within position/exposure limits"
        )

    return RiskCheckResult(RiskStatus.APPROVED, order.size, None)
