"""Gemini-backed decision engine. Returns strict JSON matching
engine.schema.DecisionOutput. Uses the SDK's structured-output mode
(response_mime_type + response_schema) so the schema is enforced by the
model, not relied on through prompt instructions alone — then validates the
result again on this side and retries on anything malformed.

Claude/Gemini proposes; it never executes — see risk/checks.py.
"""
import os

from google import genai
from google.genai import types

from engine.schema import DecisionOutput

MODEL = "gemini-3.1-flash-lite"
MAX_ATTEMPTS = 3


class DecisionEngineError(Exception):
    pass


class QuotaExhaustedError(DecisionEngineError):
    """The Gemini API key's quota/rate limit is exhausted (HTTP 429 /
    RESOURCE_EXHAUSTED). Quota is global, not per-ticker — callers should
    stop the current scan rather than hammer the remaining tickers.
    """


def _is_quota_error(exc: Exception) -> bool:
    if getattr(exc, "code", None) == 429:
        return True
    text = str(exc).upper()
    return "RESOURCE_EXHAUSTED" in text or "QUOTA" in text


def _client() -> genai.Client:
    return genai.Client(api_key=os.environ["GOOGLE_API_KEY"])


def get_decision(system_prompt: str, market_data: str, client: genai.Client | None = None) -> DecisionOutput:
    client = client or _client()
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        response_mime_type="application/json",
        response_schema=DecisionOutput,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            response = client.models.generate_content(model=MODEL, contents=market_data, config=config)
        except Exception as exc:
            if _is_quota_error(exc):
                raise QuotaExhaustedError(f"Gemini API quota exhausted: {exc}") from exc
            raise
        try:
            return DecisionOutput.model_validate_json(response.text)
        except ValueError as exc:
            last_error = exc

    raise DecisionEngineError(f"Gemini returned malformed output after {MAX_ATTEMPTS} attempts: {last_error}")


if __name__ == "__main__":
    # Round-trip smoke test: python -m engine.decision_engine
    from dotenv import load_dotenv

    load_dotenv()

    sample_prompt = (
        "You are a conservative equity trading decision engine. Given the market "
        "data below, propose exactly one action. Be concise in your reasoning."
    )
    sample_market_data = "Ticker: AAPL. Last price: $190.12. 5-day change: +1.8%. No major news."

    decision = get_decision(sample_prompt, sample_market_data)
    print(decision.model_dump_json(indent=2))
