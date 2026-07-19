"""Deterministic gate on the research agent's candidate-watchlist output:
run_research.bat only commits/pushes research/watchlist_candidates.json if
this passes. Structural checks only — tradability (does this ticker
actually exist and quote live) is NOT checked here, that's
apply_watchlist.py's job via a real API call, same split as structure
validation vs. live-state correctness everywhere else in this codebase.

Unlike validate_memory.py, an EMPTY candidates list is valid here — "no
attractive setup this week" is a legitimate outcome, not a pipeline
failure.

Exit 0 = valid, exit 1 = invalid (details on stderr).

Usage: python research/validate_watchlist.py [path]
"""
import json
import sys

_REQUIRED_CANDIDATE_FIELDS = ("ticker", "rationale")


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
    candidates = data.get("candidates")
    if not isinstance(candidates, list):
        return ["'candidates' must be a list"]

    seen_tickers = set()
    for i, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            problems.append(f"candidates[{i}] is not an object")
            continue
        for field in _REQUIRED_CANDIDATE_FIELDS:
            if not cand.get(field):
                problems.append(f"candidates[{i}] missing required field '{field}'")
        ticker = cand.get("ticker")
        if isinstance(ticker, str):
            if ticker in seen_tickers:
                problems.append(f"candidates[{i}] duplicate ticker {ticker!r}")
            seen_tickers.add(ticker)
        confidence = cand.get("confidence")
        if confidence is None:
            problems.append(f"candidates[{i}] missing required field 'confidence'")
        elif not isinstance(confidence, (int, float)) or not (0 <= confidence <= 1):
            problems.append(f"candidates[{i}] confidence must be a number in [0,1], got {confidence!r}")

    return problems


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "research/watchlist_candidates.json"
    issues = validate(target)
    if issues:
        for issue in issues:
            print(f"[validate_watchlist] {issue}", file=sys.stderr)
        sys.exit(1)
    print(f"[validate_watchlist] {target} OK")
    sys.exit(0)
