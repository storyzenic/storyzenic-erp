"""PostgreSQL-backed sliding-window rate limiter (shared across gunicorn workers)."""
from __future__ import annotations

from app.db import db_cursor


def hit(bucket: str, limit: int, window_sec: int) -> bool:
    """Atomically record one event for ``bucket``; return False (without recording) when over ``limit``."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (bucket,))
        cur.execute(
            "SELECT COUNT(*) AS c FROM rate_limit_events WHERE bucket = %s AND created_at > NOW() - make_interval(secs => %s)",
            (bucket, window_sec),
        )
        if int(cur.fetchone()["c"] or 0) >= limit:
            return False
        cur.execute("INSERT INTO rate_limit_events (bucket) VALUES (%s)", (bucket,))
    return True


def is_limited(bucket: str, limit: int, window_sec: int) -> bool:
    with db_cursor(commit=False) as cur:
        cur.execute(
            "SELECT COUNT(*) AS c FROM rate_limit_events WHERE bucket = %s AND created_at > NOW() - make_interval(secs => %s)",
            (bucket, window_sec),
        )
        return int(cur.fetchone()["c"] or 0) >= limit


def record(bucket: str) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO rate_limit_events (bucket) VALUES (%s)", (bucket,))


def purge_older_than(hours: int = 24) -> int:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM rate_limit_events WHERE created_at < NOW() - make_interval(hours => %s)", (hours,))
        return cur.rowcount or 0
