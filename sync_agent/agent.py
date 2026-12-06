"""Standalone LAN Sync Agent for ZKTeco K40 with incremental watermark, chunked push & durable offline queue."""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import time
import urllib.error
import urllib.request
from typing import Iterator
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sync_agent.mock_k40 import generate_mock_punches
from sync_agent.zk_pull import pull_punches_from_k40

logger = logging.getLogger("storyzenic.sync_agent")

BASE_DIR = Path(os.environ.get("AGENT_DATA_DIR") or Path(__file__).resolve().parent)
QUEUE_FILE = BASE_DIR / "queue.json"
STATE_FILE = BASE_DIR / "sync_state.json"
DEAD_LETTER_FILE = BASE_DIR / "dead_letter.json"
MAX_CHUNK_SIZE = 500
MAX_QUEUE_ITEMS = 50000
MAX_BISECT_PUSHES = 200
MIN_KEY_BYTES = 32
ENV_COMM_KEY_FILE = "DEVICE_COMM_KEY_FILE"
ENV_TRANSPORT = "DEVICE_TRANSPORT"
MAC_HISTORY = 3
AUTH_CONFIG_HTTP_CODES = (401, 403, 404, 405, 407)
MAX_PUNCH_ATTEMPTS = 20
POISON_HTTP_CODES = (400, 413, 422)
OVERLAP_MINUTES = int(os.environ.get("AGENT_OVERLAP_MINUTES", "60"))
TRANSIENT_HTTP_CODES = (408, 425, 429)
_TRUTHY = ("1", "true", "yes")


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _atomic_write_json(path: Path, data: object, indent: int | None = None) -> None:
    _atomic_write_text(path, json.dumps(data, indent=indent, separators=None if indent else (",", ":")))


def _quarantine(path: Path, reason: str) -> None:
    dest = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    try:
        os.replace(path, dest)
        logger.error("%s: moved %s to %s", reason, path.name, dest.name)
    except OSError:
        logger.exception("Could not quarantine %s", path)


def _quarantine_queue(reason: str) -> None:
    """Quarantine the queue and forget every pull watermark so the discarded punches are re-pulled from the K40 (ERP de-duplicates)."""
    _quarantine(QUEUE_FILE, reason)
    _reset_watermarks()


def _mac_path(path: Path) -> Path:
    return path.with_name(path.name + ".mac")


def _key_file() -> Path:
    return QUEUE_FILE.with_name("queue.key")


def _local_key(create: bool = False) -> bytes | None:
    """Return the queue MAC key, or None when it is missing/short (fail closed; never an empty-key HMAC).

    The key lives beside the data, so the MAC detects corruption and accidental edits only; it is not tamper protection.
    """
    key_file = _key_file()
    if key_file.exists():
        try:
            key = key_file.read_bytes()
        except OSError:
            logger.exception("Could not read %s", key_file.name)
            key = b""
        if len(key) >= MIN_KEY_BYTES:
            return key
        logger.error("%s is missing or shorter than %s bytes; queue integrity cannot be verified", key_file.name, MIN_KEY_BYTES)
        if not create:
            return None
    elif not create:
        return None
    key = secrets.token_bytes(MIN_KEY_BYTES)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = key_file.with_name(key_file.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, key_file)
    return key


def _queue_mac(items: list[dict], key: bytes) -> str:
    payload = json.dumps(items, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _read_macs() -> list[str]:
    mac_file = _mac_path(QUEUE_FILE)
    if not mac_file.exists():
        return []
    try:
        raw = mac_file.read_text(encoding="utf-8").strip()
    except OSError:
        logger.exception("Could not read %s", mac_file.name)
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return [raw] if raw else []
    if isinstance(parsed, dict) and isinstance(parsed.get("macs"), list):
        return [str(m) for m in parsed["macs"] if m]
    return []


def load_queue() -> list[dict]:
    if not QUEUE_FILE.exists():
        return []
    try:
        data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _quarantine_queue("Queue file is unreadable")
        return []
    if not isinstance(data, list):
        _quarantine_queue("Queue file has an unexpected shape")
        return []
    punches = [x for x in data if isinstance(x, dict)]
    key_exists = _key_file().exists()
    macs = _read_macs()
    if not key_exists and not macs:
        if len(punches) != len(data):
            _quarantine_queue("Queue file has an unexpected shape")
            return []
        logger.error(
            "Importing pre-MAC queue (%s punches) and attaching a MAC; %s had no queue.key or queue.json.mac",
            len(punches),
            QUEUE_FILE.name,
        )
        save_queue(punches)
        return punches
    key = _local_key()
    if key is None or not macs:
        _quarantine_queue("Queue integrity cannot be verified (missing key or MAC)")
        return []
    actual = _queue_mac(data, key)
    if not any(hmac.compare_digest(m, actual) for m in macs):
        _quarantine_queue("Queue integrity check failed")
        return []
    return [x for x in data if isinstance(x, dict)]


def save_queue(items: list[dict]) -> None:
    """Persist the queue; the MAC is written first and keeps the last generations so a crash between the two writes never discards the queue."""
    key = _local_key(create=True)
    if key is None:
        raise RuntimeError("Queue MAC key could not be created")
    new_mac = _queue_mac(items, key)
    history = [new_mac] + [m for m in _read_macs() if m != new_mac]
    _atomic_write_json(_mac_path(QUEUE_FILE), {"macs": history[:MAC_HISTORY]})
    _atomic_write_json(QUEUE_FILE, items)


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        _quarantine(STATE_FILE, "State file is unreadable")
        return {}


def _reset_watermarks() -> None:
    state = _load_state()
    if not state:
        return
    state.pop("last_since_utc", None)
    state.pop("devices", None)
    _atomic_write_json(STATE_FILE, state, indent=2)
    logger.error("Pull watermarks cleared; the next cycle re-reads the K40 history")


def load_since_utc(device_key: str | None = None) -> datetime | None:
    state = _load_state()
    devices = state.get("devices")
    if device_key and isinstance(devices, dict):
        raw = devices.get(device_key)
    else:
        raw = state.get("last_since_utc")
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        logger.error("Ignoring malformed watermark %r", raw)
        return None


def save_since_utc(dt: datetime, device_key: str | None = None) -> None:
    state = _load_state()
    iso = dt.astimezone(timezone.utc).isoformat()
    state["last_since_utc"] = iso
    if device_key:
        devices = state.get("devices") if isinstance(state.get("devices"), dict) else {}
        devices[device_key] = iso
        state["devices"] = devices
    _atomic_write_json(STATE_FILE, state, indent=2)


@contextmanager
def _cycle_lock() -> Iterator[bool]:
    """Exclusive per-agent-directory lock so overlapping runs cannot overwrite each other's queue."""
    lock_path = QUEUE_FILE.with_name("agent.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    acquired = False
    try:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                logger.warning("Could not release agent lock", exc_info=True)
        fh.close()


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_erp_url(erp_url: str) -> str:
    parsed = urlparse(erp_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported ERP URL scheme: {parsed.scheme or 'none'}")
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname or "") and os.environ.get("AGENT_ALLOW_INSECURE_HTTP", "0").strip().lower() not in _TRUTHY:
        raise ValueError("Refusing to send the device token over plain http to a non-loopback host; use https (or set AGENT_ALLOW_INSECURE_HTTP=1)")
    return erp_url.rstrip("/")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the device token header must not be re-sent to another URL and a POST must not turn into a GET."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect to {newurl} refused", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def push_to_erp(erp_url: str, device_token: str, payload: dict) -> dict:
    base = validate_erp_url(erp_url)
    endpoint = base + "/api/v1/attendance/push"
    req = urllib.request.Request(  # noqa: S310 - scheme validated by validate_erp_url
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Device-Token": device_token,
        },
        method="POST",
    )
    with _OPENER.open(req, timeout=20) as resp:  # nosec B310  # noqa: S310 - scheme validated above
        return json.loads(resp.read().decode("utf-8"))


def _punch_key(p: dict) -> tuple:
    return (str(p.get("device_user_id") or p.get("badge_number") or ""), str(p.get("punch_time_local") or p.get("punch_time") or p.get("punch_time_utc") or ""))


def dedupe_punches(items: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out: list[dict] = []
    for p in items:
        k = _punch_key(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _is_transient_http(exc: urllib.error.HTTPError) -> bool:
    return exc.code in TRANSIENT_HTTP_CODES or exc.code >= 500


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read(2048).decode("utf-8", "replace")
    except (OSError, ValueError, AttributeError):
        return ""


def _classify_http(exc: urllib.error.HTTPError) -> str:
    """'transient' (retry later), 'poison' (the chunk itself is invalid) or 'fatal' (auth/config/proxy problem: keep the queue)."""
    if _is_transient_http(exc):
        return "transient"
    if exc.code in AUTH_CONFIG_HTTP_CODES or 300 <= exc.code < 400:
        return "fatal"
    if exc.code in POISON_HTTP_CODES:
        return "fatal" if "https is required" in _http_error_text(exc).lower() else "poison"
    return "fatal"


def _load_dead_letter() -> list:
    if not DEAD_LETTER_FILE.exists():
        return []
    try:
        loaded = json.loads(DEAD_LETTER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _quarantine(DEAD_LETTER_FILE, "Dead-letter file is unreadable")
        return []
    return loaded if isinstance(loaded, list) else []


def _dead_letter(chunk: list[dict], reason: str) -> None:
    existing = _load_dead_letter()
    existing.append({"at": datetime.now(timezone.utc).isoformat(), "reason": reason[:200], "punches": chunk})
    _atomic_write_json(DEAD_LETTER_FILE, existing)


def dead_letter_count() -> int:
    return sum(len(e.get("punches") or []) for e in _load_dead_letter() if isinstance(e, dict))


def replay_dead_letter() -> int:
    """Move every dead-lettered punch back into the queue (the ERP de-duplicates); returns the number of punches requeued."""
    with _cycle_lock() as acquired:
        if not acquired:
            raise RuntimeError("Another agent run is in progress; retry shortly")
        entries = _load_dead_letter()
        punches = [p for e in entries if isinstance(e, dict) for p in (e.get("punches") or []) if isinstance(p, dict)]
        if not punches:
            return 0
        save_queue(dedupe_punches(load_queue() + punches))
        _atomic_write_json(DEAD_LETTER_FILE, [])
        return len(punches)


def _max_punch_ts(punches: list[dict], device_tz) -> datetime | None:
    max_ts: datetime | None = None
    for p in punches:
        raw_utc = p.get("punch_time_utc")
        raw_local = p.get("punch_time_local") or p.get("punch_time")
        parsed: datetime | None = None
        try:
            if raw_utc:
                parsed = datetime.fromisoformat(str(raw_utc))
                parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
            elif raw_local:
                parsed = datetime.fromisoformat(str(raw_local))
                parsed = parsed.replace(tzinfo=device_tz).astimezone(timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            parsed = None
        if parsed is not None and (max_ts is None or parsed > max_ts):
            max_ts = parsed
    return max_ts


def _device_tz():
    name = os.environ.get("DEVICE_TIMEZONE", "Asia/Dhaka")
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise RuntimeError(
            f"Timezone '{name}' not found; install the 'tzdata' package (pip install -r sync_agent/requirements.txt) "
            "or fix DEVICE_TIMEZONE. Refusing to guess: wrong offsets would corrupt attendance times."
        ) from exc


def run_sync_cycle(
    erp_url: str,
    device_token: str,
    device_ip: str = "",
    port: int = 4370,
    transport: str = "tcp",
    mock: bool = False,
    comm_key: int = 0,
) -> dict:
    if mock and not _is_loopback_host(urlparse(erp_url).hostname or "") and os.environ.get("ALLOW_MOCK_REMOTE", "0").strip().lower() not in _TRUTHY:
        raise ValueError("Refusing to push mock punches to a non-loopback ERP (set ALLOW_MOCK_REMOTE=1 to override)")
    validate_erp_url(erp_url)
    with _cycle_lock() as acquired:
        if not acquired:
            return {"ok": True, "pushed": 0, "queued": 0, "skipped": "another agent run is in progress"}
        return _run_locked_cycle(erp_url, device_token, device_ip, port, transport, mock, comm_key)


def _build_payload(chunk: list[dict], pulled: dict, pull_error: str | None) -> dict:
    payload: dict = {"punches": chunk}
    if pull_error:
        payload["pull_error"] = pull_error
    else:
        payload["clock_drift_seconds"] = pulled.get("clock_drift_seconds", 0)
        payload["record_count"] = pulled.get("record_count")
    return payload


def _rejected_index_map(resp: dict, chunk_len: int) -> tuple[dict[int, str], bool]:
    """Map rejected punch indexes to reasons. The map is complete only when it covers `rejected`."""
    reasons: dict[int, str] = {}
    indices = resp.get("rejected_indices")
    if isinstance(indices, list):
        for i in indices:
            if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < chunk_len:
                reasons[i] = "rejected"
    details = resp.get("rejected_details") or []
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            idx = detail.get("index")
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < chunk_len:
                reasons[idx] = str(detail.get("reason") or reasons.get(idx) or "rejected")[:80]
    try:
        n_rejected = int(resp.get("rejected") or 0)
    except (TypeError, ValueError):
        n_rejected = 0
    return reasons, n_rejected <= len(reasons)


def _stamp_drift(punches: list[dict], drift, watermark: datetime | None, device_tz) -> None:
    """Persist the drift measured at pull time on punches it can apply to.

    Punches older than the previous watermark (or older than 24 hours on a first pull) keep drift 0:
    the clock error measured now was not true for that history. `drift_unknown` marks those punches.
    """
    if not isinstance(drift, int) or isinstance(drift, bool):
        return
    now = datetime.now(timezone.utc)
    cutoff = watermark - timedelta(minutes=OVERLAP_MINUTES) if watermark is not None else now - timedelta(hours=24)
    for p in punches:
        if "clock_drift_seconds" in p:
            continue
        instant = _max_punch_ts([p], device_tz)
        if instant is not None and instant < cutoff:
            p["clock_drift_seconds"] = 0
            p["drift_unknown"] = True
        else:
            p["clock_drift_seconds"] = drift


def _run_locked_cycle(erp_url: str, device_token: str, device_ip: str, port: int, transport: str, mock: bool, comm_key: int) -> dict:
    device_tz, device_tz_name = _device_tz()
    device_key = device_ip or "default"
    queue = load_queue()
    watermark = load_since_utc(device_key)
    since_utc = watermark - timedelta(minutes=OVERLAP_MINUTES) if watermark else None

    pulled: dict = {}
    pull_error: str | None = None
    if mock:
        pulled = {"punches": generate_mock_punches(), "clock_drift_seconds": 0, "record_count": 6}
    else:
        try:
            pulled = pull_punches_from_k40(
                device_ip, port=port, comm_key=comm_key, transport=transport, since_utc=since_utc, device_timezone=device_tz_name
            )
        except Exception as exc:
            pull_error = f"{exc.__class__.__name__}: {exc}"[:200]
            logger.warning("K40 pull failed; flushing the existing queue only: %s", pull_error)

    new_punches = pulled.get("punches") or []
    _stamp_drift(new_punches, pulled.get("clock_drift_seconds"), watermark, device_tz)
    combined = dedupe_punches(queue + new_punches)
    if len(combined) > MAX_QUEUE_ITEMS:
        overflow = combined[:-MAX_QUEUE_ITEMS]
        logger.error("Queue exceeded %s items; dead-lettering the oldest %s", MAX_QUEUE_ITEMS, len(overflow))
        _dead_letter(overflow, "queue_overflow")
        combined = combined[-MAX_QUEUE_ITEMS:]
    if combined != queue:
        save_queue(combined)
    if new_punches:
        max_ts = _max_punch_ts(new_punches, device_tz)
        if max_ts is not None:
            save_since_utc(max_ts, device_key)

    pushed_total = 0
    rejected_total = 0
    dead_lettered = 0
    remaining: list[dict] = []
    last_resp: dict = {"ok": True}
    error: str | None = None

    pending: deque[list[dict]] = deque(combined[i : i + MAX_CHUNK_SIZE] for i in range(0, len(combined), MAX_CHUNK_SIZE))
    if not pending:
        pending.append([])
    bisect_pushes = 0
    attempts_changed = False
    saw_success = False

    def _take_success(done_chunk: list[dict], resp: dict) -> None:
        nonlocal pushed_total, rejected_total, dead_lettered, last_resp, saw_success
        last_resp = resp if isinstance(resp, dict) else {"ok": True}
        if done_chunk:
            saw_success = True
        pushed_total += len(done_chunk)
        try:
            n_rejected = int(last_resp.get("rejected") or 0)
        except (TypeError, ValueError):
            n_rejected = 0
        if not n_rejected or not done_chunk:
            return
        rejected_total += n_rejected
        reasons, complete = _rejected_index_map(last_resp, len(done_chunk))
        if not complete:
            logger.error(
                "ERP rejected %s punches but listed %s; dead-lettering the whole chunk so none are dropped",
                n_rejected,
                len(reasons),
            )
            _dead_letter(done_chunk, "server_rejected:incomplete_report")
            dead_lettered += len(done_chunk)
            return
        for idx, reason in sorted(reasons.items()):
            _dead_letter([done_chunk[idx]], f"server_rejected:{reason}")
            dead_lettered += 1
        logger.error("ERP rejected %s punches in this chunk (first reasons: %s)", n_rejected, sorted(set(reasons.values()))[:5])

    def _push_chunk(done_chunk: list[dict]):
        try:
            return push_to_erp(erp_url, device_token, _build_payload(done_chunk, pulled, pull_error)), None
        except urllib.error.HTTPError as exc:
            return None, exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return None, exc

    def _is_http_500(exc: BaseException | None) -> bool:
        return isinstance(exc, urllib.error.HTTPError) and exc.code == 500

    def _probe_500_halves(done_chunk: list[dict]) -> tuple[str, list[dict]]:
        """One split when nothing in this cycle has been accepted. Both halves failing with 500 is an outage, not poison."""
        mid = len(done_chunk) // 2
        left, right = done_chunk[:mid], done_chunk[mid:]
        left_resp, left_exc = _push_chunk(left)
        if left_exc is None:
            _take_success(left, left_resp)
            return "retry", right
        if not _is_http_500(left_exc):
            return "error", done_chunk
        right_resp, right_exc = _push_chunk(right)
        if right_exc is None:
            _take_success(right, right_resp)
            return "retry", left
        if _is_http_500(right_exc):
            return "outage", []
        return "error", done_chunk

    while pending:
        chunk = pending.popleft()
        try:
            resp, push_exc = _push_chunk(chunk)
            if push_exc is not None:
                raise push_exc
        except urllib.error.HTTPError as exc:
            kind = _classify_http(exc)
            if exc.code == 500 and chunk and not saw_success:
                if len(chunk) > 1:
                    status, follow = _probe_500_halves(chunk)
                    if status == "retry":
                        pending.appendleft(follow)
                        continue
                rest = [p for c in pending for p in c]
                remaining = chunk + rest
                error = "HTTP 500"
                logger.error(
                    "ERP returned HTTP 500 and no other punch in this cycle was accepted; %s punches stay queued (attempts not counted)",
                    len(remaining),
                )
                break
            if (kind == "poison" or exc.code == 500) and chunk:
                bisect_pushes += 1
                if len(chunk) == 1:
                    attempts = int(chunk[0].get("_attempts") or 0) + 1
                    chunk[0]["_attempts"] = attempts
                    attempts_changed = True
                    if kind == "poison" or attempts >= MAX_PUNCH_ATTEMPTS:
                        logger.error("ERP refused a single punch with HTTP %s (attempt %s); quarantining it", exc.code, attempts)
                        chunk[0].pop("_attempts", None)
                        _dead_letter(chunk, f"HTTP {exc.code}")
                        dead_lettered += 1
                        continue
                elif bisect_pushes <= MAX_BISECT_PUSHES:
                    mid = len(chunk) // 2
                    pending.appendleft(chunk[mid:])
                    pending.appendleft(chunk[:mid])
                    continue
            remaining = [p for c in [chunk, *pending] for p in c]
            error = f"HTTP {exc.code}" + (" (check device token / ERP URL; queue kept)" if kind == "fatal" else "")
            logger.error("ERP push stopped with HTTP %s (%s); %s punches stay queued", exc.code, kind, len(remaining))
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            remaining = [p for c in [chunk, *pending] for p in c]
            error = str(exc)
            break
        _take_success(chunk, resp)

    if attempts_changed or remaining != combined:
        save_queue(remaining)
    result: dict = {"ok": error is None, "pushed": pushed_total, "queued": len(remaining), "last_response": last_resp}
    if dead_lettered:
        result["dead_lettered"] = dead_lettered
    if rejected_total:
        result["rejected"] = rejected_total
    if error:
        result["error"] = error
    if pull_error:
        result["pull_error"] = pull_error
        if not error and not pushed_total:
            result["ok"] = False
            if not combined:
                result["error"] = pull_error
    backlog = dead_letter_count()
    if backlog:
        result["dead_letter_total"] = backlog
        logger.error("%s punches are waiting in %s; inspect and run --replay-dead-letter", backlog, DEAD_LETTER_FILE.name)
    return result


def _read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        return Path(args.token_file).read_text(encoding="utf-8").strip()
    return (args.token or os.environ.get("DEVICE_TOKEN") or "").strip()


def _read_comm_key(args: argparse.Namespace) -> int:
    if args.comm_key_file:
        return int(Path(args.comm_key_file).read_text(encoding="utf-8").strip() or 0)
    return int(args.comm_key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="StoryZenic Digital ZKTeco K40 LAN Sync Agent")
    parser.add_argument("--erp-url", default=os.environ.get("APP_BASE_URL", "http://localhost:5050"))
    parser.add_argument("--token", default=None, help="Device token (prefer DEVICE_TOKEN env or --token-file; argv is visible to other users)")
    parser.add_argument("--token-file", default=os.environ.get("DEVICE_TOKEN_FILE"))
    parser.add_argument("--ip", default=os.environ.get("DEVICE_IP", ""))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DEVICE_PORT", "4370")))
    parser.add_argument("--comm-key", type=int, default=int(os.environ.get("DEVICE_COMM_KEY", "0")))
    parser.add_argument("--comm-key-file", default=os.environ.get(ENV_COMM_KEY_FILE), help="File holding the comm key (preferred over --comm-key)")
    parser.add_argument("--transport", default=os.environ.get(ENV_TRANSPORT, "tcp"), choices=["tcp", "udp"])
    parser.add_argument("--replay-dead-letter", action="store_true", help="Move dead-lettered punches back into the queue and exit")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args(argv)

    if args.replay_dead_letter:
        print(json.dumps({"requeued": replay_dead_letter()}))
        return 0

    token = _read_token(args)
    if not token:
        parser.error("A device token is required: set DEVICE_TOKEN, DEVICE_TOKEN_FILE or pass --token-file")
    if not args.ip and not args.mock:
        parser.error("--ip (or DEVICE_IP) is required unless --mock is used")

    comm_key = _read_comm_key(args)
    backoff = 0
    while True:
        try:
            result = run_sync_cycle(args.erp_url, token, args.ip, args.port, args.transport, args.mock, comm_key)
            print(json.dumps(result))
            backoff = 0 if result.get("ok") else min(900, max(30, backoff * 2 or 30))
            if args.once:
                return 0 if result.get("ok") else 1
        except Exception:
            logger.exception("Sync cycle crashed")
            if args.once:
                return 2
            backoff = min(900, max(30, backoff * 2 or 30))
        time.sleep(max(args.interval, backoff))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [agent] %(levelname)s %(message)s")
    sys.exit(main())
