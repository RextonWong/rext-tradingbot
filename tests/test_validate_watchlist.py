"""validate_watchlist.py is the deterministic gate run_research.bat checks
before it will ever commit/push the research agent's candidate-watchlist
output. Structural checks only — tradability is apply_watchlist.py's job.
"""
import json

from research.validate_watchlist import validate


def _write(tmp_path, data):
    path = tmp_path / "watchlist_candidates.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_validate_accepts_well_formed_candidates(tmp_path):
    path = _write(tmp_path, {
        "generated_at": "2026-07-20T10:00:00Z",
        "candidates": [
            {"ticker": "NVDA", "rationale": "Breakout above 52w high.", "confidence": 0.8},
            {"ticker": "XYZ", "rationale": "Unusual volume.", "confidence": 0.4},
        ],
    })
    assert validate(path) == []


def test_validate_accepts_empty_candidates_list(tmp_path):
    # Unlike market_memory.json's notes, an empty pick list is a legitimate
    # outcome ("no attractive setup this week"), not a pipeline failure.
    path = _write(tmp_path, {"generated_at": "2026-07-20T10:00:00Z", "candidates": []})
    assert validate(path) == []


def test_validate_rejects_unparseable_json(tmp_path):
    path = tmp_path / "watchlist_candidates.json"
    path.write_text("{not valid json", encoding="utf-8")
    issues = validate(str(path))
    assert issues and "could not parse" in issues[0]


def test_validate_rejects_non_object_top_level(tmp_path):
    path = _write(tmp_path, ["just", "a", "list"])
    issues = validate(path)
    assert any("must be an object" in i for i in issues)


def test_validate_rejects_candidates_not_a_list(tmp_path):
    path = _write(tmp_path, {"candidates": "oops"})
    issues = validate(path)
    assert any("'candidates' must be a list" in i for i in issues)


def test_validate_rejects_candidate_missing_required_fields(tmp_path):
    path = _write(tmp_path, {"candidates": [{"ticker": "AAPL"}]})
    issues = validate(path)
    assert any("rationale" in i for i in issues)
    assert any("confidence" in i for i in issues)


def test_validate_rejects_confidence_out_of_range(tmp_path):
    path = _write(tmp_path, {"candidates": [{"ticker": "AAPL", "rationale": "x", "confidence": 1.5}]})
    issues = validate(path)
    assert any("confidence" in i for i in issues)


def test_validate_rejects_non_numeric_confidence(tmp_path):
    path = _write(tmp_path, {"candidates": [{"ticker": "AAPL", "rationale": "x", "confidence": "high"}]})
    issues = validate(path)
    assert any("confidence" in i for i in issues)


def test_validate_rejects_duplicate_tickers(tmp_path):
    path = _write(tmp_path, {"candidates": [
        {"ticker": "AAPL", "rationale": "x", "confidence": 0.5},
        {"ticker": "AAPL", "rationale": "y", "confidence": 0.9},
    ]})
    issues = validate(path)
    assert any("duplicate ticker" in i for i in issues)


def test_validate_missing_file(tmp_path):
    issues = validate(str(tmp_path / "nope.json"))
    assert issues and "could not parse" in issues[0]
