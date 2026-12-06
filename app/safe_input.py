"""Ingress validation helpers shared by CRM, website, MCP, production and integration endpoints."""
from __future__ import annotations

import csv
import ipaddress
import logging
import re
from decimal import Decimal, InvalidOperation
from email.utils import parseaddr
from typing import Any
from urllib.parse import urlsplit

from flask import current_app, has_app_context, jsonify, request
from psycopg import errors as pg_errors

logger = logging.getLogger("storyzenic.safe_input")

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_URL_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f\\]")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_DOMAIN_RE = re.compile(r"^(?!-)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

MAX_URL_LEN = 500
MAX_EMAIL_LEN = 254
SHORT_TEXT_MAX = 200
LONG_TEXT_MAX = 2000


class ValidationError(ValueError):
    """Raised for malformed client input; mapped to HTTP 400 by the blueprint handlers."""


def strip_control(value: Any, max_len: int | None = None, keep_newlines: bool = False) -> str:
    text = "" if value is None else str(value)
    if keep_newlines:
        text = _CONTROL_RE.sub("", text)
    else:
        text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = text.strip()
    return text[:max_len] if max_len is not None else text


def clean_text(value: Any, max_len: int = LONG_TEXT_MAX, keep_newlines: bool = True) -> str:
    """Coerce JSON scalars to a bounded, control-character-free string; reject containers."""
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        raise ValidationError("Expected a text value")
    return strip_control(value, max_len, keep_newlines=keep_newlines)


def sql_identifier(value: Any) -> str:
    """Return ``value`` when it is a plain SQL identifier (table alias); raise ValueError otherwise."""
    if not isinstance(value, str) or not _SQL_IDENT_RE.match(value):
        raise ValueError(f"Invalid SQL identifier: {value!r}")
    return value


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def json_body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def bounded_int(value: Any, lo: int, hi: int, default: int | None = None) -> int:
    if value is None or value == "":
        if default is None:
            raise ValidationError("Integer value required")
        return default
    if isinstance(value, bool):
        raise ValidationError("Integer value required")
    try:
        iv = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("Integer value required") from exc
    if iv < lo or iv > hi:
        raise ValidationError(f"Integer must be between {lo} and {hi}")
    return iv


def ascii_digits(value: Any) -> bool:
    text = str(value)
    return bool(text) and text.isascii() and text.isdigit()


def bounded_decimal(value: Any, lo: Decimal, hi: Decimal, default: Decimal | None = None) -> Decimal:
    if value is None or value == "":
        if default is None:
            raise ValidationError("Numeric value required")
        return default
    if isinstance(value, bool):
        raise ValidationError("Numeric value required")
    try:
        dv = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError("Numeric value required") from exc
    if not dv.is_finite() or dv < lo or dv > hi:
        raise ValidationError(f"Number must be between {lo} and {hi}")
    return dv.quantize(Decimal("0.01"))


def safe_http_url(value: Any, max_len: int = MAX_URL_LEN) -> str:
    """Return a clean absolute http(s) URL, or '' when the value is not a safe link."""
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not url or len(url) > max_len or _URL_FORBIDDEN_RE.search(url):
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for out-of-range ports
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not host or parts.username or parts.password:
        return ""
    from app.utils import host_is_publicly_reachable

    if not host_is_publicly_reachable(host):
        return ""
    return url


def validate_asset_link(value: Any, max_len: int = 2048) -> str:
    """Return a delivery/asset link that is https-only, credential-free, publicly reachable and allow-listed.

    Allowed hosts come from ``production.allowed_link_domains``. An empty list denies every host.
    """
    from app.settings_engine import get_setting
    from app.utils import is_valid_external_link

    url = safe_http_url(value, max_len=max_len)
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or parts.port not in (None, 443):
        return ""
    allowed = get_setting("production", "allowed_link_domains", [])
    if not isinstance(allowed, list):
        allowed = []
    if not is_valid_external_link(url, allowed):
        return ""
    return url


def clean_email(value: Any) -> str | None:
    """Return a normalised single e-mail address, '' for blank input, or None when invalid."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    email = value.strip()
    if not email:
        return ""
    if len(email) > MAX_EMAIL_LEN or re.search(r"[\s,;<>()\[\]\\\":\x00-\x1f\x7f]", email):
        return None
    if not _EMAIL_RE.match(email):
        return None
    _, addr = parseaddr(email)
    if addr != email:
        return None
    local, _, domain = email.rpartition("@")
    return f"{local}@{domain.lower()}"


def is_valid_domain(value: str) -> bool:
    return bool(_DOMAIN_RE.match((value or "").strip().lower())) and len((value or "").strip()) <= 253


def client_ip_bucket(raw_ip: str | None = None) -> str:
    """Normalise client IPs for throttling; IPv6 addresses collapse to their /64."""
    ip = (raw_ip if raw_ip is not None else (request.remote_addr if request else "")) or "unknown"
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return ip[:64]
    if addr.version == 6:
        mapped = addr.ipv4_mapped
        if mapped is not None:
            return str(mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address) + "/64"
    return str(addr)


def ip_limits_disabled() -> bool:
    return bool(has_app_context() and current_app.config.get("DISABLE_IP_RATE_LIMIT"))


def bad_request_response(exc: BaseException):
    logger.warning("Rejected malformed input on %s %s: %s", request.method, request.path, exc.__class__.__name__)
    msg = str(exc) if isinstance(exc, ValidationError) else "Invalid request payload."
    return jsonify({"error": msg}), 400


def db_data_error_response(exc: BaseException):
    from app.db import get_conn

    try:
        get_conn().rollback()
    except Exception:  # noqa: BLE001 - rollback best effort on a possibly closed connection
        logger.warning("Rollback after DataError failed", exc_info=True)
    return jsonify({"error": "Invalid numeric, date, identifier, or foreign-key reference."}), 400


def db_integrity_error_response(exc: BaseException):
    from app.db import get_conn

    try:
        get_conn().rollback()
    except Exception:  # noqa: BLE001 - rollback best effort on a possibly closed connection
        logger.warning("Rollback after IntegrityError failed", exc_info=True)
    logger.warning("Integrity violation on %s %s: %s", request.method, request.path, exc.__class__.__name__)
    return jsonify({"error": "Request conflicts with existing data or references a record that does not exist."}), 409


def register_input_error_handlers(bp) -> None:
    """Map malformed-input exceptions on a blueprint to HTTP 400/409 instead of 500 (D-29, R-D-15)."""
    for exc_cls in (ValueError, TypeError, KeyError, ArithmeticError, csv.Error):
        bp.register_error_handler(exc_cls, bad_request_response)
    bp.register_error_handler(pg_errors.DataError, db_data_error_response)
    bp.register_error_handler(pg_errors.IntegrityError, db_integrity_error_response)
