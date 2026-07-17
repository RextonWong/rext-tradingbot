"""ingest_notes is the deterministic gate between the weekly research JSON
and the market_memory table — one malformed note must never drop the rest,
and re-ingesting the same JSON on every autopilot restart must not create
duplicate rows.
"""
from research.pull_memory import ingest_notes


class _FakeCursor:
    def __init__(self, fetchone_results=None):
        self.executed = []
        self._fetchone_results = list(fetchone_results or [])

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self._fetchone_results.pop(0)


def test_ingest_notes_inserts_new_notes():
    # memory_note_exists -> None (not stored yet), then upsert RETURNING id
    cur = _FakeCursor(fetchone_results=[None, {"id": 1}])
    notes = [{"ticker": "AAPL", "category": "news", "summary": "Beat earnings."}]

    inserted = ingest_notes(cur, notes)

    assert inserted == 1
    insert_sql, insert_params = cur.executed[-1]
    assert "INSERT INTO market_memory" in insert_sql
    assert insert_params[0] == "AAPL" and insert_params[2] == "Beat earnings."


def test_ingest_notes_skips_exact_duplicate():
    # memory_note_exists -> a row (truthy) -> this exact note was already ingested
    cur = _FakeCursor(fetchone_results=[{"?column?": 1}])
    notes = [{"ticker": "AAPL", "category": "news", "summary": "Beat earnings."}]

    inserted = ingest_notes(cur, notes)

    assert inserted == 0
    assert not [sql for sql, _ in cur.executed if "INSERT INTO market_memory" in sql]


def test_ingest_notes_inserts_when_summary_differs_from_any_existing():
    cur = _FakeCursor(fetchone_results=[None, {"id": 2}])
    notes = [{"ticker": "AAPL", "category": "news", "summary": "New summary."}]

    inserted = ingest_notes(cur, notes)

    assert inserted == 1


def test_ingest_notes_multiple_distinct_notes_same_category_all_insert_once():
    # Regression test: a research pass often writes several distinct notes
    # under the same category (e.g. 3 different 'macro' notes). Dedup must
    # be per-exact-note, not "matches the newest row for this category" —
    # otherwise the 2nd/3rd notes look "changed" forever and reinsert every
    # autopilot restart.
    cur = _FakeCursor(fetchone_results=[
        None, {"id": 10},  # note 1: doesn't exist -> insert
        None, {"id": 11},  # note 2: doesn't exist -> insert
        None, {"id": 12},  # note 3: doesn't exist -> insert
    ])
    notes = [
        {"ticker": None, "category": "macro", "summary": "CPI note."},
        {"ticker": None, "category": "macro", "summary": "FOMC note."},
        {"ticker": None, "category": "macro", "summary": "Tariff note."},
    ]

    inserted = ingest_notes(cur, notes)
    assert inserted == 3

    # Re-ingesting the identical batch: all three now exist -> zero inserts
    cur2 = _FakeCursor(fetchone_results=[{"x": 1}, {"x": 1}, {"x": 1}])
    inserted_again = ingest_notes(cur2, notes)
    assert inserted_again == 0


def test_ingest_notes_skips_note_missing_required_field():
    cur = _FakeCursor()
    notes = [{"ticker": "AAPL", "summary": "no category field"}]  # missing 'category'

    inserted = ingest_notes(cur, notes)

    assert inserted == 0
    assert cur.executed == []  # never even queried


def test_ingest_notes_skips_note_with_empty_summary():
    cur = _FakeCursor()
    notes = [{"ticker": "AAPL", "category": "news", "summary": ""}]

    inserted = ingest_notes(cur, notes)

    assert inserted == 0
    assert cur.executed == []


def test_ingest_notes_sanitizes_unknown_sentiment_to_null():
    cur = _FakeCursor(fetchone_results=[None, {"id": 3}])
    notes = [{"ticker": "TQQQ", "category": "macro", "summary": "Fed holds rates.", "sentiment": "very bullish!!"}]

    ingest_notes(cur, notes)

    _, insert_params = cur.executed[-1]
    sentiment = insert_params[4]
    assert sentiment is None


def test_ingest_notes_null_ticker_for_macro_notes():
    cur = _FakeCursor(fetchone_results=[None, {"id": 4}])
    notes = [{"ticker": None, "category": "macro", "summary": "Broad market note."}]

    ingest_notes(cur, notes)

    _, insert_params = cur.executed[-1]
    assert insert_params[0] is None


def test_ingest_notes_one_bad_note_does_not_block_the_rest():
    # first note: DB error on insert; second note: succeeds
    class _ExplodingCursor(_FakeCursor):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if "INSERT INTO market_memory" in sql and params[0] == "BAD":
                raise RuntimeError("constraint violation")

    # memory_note_exists(BAD), memory_note_exists(GOOD), then GOOD's upsert RETURNING id
    cur = _ExplodingCursor(fetchone_results=[None, None, {"id": 5}])
    notes = [
        {"ticker": "BAD", "category": "news", "summary": "This one blows up."},
        {"ticker": "GOOD", "category": "news", "summary": "This one is fine."},
    ]

    inserted = ingest_notes(cur, notes)

    assert inserted == 1  # only GOOD counted
