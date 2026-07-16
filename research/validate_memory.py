"""Deterministic gate on the research agent's output: run_research.bat only
commits/pushes research/market_memory.json if this passes. The agent
proposes; this (non-AI) validation disposes — same split as risk/checks.py
for trade decisions. Exit 0 = valid, exit 1 = invalid (details on stderr).

Usage: python research/validate_memory.py [path]
"""
import json
import sys

_VALID_SENTIMENTS = {"bullish", "bearish", "neutral", "mixed"}
_REQUIRED_NOTE_FIELDS = ("category", "summary")


def validate(path: str) -> list[str]:
    """Returns a list of problems; empty list means valid."""
    problems = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return [f"could not parse {path} as JSON: {exc}"]

    if not isinstance(data, dict):
        return ["top-level JSON must be an object"]
    notes = data.get("notes")
    if not isinstance(notes, list):
        return ["'notes' must be a list"]
    if not notes:
        problems.append("'notes' is empty — nothing to ingest")

    for i, note in enumerate(notes):
        if not isinstance(note, dict):
            problems.append(f"notes[{i}] is not an object")
            continue
        for field in _REQUIRED_NOTE_FIELDS:
            if not note.get(field):
                problems.append(f"notes[{i}] missing required field '{field}'")
        sentiment = note.get("sentiment")
        if sentiment is not None and sentiment not in _VALID_SENTIMENTS:
            problems.append(f"notes[{i}] has invalid sentiment {sentiment!r}")
        sources = note.get("sources", [])
        if not isinstance(sources, list):
            problems.append(f"notes[{i}].sources must be a list")

    return problems


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "research/market_memory.json"
    issues = validate(target)
    if issues:
        for issue in issues:
            print(f"[validate_memory] {issue}", file=sys.stderr)
        sys.exit(1)
    print(f"[validate_memory] {target} OK")
    sys.exit(0)
