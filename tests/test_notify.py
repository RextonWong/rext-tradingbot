from types import SimpleNamespace

from notify import notify_telegram


def test_notify_telegram_noop_when_unconfigured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert notify_telegram("hi") is False  # no network call attempted


def test_notify_telegram_sends_when_configured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    calls = []

    def fake_post(url, json, timeout):
        calls.append((url, json, timeout))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("notify.requests.post", fake_post)

    assert notify_telegram("hello") is True
    url, payload, _ = calls[0]
    assert "tok" in url
    assert payload == {"chat_id": "123", "text": "hello"}


def test_notify_telegram_returns_false_on_non_200(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr("notify.requests.post", lambda *a, **kw: SimpleNamespace(status_code=401))
    assert notify_telegram("hello") is False


def test_notify_telegram_swallows_network_errors(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")

    def _boom(*a, **kw):
        raise ConnectionError("no network")

    monkeypatch.setattr("notify.requests.post", _boom)
    assert notify_telegram("hello") is False  # must not raise
