"""Shared classroom + SSE state for more than one server process.

The live classroom and `/api/stream` hub keep their data in memory. That is
correct for one Railway/Docker process. On Vercel, Fluid Compute can run
several instances, and an in-memory fan-out on one of them never reaches a
browser connected to another — the class looks frozen.

When `DATABASE_URL` (or `POSTGRES_URL`) is set, events and room snapshots are
stored in Postgres so every instance sees the same class. With no database
configured, the in-memory hub is left exactly as it was.
"""

import json
import os
from contextlib import contextmanager

_probed = False
_ok = False


def enabled():
    """True only when a real database URL is configured and reachable.

    The probe runs once per process. A missing URL (local dev, tests) stays
    on the in-memory hub and does not try `localhost`.
    """
    global _probed, _ok
    if _probed:
        return _ok
    _probed = True
    url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
    if not url:
        _ok = False
        return False
    try:
        import psycopg2
    except ImportError:
        print("[live_state] psycopg2 is not installed; realtime stays in-memory")
        _ok = False
        return False
    try:
        import pgdb
        conn = psycopg2.connect(_with_timeout(url), connect_timeout=5)
        conn.close()
        pgdb.initialise()
        _ok = True
        print("[live_state] shared realtime enabled")
    except Exception as exc:
        _ok = False
        print("[live_state] shared realtime disabled: %s" % str(exc)[:200])
    return _ok


def _with_timeout(url):
    if "connect_timeout" in url:
        return url
    if "://" in url:
        sep = "&" if "?" in url else "?"
        return url + sep + "connect_timeout=5"
    return url + " connect_timeout=5"


def _conn():
    import pgdb
    pool = pgdb._get_pool()
    return pool, pool.getconn()


def _put(pool, conn):
    pool.putconn(conn)


def publish(message):
    """Append one SSE message. `message` is the dict the browser already parses."""
    if not enabled():
        return None
    import psycopg2.extras
    pool, conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO realtime_events (event, payload) VALUES (%s, %s) RETURNING id",
                (str(message.get("event") or ""), psycopg2.extras.Json(message)),
            )
            row_id = cur.fetchone()[0]
            # The hub only needs a short tail. Old rows are not a replay log.
            if row_id % 50 == 0:
                cur.execute(
                    "DELETE FROM realtime_events WHERE created_at < NOW() - INTERVAL '15 minutes'"
                )
        conn.commit()
        return row_id
    except Exception:
        conn.rollback()
        raise
    finally:
        _put(pool, conn)


def latest_id():
    if not enabled():
        return 0
    pool, conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(id), 0) FROM realtime_events")
            return int(cur.fetchone()[0] or 0)
    finally:
        _put(pool, conn)


def since(cursor, limit=100):
    """Messages with id greater than `cursor`, oldest first."""
    if not enabled():
        return []
    pool, conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, payload FROM realtime_events WHERE id > %s ORDER BY id ASC LIMIT %s",
                (int(cursor or 0), int(limit)),
            )
            rows = []
            for row_id, payload in cur.fetchall():
                if isinstance(payload, str):
                    payload = json.loads(payload)
                rows.append({"id": int(row_id), "payload": payload})
            return rows
    finally:
        _put(pool, conn)


def load_room(room):
    """The saved room dict, or None when the database is off or the room is new."""
    if not enabled():
        return None
    pool, conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM classroom_rooms WHERE room = %s", (room,))
            row = cur.fetchone()
            if not row:
                return None
            state = row[0]
            if isinstance(state, str):
                state = json.loads(state)
            return state if isinstance(state, dict) else None
    finally:
        _put(pool, conn)


@contextmanager
def locked_room(room, blank):
    """Load a room under a transaction lock, yield it, and write it back.

    `blank` is a zero-arg factory used when the room has never been saved.
    The yielded dict is the one that gets stored.
    """
    import psycopg2.extras
    pool, conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (room,))
            cur.execute(
                "SELECT state FROM classroom_rooms WHERE room = %s FOR UPDATE",
                (room,),
            )
            row = cur.fetchone()
            if row:
                state = row[0]
                if isinstance(state, str):
                    state = json.loads(state)
                if not isinstance(state, dict):
                    state = blank()
            else:
                state = blank()
            yield state
            cur.execute(
                """
                INSERT INTO classroom_rooms (room, state, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (room) DO UPDATE
                  SET state = EXCLUDED.state, updated_at = NOW()
                """,
                (room, psycopg2.extras.Json(state)),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _put(pool, conn)
