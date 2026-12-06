"""Container healthcheck for worker.py: the heartbeat must be fresh and no worker step may have been failing for too long."""
from __future__ import annotations

import json
import os
import sys
import time

DEFAULT_STEP_MAX_FAILING_SECONDS = 1800


def max_age_seconds(env: dict[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        poll = int(env.get("WORKER_POLL_SECONDS", "60"))
    except ValueError:
        poll = 60
    return max(300, poll * 3 + 60)


def step_max_failing_seconds(env: dict[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        return max(60, int(env.get("WORKER_STEP_MAX_FAILING_SECONDS", str(DEFAULT_STEP_MAX_FAILING_SECONDS))))
    except ValueError:
        return DEFAULT_STEP_MAX_FAILING_SECONDS


def parse_heartbeat(text: str) -> dict:
    """The heartbeat is `<json> ok=N failed=M`; return the JSON object ({} when unreadable)."""
    head = text.rsplit(" ok=", 1)[0] if " ok=" in text else text
    try:
        data = json.loads(head)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def failing_steps(steps: dict, now: float, limit: float) -> list[str]:
    """Steps whose latest run failed and that have not succeeded (or first appeared) for longer than `limit` seconds."""
    bad: list[str] = []
    for name, st in (steps or {}).items():
        if not isinstance(st, dict) or st.get("ok", True):
            continue
        since = st.get("last_success") or st.get("first_seen") or now
        if now - float(since) > limit:
            bad.append(name)
    return sorted(bad)


def is_healthy(path: str, now: float | None = None, env: dict[str, str] | None = None) -> bool:
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return False
    current = now if now is not None else time.time()
    if (current - mtime) >= max_age_seconds(env):
        return False
    try:
        with open(path, encoding="utf-8") as fh:
            heartbeat = parse_heartbeat(fh.read(65536))
    except OSError:
        return True
    return not failing_steps(heartbeat.get("steps") or {}, current, step_max_failing_seconds(env))


def main() -> int:
    path = os.environ.get("WORKER_HEARTBEAT_FILE", "/tmp/worker_healthy")  # nosec B108  # noqa: S108 - tmpfs in the container
    return 0 if is_healthy(path) else 1


if __name__ == "__main__":
    sys.exit(main())
