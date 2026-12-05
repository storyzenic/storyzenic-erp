"""Shared utilities: UTC/Asia-Dhaka timezone conversion, money rounding, link validation."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
UTC_TZ = timezone.utc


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


def is_valid_external_link(url: str) -> bool:
    if not url or len(url) > 2048:
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def today_dhaka() -> date:
    return utc_now().astimezone(DHAKA_TZ).date()
