"""Standalone LAN Sync Agent for ZKTeco K40 with incremental watermark, chunked push & atomic offline queue."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request

from sync_agent.mock_k40 import generate_mock_punches
from sync_agent.zk_pull import pull_punches_from_k40

BASE_DIR = Path(__file__).resolve().parent
QUEUE_FILE = BASE_DIR / "queue.json"
STATE_FILE = BASE_DIR / "sync_state.json"
MAX_CHUNK_SIZE = 500


def _atomic_write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_queue() -> list[dict]:
    if not QUEUE_FILE.exists():
        return []
    try:
        data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_queue(items: list[dict]) -> None:
    _atomic_write_json(QUEUE_FILE, items)


def load_since_utc() -> datetime | None:
    if not STATE_FILE.exists():
        return None
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("last_since_utc")
        return datetime.fromisoformat(raw) if raw else None
    except Exception:
        return None


def save_since_utc(dt: datetime) -> None:
    _atomic_write_json(STATE_FILE, {"last_since_utc": dt.astimezone(timezone.utc).isoformat()})


def push_to_erp(erp_url: str, device_token: str, payload: dict) -> dict:
    from urllib.parse import urlparse
    parsed = urlparse(erp_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported ERP URL scheme: {parsed.scheme or 'none'}")
    endpoint = erp_url.rstrip("/") + "/api/v1/attendance/push"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Device-Token": device_token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # nosec B310 - scheme validated above
        return json.loads(resp.read().decode("utf-8"))


def run_sync_cycle(
    erp_url: str,
    device_token: str,
    device_ip: str = "192.168.1.201",
    port: int = 4370,
    transport: str = "tcp",
    mock: bool = False,
) -> dict:
    since_utc = load_since_utc()
    if mock:
        pulled = {"punches": generate_mock_punches(), "clock_drift_seconds": 0, "record_count": 6}
    else:
        pulled = pull_punches_from_k40(device_ip, port=port, transport=transport, since_utc=since_utc)

    queue = load_queue()
    combined = queue + (pulled.get("punches") or [])
    if not combined:
        return {"ok": True, "pushed": 0, "queued": 0}

    pushed_total = 0
    remaining: list[dict] = []
    last_resp: dict = {"ok": True}

    for idx in range(0, len(combined), MAX_CHUNK_SIZE):
        chunk = combined[idx : idx + MAX_CHUNK_SIZE]
        payload = {
            "punches": chunk,
            "clock_drift_seconds": pulled.get("clock_drift_seconds", 0),
            "record_count": pulled.get("record_count"),
        }
        try:
            last_resp = push_to_erp(erp_url, device_token, payload)
            pushed_total += len(chunk)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            remaining = combined[idx:]
            save_queue(remaining)
            return {"ok": False, "pushed": pushed_total, "queued": len(remaining), "error": str(exc)}

    save_queue([])
    from zoneinfo import ZoneInfo

    device_tz_name = os.environ.get("DEVICE_TIMEZONE", "Asia/Dhaka")
    try:
        device_tz = ZoneInfo(device_tz_name)
    except Exception:
        device_tz = timezone.utc

    max_ts: datetime | None = None
    for p in combined:
        raw_utc = p.get("punch_time_utc")
        raw_local = p.get("punch_time_local") or p.get("punch_time")
        parsed: datetime | None = None
        if raw_utc:
            try:
                parsed = datetime.fromisoformat(str(raw_utc))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                else:
                    parsed = parsed.astimezone(timezone.utc)
            except ValueError:
                parsed = None
        elif raw_local:
            try:
                parsed = datetime.fromisoformat(str(raw_local))
                if parsed.tzinfo is None:
                    # K40 punch_time_local is in device local time (Asia/Dhaka), NOT UTC (SZ-057)
                    parsed = parsed.replace(tzinfo=device_tz).astimezone(timezone.utc)
                else:
                    parsed = parsed.astimezone(timezone.utc)
            except ValueError:
                parsed = None
        if parsed is not None and (max_ts is None or parsed > max_ts):
            max_ts = parsed
    save_since_utc(max_ts or datetime.now(timezone.utc))
    return {"ok": True, "pushed": pushed_total, "queued": 0, "last_response": last_resp}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="StoryZenic Digital ZKTeco K40 LAN Sync Agent")
    parser.add_argument("--erp-url", default=os.environ.get("APP_BASE_URL", "http://localhost:5050"))
    parser.add_argument("--token", default=os.environ.get("DEVICE_TOKEN", "dev-k40-token-2026"))
    parser.add_argument("--ip", default="192.168.1.201")
    parser.add_argument("--port", type=int, default=4370)
    parser.add_argument("--transport", default="tcp", choices=["tcp", "udp"])
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()

    while True:
        result = run_sync_cycle(args.erp_url, args.token, args.ip, args.port, args.transport, args.mock)
        print(json.dumps(result))
        if args.once:
            break
        time.sleep(args.interval)
