"""Failure throttles for unauthenticated token endpoints: a shared PostgreSQL-backed one and a small in-process one.

The in-process one keeps keys in least-recently-used order and buckets IPv6 clients by /64 (see `client_key`).
"""
from __future__ import annotations

from collections import OrderedDict, deque
import ipaddress
import logging
import threading
import time

logger = logging.getLogger("storyzenic.throttle")


def client_key(ip: str | None) -> str:
    """Throttle key for a client address: IPv6 clients share a /64 bucket so rotating addresses inside a prefix does not help."""
    raw = (ip or "unknown").strip()
    try:
        addr = ipaddress.ip_address(raw.split("%")[0])
    except ValueError:
        return raw[:64] or "unknown"
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return str(mapped)
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address) + "/64"
    return str(addr)


class FailureThrottle:
    """In-process sliding window (per worker process); used as the fallback when the shared store is unavailable."""

    def __init__(self, max_failures: int = 20, window_seconds: int = 300, max_keys: int = 4096) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            q = self._hits[key] = deque()
        else:
            self._hits.move_to_end(key)
        cutoff = now - self.window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def _make_room(self, now: float) -> None:
        """Drop expired keys first, then the least-failing unlocked key; locked-out keys are evicted only as a last resort."""
        for k in [k for k, q in self._hits.items() if not q or q[-1] < now - self.window_seconds]:
            self._hits.pop(k, None)
        if len(self._hits) < self.max_keys:
            return
        unlocked = [k for k, q in self._hits.items() if len(q) < self.max_failures]
        pool = unlocked or list(self._hits)
        self._hits.pop(min(pool, key=lambda k: (len(self._hits[k]), self._hits[k][-1])))

    def blocked(self, key: str) -> bool:
        key = client_key(key)
        now = time.monotonic()
        with self._lock:
            q = self._prune(key, now)
            if not q:
                self._hits.pop(key, None)
            return len(q) >= self.max_failures

    def record_failure(self, key: str) -> int:
        key = client_key(key)
        now = time.monotonic()
        with self._lock:
            if len(self._hits) >= self.max_keys and key not in self._hits:
                self._make_room(now)
            q = self._prune(key, now)
            q.append(now)
            return len(q)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class SharedFailureThrottle:
    """Failure throttle shared by every gunicorn worker via `rate_limit_events`.

    `record_failure` takes the same transaction advisory lock as `rate_limit.hit`: count, insert while under the
    ceiling, or refuse. A database error fails closed for the credential endpoints that use this class.
    """

    def __init__(self, name: str, max_failures: int = 20, window_seconds: int = 300) -> None:
        self.name = name
        self.max_failures = max_failures
        self.window_seconds = window_seconds

    def _bucket(self, key: str) -> str:
        return f"thr:{self.name}:{client_key(key)}"

    def _locked_count(self, key: str, record: bool) -> int:
        from app.db import get_pool

        bucket = self._bucket(key)
        with get_pool().connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (bucket,))
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM rate_limit_events WHERE bucket = %s AND created_at > NOW() - make_interval(secs => %s)",
                (bucket, self.window_seconds),
            ).fetchone()
            count = int(row["c"] or 0)
            if record and count < self.max_failures:
                conn.execute("INSERT INTO rate_limit_events (bucket) VALUES (%s)", (bucket,))
                count += 1
            return count

    def blocked(self, key: str) -> bool:
        try:
            return self._locked_count(key, record=False) >= self.max_failures
        except Exception:
            logger.warning("Shared throttle read failed; failing closed", exc_info=True)
            return True

    def record_failure(self, key: str) -> int:
        try:
            return self._locked_count(key, record=True)
        except Exception:
            logger.warning("Shared throttle write failed; failing closed", exc_info=True)
            return self.max_failures

    def reset(self) -> None:
        from app.db import get_pool

        try:
            with get_pool().connection() as conn:
                conn.execute("DELETE FROM rate_limit_events WHERE bucket LIKE %s", (f"thr:{self.name}:%",))
        except Exception:
            logger.warning("Shared throttle reset failed", exc_info=True)
