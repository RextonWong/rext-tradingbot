"""Gemini-backed daily report generator. Returns strict JSON matching
engine.schema.DailyReportOutput. Same structured-output + retry pattern as
engine.decision_engine.get_decision — the LLM only ever narrates/reflects
on data it's handed; daily_report.py (the caller) is what decides what
counts as fact (session classification, headline P/L), same "AI proposes,
code disposes" split used everywhere else in this codebase.
"""
import os

from google import genai
from google.genai import types

from engine.schema import DailyReportOutput

MODEL = "gemini-3.1-flash-lite"
MAX_ATTEMPTS = 3

SYSTEM_PROMPT = (
    "You are the end-of-day reflection for a real-money trading bot. You are "
    "given today's session as JSON: session_status (\"ran\" | "
    "\"ran_zero_decisions\" | \"no_session\" - treat this as ground truth, "
    "never second-guess or reinterpret whether a session actually ran), the "
    "day's trades (filled and non-filled), all decisions including HOLDs and "
    "vetoes with their reasoning, realized P&L for the day (the authoritative "
    "headline number - do not recompute it yourself), unrealized P&L on "
    "remaining open positions if available, current positions, and whether "
    "the bot is paused.\n\n"
    "Ground everything strictly in this data - never invent a trade, a "
    "reason, or a price that isn't in it. Write three things:\n\n"
    "1. telegram_message: the full report, formatted for a phone Telegram "
    "message (plain text, short paragraphs or a simple list, no markdown "
    "tables). Cover: what got traded today and the realized P&L, the "
    "reasoning behind that P&L (what specifically went right or wrong - cite "
    "actual decision reasoning and regime context from the data, not "
    "generic commentary), and a short closing reflection. Keep it under "
    "roughly 3500 characters. If session_status is not \"ran\", lead with "
    "that fact plainly (e.g. the bot didn't run last night, or it ran but "
    "never found a trade-worthy setup) rather than fabricating trading "
    "activity that didn't happen.\n\n"
    "2. memory_summary: ONE OR TWO DENSE, ACTIONABLE SENTENCES - this is the "
    "only part of your reflection that gets shown to yourself on future "
    "days' trading decisions, so name a specific pattern or mistake if there "
    "is one (e.g. 'held a losing SOXL position past its ATR stop twice this "
    "week' or 'cut a winner too early on IWM before the regime confirmed the "
    "move'), not a vague platitude like 'had a mixed day'. If there is "
    "nothing notable to flag, say that plainly and briefly instead of "
    "padding.\n\n"
    "3. memory_detail: a fuller few-paragraph version of the reflection for "
    "a dashboard view - genuinely more detailed than telegram_message, not "
    "a copy of it, no length constraint.\n\n"
    "You are not a trading advisor and this reflection does not itself place "
    "or block trades - the deterministic risk layer does that, always. Never "
    "recommend a specific future trade; only reflect on what already "
    "happened and what discipline to keep or fix."
)


class DailyReportError(Exception):
    pass


def _client() -> genai.Client:
    return genai.Client(api_key=os.environ["GOOGLE_API_KEY"])


def generate_report(context_json: str, client: genai.Client | None = None) -> DailyReportOutput:
    client = client or _client()
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=DailyReportOutput,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        response = client.models.generate_content(model=MODEL, contents=context_json, config=config)
        try:
            return DailyReportOutput.model_validate_json(response.text)
        except ValueError as exc:
            last_error = exc

    raise DailyReportError(f"Gemini returned malformed output after {MAX_ATTEMPTS} attempts: {last_error}")
