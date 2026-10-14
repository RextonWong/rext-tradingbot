"""Read-only chat: answers questions about the bot's own recorded state
(positions, recent decisions, realized P&L) from Postgres. This is an
information surface only — it never proposes or triggers a decision, and
has no path to engine/decision_engine.py or execution/trade_client.py.
"""
import os

from google import genai
from google.genai import types

MODEL = "gemini-3.1-flash-lite"

SYSTEM_PROMPT = (
    "You are a friendly read-only assistant for a personal trading bot "
    "dashboard. The bot is rules-based: once a day near the US close it "
    "holds TQQQ, UPRO, TMF and UGL, each only while its underlying "
    "(Nasdaq-100, S&P 500, long Treasuries, gold) is above its 200-day "
    "average (+/-2% band), risk-weighted and scaled to a target volatility, "
    "with idle cash in SGOV. You are given its recorded state as JSON: open positions, "
    "recent decisions (with the rule's reasoning and the risk layer's "
    "verdict), executed/cancelled trades, account equity and day P/L, bot "
    "settings (target_vol, equity_floor, risk limits, paused flag), and "
    "whether the autopilot process is currently running. "
    "Ground your answers in that data and answer the question the user is "
    "actually asking — summarize, compute simple aggregates, and explain "
    "the bot's behavior in plain language. If something truly isn't in the "
    "data, say what you'd need instead of just refusing. Do not recommend "
    "new trades, do not speculate about future prices, and do not imply "
    "you can place or modify orders — you have no ability to do so. Be "
    "concise and conversational."
)


def _client() -> genai.Client:
    return genai.Client(api_key=os.environ["GOOGLE_API_KEY"])


def answer_question(question: str, context_json: str, client: genai.Client | None = None) -> str:
    client = client or _client()
    prompt = f"Current bot state (JSON):\n{context_json}\n\nQuestion: {question}"
    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
    )
    return response.text
