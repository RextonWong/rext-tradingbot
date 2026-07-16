"""validate_memory.py is the deterministic gate run_research.bat checks
before it will ever commit/push the research agent's output — it must
catch malformed output rather than let a bad file reach git.
"""
import json

from research.validate_memory import validate


def _write(tmp_path, data):
    path = tmp_path / "market_memory.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_validate_accepts_well_formed_notes(tmp_path):
    path = _write(tmp_path, {
        "generated_at": "2026-07-20T10:00:00Z",
        "notes": [
            {"ticker": "TQQQ", "category": "macro", "summary": "Fed holds rates.",
             "sentiment": "bullish", "sources": [{"title": "x", "url": "https://example.com"}]},
            {"ticker": None, "category": "news", "summary": "Broad market note."},
        ],
    })
    assert validate(path) == []


def test_validate_rejects_unparseable_json(tmp_path):
    path = tmp_path / "market_memory.json"
    path.write_text("{not valid json", encoding="utf-8")
    issues = validate(str(path))
    assert issues and "could not parse" in issues[0]


def test_validate_rejects_non_object_top_level(tmp_path):
    path = _write(tmp_path, ["just", "a", "list"])
    issues = validate(path)
    assert any("must be an object" in i for i in issues)


def test_validate_rejects_notes_not_a_list(tmp_path):
    path = _write(tmp_path, {"notes": "oops"})
    issues = validate(path)
    assert any("'notes' must be a list" in i for i in issues)


def test_validate_flags_empty_notes():
    from research.validate_memory import validate as v
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "market_memory.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"notes": []}, f)
        issues = v(path)
    assert any("empty" in i for i in issues)


def test_validate_rejects_note_missing_required_fields(tmp_path):
    path = _write(tmp_path, {"notes": [{"ticker": "AAPL", "sentiment": "bullish"}]})
    issues = validate(path)
    assert any("category" in i for i in issues)
    assert any("summary" in i for i in issues)


def test_validate_rejects_invalid_sentiment(tmp_path):
    path = _write(tmp_path, {"notes": [{"category": "news", "summary": "x", "sentiment": "super-bullish"}]})
    issues = validate(path)
    assert any("sentiment" in i for i in issues)


def test_validate_rejects_sources_not_a_list(tmp_path):
    path = _write(tmp_path, {"notes": [{"category": "news", "summary": "x", "sources": "not-a-list"}]})
    issues = validate(path)
    assert any("sources" in i for i in issues)


def test_validate_missing_file(tmp_path):
    issues = validate(str(tmp_path / "nope.json"))
    assert issues and "could not parse" in issues[0]
