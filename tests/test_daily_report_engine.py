"""engine.daily_report mirrors engine.decision_engine's structured-output +
retry pattern -- same test shape as tests/test_decision_engine.py.
"""
from types import SimpleNamespace

import pytest

from engine.daily_report import DailyReportError, generate_report
from engine.schema import DailyReportOutput

VALID_JSON = (
    '{"telegram_message": "Quiet day, no trades.", '
    '"memory_summary": "No notable pattern today.", '
    '"memory_detail": "Nothing traded; regime stayed MIXED across the watchlist all session."}'
)
INVALID_JSON = "not json at all"


class _FakeModels:
    def __init__(self, texts):
        self._texts = iter(texts)
        self.calls = 0

    def generate_content(self, *, model, contents, config):
        self.calls += 1
        return SimpleNamespace(text=next(self._texts))


class _FakeClient:
    def __init__(self, texts):
        self.models = _FakeModels(texts)


def test_valid_response_on_first_attempt():
    client = _FakeClient([VALID_JSON])
    result = generate_report("context", client=client)
    assert result == DailyReportOutput(
        telegram_message="Quiet day, no trades.",
        memory_summary="No notable pattern today.",
        memory_detail="Nothing traded; regime stayed MIXED across the watchlist all session.",
    )
    assert client.models.calls == 1


def test_retries_on_invalid_json_then_succeeds():
    client = _FakeClient([INVALID_JSON, VALID_JSON])
    result = generate_report("context", client=client)
    assert result.telegram_message == "Quiet day, no trades."
    assert client.models.calls == 2


def test_raises_after_exhausting_retries_on_persistent_malformed_output():
    client = _FakeClient([INVALID_JSON, INVALID_JSON, INVALID_JSON])
    with pytest.raises(DailyReportError):
        generate_report("context", client=client)
    assert client.models.calls == 3
