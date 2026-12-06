"""Reusable ZKTeco K40 pyzk pull module (read-only; never clears device logs automatically).

Residual risk (accepted): the K40 binary protocol is plaintext on the LAN and its comm key is a short integer that is
only scrambled in the handshake. Keep terminals and the sync agent on an isolated VLAN, prefer the LAN agent
(HTTPS to the ERP) over direct pulls from the web/worker processes across routed networks, and restrict targets with
ZK_ALLOWED_NETWORKS / ZK_ALLOWED_PORTS.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
import logging
import os
import re
import socket
import threading
from typing import Any
from zoneinfo import ZoneInfo

from zk import ZK

logger = logging.getLogger("storyzenic.zk_pull")

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_TRUTHY = ("1", "true", "yes")


_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*$", re.IGNORECASE)
DNS_TIMEOUT_SECONDS = 3.0
DEFAULT_ALLOWED_PORTS = "4370"
ENV_ALLOWED_PORTS = "ZK_ALLOWED_PORTS"
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")


def _check_ip(ip: ipaddress._BaseAddress, allow_loopback: bool) -> ipaddress._BaseAddress:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved or (ip.version == 4 and ip in _THIS_NETWORK):
        raise ValueError("Device address is not allowed (unspecified, multicast, link-local or reserved)")
    if ip.is_loopback and not allow_loopback:
        raise ValueError("Loopback device addresses are not allowed")
    _enforce_allowed_networks(ip)
    return ip


def _resolve_all(host: str, timeout: float = DNS_TIMEOUT_SECONDS) -> list[str]:
    result: dict[str, Any] = {}

    def _run() -> None:
        try:
            result["infos"] = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            result["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise ValueError("Device hostname resolution timed out")
    if "error" in result:
        raise ValueError("Device hostname could not be resolved")
    return sorted({str(info[4][0]).split("%", 1)[0] for info in result.get("infos") or []})


def validate_device_host(value: str, *, allow_loopback: bool | None = None, resolve: bool = False) -> str:
    """Return a normalized device host or raise ValueError.

    Blocks shell metacharacters, numeric/alternate IPv4 spellings of blocked ranges (127.1, 2130706433, 0x7f.1),
    metadata, multicast, loopback and link-local targets. With `resolve=True` a hostname that resolves has EVERY address
    checked against the same rules (an unresolvable name is accepted here and re-checked at connect time).
    """
    host = (value or "").strip()
    if not host or len(host) > 253:
        raise ValueError("Device host is required (IPv4/IPv6 address or hostname)")
    if allow_loopback is None:
        allow_loopback = os.environ.get("ZK_ALLOW_LOOPBACK", "0").strip().lower() in _TRUTHY
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is None and _NUMERIC_HOST_RE.fullmatch(host):
        try:
            ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
        except (OSError, ValueError):
            raise ValueError("Device host must be a valid IP address or hostname") from None
    if ip is not None:
        return str(_check_ip(ip, allow_loopback))
    if not _HOSTNAME_RE.fullmatch(host):
        raise ValueError("Device host must be a valid IP address or hostname")
    if host.lower().rstrip(".") in ("localhost", "metadata.google.internal") and not allow_loopback:
        raise ValueError("Loopback device hostnames are not allowed")
    if resolve:
        try:
            addresses = _resolve_all(host)
        except ValueError:
            return host
        for addr in addresses:
            _check_ip(ipaddress.ip_address(addr), allow_loopback)
    return host


def resolve_device_host(value: str, *, allow_loopback: bool | None = None) -> str:
    """Connect-time validation: return one vetted IP literal to pin (every resolved address must pass; failure is fatal)."""
    host = validate_device_host(value, allow_loopback=allow_loopback)
    try:
        return str(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        pass
    if allow_loopback is None:
        allow_loopback = os.environ.get("ZK_ALLOW_LOOPBACK", "0").strip().lower() in _TRUTHY
    addresses = _resolve_all(host)
    if not addresses:
        raise ValueError("Device hostname resolved to no addresses")
    vetted = [str(_check_ip(ipaddress.ip_address(a), allow_loopback)) for a in addresses]
    return vetted[0]


def _allowed_ports() -> set[int] | None:
    raw = os.environ.get(ENV_ALLOWED_PORTS, DEFAULT_ALLOWED_PORTS).strip()
    if raw == "*":
        return None
    ports: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo, hi = (int(x) for x in part.split("-", 1))
                ports.update(range(lo, hi + 1))
            else:
                ports.add(int(part))
        except ValueError:
            logger.warning("Ignoring invalid ZK_ALLOWED_PORTS entry %r", part)
    return ports or {4370}


def validate_device_port(port: int) -> int:
    """Restrict device ports (default 4370 only; ZK_ALLOWED_PORTS=4370,5000-5010 or * to widen)."""
    allowed = _allowed_ports()
    if allowed is not None and int(port) not in allowed:
        raise ValueError(
            f"Device port {int(port)} is not allowed. Set ZK_ALLOWED_PORTS to include it "
            f"(default {DEFAULT_ALLOWED_PORTS}; use * to allow any port)"
        )
    return int(port)


def _enforce_allowed_networks(ip: ipaddress._BaseAddress) -> None:
    raw = os.environ.get("ZK_ALLOWED_NETWORKS", "").strip()
    if not raw:
        return
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if ip in ipaddress.ip_network(part, strict=False):
                return
        except ValueError:
            logger.warning("Ignoring invalid ZK_ALLOWED_NETWORKS entry %r", part)
    raise ValueError("Device address is outside ZK_ALLOWED_NETWORKS")


def _connect(ip: str, port: int, comm_key: int, transport: str, timeout: int):
    host = resolve_device_host(ip)
    port = validate_device_port(port)
    zk = ZK(host, port=int(port), timeout=timeout, password=int(comm_key or 0), force_udp=(transport.lower() == "udp"), ommit_ping=True)
    return zk.connect()


def _safe_disconnect(conn: Any) -> None:
    try:
        conn.disconnect()
    except Exception:
        logger.warning("K40 disconnect failed", exc_info=True)


def probe_k40_device(
    ip: str,
    port: int = 4370,
    comm_key: int = 0,
    transport: str = "tcp",
    timeout: int = 6,
    device_timezone: str = "Asia/Dhaka",
) -> dict[str, Any]:
    """Read ZKTeco K40 hardware status, serial number, firmware, capacities, and clock drift."""
    dev_tz = ZoneInfo(device_timezone or "Asia/Dhaka")
    conn = _connect(ip, port, comm_key, transport, timeout)
    try:
        conn.read_sizes()
        dev_time = conn.get_time()
        now_local = datetime.now(dev_tz).replace(tzinfo=None)
        drift_sec = int((dev_time - now_local).total_seconds()) if dev_time else 0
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
        _safe_disconnect(conn)


def pull_punches_from_k40(
    ip: str,
    port: int = 4370,
    comm_key: int = 0,
    transport: str = "tcp",
    since_utc: datetime | None = None,
    device_timezone: str = "Asia/Dhaka",
    include_users: bool = False,
    lock_device: bool = False,
    max_users: int = 5000,
) -> dict[str, Any]:
    """Connect to a ZKTeco K40 over TCP or UDP, read clock drift and punches at or after since_utc.

    The filter is strict (`<`) so punches sharing the watermark second are never skipped; the ERP de-duplicates.
    If the device clock is behind the watermark (RTC reset) the watermark is ignored for this pull.
    """
    dev_tz = ZoneInfo(device_timezone or "Asia/Dhaka")
    conn = _connect(ip, port, comm_key, transport, 10)
    device_locked = False
    try:
        if lock_device:
            conn.disable_device()
            device_locked = True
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
            logger.warning("K40 serial/firmware read failed", exc_info=True)

        watermark_reset = False
        if since_utc is not None and dev_time_local is not None:
            dev_time_utc = dev_time_local.replace(tzinfo=dev_tz).astimezone(timezone.utc)
            if dev_time_utc < since_utc:
                logger.warning("K40 clock (%s) is behind watermark (%s); ignoring watermark for this pull", dev_time_utc, since_utc)
                since_utc = None
                watermark_reset = True

        users_meta: list[dict[str, Any]] = []
        if include_users:
            for u in (conn.get_users() or [])[:max_users]:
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
            ts_utc = ts_local.astimezone(timezone.utc)
            if since_utc and ts_utc < since_utc:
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
            "watermark_reset": watermark_reset,
        }
    finally:
        if device_locked:
            try:
                conn.enable_device()
            except Exception:
                logger.error("Failed to re-enable K40 device after locked pull", exc_info=True)
        _safe_disconnect(conn)


def overlap_start(watermark: datetime | None, overlap_minutes: int = 60) -> datetime | None:
    """Return the pull start (watermark minus a safety overlap) for incremental reads."""
    if watermark is None:
        return None
    return watermark - timedelta(minutes=max(0, overlap_minutes))
