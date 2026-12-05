"""Reusable ZKTeco K40 pyzk pull module (read-only; never clears device logs automatically)."""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from zk import ZK


def probe_k40_device(
    ip: str,
    port: int = 4370,
    comm_key: int = 0,
    transport: str = "tcp",
    timeout: int = 6,
) -> dict[str, Any]:
    """Read ZKTeco K40 hardware status, serial number, firmware, capacities, and clock drift."""
    zk = ZK(ip, port=port, timeout=timeout, password=comm_key, force_udp=(transport.lower() == "udp"), ommit_ping=False)
    conn = zk.connect()
    try:
        conn.read_sizes()
        dev_time = conn.get_time()
        now_dhaka = datetime.now(ZoneInfo("Asia/Dhaka")).replace(tzinfo=None)
        drift_sec = int((dev_time - now_dhaka).total_seconds()) if dev_time else 0
        return {
            "online": True,
            "ip": ip,
            "port": port,
            "device_name": (conn.get_device_name() or "ZKTeco K40").strip(),
            "serial_number": (conn.get_serialnumber() or "").strip(),
            "firmware_version": (conn.get_firmware_version() or "").strip(),
            "users_count": int(getattr(conn, "users", 0) or 0),
            "fingers_count": int(getattr(conn, "fingers", 0) or 0),
            "records_count": int(getattr(conn, "records", 0) or 0),
            "device_time": dev_time.isoformat(timespec="seconds") if dev_time else "",
            "clock_drift_seconds": drift_sec,
        }
    finally:
        try:
            conn.disconnect()
        except Exception:
            pass


def pull_punches_from_k40(
    ip: str,
    port: int = 4370,
    comm_key: int = 0,
    transport: str = "tcp",
    since_utc: datetime | None = None,
    device_timezone: str = "Asia/Dhaka",
    include_users: bool = False,
) -> dict[str, Any]:
    """Connect to a ZKTeco K40 over TCP or UDP, read clock drift and punches newer than since_utc."""
    dev_tz = ZoneInfo(device_timezone)
    zk = ZK(ip, port=port, timeout=10, password=comm_key, force_udp=(transport.lower() == "udp"), ommit_ping=False)
    conn = zk.connect()
    try:
        conn.disable_device()
        conn.read_sizes()
        dev_time_local = conn.get_time()
        now_local = datetime.now(dev_tz).replace(tzinfo=None)
        clock_drift_seconds = int((dev_time_local - now_local).total_seconds()) if dev_time_local else 0
        serial_number = ""
        firmware_version = ""
        try:
            serial_number = (conn.get_serialnumber() or "").strip()
            firmware_version = (conn.get_firmware_version() or "").strip()
        except Exception:
            pass

        users_meta: list[dict[str, Any]] = []
        if include_users:
            for u in (conn.get_users() or []):
                badge = str(getattr(u, "user_id", "") or "").strip()
                if badge:
                    users_meta.append({
                        "device_user_id": badge,
                        "name": (getattr(u, "name", "") or f"User {badge}").strip(),
                        "uid": int(getattr(u, "uid", 0) or 0),
                    })

        logs = conn.get_attendance() or []
        total_records = len(logs)
        punches = []
        for att in logs:
            if not getattr(att, "timestamp", None):
                continue
            ts_local = att.timestamp.replace(tzinfo=dev_tz)
            ts_utc = ts_local.astimezone(ZoneInfo("UTC"))
            if since_utc and ts_utc <= since_utc:
                continue
            punches.append(
                {
                    "device_user_id": str(att.user_id),
                    "punch_time_local": att.timestamp.isoformat(),
                    "raw_status": int(getattr(att, "status", 0) or 0),
                    "source": "zk_k40",
                }
            )
        return {
            "punches": punches,
            "users": users_meta,
            "record_count": total_records,
            "clock_drift_seconds": clock_drift_seconds,
            "device_time": dev_time_local.isoformat(timespec="seconds") if dev_time_local else "",
            "serial_number": serial_number,
            "firmware_version": firmware_version,
        }
    finally:
        try:
            conn.enable_device()
        except Exception:
            pass
        conn.disconnect()
