import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

from backtest.runner import HistoricalBar, run_backtest
from risk.checks import RiskLimits, RiskStatus

LIMITS = RiskLimits(
    max_position_value=Decimal("100000"),
    max_total_exposure_pct=Decimal("1"),
    max_daily_loss=Decimal("400"),
)


class _FakeModels:
    def __init__(self, texts):
        self._texts = iter(texts)

    def generate_content(self, *, model, contents, config):
        return SimpleNamespace(text=next(self._texts))


class _FakeClient:
    def __init__(self, texts):
        self.models = _FakeModels(texts)


def decision_json(action, ticker, size):
    return (
        f'{{"action": "{action}", "ticker": "{ticker}", "size": {size}, '
        '"confidence": 0.7, "reasoning": "test", "risk_flags": []}'
    )


def test_multi_day_backtest_halts_on_daily_loss_then_resets_next_day():
    day1 = dt.datetime(2026, 1, 5, 10, 0)
    day2 = dt.datetime(2026, 1, 6, 10, 0)

    bars = [
        HistoricalBar("AAPL", day1, Decimal("100"), "bar1"),  # BUY 10 @ 100
        HistoricalBar("AAPL", day1, Decimal("50"), "bar2"),  # SELL 10 @ 50 -> -500 realized loss
        HistoricalBar("AAPL", day1, Decimal("100"), "bar3"),  # BUY 1 @ 100 -> vetoed, daily loss halt
        HistoricalBar("AAPL", day2, Decimal("100"), "bar4"),  # BUY 1 @ 100 -> new day, halt reset
    ]

    client = _FakeClient(
        [
            decision_json("BUY", "AAPL", 10),
            decision_json("SELL", "AAPL", 10),
            decision_json("BUY", "AAPL", 1),
            decision_json("BUY", "AAPL", 1),
        ]
    )

    result = run_backtest(bars, "system prompt", Decimal("100000"), LIMITS, client=client)

    statuses = [step.risk_status for step in result.steps]
    assert statuses == [RiskStatus.APPROVED, RiskStatus.APPROVED, RiskStatus.VETOED, RiskStatus.APPROVED]

    assert result.final_equity == Decimal("99400")
    assert result.final_positions == {"AAPL": Decimal("1")}
