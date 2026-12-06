"""Shared utilities: UTC/Asia-Dhaka timezone conversion, money rounding, link validation."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import threading
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
UTC_TZ = timezone.utc


_SECRET_PATH_PATTERNS = (
    (re.compile(r"(/calendar/feed/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/sign/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/crm/email/track/[^/\s\"?]+/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/crm/email/unsubscribe/)[^/\s\"?]+"), r"\1<redacted>"),
)


def scrub_secret_path(value: str) -> str:
    """Redact bearer-style tokens embedded in URL paths before they reach application logs."""
    for pattern, repl in _SECRET_PATH_PATTERNS:
        value = pattern.sub(repl, value)
    return value


def utc_now() -> datetime:
    return datetime.now(UTC_TZ)


def to_dhaka(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC_TZ)
    return dt.astimezone(DHAKA_TZ)


def fmt_dhaka(dt: datetime | None, fmt: str = "%Y-%m-%d %I:%M %p") -> str:
    local_dt = to_dhaka(dt)
    if local_dt is None:
        return "—"
    return local_dt.strftime(fmt) + " BDT (UTC+6)"


def d2(value: Decimal | int | float | str | None) -> Decimal:
    if value is None or value == "":
        return Decimal("0.00")
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def d4(value: Decimal | int | float | str | None) -> Decimal:
    if value is None or value == "":
        return Decimal("1.0000")
    return Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


_BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa")
_DNS_LABEL_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)$")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
_REBINDING_SUFFIXES = ("nip.io", "sslip.io", "xip.io", "localtest.me", "lvh.me", "vcap.me", "localho.st", "traefik.me")
_RESOLVE_TIMEOUT_SEC = 2.0


def _host_is_public(host: str) -> bool:
    host = host.strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ip.is_global
    if len(host) > 253:
        return False
    labels = host.split(".")
    if len(labels) < 2 or not all(_DNS_LABEL_RE.match(label) for label in labels):
        return False
    # libc accepts 127.1, 0177.0.0.1 and 0x7f.0.0.1 as IPv4 addresses: a real TLD is never numeric or hex-numeric.
    if any(_NUMERIC_LABEL_RE.match(label) for label in labels[-2:]) or labels[-1].isdigit():
        return False
    return not _NUMERIC_LABEL_RE.match(labels[-1])


def is_rebinding_hostname(host: str) -> bool:
    """True for wildcard DNS names that answer with an address embedded in the label (nip.io and the like)."""
    name = (host or "").strip().lower().rstrip(".")
    if not name:
        return False
    return any(name == suffix or name.endswith("." + suffix) for suffix in _REBINDING_SUFFIXES)


def lookup_host_addresses(host: str) -> list[str] | None:
    """Resolve `host` to IP strings. None means the lookup failed or did not finish in time."""
    holder: dict[str, Any] = {"ips": None, "done": False}

    def work() -> None:
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            ips: list[str] = []
            for info in infos:
                addr = info[4][0]
                if addr not in ips:
                    ips.append(addr)
            holder["ips"] = ips
        except OSError:
            holder["ips"] = None
        finally:
            holder["done"] = True

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(_RESOLVE_TIMEOUT_SEC)
    if not holder["done"]:
        return None
    return holder["ips"]


def resolve_host_addresses(host: str) -> list[str] | None:
    """Indirection so tests can supply answers without calling the network."""
    return lookup_host_addresses(host)


def _addresses_are_global(ips: list[str]) -> bool:
    if not ips:
        return False
    for raw in ips:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def host_is_publicly_reachable(host: str) -> bool:
    """True when the host is a global literal, or a public name that does not resolve to a non-global address.

    A lookup that fails or times out is rejected: the name was not shown to be public.
    """
    name = (host or "").strip().lower().rstrip(".")
    if not name or not _host_is_public(name) or is_rebinding_hostname(name):
        return False
    try:
        ipaddress.ip_address(name)
    except ValueError:
        ips = resolve_host_addresses(name)
        if not ips or not _addresses_are_global(ips):
            return False
    return True


def is_valid_external_link(url: str, allowed_domains: Iterable[str] | None = None) -> bool:
    """Accept only https URLs whose host is public and does not resolve to a non-global address.

    When `allowed_domains` is given, the host must equal or be a subdomain of one entry.
    An empty list denies every host. None means no domain list (receipts), not "allow all names".
    """
    if not url or len(url) > 2048:
        return False
    cleaned = url.strip()
    if any(ord(c) < 32 or c in " \\" for c in cleaned):
        return False
    try:
        parsed = urlparse(cleaned)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.netloc or not host:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if not host_is_publicly_reachable(host):
        return False
    if allowed_domains is not None:
        host = host.lower().rstrip(".")
        domains = [str(d).strip().lower().lstrip(".") for d in allowed_domains if str(d).strip()]
        if not domains or not any(host == d or host.endswith("." + d) for d in domains):
            return False
    return True


def insecure_dev_allowed() -> bool:
    """True only for explicit local development (ALLOW_INSECURE_DEV=1 and not FLASK_ENV=production)."""
    env_mode = (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower()
    allow = os.environ.get("ALLOW_INSECURE_DEV", "0").strip().lower() in ("1", "true", "yes")
    return allow and env_mode != "production"


def get_json_object() -> dict[str, Any]:
    """Return the JSON request body as a dict ({} when absent/invalid); abort 400 for non-object JSON."""
    from flask import abort, request

    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        abort(400, description="JSON object body required")
    return data


def today_dhaka() -> date:
    return utc_now().astimezone(DHAKA_TZ).date()
