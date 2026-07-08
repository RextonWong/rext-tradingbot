"""Strict JSON schema for the decision engine output."""
from typing import Literal

from pydantic import BaseModel, Field


class DecisionOutput(BaseModel):
    action: Literal["BUY", "SELL", "HOLD"]
    ticker: str
    size: float = Field(ge=0)
    confidence: float = Field(ge=0, le=1)
    reasoning: str
    risk_flags: list[str] = Field(default_factory=list)
