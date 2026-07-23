"""Strict JSON schemas for engine outputs."""
from typing import Literal

from pydantic import BaseModel, Field


class DecisionOutput(BaseModel):
    action: Literal["BUY", "SELL", "HOLD"]
    ticker: str
    size: float = Field(ge=0)
    confidence: float = Field(ge=0, le=1)
    reasoning: str
    risk_flags: list[str] = Field(default_factory=list)


class DailyReportOutput(BaseModel):
    telegram_message: str  # full report, Telegram-formatted, ~3500 char budget
    memory_summary: str    # 1-2 dense sentences - this is what future decision scans see
    memory_detail: str     # fuller reflection, dashboard-only, genuinely separate from telegram_message
