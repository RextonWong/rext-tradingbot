import os

import psycopg2
from psycopg2.extras import RealDictCursor

# Arbitrary constant: the advisory-lock key every autopilot process contends for.
_AUTOPILOT_LOCK_KEY = 7720013


def _database_url() -> str:
    # .strip(): values pasted into a hosting dashboard's textarea can carry a
    # trailing newline, which psycopg2 rejects as an invalid sslmode value.
    return os.environ["DATABASE_URL"].strip()


def get_connection():
    return psycopg2.connect(_database_url(), cursor_factory=RealDictCursor)


def acquire_autopilot_lock():
    """Single-instance guard, held in Postgres rather than a local lock file
    so it covers every machine pointed at the same database (laptop AND
    Render). Two live loops on one account caused the 2026-07-10 stuck-SELL
    incident. Returns the connection holding the lock — keep it open for the
    life of the process (the lock dies with it) — or None if another
    autopilot already holds it. Needs a session-mode connection (Supabase's
    session pooler on :5432 or a direct one), not the transaction pooler.
    """
    conn = psycopg2.connect(_database_url())
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (_AUTOPILOT_LOCK_KEY,))
        if cur.fetchone()[0]:
            return conn
    conn.close()
    return None


def lock_still_held(conn) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:
        return False
