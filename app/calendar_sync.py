"""External Calendar Sync Engine: Google Calendar, ClickUp Tasks, Outlook 365, Calendly, and ICS Feeds."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import time as time_module
from typing import Any, Mapping
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context
from psycopg.types.json import Jsonb

from app.adapters import get_connection_raw, record_integration_event, refresh_connection_now, safe_http_request
from app.audit import log_audit, push_notification
from app.crypto_vault import decrypt_credentials, encrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.utils import DHAKA_TZ, utc_now

logger = logging.getLogger("storyzenic.calendar_sync")

PROVIDER_COLORS = {
    "google_calendar": "#4285f4",
    "clickup": "#7b68ee",
    "outlook_365": "#0078d4",
    "calendly": "#006bff",
    "apple_ical": "#94a3b8",
    "notion": "#e2e8f0",
    "custom_ics": "#38bdf8",
}

MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_EVENTS_PER_SYNC = 5000
MAX_PAGES = 10
RRULE_WINDOW_PAST_DAYS = 30
RRULE_WINDOW_FUTURE_DAYS = 365
MAX_INSTANCES_PER_RULE = 500
FEED_SYNC_INTERVAL_MINUTES = 30
FEED_MAX_BACKOFF_MINUTES = 24 * 60

WINDOWS_TZ_MAP = {
    "pacific standard time": "America/Los_Angeles",
    "mountain standard time": "America/Denver",
    "central standard time": "America/Chicago",
    "eastern standard time": "America/New_York",
    "gmt standard time": "Europe/London",
    "greenwich standard time": "Atlantic/Reykjavik",
    "w. europe standard time": "Europe/Berlin",
    "central europe standard time": "Europe/Budapest",
    "romance standard time": "Europe/Paris",
    "e. europe standard time": "Europe/Chisinau",
    "india standard time": "Asia/Kolkata",
    "bangladesh standard time": "Asia/Dhaka",
    "singapore standard time": "Asia/Singapore",
    "china standard time": "Asia/Shanghai",
    "tokyo standard time": "Asia/Tokyo",
    "arabian standard time": "Asia/Dubai",
    "aus eastern standard time": "Australia/Sydney",
    "utc": "UTC",
}

_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def safe_external_url(value: Any) -> str:
    """Return the URL only for http(s) with a host; anything else (javascript:, data:, ...) becomes ''."""
    raw = str(value or "").strip()
    if not raw or any(ord(c) < 32 for c in raw):
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return raw[:500]
    return ""


_ICS_ESCAPE_RE = re.compile(r"\\([nN,;\\])")


def _ics_unescape(val: str) -> str:
    return _ICS_ESCAPE_RE.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), val).strip()


def _resolve_tz(tzid: str) -> ZoneInfo | None:
    name = (tzid or "").strip().strip('"').strip()
    if not name:
        return None
    mapped = WINDOWS_TZ_MAP.get(name.lower())
    try:
        return ZoneInfo(mapped or name)
    except Exception:
        return None


def _parse_ics_dt_full(raw_val: str, params_str: str, default_tz: Any = None) -> tuple[datetime | None, bool, Any]:
    """Return (UTC datetime, is_all_day, tz used for wall-clock expansion). Years outside 1970-2100 are unparsable."""
    val = (raw_val or "").strip()
    if not val:
        return None, False, None
    fallback_tz = default_tz or DHAKA_TZ
    is_date_only = "VALUE=DATE" in params_str.upper() and "DATE-TIME" not in params_str.upper() or (len(val) == 8 and val.isdigit())
    if is_date_only:
        try:
            d = date.fromisoformat(f"{val[:4]}-{val[4:6]}-{val[6:8]}")
        except (ValueError, OverflowError):
            return None, True, fallback_tz
        if d.year < 1970 or d.year > 2100:
            return None, True, fallback_tz
        try:
            return datetime.combine(d, time(0, 0), tzinfo=fallback_tz).astimezone(timezone.utc), True, fallback_tz
        except (ValueError, OverflowError, OSError):
            return None, True, fallback_tz

    tz: Any = fallback_tz
    m_tz = re.search(r"TZID=([^:;]+)", params_str, re.IGNORECASE)
    if m_tz:
        resolved = _resolve_tz(m_tz.group(1))
        if resolved is None:
            logger.warning("Unknown ICS TZID %r; treating as studio local time", m_tz.group(1))
        else:
            tz = resolved
    if val.endswith("Z"):
        tz = timezone.utc
        val = val[:-1]
    clean = re.sub(r"[^0-9T]", "", val)
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            dt = datetime.strptime(clean, fmt)
        except (ValueError, OverflowError):
            continue
        if dt.year < 1970 or dt.year > 2100:
            return None, False, None
        try:
            return dt.replace(tzinfo=tz).astimezone(timezone.utc), False, tz
        except (ValueError, OverflowError, OSError):
            return None, False, None
    return None, False, None


def _parse_ics_dt(raw_val: str, params_str: str) -> tuple[datetime | None, bool]:
    dt, all_day, _ = _parse_ics_dt_full(raw_val, params_str)
    return dt, all_day


_DURATION_RE = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _parse_duration(val: str) -> timedelta | None:
    m = _DURATION_RE.match((val or "").strip().upper())
    if not m:
        return None
    w, d, h, mi, s = (int(x or 0) for x in m.groups())
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _parse_rrule(val: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (val or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().upper()] = v.strip()
    return out


def _add_months(year: int, month0: int, delta: int) -> tuple[int, int]:
    total = year * 12 + month0 + delta
    return total // 12, total % 12


_FREQ_STEPS = {
    "HOURLY": timedelta(hours=1),
    "MINUTELY": timedelta(minutes=1),
    "SECONDLY": timedelta(seconds=1),
}
_UNSUPPORTED_RRULE_PARTS = ("BYWEEKNO", "BYYEARDAY", "BYHOUR", "BYMINUTE", "BYSECOND", "RSCALE", "SKIP")
RRULE_MAX_ITERATIONS = 4000
RRULE_TOTAL_ITERATION_BUDGET = 200_000
RRULE_MAX_INTERVAL = 10_000
RRULE_MAX_COUNT = 10_000
MAX_VEVENTS_PER_FEED = 5000
ICS_PARSE_BUDGET_SECONDS = 20.0


def rrule_support_note(rule: dict[str, str]) -> str:
    """Non-empty when the rule uses parts this expander does not honour (the instances shown are then approximate)."""
    freq = rule.get("FREQ", "").upper()
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY", *_FREQ_STEPS):
        return f"FREQ={freq or '?'} is not supported"
    unsupported = [p for p in _UNSUPPORTED_RRULE_PARTS if p in rule]
    if unsupported:
        return "unsupported rule parts: " + ", ".join(unsupported)
    return ""


def _parse_byday(raw: str) -> list[tuple[int | None, int]]:
    out: list[tuple[int | None, int]] = []
    for token in (raw or "").split(","):
        token = token.strip().upper()
        if token[-2:] not in _WEEKDAYS:
            continue
        prefix = token[:-2]
        try:
            ordinal = int(prefix) if prefix else None
        except ValueError:
            continue
        out.append((ordinal, _WEEKDAYS[token[-2:]]))
    return out


def _parse_int_list(raw: str, lo: int, hi: int) -> list[int]:
    out: list[int] = []
    for x in (raw or "").split(","):
        x = x.strip()
        try:
            n = int(x)
        except ValueError:
            continue
        if n != 0 and lo <= n <= hi:
            out.append(n)
    return out


def _month_days(year: int, month: int, byday: list[tuple[int | None, int]], bymonthday: list[int], default_day: int) -> list[int]:
    """Day numbers in the month selected by BYDAY (with optional ordinals) and/or BYMONTHDAY (negatives count from the end)."""
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    by_md = {d if d > 0 else last + 1 + d for d in bymonthday if 1 <= (d if d > 0 else last + 1 + d) <= last}
    by_wd: set[int] = set()
    if byday:
        weekday_days = {wd: [d for d in range(1, last + 1) if date(year, month, d).weekday() == wd] for _, wd in byday}
        for ordinal, wd in byday:
            days = weekday_days[wd]
            if ordinal is None:
                by_wd.update(days)
            elif 0 < ordinal <= len(days):
                by_wd.add(days[ordinal - 1])
            elif ordinal < 0 and -ordinal <= len(days):
                by_wd.add(days[ordinal])
    if byday and bymonthday:
        return sorted(by_wd & by_md)
    if byday:
        return sorted(by_wd)
    if bymonthday:
        return sorted(by_md)
    return [default_day] if default_day <= last else []


def _apply_setpos(days: list, setpos: list[int]) -> list:
    if not setpos:
        return days
    picked = []
    for pos in setpos:
        idx = pos - 1 if pos > 0 else pos
        if -len(days) <= idx < len(days):
            picked.append(days[idx])
    return sorted(set(picked))


def _expand_rrule(
    start_utc: datetime,
    tz: Any,
    rule: dict[str, str],
    win_start: datetime,
    win_end: datetime,
    duration: timedelta,
    budget: list[int] | None = None,
    flags: dict | None = None,
) -> list[datetime]:
    """Expand a bounded RFC 5545 RRULE subset (all FREQ values, INTERVAL, COUNT, UNTIL, BYDAY with ordinals, BYMONTHDAY incl. negatives,
    BYMONTH, BYSETPOS). Simple rules jump to the window; a COUNT rule with BY* filters iterates from DTSTART and is flagged if the cap is hit."""
    freq = rule.get("FREQ", "").upper()
    if rrule_support_note(rule) and freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY", *_FREQ_STEPS):
        return [start_utc]
    try:
        interval = int(rule.get("INTERVAL", "1"))
        count = int(rule["COUNT"]) if rule.get("COUNT") else None
    except (ValueError, OverflowError):
        return [start_utc]
    if interval > RRULE_MAX_INTERVAL or (count is not None and count > RRULE_MAX_COUNT):
        if flags is not None:
            flags["truncated"] = True
            flags["cap_hit"] = True
    interval = max(1, min(RRULE_MAX_INTERVAL, interval))
    if count is not None:
        if count < 1:
            return []
        count = min(RRULE_MAX_COUNT, count)
    until: datetime | None = None
    raw_until = (rule.get("UNTIL") or "").strip()
    if raw_until:
        if len(raw_until) == 8 and raw_until.isdigit():
            try:
                d_until = date.fromisoformat(f"{raw_until[:4]}-{raw_until[4:6]}-{raw_until[6:8]}")
                if 1970 <= d_until.year <= 2100:
                    until = datetime.combine(d_until, time(23, 59, 59), tzinfo=tz).astimezone(timezone.utc)
            except (ValueError, OverflowError, OSError):
                until = None
        else:
            until, _, _ = _parse_ics_dt_full(raw_until, "", tz)
    local_start = start_utc.astimezone(tz).replace(tzinfo=None)
    byday = _parse_byday(rule.get("BYDAY", ""))
    bymonthday = _parse_int_list(rule.get("BYMONTHDAY", ""), -31, 31)
    bymonth = set(_parse_int_list(rule.get("BYMONTH", ""), 1, 12))
    setpos = _parse_int_list(rule.get("BYSETPOS", ""), -366, 366)
    weekdays_only = {wd for _, wd in byday}

    out: list[datetime] = []
    produced = 0
    steps = 0
    win_start_local = win_start.astimezone(tz).replace(tzinfo=None) - duration - timedelta(days=1)
    win_end_local = win_end.astimezone(tz).replace(tzinfo=None) + timedelta(days=1)

    def emit(naive: datetime) -> bool:
        nonlocal produced
        if naive < local_start:
            return True
        cand = naive.replace(tzinfo=tz).astimezone(timezone.utc)
        if until is not None and cand > until:
            return False
        if count is not None and produced >= count:
            return False
        produced += 1
        if cand > win_end:
            return False
        if cand + duration >= win_start and len(out) < MAX_INSTANCES_PER_RULE:
            out.append(cand)
        return True

    hit_cap = False

    def tick() -> bool:
        nonlocal steps, hit_cap
        steps += 1
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                hit_cap = True
                return False
        if steps > RRULE_MAX_ITERATIONS:
            hit_cap = True
            return False
        return True

    def first_period(unit_len_days: float) -> int:
        gap = (win_start_local - local_start).total_seconds() / 86400.0
        return max(0, int(gap // (unit_len_days * interval)) - 1)

    def note_cap() -> None:
        if hit_cap and flags is not None:
            flags["truncated"] = True
            flags["cap_hit"] = True

    time_of_day = local_start.time()
    if freq in _FREQ_STEPS:
        step = _FREQ_STEPS[freq] * interval
        simple_step = not (byday or bymonth)
        if count is not None and not simple_step:
            n0 = 0
        else:
            n0 = max(0, int((win_start_local - local_start) / step) - 1) if step else 0
            if count is not None:
                if n0 >= count:
                    return out
                produced = n0
        n = n0
        while tick():
            cur = local_start + step * n
            if cur > win_end_local and count is None:
                break
            if (not bymonth or cur.month in bymonth) and (not byday or cur.weekday() in weekdays_only):
                if not emit(cur):
                    break
            n += 1
        note_cap()
        return out

    if freq == "DAILY":
        simple_daily = not (byday or bymonthday or bymonth)
        if count is not None and not simple_daily:
            n = 0
        else:
            n = first_period(1)
            if count is not None:
                if n >= count:
                    return out
                produced = n
        while tick():
            cur = local_start + timedelta(days=interval * n)
            n += 1
            if cur > win_end_local and count is None:
                break
            if bymonth and cur.month not in bymonth:
                continue
            if byday and cur.weekday() not in weekdays_only:
                continue
            if bymonthday and cur.day not in {d if d > 0 else (date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1) - timedelta(days=1)).day + 1 + d for d in bymonthday}:
                continue
            if not emit(cur):
                break
        note_cap()
        return out

    if freq == "WEEKLY":
        simple_weekly = not (byday or bymonth or setpos)
        if count is not None and not simple_weekly:
            n = 0
        else:
            n = first_period(7)
            if count is not None:
                if n >= count:
                    return out
                produced = n
        days_of_week = sorted(weekdays_only) if weekdays_only else [local_start.weekday()]
        monday0 = local_start - timedelta(days=local_start.weekday())
        while tick():
            monday = monday0 + timedelta(weeks=interval * n)
            n += 1
            if monday > win_end_local and count is None:
                break
            stop = False
            period = [monday + timedelta(days=wd) for wd in days_of_week]
            period = [c for c in period if not bymonth or c.month in bymonth]
            for cur in _apply_setpos(period, setpos):
                if not emit(cur):
                    stop = True
                    break
            if stop:
                break
        note_cap()
        return out

    n = 0
    if count is None:
        gap_months = (win_start_local.year - local_start.year) * 12 + win_start_local.month - local_start.month
        n = max(0, gap_months // interval - 1) if freq == "MONTHLY" else max(0, (win_start_local.year - local_start.year) // interval - 1)
    while tick():
        if freq == "MONTHLY":
            y, m0 = _add_months(local_start.year, local_start.month - 1, interval * n)
            months = [m0 + 1] if not bymonth or (m0 + 1) in bymonth else []
        else:
            y = local_start.year + interval * n
            months = sorted(bymonth) if bymonth else [local_start.month]
        n += 1
        if y > win_end_local.year + 1 and count is None:
            break
        if freq == "MONTHLY" and count is None and (y, months[0] if months else 1) > (win_end_local.year, win_end_local.month + 1):
            break
        if y > 9998:
            break
        candidates: list[datetime] = []
        for month in months:
            for day in _month_days(y, month, byday, bymonthday, local_start.day):
                candidates.append(datetime.combine(date(y, month, day), time_of_day))
        stop = False
        for cur in _apply_setpos(sorted(candidates), setpos):
            if not emit(cur):
                stop = True
                break
        if stop:
            break
    note_cap()
    return out


def parse_ics_events_ex(
    ics_text: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse VCALENDAR text into normalized UTC events plus parser stats (dropped VEVENTs, truncation, approximate rules).

    The feed is bounded three ways: at most MAX_VEVENTS_PER_FEED VEVENTs, a shared RRULE iteration budget, and an optional
    monotonic `deadline` (TimeoutError when exceeded).
    """
    now = utc_now()
    win_start = window_start or (now - timedelta(days=RRULE_WINDOW_PAST_DAYS))
    win_end = window_end or (now + timedelta(days=RRULE_WINDOW_FUTURE_DAYS))
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text or "")
    raw_events: list[dict[str, Any]] = []
    stack: list[str] = []
    cur_ev: dict[str, Any] | None = None
    stats: dict[str, Any] = {"dropped": 0, "truncated": False, "approximate_rules": 0}
    vevents_seen = 0

    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            comp = upper[6:].strip()
            stack.append(comp)
            if comp == "VEVENT" and len(stack) == 2:
                vevents_seen += 1
                if vevents_seen > MAX_VEVENTS_PER_FEED:
                    stats["truncated"] = True
                    break
                cur_ev = {"exdates": []}
            continue
        if upper.startswith("END:"):
            comp = upper[4:].strip()
            if comp == "VEVENT" and len(stack) == 2 and cur_ev is not None:
                if cur_ev.get("title") and cur_ev.get("start_at"):
                    raw_events.append(cur_ev)
                else:
                    stats["dropped"] += 1
                cur_ev = None
            if stack:
                stack.pop()
            continue
        if cur_ev is None or not stack or stack[-1] != "VEVENT" or ":" not in line:
            continue

        key_part, val_part = line.split(":", 1)
        if ";" in key_part:
            prop, params = key_part.split(";", 1)
        else:
            prop, params = key_part, ""
        prop = prop.upper().strip()

        if prop == "UID":
            cur_ev["external_uid"] = val_part.strip()[:150]
        elif prop == "SUMMARY":
            cur_ev["title"] = _ics_unescape(val_part)[:240]
        elif prop == "LOCATION":
            cur_ev["location"] = _ics_unescape(val_part)[:240]
        elif prop == "DESCRIPTION":
            cur_ev["description"] = _ics_unescape(val_part)[:1000]
        elif prop == "URL":
            cur_ev["external_url"] = safe_external_url(val_part)
        elif prop == "STATUS":
            cur_ev["raw_status"] = val_part.strip().lower()[:40]
        elif prop == "DTSTART":
            dt, is_all, tz = _parse_ics_dt_full(val_part, params)
            cur_ev["start_at"] = dt
            cur_ev["all_day"] = is_all
            cur_ev["tz"] = tz
        elif prop == "DTEND":
            dt, _, _ = _parse_ics_dt_full(val_part, params)
            cur_ev["end_at"] = dt
        elif prop == "DURATION":
            cur_ev["duration"] = _parse_duration(val_part)
        elif prop == "RRULE":
            cur_ev["rrule"] = _parse_rrule(val_part)
        elif prop == "EXDATE":
            for piece in val_part.split(","):
                dt, _, _ = _parse_ics_dt_full(piece, params)
                if dt is not None:
                    cur_ev["exdates"].append(dt)
        elif prop == "RECURRENCE-ID":
            dt, _, _ = _parse_ics_dt_full(val_part, params)
            cur_ev["recurrence_id"] = dt

    overrides: set[tuple[str, datetime]] = set()
    for ev in raw_events:
        if ev.get("recurrence_id") is not None and ev.get("external_uid"):
            overrides.add((ev["external_uid"], ev["recurrence_id"]))

    events: list[dict[str, Any]] = []

    def finalize(ev: dict[str, Any], start_at: datetime, uid: str, note: str = "") -> None:
        duration = ev.get("duration")
        end_at = ev.get("end_at")
        if ev.get("rrule") is not None and ev.get("_master_duration") is not None:
            end_at = start_at + ev["_master_duration"]
        elif not end_at:
            end_at = start_at + (duration or (timedelta(days=1) if ev.get("all_day") else timedelta(hours=1)))
        description = ev.get("description", "")
        if note:
            description = (f"[Recurrence only partially supported: {note}] " + description)[:1000]
        events.append({
            "external_uid": uid[:180],
            "title": ev["title"],
            "start_at": start_at,
            "end_at": end_at,
            "all_day": bool(ev.get("all_day")),
            "location": ev.get("location", ""),
            "description": description,
            "external_url": ev.get("external_url", ""),
            "raw_status": ev.get("raw_status", "confirmed"),
        })

    budget = [RRULE_TOTAL_ITERATION_BUDGET]
    for ev in raw_events:
        if deadline is not None and time_module.monotonic() > deadline:
            raise TimeoutError("ICS parse time budget exceeded")
        base_uid = ev.get("external_uid") or f"ics-{ev['title'][:24]}-{ev['start_at'].isoformat()}"
        if ev.get("recurrence_id") is not None:
            finalize(ev, ev["start_at"], f"{base_uid}::{ev['recurrence_id'].strftime('%Y%m%dT%H%M%SZ')}")
            continue
        rule = ev.get("rrule")
        if not rule:
            finalize(ev, ev["start_at"], base_uid)
            continue
        if ev.get("end_at"):
            span = ev["end_at"] - ev["start_at"]
        else:
            span = ev.get("duration") or (timedelta(days=1) if ev.get("all_day") else timedelta(hours=1))
        ev["_master_duration"] = max(span, timedelta(0))
        skip = set(ev["exdates"])
        note = rrule_support_note(rule)
        if note:
            stats["approximate_rules"] += 1
        if budget[0] <= 0:
            stats["truncated"] = True
            continue
        try:
            stats.pop("cap_hit", None)
            instances = _expand_rrule(ev["start_at"], ev.get("tz") or DHAKA_TZ, rule, win_start, win_end, ev["_master_duration"], budget, stats)
        except (ValueError, OverflowError, OSError):
            stats["dropped"] += 1
            stats["truncated"] = True
            continue
        if stats.pop("cap_hit", None):
            note = (note + "; " if note else "") + "expansion hit the iteration cap"
            stats["approximate_rules"] += 1
        if note and instances == [ev["start_at"]]:
            instances = [ev["start_at"]]
        for inst in instances:
            if inst in skip or (ev.get("external_uid"), inst) in overrides:
                continue
            finalize(ev, inst, f"{base_uid}::{inst.strftime('%Y%m%dT%H%M%SZ')}", note)
    return events, stats


def parse_ics_events(ics_text: str, window_start: datetime | None = None, window_end: datetime | None = None) -> list[dict[str, Any]]:
    """Parse RFC 5545 VCALENDAR/VEVENT text into normalized UTC event dicts (VALARM-safe, TZID-aware, bounded RRULE expansion)."""
    return parse_ics_events_ex(ics_text, window_start, window_end)[0]


def _upsert_external_events(
    provider: str,
    feed_id: int | None,
    items: list[dict[str, Any]],
    default_color: str,
    seen_at: datetime | None = None,
    visibility: str = "shared",
    owner_user_id: int | None = None,
) -> int:
    seen = seen_at or utc_now()
    visibility = visibility if visibility in ("shared", "restricted") else "shared"
    rows = []
    for ev in items[:MAX_EVENTS_PER_SYNC]:
        if not ev.get("start_at") or not ev.get("title"):
            continue
        end_at = ev.get("end_at") or ev["start_at"] + timedelta(hours=1)
        ev_owner = ev.get("owner_user_id") if ev.get("owner_user_id") is not None else owner_user_id
        rows.append((
            feed_id,
            provider,
            str(ev["external_uid"])[:180],
            str(ev["title"])[:240],
            ev["start_at"],
            end_at,
            bool(ev.get("all_day", False)),
            str(ev.get("location") or "")[:240],
            str(ev.get("description") or "")[:1000],
            safe_external_url(ev.get("external_url")),
            default_color,
            str(ev.get("raw_status") or "confirmed")[:40],
            seen,
            visibility,
            ev_owner,
        ))
    if not rows:
        return 0
    conflict = (
        "ON CONFLICT (feed_id, provider, external_uid) WHERE feed_id IS NOT NULL"
        if feed_id is not None
        else "ON CONFLICT (provider, external_uid) WHERE feed_id IS NULL"
    )
    with db_cursor(commit=True) as cur:
        cur.executemany(
            f"""
            INSERT INTO external_calendar_events
                (feed_id, provider, external_uid, title, start_at, end_at, all_day, location, description, external_url, color, raw_status, last_seen_at, visibility, owner_user_id, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            {conflict} DO UPDATE SET
                title = EXCLUDED.title,
                start_at = EXCLUDED.start_at,
                end_at = EXCLUDED.end_at,
                all_day = EXCLUDED.all_day,
                location = EXCLUDED.location,
                description = EXCLUDED.description,
                external_url = EXCLUDED.external_url,
                color = EXCLUDED.color,
                raw_status = EXCLUDED.raw_status,
                last_seen_at = EXCLUDED.last_seen_at,
                visibility = EXCLUDED.visibility,
                owner_user_id = COALESCE(EXCLUDED.owner_user_id, external_calendar_events.owner_user_id),
                updated_at = NOW()
            """,  # nosec B608  # conflict is one of two static clauses; values bound, see docs/security/SQL_REVIEW.md
            rows,
        )
    return len(rows)


def _reconcile_stale(provider: str, feed_id: int | None, seen_since: datetime, window: tuple[datetime, datetime] | None = None) -> int:
    sql = "DELETE FROM external_calendar_events WHERE provider = %s AND feed_id IS NOT DISTINCT FROM %s AND last_seen_at < %s"
    params: list[Any] = [provider, feed_id, seen_since]
    if window is not None:
        sql += " AND start_at >= %s AND start_at <= %s"
        params += [window[0], window[1]]
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params)
        return cur.rowcount or 0


def encrypt_feed_url(url: str) -> str:
    return encrypt_credentials({"feed_url": url})


def feed_url_hint(url: str) -> str:
    """Non-secret hint: scheme and host only (the path/query often IS the secret)."""
    parsed = urlparse((url or "").replace("webcal://", "https://", 1))
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.hostname or parsed.netloc}/…"


def get_feed_url(feed: dict[str, Any]) -> str:
    """Return the decrypted feed URL, lazily encrypting any legacy plaintext value."""
    enc = (feed.get("feed_url_encrypted") or "").strip()
    if enc:
        return decrypt_credentials(enc).get("feed_url", "").strip()
    legacy = (feed.get("feed_url") or "").strip()
    if legacy and feed.get("id"):
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE calendar_external_feeds SET feed_url_encrypted = %s, feed_url = '' WHERE id = %s AND feed_url_encrypted = ''",
                (encrypt_feed_url(legacy), feed["id"]),
            )
    return legacy


def migrate_legacy_feed_urls() -> int:
    """Encrypt any plaintext feed URL and blank the legacy column (also clears a plaintext copy left beside an encrypted one)."""
    done = 0
    for row in query_all("SELECT id, feed_url, feed_url_encrypted FROM calendar_external_feeds WHERE feed_url <> ''"):
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE calendar_external_feeds SET feed_url_encrypted = CASE WHEN feed_url_encrypted = '' THEN %s ELSE feed_url_encrypted END, feed_url = '' WHERE id = %s",
                (encrypt_feed_url(row["feed_url"]), row["id"]),
            )
            done += cur.rowcount or 0
    return done


def _scrub_error(err: str, url: str) -> str:
    out = err
    for token in {url, url.replace("https://", "", 1), urlparse(url).path.strip("/"), urlparse(url).query}:
        if token and len(token) > 6:
            out = out.replace(token, "[feed]")
    return out[:240]


def _feed_failure_update(feed_id: int, failures: int, err: str) -> None:
    delay = min(FEED_MAX_BACKOFF_MINUTES, FEED_SYNC_INTERVAL_MINUTES * (2 ** min(failures, 6)))
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_external_feeds
            SET last_synced_at = NOW(), last_sync_status = 'error', last_sync_message = %s,
                consecutive_failures = %s, next_sync_at = %s, updated_at = NOW()
            WHERE id = %s
            """,
            (err, failures, utc_now() + timedelta(minutes=delay), feed_id),
        )


STALE_HOLD_MIN_EVENTS = 5
STALE_HOLD_RATIO = 0.5


def _stale_hold_reason(
    provider: str,
    feed_id: int | None,
    started: datetime,
    parsed_count: int,
    window: tuple[datetime, datetime] | None = None,
) -> str:
    """Reason to withhold stale-event deletion (empty feed or >50% shrink), or '' when pruning is safe."""
    row = query_one(
        """
        SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE last_seen_at < %s) AS stale
        FROM external_calendar_events
        WHERE provider = %s AND feed_id IS NOT DISTINCT FROM %s
          AND (%s::boolean IS FALSE OR (start_at >= %s AND start_at <= %s))
        """,
        (
            started,
            provider,
            feed_id,
            window is not None,
            window[0] if window is not None else started,
            window[1] if window is not None else started,
        ),
    ) or {}
    total, stale = int(row.get("total") or 0), int(row.get("stale") or 0)
    if not stale:
        return ""
    if parsed_count == 0:
        return f"feed returned no events; kept {stale} previously synced events"
    if total >= STALE_HOLD_MIN_EVENTS and stale / total > STALE_HOLD_RATIO:
        return f"feed shrank by {int(100 * stale / total)}%; kept {stale} previously synced events for review"
    return ""


def _guarded_reconcile(
    provider: str,
    feed_id: int | None,
    started: datetime,
    seen_count: int,
    complete: bool,
    skipped: int,
    window: tuple[datetime, datetime] | None = None,
) -> tuple[int, str]:
    """Delete unseen events unless the pull is empty or shrinks the window by more than half."""
    if not complete or skipped:
        return 0, ""
    hold = _stale_hold_reason(provider, feed_id, started, seen_count, window)
    if hold:
        push_notification(
            title=f"Calendar sync needs review: {provider}",
            body=hold[:200],
            link="/calendar",
            severity="warn",
            role_code="owner",
        )
        return 0, hold
    return _reconcile_stale(provider, feed_id, started, window), ""


def sync_external_ics_feed(feed_id: int, ics_override_text: str | None = None, force_prune: bool = False) -> dict[str, Any]:
    """Fetch an external Google/ClickUp/Calendly/Apple iCal HTTPS feed (SSRF-safe, size-capped) and reconcile events."""
    feed = query_one("SELECT * FROM calendar_external_feeds WHERE id = %s", (feed_id,))
    if not feed:
        return {"ok": False, "error": "External feed not found"}
    if not feed.get("is_active", True):
        return {"ok": False, "feed_id": feed_id, "error": "Feed is inactive"}

    started = utc_now()
    url = get_feed_url(feed).replace("webcal://", "https://", 1)
    failures = int(feed.get("consecutive_failures") or 0)
    try:
        if ics_override_text is not None:
            ics_text = ics_override_text
        else:
            if not url:
                raise RuntimeError("Feed URL is not readable; re-add the feed")
            if url.lower().startswith("http://") and not _is_testing():
                raise RuntimeError("Feed URL must use https://")
            code, raw = safe_http_request(
                url, method="GET", headers={"Accept": "text/calendar, text/plain"}, timeout=15, max_bytes=MAX_FEED_BYTES
            )
            if code >= 400:
                raise RuntimeError(f"ICS feed returned HTTP {code}")
            ics_text = raw.decode("utf-8", errors="replace")
        if len(ics_text.encode("utf-8", errors="ignore")) > MAX_FEED_BYTES:
            raise RuntimeError("ICS content exceeds the size limit")
        if "BEGIN:VCALENDAR" not in ics_text.upper():
            raise RuntimeError("Response is not an iCalendar document")

        parsed, pstats = parse_ics_events_ex(ics_text, deadline=time_module.monotonic() + ICS_PARSE_BUDGET_SECONDS)
        truncated = len(parsed) > MAX_EVENTS_PER_SYNC or bool(pstats.get("truncated"))
        color = feed.get("color") or PROVIDER_COLORS.get(feed["provider"], "#38bdf8")
        cnt = _upsert_external_events(feed["provider"], feed["id"], parsed, color, seen_at=started, visibility=feed.get("visibility") or "shared")
        removed = 0
        hold = ""
        if not truncated:
            hold = "" if force_prune else _stale_hold_reason(feed["provider"], feed["id"], started, len(parsed))
            if not hold:
                removed = _reconcile_stale(feed["provider"], feed["id"], started)
        note = f"Synced {cnt} events from {feed['provider']} feed" + (" (truncated)" if truncated else "") + "."
        if hold:
            note += f" Deletions withheld: {hold}."
            push_notification(
                title=f"Calendar feed needs review: {feed.get('name') or feed['provider']}",
                body=hold[:200],
                link="/calendar",
                severity="warn",
                role_code="owner",
            )
        if pstats.get("dropped"):
            note += f" {pstats['dropped']} events skipped (unreadable)."
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE calendar_external_feeds
                SET last_synced_at = NOW(), last_sync_status = 'ok', last_sync_message = %s, last_event_count = %s,
                    consecutive_failures = 0, next_sync_at = %s, updated_at = NOW()
                WHERE id = %s
                """,
                (
                    note[:240],
                    cnt,
                    started + timedelta(minutes=FEED_SYNC_INTERVAL_MINUTES),
                    feed_id,
                ),
            )
        record_integration_event(feed["provider"], "calendar.ics_sync", {"feed_id": feed_id, "count": cnt, "removed": removed}, status="sent")
        return {
            "ok": True, "feed_id": feed_id, "synced": cnt, "removed": removed, "truncated": truncated, "provider": feed["provider"],
            "dropped": int(pstats.get("dropped") or 0), "deletions_withheld": bool(hold),
        }
    except Exception as exc:
        err = _scrub_error(str(exc) or exc.__class__.__name__, url)
        logger.warning("ICS feed %s sync failed: %s", feed_id, err)
        _feed_failure_update(feed_id, failures + 1, err)
        record_integration_event(feed["provider"], "calendar.ics_sync", {"feed_id": feed_id}, status="failed", error_message=err)
        return {"ok": False, "feed_id": feed_id, "error": err}


def sync_due_feeds(limit: int = 20) -> int:
    """Worker entry point: sync active feeds whose next_sync_at is due (per-feed exponential backoff on failures)."""
    rows = query_all(
        """
        SELECT id FROM calendar_external_feeds
        WHERE is_active = TRUE AND sync_direction IN ('pull', 'two_way') AND (next_sync_at IS NULL OR next_sync_at <= NOW())
        ORDER BY COALESCE(next_sync_at, to_timestamp(0)) ASC
        LIMIT %s
        """,
        (limit,),
    )
    ok = 0
    for r in rows:
        if sync_external_ics_feed(r["id"]).get("ok"):
            ok += 1
    return ok


def _is_testing() -> bool:
    return bool(has_app_context() and current_app.config.get("TESTING"))


def _sandbox_or_testing(conn: dict[str, Any] | None) -> bool:
    return _is_testing() or (bool(conn.get("sandbox_mode")) if conn else True)


def _credentials_unreadable(provider: str, conn: dict[str, Any], sec: dict[str, str]) -> dict[str, Any] | None:
    if (conn.get("credentials_encrypted") or "").strip() and not sec:
        record_integration_event(provider, "calendar.pull", {"reason": "credentials_unreadable"}, status="failed", error_message="credentials_unreadable")
        push_notification(
            title=f"Calendar sync blocked: {provider} credentials unreadable",
            body="Stored credentials could not be decrypted. Check INTEGRATION_ENCRYPTION_KEY rotation or re-enter the credentials.",
            link="/integrations",
            severity="danger",
            role_code="owner",
        )
        return {"ok": False, "status": "failed", "synced": 0, "error": "credentials_unreadable", "message": "Stored credentials are unreadable; re-enter them in Integrations Hub."}
    return None


def _sandbox_preview(provider: str, items: list[dict[str, Any]], label: str, visibility: str = "shared") -> dict[str, Any]:
    """Preview data is persisted only under TESTING; in real deployments it is returned in the response only."""
    if _is_testing():
        cnt = _upsert_external_events(provider, None, items, PROVIDER_COLORS[provider], visibility=visibility)
        record_integration_event(provider, "calendar.pull", {"synced": cnt, "simulated": True}, status="simulated")
        return {"ok": True, "simulated": True, "synced": cnt, "provider": provider, "message": f"Synced {cnt} {label} preview event (sandbox mode)."}
    record_integration_event(provider, "calendar.pull", {"synced": 0, "simulated": True}, status="simulated")
    return {
        "ok": True,
        "simulated": True,
        "synced": 0,
        "provider": provider,
        "preview": [{"title": i["title"], "start_at": i["start_at"].isoformat()} for i in items],
        "message": f"{label} is in sandbox mode: preview only, nothing was written to the calendar.",
    }


def _no_token_response(provider: str) -> dict[str, Any]:
    record_integration_event(provider, "calendar.pull", {"reason": "no_access_token"}, status="failed", error_message="No access token configured")
    return {"ok": False, "status": "failed", "synced": 0, "error": "No access token; connect the provider via OAuth in Integrations Hub"}


def _token_of(provider: str) -> str:
    conn = get_connection_raw(provider)
    sec = decrypt_credentials((conn or {}).get("credentials_encrypted") or "")
    return (sec.get("access_token") or "").strip()


def _authorized_request(provider: str, url: str, token: str, auth_fmt: str, method: str = "GET", data: bytes | None = None, extra_headers: dict[str, str] | None = None, timeout: int = 15):
    """Perform a provider API call, refreshing the OAuth token once on 401. Returns (status, body, token_used)."""
    def _do(tok: str):
        headers = {"Authorization": auth_fmt.format(token=tok), "Accept": "application/json", **(extra_headers or {})}
        return safe_http_request(url, method=method, data=data, headers=headers, timeout=timeout)

    code, raw = _do(token)
    if code == 401 and refresh_connection_now(provider):
        token = _token_of(provider) or token
        code, raw = _do(token)
    return code, raw, token


def _json_object(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _provider_visibility(provider: str, conn: dict[str, Any] | None) -> str:
    """Personal calendars (Google/Outlook) are restricted unless the connection config opts in to sharing."""
    if provider in ("google_calendar", "outlook_365") and ((conn or {}).get("config_json") or {}).get("calendar_visibility") != "shared":
        return "restricted"
    return "shared"


def _failure(provider: str, event: str, code: int, label: str, raw: bytes = b"") -> dict[str, Any]:
    if code == 429:
        err = f"{label} rate limited the request (HTTP 429); retry later"
    else:
        err = f"{label} HTTP {code}"
    record_integration_event(provider, event, {"http_status": code}, status="failed", error_message=raw.decode("utf-8", "replace")[:240])
    return {"ok": False, "status": "failed", "synced": 0, "error": err}


def _graph_dt(raw: str) -> datetime:
    txt = re.sub(r"(\.\d{6})\d+", r"\1", raw.strip().replace("Z", "+00:00"))
    dt = datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _date_or_datetime(raw: str, end: bool) -> tuple[datetime, bool]:
    if "T" in raw:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), False
    d = date.fromisoformat(raw)
    return datetime.combine(d, time(0, 0), tzinfo=DHAKA_TZ).astimezone(timezone.utc), True


def sync_google_calendar(actor_id: int | None = None) -> dict[str, Any]:
    """Pull upcoming events from Google Calendar API v3 (paginated), or an explicit sandbox preview."""
    provider = "google_calendar"
    conn = get_connection_raw(provider)
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable Google Calendar in Integrations Hub (or paste a Google iCal URL below)."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    bad = _credentials_unreadable(provider, conn, sec)
    if bad:
        return bad
    cfg = conn.get("config_json") or {}
    cal_id = quote((cfg.get("calendar_id") or "primary").strip(), safe="")
    token = (sec.get("access_token") or "").strip()

    if _sandbox_or_testing(conn):
        base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
        return _sandbox_preview(provider, [{
            "external_uid": "sz-gcal-sandbox-1",
            "title": "Google Cal: Creator Retainer Kickoff (Sandbox Preview)",
            "start_at": base.replace(hour=10),
            "end_at": base.replace(hour=11),
            "all_day": False,
            "location": "Google Meet",
            "description": "Synced via Google Calendar sandbox preview. Disable sandbox_mode + connect OAuth for live Google Workspace events.",
            "external_url": "",
            "raw_status": "confirmed",
        }], "Google Calendar", _provider_visibility(provider, conn))
    if not token:
        return _no_token_response(provider)

    started = utc_now()
    t_min, t_max = started - timedelta(days=14), started + timedelta(days=90)
    items: list[dict[str, Any]] = []
    skipped = 0
    page_token = ""
    complete = False
    for _ in range(MAX_PAGES):
        params = {"singleEvents": "true", "orderBy": "startTime", "timeMin": t_min.isoformat(), "timeMax": t_max.isoformat(), "maxResults": 250}
        if page_token:
            params["pageToken"] = page_token
        code, raw, token = _authorized_request(provider, f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events?{urlencode(params)}", token, "Bearer {token}")
        if code >= 400:
            return _failure(provider, "calendar.pull", code, "Google Calendar API", raw)
        try:
            data = _json_object(raw)
        except ValueError:
            record_integration_event(provider, "calendar.pull", {}, status="failed", error_message="Invalid JSON from Google")
            return {"ok": False, "status": "failed", "synced": 0, "error": "Google Calendar returned invalid JSON"}
        for g_ev in data.get("items") or []:
            try:
                st_obj, en_obj = g_ev.get("start") or {}, g_ev.get("end") or {}
                raw_s = st_obj.get("dateTime") or st_obj.get("date")
                raw_e = en_obj.get("dateTime") or en_obj.get("date")
                if not raw_s:
                    continue
                s_dt, all_day = _date_or_datetime(raw_s, False)
                e_dt = _date_or_datetime(raw_e, True)[0] if raw_e else s_dt + timedelta(hours=1)
                items.append({
                    "external_uid": g_ev.get("id") or f"gcal-{s_dt.isoformat()}",
                    "title": g_ev.get("summary") or "Google Calendar Event",
                    "start_at": s_dt,
                    "end_at": e_dt,
                    "all_day": all_day,
                    "location": g_ev.get("location") or g_ev.get("hangoutLink") or "Google Calendar",
                    "description": g_ev.get("description") or "",
                    "external_url": g_ev.get("htmlLink") or "",
                    "raw_status": g_ev.get("status") or "confirmed",
                })
            except (ValueError, TypeError, AttributeError):
                skipped += 1
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            complete = True
            break
    cnt = _upsert_external_events(provider, None, items, PROVIDER_COLORS[provider], seen_at=started, visibility=_provider_visibility(provider, conn))
    removed, hold = _guarded_reconcile(provider, None, started, len(items), complete, skipped, (t_min, t_max))
    record_integration_event(provider, "calendar.pull", {"synced": cnt, "simulated": False, "skipped": skipped, "removed": removed, "complete": complete}, status="sent")
    message = f"Synced {cnt} live events from Google Calendar." + (f" Deletions withheld: {hold}." if hold else "")
    return {"ok": True, "simulated": False, "synced": cnt, "skipped": skipped, "removed": removed, "truncated": not complete, "deletions_withheld": bool(hold), "provider": provider, "message": message}


def sync_clickup_tasks(actor_id: int | None = None) -> dict[str, Any]:
    """Pull ClickUp workspace/list tasks with due dates into Master Calendar (paginated live API v2 or explicit sandbox preview)."""
    provider = "clickup"
    conn = get_connection_raw(provider)
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable ClickUp Tasks in Integrations Hub to sync sprint tasks."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    bad = _credentials_unreadable(provider, conn, sec)
    if bad:
        return bad
    cfg = conn.get("config_json") or {}
    token = (sec.get("access_token") or "").strip()
    team_id = str(cfg.get("workspace_id") or "").strip()
    list_id = str(cfg.get("list_id") or "").strip()

    if _sandbox_or_testing(conn):
        base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=2)
        return _sandbox_preview(provider, [{
            "external_uid": "sz-clickup-sandbox-1",
            "title": "ClickUp: Thumbnail + Retention Hook Sprint (Sandbox Preview)",
            "start_at": base.replace(hour=9),
            "end_at": base.replace(hour=12),
            "all_day": False,
            "location": "ClickUp Production List",
            "description": "Synced via ClickUp sandbox preview. Provide OAuth token + workspace/list ID in live mode for ClickUp v2 tasks.",
            "external_url": "",
            "raw_status": "in progress",
        }], "ClickUp")
    if not token or not (list_id or team_id):
        return _no_token_response(provider)

    started = utc_now()
    api_base = (
        f"https://api.clickup.com/api/v2/list/{quote(list_id, safe='')}/task"
        if list_id
        else f"https://api.clickup.com/api/v2/team/{quote(team_id, safe='')}/task"
    )
    items: list[dict[str, Any]] = []
    skipped = 0
    complete = False
    for page in range(MAX_PAGES):
        code, raw, token = _authorized_request(provider, f"{api_base}?include_closed=false&page={page}", token, "{token}")
        if code >= 400:
            return _failure(provider, "tasks.pull", code, "ClickUp API", raw)
        try:
            data = _json_object(raw)
        except ValueError:
            return {"ok": False, "status": "failed", "synced": 0, "error": "ClickUp returned invalid JSON"}
        tasks = data.get("tasks") or []
        for task in tasks:
            try:
                due_ms, start_ms = task.get("due_date"), task.get("start_date")
                if not due_ms and not start_ms:
                    continue
                due_dt = datetime.fromtimestamp(int(due_ms or start_ms) / 1000.0, tz=timezone.utc)
                st_dt = datetime.fromtimestamp(int(start_ms or due_ms) / 1000.0, tz=timezone.utc)
                if due_dt <= st_dt:
                    due_dt = st_dt + timedelta(hours=2)
                st_obj = task.get("status") or {}
                items.append({
                    "external_uid": f"cu-{task['id']}",
                    "title": f"ClickUp: {task.get('name') or 'Task'}",
                    "start_at": st_dt,
                    "end_at": due_dt,
                    "all_day": False,
                    "location": ((task.get("list") or {}).get("name") or "ClickUp Space"),
                    "description": (task.get("text_content") or "")[:400],
                    "external_url": task.get("url") or "",
                    "raw_status": str(st_obj.get("status") or "open"),
                })
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                skipped += 1
        if data.get("last_page", True) or not tasks:
            complete = True
            break
    cnt = _upsert_external_events(provider, None, items, PROVIDER_COLORS[provider], seen_at=started, visibility=_provider_visibility(provider, conn))
    removed, hold = _guarded_reconcile(provider, None, started, len(items), complete, skipped)
    record_integration_event(provider, "tasks.pull", {"synced": cnt, "simulated": False, "skipped": skipped, "removed": removed, "complete": complete}, status="sent")
    message = f"Synced {cnt} ClickUp tasks onto Calendar." + (f" Deletions withheld: {hold}." if hold else "")
    return {"ok": True, "simulated": False, "synced": cnt, "skipped": skipped, "removed": removed, "truncated": not complete, "deletions_withheld": bool(hold), "provider": provider, "message": message}


def sync_outlook_calendar(actor_id: int | None = None) -> dict[str, Any]:
    """Pull Outlook / Microsoft 365 calendar events via Graph API (paginated), or explicit sandbox preview."""
    provider = "outlook_365"
    conn = get_connection_raw(provider)
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable Outlook / Microsoft 365 in Integrations Hub."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    bad = _credentials_unreadable(provider, conn, sec)
    if bad:
        return bad
    token = (sec.get("access_token") or "").strip()

    if _sandbox_or_testing(conn):
        base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=3)
        return _sandbox_preview(provider, [{
            "external_uid": "sz-outlook-sandbox-1",
            "title": "Outlook: Sponsor Review Call (Sandbox Preview)",
            "start_at": base.replace(hour=14),
            "end_at": base.replace(hour=15),
            "all_day": False,
            "location": "Microsoft Teams",
            "description": "Outlook 365 sandbox preview event.",
            "external_url": "",
            "raw_status": "confirmed",
        }], "Outlook 365", _provider_visibility(provider, conn))
    if not token:
        return _no_token_response(provider)

    started = utc_now()
    w0, w1 = started - timedelta(days=7), started + timedelta(days=60)
    qs = urlencode({"startDateTime": w0.isoformat(), "endDateTime": w1.isoformat(), "$top": 100})
    next_url = f"https://graph.microsoft.com/v1.0/me/calendarview?{qs}"
    items: list[dict[str, Any]] = []
    skipped = 0
    complete = False
    for _ in range(MAX_PAGES):
        code, raw, token = _authorized_request(provider, next_url, token, "Bearer {token}", extra_headers={"Prefer": 'outlook.timezone="UTC"'})
        if code >= 400:
            return _failure(provider, "calendar.pull", code, "Microsoft Graph", raw)
        try:
            data = _json_object(raw)
        except ValueError:
            return {"ok": False, "status": "failed", "synced": 0, "error": "Microsoft Graph returned invalid JSON"}
        for ev in data.get("value") or []:
            try:
                s_raw = (ev.get("start") or {}).get("dateTime")
                e_raw = (ev.get("end") or {}).get("dateTime")
                if not s_raw:
                    continue
                s_dt = _graph_dt(s_raw)
                e_dt = _graph_dt(e_raw or s_raw)
                items.append({
                    "external_uid": ev.get("id") or f"ms-{s_dt.isoformat()}",
                    "title": f"Outlook: {ev.get('subject') or 'Meeting'}",
                    "start_at": s_dt.astimezone(timezone.utc),
                    "end_at": e_dt.astimezone(timezone.utc),
                    "all_day": bool(ev.get("isAllDay", False)),
                    "location": ((ev.get("location") or {}).get("displayName") or "Teams"),
                    "description": (ev.get("bodyPreview") or "")[:400],
                    "external_url": ev.get("webLink") or "",
                    "raw_status": "cancelled" if ev.get("isCancelled") else "confirmed",
                })
            except (ValueError, TypeError, AttributeError):
                skipped += 1
        next_url = data.get("@odata.nextLink") or ""
        if not next_url:
            complete = True
            break
        if not next_url.startswith("https://graph.microsoft.com/"):
            logger.warning("Ignoring unexpected Graph nextLink host")
            break
    cnt = _upsert_external_events(provider, None, items, PROVIDER_COLORS[provider], seen_at=started, visibility=_provider_visibility(provider, conn))
    removed, hold = _guarded_reconcile(provider, None, started, len(items), complete, skipped, (w0, w1))
    record_integration_event(provider, "calendar.pull", {"synced": cnt, "simulated": False, "skipped": skipped, "removed": removed, "complete": complete}, status="sent")
    message = f"Synced {cnt} Outlook 365 events." + (f" Deletions withheld: {hold}." if hold else "")
    return {"ok": True, "simulated": False, "synced": cnt, "skipped": skipped, "removed": removed, "truncated": not complete, "deletions_withheld": bool(hold), "provider": provider, "message": message}


def _provider_sync_due(provider: str) -> bool:
    row = query_one("SELECT next_sync_at FROM calendar_provider_sync_state WHERE provider = %s", (provider,))
    return not row or row["next_sync_at"] is None or row["next_sync_at"] <= utc_now()


def _record_provider_sync(provider: str, ok: bool, message: str = "") -> None:
    row = query_one("SELECT consecutive_failures FROM calendar_provider_sync_state WHERE provider = %s", (provider,))
    failures = 0 if ok else int((row or {}).get("consecutive_failures") or 0) + 1
    next_at = None if ok else utc_now() + timedelta(minutes=min(FEED_MAX_BACKOFF_MINUTES, FEED_SYNC_INTERVAL_MINUTES * (2 ** min(failures, 6))))
    status = "ok" if ok else f"error: {message}"[:200]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_provider_sync_state (provider, consecutive_failures, next_sync_at, last_status, last_synced_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (provider) DO UPDATE SET
                consecutive_failures = EXCLUDED.consecutive_failures,
                next_sync_at = EXCLUDED.next_sync_at,
                last_status = EXCLUDED.last_status,
                last_synced_at = NOW()
            """,
            (provider, failures, next_at, status),
        )


def sync_enabled_providers() -> dict[str, int]:
    """Worker entry point: pull live (non-sandbox) provider calendars; one failing provider never blocks the others and backs off."""
    out: dict[str, int] = {}
    for provider, fn in (("google_calendar", sync_google_calendar), ("clickup", sync_clickup_tasks), ("outlook_365", sync_outlook_calendar)):
        conn = get_connection_raw(provider)
        if not conn or not conn.get("is_enabled") or conn.get("sandbox_mode"):
            continue
        if not _provider_sync_due(provider):
            continue
        try:
            res = fn()
        except Exception as exc:
            logger.exception("Live calendar pull for %s failed", provider)
            _record_provider_sync(provider, False, _scrub_error(str(exc) or exc.__class__.__name__, ""))
            out[provider] = -1
            continue
        ok = bool(res.get("ok"))
        _record_provider_sync(provider, ok, str(res.get("error") or ""))
        out[provider] = int(res.get("synced") or 0) if ok else -1
    return out


def push_studio_event_to_provider(event_id: int, provider: str, include_notes: bool = False) -> dict[str, Any]:
    """Two-way push: export a StoryZenic Studio Calendar event to Google Calendar or ClickUp Task (idempotent)."""
    ev = query_one("SELECT * FROM calendar_events WHERE id = %s", (event_id,))
    if not ev:
        return {"ok": False, "error": "Calendar event not found"}

    provider = (provider or "").strip().lower()
    if provider not in ("google_calendar", "clickup"):
        return {"ok": False, "error": "Push supported for google_calendar or clickup"}

    conn = get_connection_raw(provider)
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "error": f"{provider} is not enabled in Integrations Hub"}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    bad = _credentials_unreadable(provider, conn, sec)
    if bad:
        return {"ok": False, "error": bad["error"]}
    cfg = conn.get("config_json") or {}
    refs = dict(ev.get("external_refs_json") or {})
    start_at = ev["start_at"]
    end_at = ev.get("end_at") or (start_at + timedelta(hours=1))
    notes = (ev.get("notes") or "") if include_notes else ""
    token = (sec.get("access_token") or "").strip()
    simulated = True

    if provider == "google_calendar":
        cal_id = quote((cfg.get("calendar_id") or "primary").strip(), safe="")
        if not _sandbox_or_testing(conn) and token:
            payload = {
                "summary": ev["title"],
                "location": ev.get("location_or_link") or "StoryZenic Studio",
                "description": notes,
                "start": {"dateTime": start_at.astimezone(timezone.utc).isoformat()},
                "end": {"dateTime": end_at.astimezone(timezone.utc).isoformat()},
            }
            existing_id = refs.get("google_calendar_id") or ""
            if existing_id and not existing_id.startswith("sz-sim-"):
                target_id, created = existing_id, False
            else:
                target_id, created = f"sevt{int(ev['id']):08d}", True
            base = f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events"
            if created:
                body = json.dumps({**payload, "id": target_id}).encode("utf-8")
                code, raw, token = _authorized_request(provider, base, token, "Bearer {token}", "POST", body, {"Content-Type": "application/json"}, 12)
                if code == 409:
                    created = False
            if not created:
                code, raw, token = _authorized_request(
                    provider, f"{base}/{quote(target_id, safe='')}", token, "Bearer {token}", "PATCH", json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}, 12
                )
            if code >= 400:
                return {"ok": False, "error": f"Google Calendar push HTTP {code}"}
            try:
                remote = _json_object(raw)
            except ValueError:
                return {"ok": False, "error": "Google Calendar push returned an invalid response"}
            refs["google_calendar_id"] = remote.get("id", target_id)
            refs["google_calendar_url"] = safe_external_url(remote.get("htmlLink", ""))
            simulated = False
        else:
            refs["google_calendar_id"] = f"sz-sim-gcal-{ev['id']}"
    else:
        list_id = str(cfg.get("list_id") or "").strip()
        if not _sandbox_or_testing(conn) and token and list_id:
            payload = {
                "name": ev["title"],
                "description": (f"{notes}\nLocation: {ev.get('location_or_link') or 'Studio'}" if notes else f"Location: {ev.get('location_or_link') or 'Studio'}").strip(),
                "start_date": int(start_at.timestamp() * 1000),
                "due_date": int(end_at.timestamp() * 1000),
            }
            existing_id = refs.get("clickup_task_id") or ""
            if existing_id and not existing_id.startswith("sz-sim-"):
                url, method = f"https://api.clickup.com/api/v2/task/{quote(existing_id, safe='')}", "PUT"
            else:
                url, method = f"https://api.clickup.com/api/v2/list/{quote(list_id, safe='')}/task", "POST"
            code, raw, token = _authorized_request(provider, url, token, "{token}", method, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}, 12)
            if code >= 400:
                return {"ok": False, "error": f"ClickUp push HTTP {code}"}
            try:
                remote = _json_object(raw)
            except ValueError:
                return {"ok": False, "error": "ClickUp push returned an invalid response"}
            refs["clickup_task_id"] = remote.get("id", existing_id)
            refs["clickup_task_url"] = safe_external_url(remote.get("url", ""))
            simulated = False
        else:
            refs["clickup_task_id"] = f"sz-sim-cu-{ev['id']}"

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE calendar_events SET external_refs_json = %s, updated_at = NOW() WHERE id = %s", (Jsonb(refs), event_id))
    record_integration_event(provider, "calendar.push_event", {"event_id": event_id, "simulated": simulated, "notes_exported": bool(notes)}, status="simulated" if simulated else "sent")
    return {"ok": True, "provider": provider, "simulated": simulated, "external_refs": refs}


# ---------------------------------------------------------------------------
# Phase 3: Google Calendar Two-Way Sync, Push Watch Channels & Calendly Dedupe
# ---------------------------------------------------------------------------

_CALENDLY_EVENT_URI_RE = re.compile(
    r"https://(?:api\.)?calendly\.com/(?:scheduled_events|events)/([A-Za-z0-9-]+)"
)


def _encrypt_sync_token(sync_token: str) -> str:
    token = (sync_token or "").strip()
    if not token:
        return ""
    return encrypt_credentials({"sync_token": token})


def _decrypt_sync_token(ciphertext: str) -> str:
    raw = (ciphertext or "").strip()
    if not raw:
        return ""
    return (decrypt_credentials(raw).get("sync_token") or "").strip()


def _extract_calendly_uris(g_ev: Mapping[str, Any]) -> list[str]:
    blobs = [
        str(g_ev.get("description") or ""),
        str(g_ev.get("location") or ""),
        str(g_ev.get("htmlLink") or ""),
    ]
    ext_props = g_ev.get("extendedProperties") or {}
    if isinstance(ext_props, Mapping):
        for scope_name in ("shared", "private"):
            bag = ext_props.get(scope_name)
            if isinstance(bag, Mapping):
                blobs.extend(str(v) for v in bag.values() if v)
    uris: list[str] = []
    for blob in blobs:
        for m in _CALENDLY_EVENT_URI_RE.finditer(blob):
            uri = m.group(0)
            canonical = f"https://api.calendly.com/scheduled_events/{m.group(1)}"
            if uri not in uris:
                uris.append(uri)
            if canonical not in uris:
                uris.append(canonical)
    return uris


def _link_google_event_to_meeting(meeting_id: int, google_event_id: str, external_url: str = "") -> None:
    if not google_event_id:
        return
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO external_object_links (provider, entity_kind, entity_id, external_id, external_container_id, last_direction, last_synced_at)
            VALUES ('google_calendar', 'meeting', %s, %s, %s, 'pull', NOW())
            ON CONFLICT (provider, entity_kind, entity_id)
            DO UPDATE SET external_id = EXCLUDED.external_id,
                          external_container_id = COALESCE(NULLIF(EXCLUDED.external_container_id, ''), external_object_links.external_container_id),
                          last_direction = 'pull',
                          last_synced_at = NOW()
            """,
            (meeting_id, google_event_id[:200], safe_external_url(external_url)),
        )


def dedupe_google_event_to_meeting(
    g_ev: Mapping[str, Any],
    start_at: datetime,
    end_at: datetime | None = None,
) -> dict[str, Any] | None:
    """Match an incoming Google Calendar event to an existing ERP Calendly/booking meeting to prevent duplicate rows."""
    g_id = str(g_ev.get("id") or "").strip()
    html_link = str(g_ev.get("htmlLink") or "").strip()
    join_candidate = safe_external_url(g_ev.get("hangoutLink") or "")

    # 1. Explicit Calendly URI match in description / extendedProperties
    uris = _extract_calendly_uris(g_ev)
    if uris:
        row = query_one(
            """
            SELECT * FROM meetings
            WHERE provider = 'calendly'
              AND external_uri = ANY(%s)
            ORDER BY id DESC
            LIMIT 1
            """,
            (uris,),
        )
        if row:
            _link_google_event_to_meeting(row["id"], g_id, html_link)
            if join_candidate and not (row.get("join_url") or "").strip():
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "UPDATE meetings SET join_url = %s, updated_at = NOW() WHERE id = %s AND join_url = ''",
                        (join_candidate, row["id"]),
                    )
            return row

    # 2. Fallback match on exact start window (+/- 60s) + attendee email matching crm_people.email
    attendees = g_ev.get("attendees") or []
    emails = [
        str(a.get("email") or "").strip().lower()
        for a in attendees
        if isinstance(a, Mapping) and (a.get("email") or "").strip()
    ]
    if emails:
        win_start = start_at - timedelta(seconds=60)
        win_end = start_at + timedelta(seconds=60)
        row = query_one(
            """
            SELECT m.*
            FROM meetings m
            JOIN crm_people p ON p.id = m.person_id
            WHERE m.provider = 'calendly'
              AND m.starts_at BETWEEN %s AND %s
              AND LOWER(p.email) = ANY(%s)
            ORDER BY m.id DESC
            LIMIT 1
            """,
            (win_start, win_end, emails),
        )
        if row:
            _link_google_event_to_meeting(row["id"], g_id, html_link)
            return row
    return None


def _parse_gcal_items(raw_items: list[Any], owner_user_id: int | None = None) -> tuple[list[dict[str, Any]], list[str], int, int]:
    """Convert raw Google Calendar v3 event dicts into external event rows, canceled UIDs, deduped meeting count, and skipped count."""
    upserts: list[dict[str, Any]] = []
    canceled_uids: list[str] = []
    deduped = 0
    skipped = 0
    for g_ev in raw_items:
        if not isinstance(g_ev, Mapping):
            skipped += 1
            continue
        uid = str(g_ev.get("id") or "").strip()
        status = str(g_ev.get("status") or "confirmed").strip().lower()
        if status == "cancelled":
            if uid:
                canceled_uids.append(uid[:180])
            continue
        st_obj = g_ev.get("start") or {}
        en_obj = g_ev.get("end") or {}
        raw_s = st_obj.get("dateTime") or st_obj.get("date")
        raw_e = en_obj.get("dateTime") or en_obj.get("date")
        if not raw_s:
            skipped += 1
            continue
        try:
            s_dt, all_day = _date_or_datetime(str(raw_s), False)
            e_dt = _date_or_datetime(str(raw_e), True)[0] if raw_e else s_dt + timedelta(hours=1)
        except (ValueError, TypeError, AttributeError):
            skipped += 1
            continue

        matched_meeting = dedupe_google_event_to_meeting(g_ev, s_dt, e_dt)
        if matched_meeting:
            deduped += 1
            if uid:
                canceled_uids.append(uid[:180])
            continue

        upserts.append({
            "external_uid": uid or f"gcal-{s_dt.isoformat()}",
            "title": g_ev.get("summary") or "Google Calendar Event",
            "start_at": s_dt,
            "end_at": e_dt,
            "all_day": all_day,
            "location": g_ev.get("location") or g_ev.get("hangoutLink") or "Google Calendar",
            "description": g_ev.get("description") or "",
            "external_url": g_ev.get("htmlLink") or "",
            "raw_status": status or "confirmed",
            "owner_user_id": owner_user_id,
        })
    return upserts, canceled_uids, deduped, skipped


def sync_google_channel_incremental(channel_id: str, fetcher=None) -> dict[str, Any]:
    """Pull Google Calendar deltas using encrypted syncToken; falls back to full window resync on HTTP 410 / SyncTokenInvalid."""
    channel = query_one(
        "SELECT * FROM calendar_watch_channels WHERE channel_id = %s",
        (channel_id,),
    )
    if not channel:
        return {"ok": False, "status": "not_found", "error": "Unknown calendar watch channel"}

    conn = get_connection_raw("google_calendar")
    if fetcher is None and (not conn or not conn.get("is_enabled")):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Google Calendar integration is disabled"}

    sync_token = _decrypt_sync_token(channel.get("sync_token_encrypted") or "")
    cal_id = (channel.get("calendar_id") or "primary").strip() or "primary"
    quoted_cal = quote(cal_id, safe="")
    token = _token_of("google_calendar") if fetcher is None else "offline-fixture"
    if fetcher is None and _sandbox_or_testing(conn):
        return {"ok": True, "simulated": True, "synced": 0, "deduped": 0, "full_resync": False, "message": "Google Calendar channel sync skipped in sandbox mode"}
    if fetcher is None and not token:
        return _no_token_response("google_calendar")

    def _call_page(active_sync_token: str, page_token: str) -> tuple[int, dict[str, Any], str]:
        nonlocal token
        params: dict[str, Any] = {"maxResults": 250}
        if active_sync_token:
            params["syncToken"] = active_sync_token
        else:
            now_dt = utc_now()
            params.update({
                "singleEvents": "true",
                "orderBy": "startTime",
                "timeMin": (now_dt - timedelta(days=14)).isoformat(),
                "timeMax": (now_dt + timedelta(days=90)).isoformat(),
            })
        if page_token:
            params["pageToken"] = page_token
        if fetcher is not None:
            code, payload = fetcher(cal_id, active_sync_token, page_token)
            return int(code), (payload if isinstance(payload, dict) else {}), token
        url = f"https://www.googleapis.com/calendar/v3/calendars/{quoted_cal}/events?{urlencode(params)}"
        code, raw, token = _authorized_request("google_calendar", url, token, "Bearer {token}")
        if code >= 400:
            return code, {}, token
        return code, _json_object(raw), token

    full_resync = False
    active_token = sync_token
    all_raw_items: list[Any] = []
    next_sync_token = ""
    attempt = 0

    while attempt < 2:
        attempt += 1
        all_raw_items = []
        page_token = ""
        reset_needed = False
        for _ in range(MAX_PAGES):
            code, data, token = _call_page(active_token, page_token)
            if code == 410 or (code == 400 and "SyncToken" in str(data.get("error", ""))):
                reset_needed = True
                break
            if code >= 400:
                return _failure("google_calendar", "calendar.incremental_pull", code, "Google Calendar API")
            all_raw_items.extend(data.get("items") or [])
            page_token = str(data.get("nextPageToken") or "")
            if not page_token:
                next_sync_token = str(data.get("nextSyncToken") or "")
                break
        if reset_needed:
            full_resync = True
            active_token = ""
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE calendar_watch_channels SET sync_token_encrypted = '', updated_at = NOW() WHERE id = %s",
                    (channel["id"],),
                )
            continue
        break

    visibility = _provider_visibility("google_calendar", conn)
    upserts, canceled_uids, deduped, skipped = _parse_gcal_items(all_raw_items, owner_user_id=channel["user_id"])
    started = utc_now()
    synced = _upsert_external_events(
        "google_calendar",
        None,
        upserts,
        PROVIDER_COLORS["google_calendar"],
        seen_at=started,
        visibility=visibility,
        owner_user_id=channel["user_id"],
    )
    if canceled_uids:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                DELETE FROM external_calendar_events
                WHERE provider = 'google_calendar'
                  AND feed_id IS NULL
                  AND external_uid = ANY(%s)
                  AND (owner_user_id IS NULL OR owner_user_id = %s)
                """,
                (canceled_uids, channel["user_id"]),
            )
    enc_next = _encrypt_sync_token(next_sync_token) if next_sync_token else ""
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_watch_channels
            SET sync_token_encrypted = CASE WHEN %s <> '' THEN %s ELSE sync_token_encrypted END,
                last_synced_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
            """,
            (enc_next, enc_next, channel["id"]),
        )
    record_integration_event(
        "google_calendar",
        "calendar.incremental_pull",
        {"channel_id": channel_id, "synced": synced, "deduped": deduped, "full_resync": full_resync, "skipped": skipped},
        status="sent",
    )
    return {
        "ok": True,
        "provider": "google_calendar",
        "channel_id": channel_id,
        "synced": synced,
        "deduped": deduped,
        "canceled": len(canceled_uids),
        "full_resync": full_resync,
        "skipped": skipped,
    }


def handle_google_calendar_push(headers: Mapping[str, str], fetcher=None) -> tuple[dict[str, Any], int]:
    """Verify Google Calendar webhook push headers (X-Goog-Channel-ID + constant-time token_hash) and sync deltas."""
    ci_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    channel_id = ci_headers.get("x-goog-channel-id", "")
    raw_token = ci_headers.get("x-goog-channel-token", "")
    resource_state = ci_headers.get("x-goog-resource-state", "").lower()
    resource_id = ci_headers.get("x-goog-resource-id", "")

    if not channel_id or not raw_token:
        return {"ok": False, "error": "Missing Google watch channel headers"}, 401

    channel = query_one(
        "SELECT * FROM calendar_watch_channels WHERE channel_id = %s AND is_active = TRUE",
        (channel_id,),
    )
    if not channel:
        return {"ok": False, "error": "Unknown or inactive Google watch channel"}, 401

    actual_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual_hash, str(channel.get("token_hash") or "")):
        return {"ok": False, "error": "Invalid watch channel token"}, 401

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_watch_channels
            SET last_notified_at = NOW(),
                resource_id = CASE WHEN resource_id = '' AND %s <> '' THEN %s ELSE resource_id END,
                updated_at = NOW()
            WHERE id = %s
            """,
            (resource_id[:200], resource_id[:200], channel["id"]),
        )

    if resource_state == "sync":
        return {"ok": True, "state": "sync", "channel_id": channel_id}, 200

    res = sync_google_channel_incremental(channel_id, fetcher=fetcher)
    return res, 200 if res.get("ok") else 400


def renew_expiring_watch_channels(
    hours_ahead: int = 48,
    watcher=None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Renew active Google Calendar watch channels expiring within `hours_ahead` hours (default 48h)."""
    ref_now = now or utc_now()
    cutoff = ref_now + timedelta(hours=max(1, int(hours_ahead)))
    expiring = query_all(
        """
        SELECT * FROM calendar_watch_channels
        WHERE is_active = TRUE AND provider = 'google_calendar' AND expires_at <= %s
        ORDER BY expires_at ASC
        """,
        (cutoff,),
    )
    if not expiring:
        return {"ok": True, "renewed": 0, "errors": 0}

    conn = get_connection_raw("google_calendar")
    live_allowed = bool(conn and conn.get("is_enabled") and not _sandbox_or_testing(conn))
    app_base = ""
    if has_app_context():
        app_base = str(current_app.config.get("APP_BASE_URL") or "").strip().rstrip("/")

    renewed = 0
    errors = 0
    for old_ch in expiring:
        new_channel_id = f"sz-gcal-{old_ch['user_id']}-{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        new_resource_id = old_ch.get("resource_id") or f"sim-res-{secrets.token_hex(6)}"
        new_expires_at = ref_now + timedelta(days=7)

        if watcher is not None:
            try:
                w_res = watcher(old_ch, new_channel_id, raw_token)
                if not w_res or not w_res.get("ok"):
                    errors += 1
                    continue
                new_resource_id = str(w_res.get("resource_id") or new_resource_id)[:200]
                if w_res.get("expires_at"):
                    new_expires_at = w_res["expires_at"]
            except Exception as exc:
                logger.warning("Watch channel renewal callback failed for %s: %s", old_ch["channel_id"], exc)
                errors += 1
                continue
        elif live_allowed and app_base.startswith("https://"):
            token = _token_of("google_calendar")
            if not token:
                errors += 1
                continue
            cal_id = quote((old_ch.get("calendar_id") or "primary").strip(), safe="")
            body = json.dumps({
                "id": new_channel_id,
                "type": "web_hook",
                "address": f"{app_base}/api/v1/webhooks/google-calendar",
                "token": raw_token,
            }).encode("utf-8")
            code, raw, token = _authorized_request(
                "google_calendar",
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events/watch",
                token,
                "Bearer {token}",
                "POST",
                body,
                {"Content-Type": "application/json"},
                12,
            )
            if code >= 400:
                errors += 1
                continue
            try:
                remote = _json_object(raw)
                new_resource_id = str(remote.get("resourceId") or new_resource_id)[:200]
                if remote.get("expiration"):
                    new_expires_at = datetime.fromtimestamp(int(remote["expiration"]) / 1000.0, tz=timezone.utc)
            except (ValueError, TypeError):
                pass

        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE calendar_watch_channels SET is_active = FALSE, updated_at = NOW() WHERE id = %s",
                (old_ch["id"],),
            )
            cur.execute(
                """
                INSERT INTO calendar_watch_channels
                    (user_id, provider, calendar_id, channel_id, resource_id, token_hash, expires_at, sync_token_encrypted, is_active, last_synced_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s)
                RETURNING id
                """,
                (
                    old_ch["user_id"],
                    old_ch["provider"],
                    old_ch["calendar_id"],
                    new_channel_id,
                    new_resource_id,
                    token_hash,
                    new_expires_at,
                    old_ch.get("sync_token_encrypted") or "",
                    old_ch.get("last_synced_at"),
                ),
            )
            new_row_id = cur.fetchone()["id"]
            log_audit(
                "calendar_watch_renewed",
                "calendar_watch_channel",
                new_row_id,
                old_data={"channel_id": old_ch["channel_id"], "expires_at": old_ch["expires_at"].isoformat() if old_ch.get("expires_at") else ""},
                new_data={"channel_id": new_channel_id, "expires_at": new_expires_at.isoformat()},
                cur=cur,
            )
        renewed += 1

    record_integration_event(
        "google_calendar",
        "calendar.watch_renewal",
        {"renewed": renewed, "errors": errors, "hours_ahead": hours_ahead},
        status="sent" if errors == 0 else "failed",
    )
    return {"ok": errors == 0, "renewed": renewed, "errors": errors}


def push_meeting_to_google_calendar(meeting_id: int, actor_id: int | None = None) -> dict[str, Any]:
    """Push an ERP `meetings` row to Google Calendar (`safe_http_request` when live, simulated otherwise)."""
    meeting = query_one(
        """
        SELECT m.*, p.full_name AS person_name, p.email AS person_email
        FROM meetings m
        LEFT JOIN crm_people p ON p.id = m.person_id
        WHERE m.id = %s
        """,
        (meeting_id,),
    )
    if not meeting:
        return {"ok": False, "error": "Meeting not found"}

    conn = get_connection_raw("google_calendar")
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "error": "Google Calendar adapter is disabled"}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    bad = _credentials_unreadable("google_calendar", conn, sec)
    if bad:
        return bad

    cfg = conn.get("config_json") or {}
    cal_id = quote((cfg.get("calendar_id") or "primary").strip(), safe="")
    token = (sec.get("access_token") or "").strip()
    existing_link = query_one(
        "SELECT * FROM external_object_links WHERE provider = 'google_calendar' AND entity_kind = 'meeting' AND entity_id = %s",
        (meeting_id,),
    )
    title = f"{meeting.get('event_type_name') or 'Call'} - {meeting.get('person_name') or 'Lead'}"
    simulated = True
    ext_id = (existing_link or {}).get("external_id") or f"sz-sim-mtg-{meeting_id}"
    ext_url = (existing_link or {}).get("external_container_id") or ""

    if not _sandbox_or_testing(conn) and token:
        payload: dict[str, Any] = {
            "summary": title[:240],
            "location": meeting.get("join_url") or "Online",
            "description": f"Calendly/ERP meeting #{meeting_id}\n{meeting.get('external_uri') or ''}".strip(),
            "start": {"dateTime": meeting["starts_at"].astimezone(timezone.utc).isoformat()},
            "end": {"dateTime": meeting["ends_at"].astimezone(timezone.utc).isoformat()},
        }
        if meeting.get("person_email"):
            payload["attendees"] = [{"email": meeting["person_email"]}]
        base = f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events"
        if existing_link and existing_link.get("external_id") and not existing_link["external_id"].startswith("sz-sim-"):
            code, raw, token = _authorized_request(
                "google_calendar",
                f"{base}/{quote(existing_link['external_id'], safe='')}",
                token,
                "Bearer {token}",
                "PATCH",
                json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"},
                12,
            )
        else:
            code, raw, token = _authorized_request(
                "google_calendar",
                base,
                token,
                "Bearer {token}",
                "POST",
                json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json"},
                12,
            )
        if code >= 400:
            return {"ok": False, "error": f"Google Calendar push HTTP {code}"}
        try:
            remote = _json_object(raw)
        except ValueError:
            return {"ok": False, "error": "Google Calendar push returned an invalid response"}
        ext_id = str(remote.get("id") or ext_id)[:200]
        ext_url = safe_external_url(remote.get("htmlLink") or "")
        simulated = False

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO external_object_links (provider, entity_kind, entity_id, external_id, external_container_id, last_direction, last_synced_at)
            VALUES ('google_calendar', 'meeting', %s, %s, %s, 'push', NOW())
            ON CONFLICT (provider, entity_kind, entity_id)
            DO UPDATE SET external_id = EXCLUDED.external_id,
                          external_container_id = EXCLUDED.external_container_id,
                          last_direction = 'push',
                          last_synced_at = NOW()
            """,
            (meeting_id, ext_id, ext_url),
        )
        log_audit("meeting_pushed_google_calendar", "meeting", meeting_id, actor_id=actor_id, new_data={"external_id": ext_id, "simulated": simulated}, cur=cur)

    record_integration_event(
        "google_calendar",
        "meeting.push",
        {"meeting_id": meeting_id, "external_id": ext_id, "simulated": simulated},
        status="simulated" if simulated else "sent",
    )
    return {"ok": True, "meeting_id": meeting_id, "external_id": ext_id, "external_url": ext_url, "simulated": simulated}
