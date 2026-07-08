"""Replays historical data through the decision engine and risk layer
without touching the Webull API at all. Used to validate strategy changes
before running them against test or live.
"""
import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from accounting import apply_fill
from engine.decision_engine import get_decision
from engine.schema import DecisionOutput
from risk.checks import AccountState, ProposedOrder, RiskLimits, RiskStatus, check_order


@dataclass(frozen=True)
class HistoricalBar:
    ticker: str
    timestamp: dt.datetime
    price: Decimal
    market_data: str  # text payload fed to the decision engine for this bar


@dataclass
class BacktestStep:
    bar: HistoricalBar
    decision: DecisionOutput
    risk_status: RiskStatus
    filled_size: Decimal


@dataclass
class BacktestResult:
    steps: list[BacktestStep] = field(default_factory=list)
    final_equity: Decimal = Decimal(0)
    final_positions: dict = field(default_factory=dict)


def run_backtest(
    bars: list[HistoricalBar],
    system_prompt: str,
    starting_equity: Decimal,
    limits: RiskLimits,
    client=None,
) -> BacktestResult:
    equity = starting_equity
    daily_realized_pnl = Decimal(0)
    current_date = None
    position_qty_by_ticker: dict[str, Decimal] = {}
    position_value_by_ticker: dict[str, Decimal] = {}
    total_exposure = Decimal(0)
    steps = []

    for bar in bars:
        bar_date = bar.timestamp.date()
        if bar_date != current_date:
            current_date = bar_date
            daily_realized_pnl = Decimal(0)

        decision = get_decision(system_prompt, bar.market_data, client=client)

        account = AccountState(
            equity=equity,
            daily_realized_pnl=daily_realized_pnl,
            position_value_by_ticker=dict(position_value_by_ticker),
            total_exposure=total_exposure,
        )
        order = ProposedOrder(
            ticker=decision.ticker,
            action=decision.action,
            size=Decimal(str(decision.size)),
            price=bar.price,
        )
        result = check_order(order, account, limits)
        filled_size = result.approved_size or Decimal(0)

        if result.status != RiskStatus.VETOED and decision.action != "HOLD" and filled_size > 0:
            existing_qty = position_qty_by_ticker.get(decision.ticker, Decimal(0))
            existing_value = position_value_by_ticker.get(decision.ticker, Decimal(0))
            existing_avg_cost = (existing_value / existing_qty) if existing_qty > 0 else Decimal(0)

            new_qty, new_avg_cost, realized_pnl_delta = apply_fill(
                existing_qty, existing_avg_cost, decision.action, filled_size, bar.price
            )
            position_qty_by_ticker[decision.ticker] = new_qty
            position_value_by_ticker[decision.ticker] = new_qty * new_avg_cost

            if decision.action == "BUY":
                notional = filled_size * bar.price
                total_exposure += notional
                equity -= notional
            elif decision.action == "SELL":
                sell_qty = min(filled_size, existing_qty)
                cost_basis = sell_qty * existing_avg_cost
                daily_realized_pnl += realized_pnl_delta
                equity += sell_qty * bar.price
                total_exposure -= cost_basis

        steps.append(BacktestStep(bar=bar, decision=decision, risk_status=result.status, filled_size=filled_size))

    return BacktestResult(
        steps=steps,
        final_equity=equity,
        final_positions={t: q for t, q in position_qty_by_ticker.items() if q != 0},
    )
