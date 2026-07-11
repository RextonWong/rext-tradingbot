"""Telegram notifications — session start and operational alerts. Optional:
a no-op when TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID aren't set, so nothing else
depends on this working. Never raises — a notification failing must not
stop the bot from trading.
"""
import os

import requests

_API_BASE = "https://api.telegram.org"


def notify_telegram(message: str) -> bool:
    """Best-effort send. Returns whether it actually sent (callers generally
    don't need to check this — it's for the local self-test).
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    try:
        res = requests.post(
            f"{_API_BASE}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=10,
        )
        return res.status_code == 200
    except Exception as exc:  # noqa: BLE001 — notification failure is never fatal
        print(f"[notify] Telegram send failed (non-fatal): {exc}")
        return False
