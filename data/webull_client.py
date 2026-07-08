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
"""
import os

from webull.core.client import ApiClient
from webull.core.common.api_type import DEFAULT as API_TYPE_TRADE, EVENTS as API_TYPE_EVENTS, QUOTES as API_TYPE_QUOTES
from webull.data.data_client import DataClient

REGION_ID = "my"

_ENDPOINT_OVERRIDE_VARS = (
    ("WEBULL_API_ENDPOINT", API_TYPE_TRADE),
    ("WEBULL_QUOTES_ENDPOINT", API_TYPE_QUOTES),
    ("WEBULL_EVENTS_ENDPOINT", API_TYPE_EVENTS),
)


def build_api_client() -> ApiClient:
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
    return DataClient(build_api_client())
