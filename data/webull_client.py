"""Builds Webull OpenAPI clients (webull-openapi-python-sdk, import name `webull`).

WEBULL_ENV=test points the client at a sandbox/UAT host via WEBULL_*_ENDPOINT
overrides (filled in once Webull's developer portal issues them for this app).
WEBULL_ENV=my uses the SDK's built-in production hosts untouched.

REGION_ID is "my" because this app is registered under Webull's Malaysia
entity (account/app region, i.e. which API gateway serves requests) — this is
independent of which exchange's securities get traded, which is controlled
per-order by the "market" field in execution/trade_client.py (still "US":
this account trades US-listed stocks through the Malaysia gateway).

WEBULL_API_ENDPOINT must be set for test even when only fetching quotes:
DataClient.__init__ calls the "api" host for a config/token check before it
touches the "quotes-api" host (confirmed against the installed SDK).

Token persistence: the SDK caches its access token in conf/token.txt. On
Render that disk is wiped every deploy/restart, and a brand-new token
needs 2FA approval in the Webull app before it works — an unattended
restart would just hang. So the file is restored from the webull_token DB
row before a client is built, and saved back after (Webull extends a token
each time it's used). Both directions are best-effort: a DB problem here
must never stop the bot from reaching Webull with whatever token it has.
"""
import os
from pathlib import Path

from webull.core.client import ApiClient
from webull.core.common.api_type import DEFAULT as API_TYPE_TRADE, EVENTS as API_TYPE_EVENTS, QUOTES as API_TYPE_QUOTES
from webull.data.data_client import DataClient

REGION_ID = "my"

_ENDPOINT_OVERRIDE_VARS = (
    ("WEBULL_API_ENDPOINT", API_TYPE_TRADE),
    ("WEBULL_QUOTES_ENDPOINT", API_TYPE_QUOTES),
    ("WEBULL_EVENTS_ENDPOINT", API_TYPE_EVENTS),
)


def _token_file() -> Path:
    return Path(os.environ.get("WEBULL_OPENAPI_TOKEN_DIR") or "conf").absolute() / "token.txt"


def restore_token_from_db() -> None:
    path = _token_file()
    if path.exists() or not os.environ.get("DATABASE_URL"):
        return
    try:
        from db.connection import get_connection
        from db.queries import load_webull_token

        with get_connection() as conn, conn.cursor() as cur:
            content = load_webull_token(cur)
        if content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            print("[webull] restored cached access token from the database")
    except Exception as exc:  # noqa: BLE001 — best-effort, see module docstring
        print(f"[webull] could not restore token from the database (non-fatal): {exc}")


def save_token_to_db() -> None:
    path = _token_file()
    if not path.exists() or not os.environ.get("DATABASE_URL"):
        return
    try:
        from db.connection import get_connection
        from db.queries import save_webull_token

        with get_connection() as conn, conn.cursor() as cur:
            save_webull_token(cur, path.read_text())
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — best-effort, see module docstring
        print(f"[webull] could not save token to the database (non-fatal): {exc}")


def build_api_client() -> ApiClient:
    restore_token_from_db()
    app_key = os.environ["WEBULL_APP_KEY"]
    app_secret = os.environ["WEBULL_APP_SECRET"]
    env = os.environ.get("WEBULL_ENV", "test")

    api_client = ApiClient(app_key, app_secret, REGION_ID)

    if env == "test":
        for env_var, api_type in _ENDPOINT_OVERRIDE_VARS:
            endpoint = os.environ.get(env_var)
            if endpoint:
                api_client.add_endpoint(REGION_ID, endpoint, api_type=api_type)
    elif env != "my":
        raise ValueError(f"WEBULL_ENV must be 'test' or 'my', got {env!r}")

    return api_client


def build_data_client() -> DataClient:
    client = DataClient(build_api_client())
    save_token_to_db()
    return client
