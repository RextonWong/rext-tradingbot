from types import SimpleNamespace

import pytest

from engine.decision_engine import DecisionEngineError, QuotaExhaustedError, get_decision
from engine.schema import DecisionOutput

VALID_JSON = (
    '{"action": "BUY", "ticker": "AAPL", "size": 10, '
    '"confidence": 0.8, "reasoning": "momentum", "risk_flags": []}'
)
INVALID_JSON = "not json at all"
SCHEMA_VIOLATING_JSON = '{"action": "MAYBE", "ticker": "AAPL", "size": 10, "confidence": 0.8, "reasoning": "x"}'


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
    result = get_decision("sys", "data", client=client)
    assert result == DecisionOutput(action="BUY", ticker="AAPL", size=10, confidence=0.8, reasoning="momentum")
    assert client.models.calls == 1


def test_retries_on_invalid_json_then_succeeds():
    client = _FakeClient([INVALID_JSON, VALID_JSON])
    result = get_decision("sys", "data", client=client)
    assert result.action == "BUY"
    assert client.models.calls == 2


def test_retries_on_schema_violation_then_succeeds():
    client = _FakeClient([SCHEMA_VIOLATING_JSON, VALID_JSON])
    result = get_decision("sys", "data", client=client)
    assert result.action == "BUY"
    assert client.models.calls == 2


def test_raises_after_exhausting_retries_on_persistent_malformed_output():
    client = _FakeClient([INVALID_JSON, INVALID_JSON, INVALID_JSON])
    with pytest.raises(DecisionEngineError):
        get_decision("sys", "data", client=client)
    assert client.models.calls == 3


class _RaisingModels:
    def __init__(self, exc):
        self._exc = exc

    def generate_content(self, *, model, contents, config):
        raise self._exc


def _raising_client(exc):
    client = SimpleNamespace()
    client.models = _RaisingModels(exc)
    return client


def test_quota_error_by_code_raises_quota_exhausted():
    exc = Exception("boom")
    exc.code = 429
    with pytest.raises(QuotaExhaustedError):
        get_decision("sys", "data", client=_raising_client(exc))


def test_quota_error_by_message_raises_quota_exhausted():
    with pytest.raises(QuotaExhaustedError):
        get_decision("sys", "data", client=_raising_client(Exception("429 RESOURCE_EXHAUSTED: rate limit")))


def test_non_quota_api_error_propagates_unchanged():
    with pytest.raises(ValueError):
        get_decision("sys", "data", client=_raising_client(ValueError("some other API failure")))
