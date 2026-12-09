"""ZKTeco K40 Attendance Integration, Push Endpoint, Unmapped Queue & Midnight-Crossing Shift Engine."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, g, has_app_context, jsonify, render_template, request
from psycopg import errors as pg_errors

from app.approvals import create_approval_request
from app.audit import log_audit, push_notification
from app.auth import require_recent_auth
from app.crypto_vault import decrypt_credentials, encrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission, require_module
from app.settings_engine import get_setting
from app.throttle import SharedFailureThrottle
from app.utils import DHAKA_TZ, UTC_TZ, get_json_object, insecure_dev_allowed, utc_now
from sync_agent.zk_pull import overlap_start, validate_device_host, validate_device_port

attendance_bp = Blueprint("attendance", __name__)
logger = logging.getLogger("storyzenic.attendance")

MAX_PUNCHES_PER_REQUEST = 1000
INGEST_CHUNK_SIZE = 1000
MAX_DRIFT_SECONDS = 86400
MIN_DEVICE_TOKEN_LENGTH = 32
MAX_COMM_KEY = 999999
CORRECTION_MAX_BACKDAYS = 31
LATE_AUTOMATION_MAX_AGE_DAYS = 3
MAP_RECOMPUTE_DAYS = 92
MAX_MAP_RECOMPUTE_DATES = 200
MAX_INLINE_RECOMPUTE_DATES = 300
MAX_REJECTED_DETAILS = MAX_PUNCHES_PER_REQUEST
DEFAULT_MAX_PUNCH_AGE_DAYS = 400
DRIFT_RECENT_HOURS = 24
ENV_MAX_PUNCH_AGE_DAYS = "ATTENDANCE_MAX_PUNCH_AGE_DAYS"
ENV_PULSE_ALLOW_HTTP_KEY = "ZKTECO_PULSE_ALLOW_HTTP_KEY"
REGISTER_PAGE_SIZE = 100
DEVICE_LOCK_NAMESPACE = 41070
REGISTER_DEFAULT_DAYS = 30
PULSE_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
PULL_OVERLAP_MINUTES = 60

_PLACEHOLDER_SALTS = {"", "dev-salt", "change-me", "change-me-device-salt", "replace-me"}
_DEVICE_NAME_RE = re.compile(r"^[\w .\-:()#/&]{1,80}$")
_BADGE_RE = re.compile(r"^[\w.\-]{1,64}$")
_TRUTHY = ("1", "true", "yes")
_CORRECTION_TYPES = ("missing_punch", "remote_checkin", "time_fix", "channel_conflict")
_PRIVILEGED_ROLES = ("owner", "pm", "accounts")

device_auth_throttle = SharedFailureThrottle("device_auth", max_failures=20, window_seconds=300)


def _insecure_dev_allowed() -> bool:
    testing = bool(has_app_context() and current_app.config.get("TESTING"))
    return testing or insecure_dev_allowed()


def mock_attendance_allowed() -> bool:
    """Mock K40 sync writes synthetic punches; never honoured when FLASK_ENV=production, whatever the flag says."""
    testing = bool(has_app_context() and current_app.config.get("TESTING"))
    if testing:
        return True
    return os.environ.get("ALLOW_MOCK_ATTENDANCE", "0").strip().lower() in _TRUTHY and not _is_production()


def hash_device_token(raw_token: str) -> str:
    salt = (os.environ.get("DEVICE_PUSH_SHARED_SALT") or "").strip()
    if salt in _PLACEHOLDER_SALTS:
        if not _insecure_dev_allowed():
            raise RuntimeError("DEVICE_PUSH_SHARED_SALT must be set to a non-placeholder secret")
        salt = salt or "dev-salt"
    return hashlib.sha256(f"{salt}:{raw_token}".encode("utf-8")).hexdigest()


def _query_date(name: str, default: date) -> date:
    raw = (request.args.get(name) or "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return default


def _query_page() -> int:
    try:
        return max(1, min(10_000, int(request.args.get("page", "1"))))
    except ValueError:
        return 1


def _business_tz() -> ZoneInfo:
    name = str(get_setting("attendance", "timezone", "Asia/Dhaka") or "Asia/Dhaka")
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("Invalid attendance timezone %r; using Asia/Dhaka", name)
        return DHAKA_TZ


def business_today() -> date:
    """Today's date in the configurable business timezone (the same zone shifts are evaluated in)."""
    return utc_now().astimezone(_business_tz()).date()


def _is_attendance_manager(user: dict) -> bool:
    from app.rbac import is_superadmin_user

    return is_superadmin_user(user) or has_permission(user, "attendance", "approve")


def get_device_comm_key(device: dict) -> int:
    enc = (device.get("comm_key_encrypted") or "").strip()
    if enc:
        raw = decrypt_credentials(enc).get("comm_key", "")
        try:
            return int(raw)
        except (TypeError, ValueError):
            logger.error("Device %s comm key could not be decrypted", device.get("id"))
            raise ValueError("Device comm key is unreadable; re-enter it") from None
    return int(device.get("comm_key") or 0)


def _encrypt_comm_key(value: int) -> str:
    return encrypt_credentials({"comm_key": str(value)}) if value else ""


def _get_employee_shift(cur, emp_id: int, work_date: date) -> dict:
    cur.execute(
        """
        SELECT s.* FROM shift_assignments sa
        JOIN shifts s ON s.id = sa.shift_id
        WHERE sa.employee_id = %s AND sa.effective_from <= %s AND (sa.effective_to IS NULL OR sa.effective_to >= %s)
        ORDER BY sa.effective_from DESC LIMIT 1
        """,
        (emp_id, work_date, work_date),
    )
    row = cur.fetchone()
    if row:
        return row
    cur.execute("SELECT * FROM shifts WHERE is_default = TRUE LIMIT 1")
    return cur.fetchone()


def _shift_local_bounds(shift: dict | None, work_date: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    st_time: time = shift["start_time"] if shift else time(10, 0)
    en_time: time = shift["end_time"] if shift else time(19, 0)
    crosses = bool(shift and shift["crosses_midnight"])
    local_start = datetime.combine(work_date, st_time, tzinfo=tz)
    local_end = datetime.combine(work_date + timedelta(days=1 if crosses else 0), en_time, tzinfo=tz)
    return local_start, local_end


def _punch_window_utc(cur, employee_id: int, work_date: date, shift: dict | None, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[start-4h, end+6h] clipped to the midpoint between neighbouring shifts so one punch never counts in two days."""
    local_start, local_end = _shift_local_bounds(shift, work_date, tz)
    lo = local_start - timedelta(hours=4)
    hi = local_end + timedelta(hours=6)
    prev_shift = _get_employee_shift(cur, employee_id, work_date - timedelta(days=1))
    _, prev_end = _shift_local_bounds(prev_shift, work_date - timedelta(days=1), tz)
    if prev_end < local_start:
        lo = max(lo, prev_end + (local_start - prev_end) / 2)
    next_shift = _get_employee_shift(cur, employee_id, work_date + timedelta(days=1))
    next_start, _ = _shift_local_bounds(next_shift, work_date + timedelta(days=1), tz)
    if next_start > local_end:
        hi = min(hi, local_end + (next_start - local_end) / 2)
    return lo.astimezone(UTC_TZ), hi.astimezone(UTC_TZ)


def _setting_int(module: str, key: str, fallback: int) -> int:
    try:
        return int(get_setting(module, key, fallback))
    except (TypeError, ValueError):
        return fallback


def _stop_timer_on_checkout_event(cur, employee_id: int, work_date: date, fallback_out_utc: datetime | None = None, actor_id: int | None = None) -> None:
    """Stop any running timer when an attendance check_out occurs after timer start (spec 03 §3.7)."""
    cur.execute(
        "SELECT id, started_at FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
        (employee_id,),
    )
    active = cur.fetchone()
    if not active:
        return
    cur.execute(
        """
        SELECT are.occurred_at_utc
        FROM attendance_raw_events are
        JOIN attendance_channel_identities aci
          ON aci.channel_id = are.channel_id AND aci.external_subject = are.external_subject AND aci.is_active = TRUE
        WHERE aci.employee_id = %s
          AND are.event_kind = 'check_out'
          AND are.occurred_at_utc > %s
          AND (are.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::date = %s
        ORDER BY are.occurred_at_utc ASC
        LIMIT 1
        """,
        (employee_id, active["started_at"], work_date),
    )
    ev = cur.fetchone()
    out_ts = ev["occurred_at_utc"] if ev else fallback_out_utc
    if out_ts and out_ts > active["started_at"]:
        from app.work_service import auto_stop_employee_timer

        auto_stop_employee_timer(cur, employee_id, actor_id, end_at=out_ts, auto_stopped=True, reason="attendance_check_out")


def recompute_attendance_day(cur, employee_id: int, work_date: date, shift_tz: ZoneInfo | None = None) -> dict:
    """Compute daily attendance from raw_punches/channels and approved corrections using shift rules.

    Routes according to `ATTENDANCE_ENGINE` ('legacy', 'shadow', or 'v2').
    """
    from app.attendance_engine import attendance_engine_mode, reconcile_day, shadow_compare_day

    mode = attendance_engine_mode()
    if mode == "v2":
        res = reconcile_day(cur, employee_id, work_date, shift_tz=shift_tz, write_db=True)
        _stop_timer_on_checkout_event(cur, employee_id, work_date, fallback_out_utc=res.get("last_out_utc") if res else None)
        return res

    biz_tz = _business_tz()
    cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (employee_id, work_date.toordinal()))
    cur.execute("SELECT * FROM employees WHERE id = %s", (employee_id,))
    emp = cur.fetchone()
    shift = _get_employee_shift(cur, employee_id, work_date)

    cur.execute("SELECT * FROM holidays WHERE holiday_date = %s", (work_date,))
    holiday = cur.fetchone()
    cur.execute(
        "SELECT * FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved' LIMIT 1",
        (employee_id, work_date),
    )
    leave = cur.fetchone()

    weekly_hol = (shift["weekly_holiday"] if shift and shift["weekly_holiday"] else None) or str(get_setting("attendance", "weekly_holiday", "Friday"))
    is_weekend = work_date.strftime("%A").lower() == weekly_hol.lower()

    local_start, local_end = _shift_local_bounds(shift, work_date, biz_tz)
    window_start_utc, window_end_utc = _punch_window_utc(cur, employee_id, work_date, shift, biz_tz)
    sched_start_utc = local_start.astimezone(UTC_TZ)
    sched_end_utc = local_end.astimezone(UTC_TZ)

    punches: list[dict] = []
    duid = (emp["device_user_id"] if emp else None) or ""
    cur.execute(
        """
        SELECT COALESCE(rp.corrected_time_utc, rp.punch_time_utc) AS punch_time_utc, rp.source
        FROM raw_punches rp
        WHERE rp.punch_time_utc >= %s AND rp.punch_time_utc <= %s
          AND COALESCE(rp.corrected_time_utc, rp.punch_time_utc) >= %s
          AND COALESCE(rp.corrected_time_utc, rp.punch_time_utc) <= %s
          AND (%s OR rp.source <> 'mock')
          AND (
                (rp.device_user_id = %s
                 AND EXISTS (SELECT 1 FROM devices dv WHERE dv.id = rp.device_id AND dv.legacy_badge_fallback)
                 AND NOT EXISTS (
                    SELECT 1 FROM device_user_map m2
                    WHERE m2.device_id = rp.device_id AND m2.device_user_id = rp.device_user_id AND m2.employee_id <> %s))
                OR EXISTS (
                    SELECT 1 FROM device_user_map m
                    WHERE m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id AND m.employee_id = %s)
          )
        ORDER BY 1 ASC
        """,
        (
            window_start_utc - timedelta(days=1),
            window_end_utc + timedelta(days=1),
            window_start_utc,
            window_end_utc,
            mock_attendance_allowed(),
            duid,
            employee_id,
            employee_id,
        ),
    )
    punches.extend(cur.fetchall())
    punches.sort(key=lambda p: p["punch_time_utc"])

    cur.execute(
        """
        SELECT requested_in_utc, requested_out_utc, correction_type FROM punch_corrections
        WHERE employee_id = %s AND work_date = %s AND status = 'approved' ORDER BY id
        """,
        (employee_id, work_date),
    )
    corrections = cur.fetchall()
    fix_in = fix_out = None
    for corr in corrections:
        if corr["correction_type"] == "time_fix":
            fix_in = corr["requested_in_utc"] or fix_in
            fix_out = corr["requested_out_utc"] or fix_out
    if fix_in is not None and punches:
        punches = punches[1:]
    if fix_out is not None and punches:
        punches = punches[:-1]
    for corr in corrections:
        for ts in (corr["requested_in_utc"], corr["requested_out_utc"]):
            if ts is not None:
                punches.append({"punch_time_utc": ts, "source": "correction"})
    punches.sort(key=lambda p: p["punch_time_utc"])

    cur.execute("SELECT value_json FROM system_settings WHERE key = 'duplicate_punch_merge_minutes'")
    merge_row = cur.fetchone()
    merge_default = get_setting("attendance", "duplicate_punch_merge_minutes", 2)
    merge_val = merge_row["value_json"] if merge_row else None
    if isinstance(merge_val, dict):
        merge_val = merge_val.get("minutes", merge_default)
    try:
        merge_min = int(merge_val if merge_val is not None else merge_default)
    except (TypeError, ValueError):
        merge_min = int(merge_default)

    deduped: list[dict] = []
    for p in punches:
        if not deduped or (p["punch_time_utc"] - deduped[-1]["punch_time_utc"]).total_seconds() > merge_min * 60:
            deduped.append(p)

    if leave:
        day_off_status = "on_leave"
    elif holiday:
        day_off_status = "holiday"
    elif is_weekend:
        day_off_status = "weekend"
    else:
        day_off_status = None

    if not deduped:
        status = day_off_status or "absent"
        first_in, last_out = None, None
        worked_min, late_min, ot_min = 0, 0, 0
        src = "schedule"
    else:
        first_in = deduped[0]["punch_time_utc"]
        last_out = deduped[-1]["punch_time_utc"]
        worked_min = max(0, int((last_out - first_in).total_seconds() // 60))
        src = deduped[0]["source"]

        if day_off_status:
            status = day_off_status
            late_min = 0
            ot_min = 0 if leave else worked_min
        else:
            grace_min = int(shift["grace_minutes"] if shift else get_setting("attendance", "grace_minutes", 15))
            late_sec = (first_in - sched_start_utc).total_seconds()
            late_min = max(0, int(late_sec // 60)) if late_sec > grace_min * 60 else 0

            shift_len_min = max(0, int((sched_end_utc - sched_start_utc).total_seconds() // 60))
            thr_hours = shift["ot_threshold_hours"] if shift and shift["ot_threshold_hours"] is not None else None
            ot_thresh_min = int(float(thr_hours) * 60) if thr_hours is not None else (shift_len_min or int(float(get_setting("attendance", "ot_threshold_hours", 9.0)) * 60))
            ot_worked_min = max(0, int((last_out - max(first_in, sched_start_utc)).total_seconds() // 60))
            ot_min = max(0, ot_worked_min - ot_thresh_min)

            half_day_min = int(float(shift["half_day_hours"] if shift else get_setting("attendance", "half_day_hours", 4.5)) * 60)
            missing_out_grace = _setting_int("attendance", "missing_out_grace_minutes", 120)
            if len(deduped) == 1 and not corrections and utc_now() > sched_end_utc + timedelta(minutes=missing_out_grace):
                status = "missing_out"
            elif worked_min > 0 and len(deduped) > 1 and worked_min < half_day_min and not corrections:
                status = "half_day"
            elif late_min > 0:
                status = "late"
            else:
                status = "present"

    cur.execute(
        """
        INSERT INTO attendance_days
            (employee_id, work_date, shift_id, first_in_utc, last_out_utc, worked_minutes, ot_minutes, late_minutes, status, source)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (employee_id, work_date) DO UPDATE SET
            shift_id = EXCLUDED.shift_id,
            first_in_utc = EXCLUDED.first_in_utc,
            last_out_utc = EXCLUDED.last_out_utc,
            worked_minutes = EXCLUDED.worked_minutes,
            ot_minutes = EXCLUDED.ot_minutes,
            late_minutes = EXCLUDED.late_minutes,
            status = EXCLUDED.status,
            source = EXCLUDED.source,
            updated_at = NOW()
        WHERE attendance_days.locked_by_payroll = FALSE
        RETURNING *
        """,
        (employee_id, work_date, shift["id"] if shift else None, first_in, last_out, worked_min, ot_min, late_min, status, src),
    )
    row = cur.fetchone()
    _stop_timer_on_checkout_event(cur, employee_id, work_date)
    if mode == "shadow" and row:
        try:
            shadow_compare_day(cur, employee_id, work_date, row)
        except Exception:
            logger.warning("attendance shadow compare failed for emp=%s date=%s", employee_id, work_date, exc_info=True)
    return row


def _sanitize_drift(value) -> tuple[int, int]:
    """Return (drift_to_apply, drift_to_record); out-of-range or invalid values are never applied."""
    try:
        raw = int(value or 0)
    except (TypeError, ValueError):
        return 0, 0
    recorded = max(-2_000_000_000, min(2_000_000_000, raw))
    applied = raw if abs(raw) <= MAX_DRIFT_SECONDS else 0
    return applied, recorded


def _drift_is_historical(punch_utc: datetime, device: dict, now_utc: datetime) -> bool:
    """Current clock drift applies only to punches since the previous sync (or the last day, on a first sync)."""
    last_sync = device.get("last_sync_at")
    if last_sync is not None:
        if getattr(last_sync, "tzinfo", None) is None:
            last_sync = last_sync.replace(tzinfo=UTC_TZ)
        return punch_utc < last_sync - timedelta(minutes=PULL_OVERLAP_MINUTES)
    return punch_utc < now_utc - timedelta(hours=DRIFT_RECENT_HOURS)


def _max_punch_age_days() -> int:
    try:
        return max(1, int(os.environ.get(ENV_MAX_PUNCH_AGE_DAYS, str(DEFAULT_MAX_PUNCH_AGE_DAYS))))
    except ValueError:
        return DEFAULT_MAX_PUNCH_AGE_DAYS


def _punch_floor(device: dict, now_utc: datetime) -> datetime:
    """Oldest accepted punch time: bounded by a global age cap and, once the device has history, by its own watermark."""
    floor = now_utc - timedelta(days=_max_punch_age_days())
    last = device.get("last_punch_utc")
    if last is not None:
        floor = max(floor, last - timedelta(days=MAP_RECOMPUTE_DAYS))
    return floor


def _parse_punch(p, dev_tz: ZoneInfo, now_utc: datetime, mock_ok: bool, floor: datetime | None = None) -> tuple[dict | None, str]:
    if not isinstance(p, dict):
        return None, "not_an_object"
    duid = str(p.get("device_user_id") or p.get("badge_number") or "").strip()
    raw_ts = p.get("punch_time_local") or p.get("punch_time")
    if not duid or not raw_ts:
        return None, "missing_fields"
    if not _BADGE_RE.fullmatch(duid):
        return None, "invalid_device_user_id"
    try:
        dt = datetime.fromisoformat(raw_ts) if isinstance(raw_ts, str) else raw_ts
        if not isinstance(dt, datetime):
            return None, "invalid_timestamp"
        if dt.tzinfo is not None:
            dt_utc = dt.astimezone(UTC_TZ)
            dt_local = dt.astimezone(dev_tz).replace(tzinfo=None)
        else:
            dt_local = dt
            dt_utc = dt.replace(tzinfo=dev_tz).astimezone(UTC_TZ)
        raw_status = int(p.get("raw_status", p.get("punch_state", 0)) or 0)
    except (TypeError, ValueError, OverflowError):
        return None, "invalid_value"
    if dt_utc.year < 2000 or dt_utc > now_utc + timedelta(days=1):
        return None, "timestamp_out_of_range"
    if floor is not None and dt_utc < floor:
        return None, "timestamp_too_old"
    if not (0 <= raw_status <= 255):
        return None, "invalid_status"
    raw_src = str(p.get("source") or "zk_k40").strip().lower()
    if raw_src == "mock":
        if not mock_ok:
            return None, "mock_source_not_allowed"
        src = "mock"
    else:
        src = "zk_k40"
    return {"duid": duid, "utc": dt_utc, "local": dt_local, "status": raw_status, "source": src}, ""


def _resolve_employee(cur, cache: dict, device: dict, duid: str) -> int | None:
    """Resolve a badge through the per-device map; the legacy global badge applies only to devices flagged for it."""
    device_id = device["id"]
    key = (device_id, duid)
    if key in cache:
        return cache[key]
    cur.execute("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = %s", (device_id, duid))
    row = cur.fetchone()
    if row:
        emp_id = row["employee_id"]
    elif device.get("legacy_badge_fallback", True):
        cur.execute("SELECT id FROM employees WHERE device_user_id = %s", (duid,))
        row = cur.fetchone()
        emp_id = row["id"] if row else None
    else:
        emp_id = None
    cache[key] = emp_id
    return emp_id


def ingest_raw_punches(
    device: dict,
    punches: list[dict],
    clock_drift_seconds: int | None = 0,
    record_count: int | None = None,
    pull_error: str | None = None,
) -> dict:
    """Shared ingestion pipeline for both local pyzk pull and HTTPS LAN Sync Agent push.

    Each punch is validated independently; invalid punches are skipped and reported in `rejected`.
    The dedupe key is the uncorrected device timestamp; drift-corrected UTC is stored in `corrected_time_utc`.
    A punch may carry its own `clock_drift_seconds` (measured when it was pulled); otherwise the request-level drift applies.
    `clock_drift_seconds=None` means the device clock could not be read, so the stored drift is left untouched, and
    `pull_error` marks the device offline while still recording that the agent is alive.
    """
    tz_name = device.get("timezone") or "Asia/Dhaka"
    dev_tz = ZoneInfo(tz_name)
    drift_known = clock_drift_seconds is not None and not pull_error
    drift_apply, drift_record = _sanitize_drift(clock_drift_seconds if drift_known else 0)
    mock_ok = mock_attendance_allowed()
    now_utc = utc_now()
    floor = _punch_floor(device, now_utc)
    inserted = 0
    duplicates = 0
    rejected: list[dict] = []
    rejected_total = 0
    unmapped_users: set[str] = set()
    affected_emp_dates: set[tuple[int, date]] = set()
    max_punch_utc: datetime | None = None
    emp_cache: dict = {}
    locked_days_skipped = 0
    biz_tz = _business_tz()

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM devices WHERE id = %s FOR UPDATE", (device["id"],))
        prev_device = cur.fetchone()
        prev_status = prev_device["status"] if prev_device else ""
        for idx, p in enumerate(punches):
            parsed, reason = _parse_punch(p, dev_tz, now_utc, mock_ok, floor)
            if parsed is None:
                rejected_total += 1
                if len(rejected) < MAX_REJECTED_DETAILS:
                    rejected.append({"index": idx, "reason": reason})
                continue
            explicit = p.get("clock_drift_seconds")
            if p.get("drift_unknown") is True or _drift_is_historical(parsed["utc"], device, now_utc):
                punch_drift, drift_unknown = 0, True
            elif explicit is not None:
                punch_drift, drift_unknown = _sanitize_drift(explicit)[0], False
            else:
                punch_drift, drift_unknown = drift_apply, False
            corrected_utc = parsed["utc"] - timedelta(seconds=punch_drift)
            cur.execute(
                """
                INSERT INTO raw_punches
                    (device_id, device_user_id, punch_time_utc, punch_time_local, raw_status, source, corrected_time_utc, drift_seconds_applied, drift_unknown)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (device_id, device_user_id, punch_time_utc) DO NOTHING
                RETURNING id
                """,
                (device["id"], parsed["duid"], parsed["utc"], parsed["local"], parsed["status"], parsed["source"], corrected_utc, punch_drift, drift_unknown),
            )
            if cur.fetchone():
                inserted += 1
            else:
                duplicates += 1
            if max_punch_utc is None or parsed["utc"] > max_punch_utc:
                max_punch_utc = parsed["utc"]

            emp_id = _resolve_employee(cur, emp_cache, device, parsed["duid"])
            if emp_id is None:
                unmapped_users.add(parsed["duid"])
            else:
                biz_day = corrected_utc.astimezone(biz_tz).date()
                for offset in (-1, 0, 1):
                    affected_emp_dates.add((emp_id, biz_day + timedelta(days=offset)))

        late_events: list[tuple[int, date, int]] = []
        ordered_dates = sorted(affected_emp_dates, key=lambda x: (x[1], x[0]), reverse=True)
        inline, deferred = ordered_dates[:MAX_INLINE_RECOMPUTE_DATES], ordered_dates[MAX_INLINE_RECOMPUTE_DATES:]
        failed_days: list[tuple[int, date]] = []
        for emp_id, wdate in sorted(inline):
            cur.execute("SAVEPOINT sz_ingest_recompute")
            try:
                day_rec = recompute_attendance_day(cur, emp_id, wdate)
            except Exception:
                logger.exception("Attendance recompute failed for employee %s on %s; raw punches kept, retry deferred", emp_id, wdate)
                cur.execute("ROLLBACK TO SAVEPOINT sz_ingest_recompute")
                failed_days.append((emp_id, wdate))
                day_rec = None
            cur.execute("RELEASE SAVEPOINT sz_ingest_recompute")
            if day_rec is None:
                locked_days_skipped += 1
            elif day_rec["status"] == "late" and (now_utc.date() - wdate).days <= LATE_AUTOMATION_MAX_AGE_DAYS:
                late_events.append((emp_id, wdate, day_rec["late_minutes"]))
        deferred = deferred + failed_days
        if deferred:
            cur.executemany(
                "INSERT INTO attendance_recompute_queue (employee_id, work_date) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                deferred,
            )

        drift_warn = drift_known and abs(drift_record) > 120
        if pull_error:
            new_status = "offline"
        else:
            new_status = "warning" if drift_warn else "online"
        cur.execute(
            """
            UPDATE devices
            SET last_sync_at = NOW(),
                last_record_count = COALESCE(%s, last_record_count + %s),
                clock_drift_seconds = CASE WHEN %s THEN %s ELSE clock_drift_seconds END,
                status = %s,
                last_error = COALESCE(%s::text, ''),
                last_punch_utc = CASE WHEN %s::timestamptz IS NULL THEN last_punch_utc
                                      ELSE GREATEST(COALESCE(last_punch_utc, '-infinity'::timestamptz), %s::timestamptz) END
            WHERE id = %s
            """,
            (
                record_count,
                inserted,
                drift_known,
                drift_record,
                new_status,
                _public_agent_error(pull_error),
                max_punch_utc,
                max_punch_utc,
                device["id"],
            ),
        )
        if drift_warn and prev_status != "warning":
            drift_title = f"Clock Drift Warning: {device['name']}"
            cur.execute(
                "SELECT 1 FROM notifications WHERE title = %s AND created_at > NOW() - INTERVAL '12 hours' LIMIT 1",
                (drift_title,),
            )
            if not cur.fetchone():
                push_notification(
                    title=drift_title,
                    body=f"Device clock drift is {drift_record}s (>120s threshold).",
                    link="/attendance",
                    severity="warn",
                    role_code="pm",
                    commit=False,
                )
        if locked_days_skipped:
            lock_title = f"Attendance punches for a finalized payroll month: {device['name']}"
            cur.execute(
                "SELECT 1 FROM notifications WHERE title = %s AND created_at > NOW() - INTERVAL '12 hours' LIMIT 1",
                (lock_title,),
            )
            if not cur.fetchone():
                push_notification(
                    title=lock_title,
                    body=f"{locked_days_skipped} attendance day(s) were locked or left unchanged because payroll for that month is already finalized.",
                    link="/attendance",
                    severity="warn",
                    role_code="accounts",
                    commit=False,
                )

    if late_events:
        from app.automation_engine import trigger_automations

        for emp_id, wdate, late_minutes in late_events:
            trigger_automations(
                "attendance.late",
                {"entity_type": "employee", "entity_id": emp_id, "employee_id": emp_id, "work_date": wdate.isoformat(), "late_minutes": late_minutes},
                idempotency_key_base=f"att.late:{emp_id}:{wdate.isoformat()}",
                execute_inline=False,
            )

    return {
        "inserted": inserted,
        "duplicates": duplicates,
        "rejected": rejected_total,
        "rejected_details": rejected,
        "unmapped_user_ids": sorted(unmapped_users),
        "recomputed_days": len(inline) - len(failed_days),
        "deferred_days": len(deferred),
        "recompute_failures": len(failed_days),
        "clock_drift_warning": bool(drift_warn),
        "locked_days_skipped": locked_days_skipped,
        "rejected_indices": [d["index"] for d in rejected],
    }


def _public_agent_error(pull_error: str | None) -> str | None:
    """Store only a short, control-character-free agent-reported device error."""
    if not pull_error:
        return None
    return re.sub(r"[^\w .:()/\-]", "", str(pull_error))[:200] or "device unreachable"


def _merge_ingest_results(parts: list[dict]) -> dict:
    out = {
        "inserted": 0, "duplicates": 0, "rejected": 0, "rejected_details": [], "rejected_indices": [],
        "unmapped_user_ids": [], "recomputed_days": 0, "deferred_days": 0, "recompute_failures": 0,
        "clock_drift_warning": False, "locked_days_skipped": 0,
    }
    unmapped: set[str] = set()
    for r in parts:
        out["inserted"] += r["inserted"]
        out["duplicates"] += r["duplicates"]
        out["rejected"] += r["rejected"]
        out["recomputed_days"] += r["recomputed_days"]
        out["deferred_days"] += r.get("deferred_days", 0)
        out["recompute_failures"] += r.get("recompute_failures", 0)
        out["locked_days_skipped"] += r.get("locked_days_skipped", 0)
        out["rejected_details"].extend(r["rejected_details"])
        out["rejected_indices"].extend(r.get("rejected_indices") or [d["index"] for d in r["rejected_details"]])
        out["clock_drift_warning"] = out["clock_drift_warning"] or r["clock_drift_warning"]
        unmapped.update(r["unmapped_user_ids"])
    out["rejected_details"] = out["rejected_details"][:MAX_REJECTED_DETAILS]
    out["rejected_indices"] = out["rejected_indices"][:MAX_REJECTED_DETAILS]
    out["unmapped_user_ids"] = sorted(unmapped)
    return out


def ingest_punches_chunked(device: dict, punches: list[dict], clock_drift_seconds: int = 0, record_count: int | None = None) -> dict:
    if len(punches) <= INGEST_CHUNK_SIZE:
        return ingest_raw_punches(device, punches, clock_drift_seconds=clock_drift_seconds, record_count=record_count)
    parts = [
        ingest_raw_punches(device, punches[i : i + INGEST_CHUNK_SIZE], clock_drift_seconds=clock_drift_seconds, record_count=record_count)
        for i in range(0, len(punches), INGEST_CHUNK_SIZE)
    ]
    return _merge_ingest_results(parts)


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _is_production() -> bool:
    return (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower() == "production"


def _https_required_failure():
    if _is_production() and not request.is_secure and os.environ.get("DEVICE_PUSH_ALLOW_HTTP", "0").strip().lower() not in _TRUTHY:
        return jsonify({"error": "HTTPS is required for device ingestion"}), 400
    return None


def _device_auth_failed(reason: str, status: int):
    ip = _client_ip()
    count = device_auth_throttle.record_failure(ip)
    logger.warning("Device ingestion auth failure (%s) from %s (%s recent)", reason, ip, count)
    if count == device_auth_throttle.max_failures:
        log_audit("device_auth_lockout", "device", "", new_data={"ip": ip, "reason": reason}, source="device_ingest")
    return jsonify({"error": "Invalid device credentials" if status == 403 else reason}), status


def _parse_drift_and_count(data: dict) -> tuple[object, int | None]:
    rec = data.get("record_count")
    try:
        rec_cnt = int(rec) if rec is not None else None
    except (TypeError, ValueError):
        rec_cnt = None
    return data.get("clock_drift_seconds"), rec_cnt


@attendance_bp.route("/api/v1/attendance/push", methods=["POST"])
def api_push_punches():
    """Token-authenticated endpoint for the standalone LAN Sync Agent (sync_agent/agent.py)."""
    if device_auth_throttle.blocked(_client_ip()):
        return jsonify({"error": "Too many failed attempts; retry later"}), 429
    https_fail = _https_required_failure()
    if https_fail:
        return https_fail
    token = request.headers.get("X-Device-Token", "").strip()
    if not token:
        return _device_auth_failed("Missing X-Device-Token", 401)
    try:
        token_hash = hash_device_token(token)
    except RuntimeError:
        logger.error("DEVICE_PUSH_SHARED_SALT is not configured; device ingestion unavailable")
        return jsonify({"error": "Device ingestion is not configured"}), 503
    device = query_one("SELECT * FROM devices WHERE api_token_hash = %s", (token_hash,))
    if not device:
        return _device_auth_failed("Invalid device token", 403)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object body required"}), 400
    punches = data.get("punches") or []
    if not isinstance(punches, list):
        return jsonify({"error": "punches must be a list"}), 400
    if len(punches) > MAX_PUNCHES_PER_REQUEST:
        return jsonify({"error": f"Too many punches in one request (max {MAX_PUNCHES_PER_REQUEST})"}), 413
    drift, rec_cnt = _parse_drift_and_count(data)
    pull_error = data.get("pull_error") if isinstance(data.get("pull_error"), str) else None
    res = ingest_raw_punches(device, punches, clock_drift_seconds=drift, record_count=rec_cnt, pull_error=pull_error)
    if punches or pull_error:
        log_audit("device_sync_push", "device", device["id"], new_data=res, source="sync_agent")
    return jsonify({"ok": True, **res})


def _verify_pulse_signature(raw: bytes, secret: str, sig_hdr: str) -> tuple[bool, str]:
    ts_hdr = request.headers.get("X-ZKTeco-Timestamp", "").strip()
    require_ts = os.environ.get("ZKTECO_PULSE_REQUIRE_TIMESTAMP", "1" if _is_production() else "0").strip().lower() in _TRUTHY
    if ts_hdr:
        try:
            ts = int(ts_hdr)
        except ValueError:
            return False, "Invalid X-ZKTeco-Timestamp"
        if abs(int(utc_now().timestamp()) - ts) > 300:
            return False, "Stale X-ZKTeco-Timestamp"
        material = ts_hdr.encode("utf-8") + b"." + raw
    elif require_ts:
        return False, "X-ZKTeco-Timestamp required"
    else:
        material = raw
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_hdr), "Invalid ZKTeco webhook signature"


def _pulse_signature_key(sig_hdr: str) -> str:
    return hashlib.sha256(sig_hdr.encode("utf-8")).hexdigest()


def _pulse_signature_replayed(sig_hdr: str) -> bool:
    """True when this exact signed request was already ingested (a captured webhook cannot refresh device status again)."""
    row = query_one(
        "SELECT 1 AS seen FROM webhook_idempotency_events WHERE provider = 'zkteco_pulse' AND idempotency_key = %s",
        (_pulse_signature_key(sig_hdr),),
    )
    return row is not None


def _pulse_mark_signature_seen(sig_hdr: str) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type)
            VALUES ('zkteco_pulse', %s, 'attendance.punches_synced')
            ON CONFLICT (provider, idempotency_key) DO NOTHING
            """,
            (_pulse_signature_key(sig_hdr),),
        )


def _resolve_pulse_device(data: dict):
    """Resolve the target device strictly from identifiers inside the signed body (or the only device)."""
    dev_id = data.get("device_id")
    serial = str(data.get("device_serial") or data.get("serial_number") or "").strip()
    name = str(data.get("device_name") or "").strip()
    if dev_id is not None:
        try:
            return query_one("SELECT * FROM devices WHERE id = %s", (int(dev_id),)), True
        except (TypeError, ValueError):
            return None, True
    if serial:
        return query_one("SELECT * FROM devices WHERE serial_number = %s", (serial,)), True
    if name:
        return query_one("SELECT * FROM devices WHERE name = %s", (name,)), True
    rows = query_all("SELECT * FROM devices ORDER BY id LIMIT 2")
    if len(rows) == 1:
        return rows[0], False
    return None, False


@attendance_bp.route("/api/v1/webhooks/zkteco-pulse", methods=["POST"])
def webhook_zkteco_pulse():
    """Signed webhook receiver for ZKTeco-Pulse push events (attendance.punches_synced)."""
    if device_auth_throttle.blocked(_client_ip()):
        return jsonify({"error": "Too many failed attempts; retry later"}), 429
    https_fail = _https_required_failure()
    if https_fail:
        return https_fail

    raw = request.get_data()
    dev_token = request.headers.get("X-Device-Token", "").strip()
    sig_hdr = request.headers.get("X-ZKTeco-Signature", "").strip()
    device = None
    if dev_token:
        try:
            device = query_one("SELECT * FROM devices WHERE api_token_hash = %s", (hash_device_token(dev_token),))
        except RuntimeError:
            return jsonify({"error": "Device ingestion is not configured"}), 503
        if not device:
            return _device_auth_failed("Invalid device token", 403)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    if sig_hdr:
        secret = os.environ.get("ZKTECO_PULSE_WEBHOOK_SECRET", "").strip()
        if not secret:
            return jsonify({"error": "ZKTECO_PULSE_WEBHOOK_SECRET is not configured"}), 503
        ok, msg = _verify_pulse_signature(raw, secret, sig_hdr)
        if not ok:
            return _device_auth_failed(msg, 401)
        if _pulse_signature_replayed(sig_hdr):
            return jsonify({"ok": True, "replay": True, "inserted": 0, "duplicates": 0, "rejected": 0}), 200
        if not device:
            device, identified = _resolve_pulse_device(data)
            if not device:
                if identified:
                    return jsonify({"error": "Unknown device identifier in signed payload"}), 404
                return jsonify({"error": "Signed payload must identify the device (device_id, device_serial or device_name)"}), 400
    elif not device:
        return _device_auth_failed("Valid X-ZKTeco-Signature or X-Device-Token required", 401)

    punches = data.get("punches") or []
    if not isinstance(punches, list):
        return jsonify({"error": "punches must be a list"}), 400
    if len(punches) > MAX_PUNCHES_PER_REQUEST:
        return jsonify({"error": f"Too many punches in one request (max {MAX_PUNCHES_PER_REQUEST})"}), 413
    drift, _ = _parse_drift_and_count(data)
    res = ingest_raw_punches(device, punches, clock_drift_seconds=drift)
    if sig_hdr:
        _pulse_mark_signature_seen(sig_hdr)
    log_audit("zkteco_pulse_webhook_push", "device", device["id"], new_data=res, source="zkteco_pulse")
    return jsonify({"ok": True, **res})


_DEVICE_PUBLIC_COLUMNS = (
    "id, name, ip_address, port, timezone, transport, pulse_bridge_url, serial_number, firmware_version, last_sync_at, "
    "last_record_count, device_capacity, clock_drift_seconds, last_device_time, last_error, status, "
    "(comm_key <> 0 OR comm_key_encrypted <> '') AS has_comm_key"
)


@attendance_bp.route("/attendance")
@require_module("attendance", "view")
def attendance_home():
    user = g.current_user
    manager = _is_attendance_manager(user)
    can_edit = has_permission(user, "attendance", "edit")
    emp = query_one("SELECT * FROM employees WHERE user_id = %s", (user["id"],))
    devices = query_all(f"SELECT {_DEVICE_PUBLIC_COLUMNS} FROM devices ORDER BY id") if can_edit else []  # nosec B608  # column list is a module constant or static assignments; values bound, see docs/security/SQL_REVIEW.md
    shifts = query_all("SELECT * FROM shifts ORDER BY id")
    today = business_today()
    range_to = _query_date("to", today)
    range_from = _query_date("from", range_to - timedelta(days=REGISTER_DEFAULT_DAYS))
    if range_from > range_to:
        range_from, range_to = range_to, range_from
    page = _query_page()
    scope_sql, scope_params = "", ()
    if not manager:
        scope_sql, scope_params = " AND ad.employee_id = %s", (emp["id"],) if emp else (-1,)
    base_where = "FROM attendance_days ad JOIN employees e ON e.id = ad.employee_id WHERE ad.work_date BETWEEN %s AND %s" + scope_sql
    total_days = int(query_one("SELECT COUNT(*) AS c " + base_where, (range_from, range_to, *scope_params))["c"])  # nosec B608  # static fragments, values bound
    days = query_all(
        "SELECT ad.*, e.full_name, (SELECT s.name FROM shifts s WHERE s.id = ad.shift_id) AS shift_name "  # nosec B608  # static fragments, values bound
        + base_where
        + " ORDER BY ad.work_date DESC, e.full_name LIMIT %s OFFSET %s",
        (range_from, range_to, *scope_params, REGISTER_PAGE_SIZE, (page - 1) * REGISTER_PAGE_SIZE),
    )
    ot_summary = query_all(
        "SELECT e.id, e.full_name, SUM(ad.ot_minutes)::int AS ot_minutes, SUM(ad.worked_minutes)::int AS worked_minutes, "  # nosec B608  # static fragments, values bound
        "COUNT(*) FILTER (WHERE ad.ot_minutes > 0)::int AS ot_days "
        + base_where
        + " GROUP BY e.id, e.full_name HAVING SUM(ad.ot_minutes) > 0 ORDER BY SUM(ad.ot_minutes) DESC, e.full_name LIMIT 200",
        (range_from, range_to, *scope_params),
    )
    if manager:
        corrections = query_all(
            "SELECT pc.*, e.full_name FROM punch_corrections pc JOIN employees e ON e.id = pc.employee_id ORDER BY pc.id DESC LIMIT 50"
        )
    elif emp:
        corrections = query_all(
            "SELECT pc.*, e.full_name FROM punch_corrections pc JOIN employees e ON e.id = pc.employee_id WHERE pc.employee_id = %s ORDER BY pc.id DESC LIMIT 50",
            (emp["id"],),
        )
    else:
        corrections = []

    unmapped: list[dict] = []
    employees: list[dict] = []
    if manager and can_edit:
        unmapped = query_all(
            """
            SELECT rp.device_id, d.name AS device_name, rp.device_user_id, COUNT(*) AS punch_count, MAX(rp.punch_time_utc) AS last_seen
            FROM raw_punches rp
            JOIN devices d ON d.id = rp.device_id
            WHERE rp.punch_time_utc >= NOW() - INTERVAL '90 days'
              AND NOT EXISTS (SELECT 1 FROM device_user_map m WHERE m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id)
              AND NOT (d.legacy_badge_fallback AND EXISTS (SELECT 1 FROM employees e WHERE e.device_user_id = rp.device_user_id))
            GROUP BY rp.device_id, d.name, rp.device_user_id
            ORDER BY last_seen DESC
            LIMIT 50
            """
        )
        employees = query_all("SELECT id, full_name, device_user_id FROM employees WHERE status = 'active' ORDER BY full_name")
    holidays = query_all("SELECT * FROM holidays ORDER BY holiday_date DESC LIMIT 20")
    from app.i18n import BN, EN, t
    from app.permissions import scope_sql as perm_scope_sql

    can_manage_channels = has_permission(user, "attendance", "manage_settings")
    ui_lang = (emp.get("preferred_language") if emp else "en") or "en"
    if (request.args.get("lang") or "").strip().lower() in ("en", "bn"):
        ui_lang = request.args.get("lang").strip().lower()
    channels = (
        query_all(
            "SELECT id, channel_key, adapter_key, display_name, role, priority, trust_level, health_status, is_enabled, last_event_at, last_health_at, config_json FROM attendance_channels ORDER BY priority"
        )
        if can_manage_channels
        else []
    )
    active_outages = (
        query_all(
            """
            SELECT o.*, c.channel_key, c.display_name
            FROM attendance_channel_outages o
            JOIN attendance_channels c ON c.id = o.channel_id
            ORDER BY (o.ended_at IS NULL) DESC, o.started_at DESC LIMIT 20
            """
        )
        if can_manage_channels
        else []
    )
    web_channel = query_one("SELECT is_enabled FROM attendance_channels WHERE channel_key = 'web'")
    sc_ad_sql, sc_ad_params = perm_scope_sql(user, "attendance", "view", alias="le")
    late_explanations = query_all(
        f"""
        SELECT le.*, e.full_name
        FROM late_explanations le
        JOIN employees e ON e.id = le.employee_id
        WHERE {sc_ad_sql}
        ORDER BY (le.status = 'pending') DESC, le.work_date DESC, le.id DESC
        LIMIT 80
        """,  # nosec B608  # sc_ad_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        tuple(sc_ad_params),
    )
    sc_oc_sql, sc_oc_params = perm_scope_sql(user, "attendance", "view", alias="oc")
    overtime_queue = query_all(
        f"""
        SELECT oc.*, e.full_name
        FROM overtime_candidates oc
        JOIN employees e ON e.id = oc.employee_id
        WHERE {sc_oc_sql} AND oc.status <> 'superseded'
        ORDER BY (oc.status = 'pending') DESC, oc.work_date DESC, oc.id DESC
        LIMIT 80
        """,  # nosec B608  # sc_oc_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        tuple(sc_oc_params),
    )
    sc_oa_sql, sc_oa_params = perm_scope_sql(user, "attendance", "view", alias="oa")
    off_day_awards = query_all(
        f"""
        SELECT oa.*, e.full_name
        FROM off_day_work_awards oa
        JOIN employees e ON e.id = oa.employee_id
        WHERE {sc_oa_sql} AND oa.status <> 'voided'
        ORDER BY oa.work_date DESC, oa.id DESC
        LIMIT 60
        """,  # nosec B608  # sc_oa_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        tuple(sc_oa_params),
    )
    streak_info = None
    if emp:
        with db_cursor(commit=False) as s_cur:
            from app.attendance_engine import desired_late_penalties

            streak_info = desired_late_penalties(s_cur, emp["id"], today - timedelta(days=90), today)
        streak_info["live_penalties"] = query_all(
            "SELECT * FROM late_streak_penalties WHERE employee_id = %s AND status IN ('accrued', 'locked', 'reversal_pending') ORDER BY trigger_date DESC LIMIT 20",
            (emp["id"],),
        )
    channel_identities = (
        query_all(
            """
            SELECT i.*, c.channel_key, e.full_name
            FROM attendance_channel_identities i
            JOIN attendance_channels c ON c.id = i.channel_id
            JOIN employees e ON e.id = i.employee_id
            ORDER BY i.id DESC LIMIT 100
            """
        )
        if can_manage_channels
        else []
    )
    return render_template(
        "attendance.html",
        devices=devices,
        shifts=shifts,
        days=days,
        corrections=corrections,
        unmapped=unmapped,
        employees=employees,
        holidays=holidays,
        can_edit_devices=can_edit,
        is_attendance_manager=manager,
        can_manage_channels=can_manage_channels,
        web_checkin_enabled=bool(web_channel and web_channel.get("is_enabled")),
        ui_lang=ui_lang,
        i18n_tbl=BN if ui_lang == "bn" else EN,
        t_fn=lambda k, **kw: t(k, ui_lang, **kw),
        channels=channels,
        active_outages=active_outages,
        late_explanations=late_explanations,
        overtime_queue=overtime_queue,
        off_day_awards=off_day_awards,
        streak_info=streak_info,
        channel_identities=channel_identities,
        mock_enabled=mock_attendance_allowed(),
        ot_summary=ot_summary,
        range_from=range_from.isoformat(),
        range_to=range_to.isoformat(),
        page=page,
        page_size=REGISTER_PAGE_SIZE,
        total_days=total_days,
    )


def _parse_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _TRUTHY


def _validate_pulse_url(pulse_url: str) -> str | None:
    if not pulse_url:
        return None
    parsed = urlparse(pulse_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return "pulse_bridge_url must be an http(s) URL without embedded credentials"
    if len(pulse_url) > 300:
        return "pulse_bridge_url is too long"
    return None


@attendance_bp.route("/attendance/api/devices", methods=["GET", "POST"])
@require_module("attendance", "edit")
def api_upsert_device():
    """Register or update a live physical ZKTeco K40 device and optionally its ZKTeco-Pulse bridge URL."""
    if request.method == "GET":
        rows = query_all(f"SELECT {_DEVICE_PUBLIC_COLUMNS} FROM devices ORDER BY id")  # nosec B608  # column list is a module constant or static assignments; values bound, see docs/security/SQL_REVIEW.md
        return jsonify({"ok": True, "devices": rows})

    data = get_json_object()
    denied = _step_up_denied()
    if denied:
        return denied
    dev_id_raw = data.get("id")
    dev_id: int | None = None
    if dev_id_raw not in (None, ""):
        try:
            dev_id = int(dev_id_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "id must be an integer"}), 400
    name = str(data.get("name") or "").strip()
    ip_addr = str(data.get("ip_address") or "").strip()
    if not name or not ip_addr:
        return jsonify({"error": "Device name and ip_address are required"}), 400
    if not _DEVICE_NAME_RE.fullmatch(name):
        return jsonify({"error": "Device name may contain letters, digits, spaces and . - _ : ( ) # / & only (max 80 chars)"}), 400
    try:
        ip_addr = validate_device_host(ip_addr, resolve=True)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        port = int(data.get("port", 4370))
    except (TypeError, ValueError):
        return jsonify({"error": "port must be an integer"}), 400
    if not (1 <= port <= 65535):
        return jsonify({"error": "port must be between 1 and 65535"}), 400
    try:
        validate_device_port(port)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    comm_key_given = data.get("comm_key") not in (None, "")
    comm_key = 0
    if comm_key_given:
        try:
            comm_key = int(data.get("comm_key"))
        except (TypeError, ValueError):
            return jsonify({"error": "comm_key must be an integer"}), 400
        if not (0 <= comm_key <= MAX_COMM_KEY):
            return jsonify({"error": f"comm_key must be between 0 and {MAX_COMM_KEY}"}), 400
    transport = (data.get("transport") or "tcp").strip().lower()
    if transport not in ("tcp", "udp"):
        return jsonify({"error": "transport must be 'tcp' or 'udp'"}), 400
    tz_name = (data.get("timezone") or "Asia/Dhaka").strip()
    try:
        ZoneInfo(tz_name)
    except Exception:
        return jsonify({"error": "Invalid timezone"}), 400
    pulse_url = (data.get("pulse_bridge_url") or "").strip()
    pulse_err = _validate_pulse_url(pulse_url)
    if pulse_err:
        return jsonify({"error": pulse_err}), 400

    raw_token = (data.get("device_token") or "").strip()
    if raw_token and len(raw_token) < MIN_DEVICE_TOKEN_LENGTH:
        return jsonify({"error": f"device_token must be at least {MIN_DEVICE_TOKEN_LENGTH} characters (leave blank to auto-generate)"}), 400
    rotate_requested = dev_id is not None and _parse_flag(data.get("rotate_token")) and not raw_token
    issued_token = None
    if rotate_requested:
        issued_token = "szk40_" + secrets.token_urlsafe(32)
        raw_token = issued_token
    try:
        token_hash = hash_device_token(raw_token) if raw_token else None
    except RuntimeError:
        return jsonify({"error": "DEVICE_PUSH_SHARED_SALT is not configured on the server"}), 503

    try:
        if dev_id is not None:
            sets = ["name = %s", "ip_address = %s", "port = %s", "timezone = %s", "transport = %s", "pulse_bridge_url = %s"]
            params: list = [name, ip_addr, port, tz_name, transport, pulse_url]
            if comm_key_given:
                sets += ["comm_key = %s", "comm_key_encrypted = %s"]
                params += [0, _encrypt_comm_key(comm_key)]
            if token_hash:
                sets.append("api_token_hash = %s")
                params.append(token_hash)
            params.append(dev_id)
            with db_cursor(commit=True) as cur:
                cur.execute("SELECT timezone FROM devices WHERE id = %s FOR UPDATE", (dev_id,))
                current = cur.fetchone()
                if not current:
                    return jsonify({"error": "Device not found"}), 404
                if current["timezone"] != tz_name:
                    cur.execute("SELECT 1 FROM raw_punches WHERE device_id = %s LIMIT 1", (dev_id,))
                    if cur.fetchone():
                        return jsonify({"error": "timezone cannot change once the device has recorded punches (it keys duplicate detection)"}), 409
                cur.execute(
                    f"UPDATE devices SET {', '.join(sets)} WHERE id = %s RETURNING id, name, ip_address, port, timezone, transport, pulse_bridge_url, status",  # nosec B608  # column list is a module constant or static assignments; values bound, see docs/security/SQL_REVIEW.md
                    params,
                )
                row = cur.fetchone()
            log_audit(
                "device_updated",
                "device",
                row["id"],
                new_data={"name": name, "ip": ip_addr, "port": port, "token_rotated": bool(token_hash), "comm_key_changed": comm_key_given},
            )
            if token_hash:
                _alert_device_token(row["id"], name, "rotated")
            resp = {"ok": True, "device": row}
            if issued_token:
                resp["device_token"] = issued_token
            return jsonify(resp)

        if not raw_token:
            issued_token = "szk40_" + secrets.token_urlsafe(32)
            raw_token = issued_token
            token_hash = hash_device_token(raw_token)
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM devices WHERE name = %s", (name,))
            if cur.fetchone():
                return jsonify({"error": "A device with this name already exists; edit it instead"}), 409
            cur.execute(
                """
                INSERT INTO devices (name, ip_address, port, comm_key, comm_key_encrypted, timezone, transport, pulse_bridge_url, api_token_hash, status, legacy_badge_fallback)
                VALUES (%s, %s, %s, 0, %s, %s, %s, %s, %s, 'online', FALSE)
                RETURNING id, name, ip_address, port, timezone, transport, pulse_bridge_url, status
                """,
                (name, ip_addr, port, _encrypt_comm_key(comm_key), tz_name, transport, pulse_url, token_hash),
            )
            row = cur.fetchone()
    except pg_errors.UniqueViolation:
        return jsonify({"error": "Device name or token already in use"}), 409
    log_audit(
        "device_registered",
        "device",
        row["id"],
        new_data={"name": name, "ip": ip_addr, "port": port, "token_issued": bool(issued_token), "comm_key_set": bool(comm_key)},
    )
    if token_hash:
        _alert_device_token(row["id"], name, "issued")
    resp = {"ok": True, "device": row}
    if issued_token:
        resp["device_token"] = issued_token
    return jsonify(resp), 201


class DeviceBusyError(RuntimeError):
    """Another pull/probe already holds this terminal's single protocol session."""


@contextmanager
def device_session_lock(device_id: int):
    """Serialize K40 sessions per device across web, worker and agent-adjacent callers (a K40 accepts one connection at a time)."""
    from app.db import get_pool

    with get_pool().connection() as lock_conn:
        got = lock_conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS ok", (DEVICE_LOCK_NAMESPACE, int(device_id))).fetchone()["ok"]
        if not got:
            raise DeviceBusyError("Device is busy with another sync; retry shortly")
        try:
            yield
        finally:
            lock_conn.execute("SELECT pg_advisory_unlock(%s, %s)", (DEVICE_LOCK_NAMESPACE, int(device_id)))


def _public_device_error(exc: Exception) -> str:
    from zk.exception import ZKErrorConnection, ZKErrorResponse, ZKNetworkError

    if isinstance(exc, ValueError):
        return str(exc)[:200]
    if isinstance(exc, ZKErrorResponse):
        return "Device rejected the request (check comm key)"
    if isinstance(exc, (OSError, TimeoutError, ZKNetworkError, ZKErrorConnection)):
        return "Device unreachable or timed out"
    return "Device error; see server logs"


def record_device_failure(device_id: int, exc: Exception) -> str:
    logger.warning("K40 device %s sync/probe failed: %s", device_id, exc, exc_info=True)
    err_str = _public_device_error(exc)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE devices SET status = 'offline', last_error = %s, last_pull_at = NOW() WHERE id = %s", (err_str, device_id))
    return err_str


@attendance_bp.route("/attendance/api/devices/<int:device_id>/test", methods=["POST"])
@require_module("attendance", "edit")
def api_test_k40_device(device_id: int):
    """Live TCP/UDP hardware connectivity check against a ZKTeco K40 terminal."""
    from sync_agent.zk_pull import probe_k40_device

    device = query_one("SELECT * FROM devices WHERE id = %s", (device_id,))
    if not device:
        return jsonify({"error": "Device not found"}), 404

    try:
        with device_session_lock(device_id):
            info = probe_k40_device(
                device["ip_address"],
                port=int(device["port"] or 4370),
                comm_key=get_device_comm_key(device),
                transport=device.get("transport") or "tcp",
                timeout=6,
                device_timezone=device.get("timezone") or "Asia/Dhaka",
            )
        new_status = "warning" if abs(info["clock_drift_seconds"]) > 120 else "online"
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE devices
                SET status = %s,
                    serial_number = COALESCE(NULLIF(%s, ''), serial_number),
                    firmware_version = COALESCE(NULLIF(%s, ''), firmware_version),
                    last_record_count = %s,
                    clock_drift_seconds = %s,
                    last_device_time = %s,
                    last_error = ''
                WHERE id = %s
                """,
                (
                    new_status,
                    info.get("serial_number", ""),
                    info.get("firmware_version", ""),
                    info.get("records_count", 0),
                    info.get("clock_drift_seconds", 0),
                    info.get("device_time", ""),
                    device_id,
                ),
            )
        log_audit("device_probe_ok", "device", device_id, new_data=info)
        return jsonify({"ok": True, "probe": info, "status": new_status})
    except DeviceBusyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:
        err_str = record_device_failure(device_id, exc)
        log_audit("device_probe_failed", "device", device_id, new_data={"error": err_str})
        return jsonify({"ok": False, "status": "offline", "error": err_str}), 502


def _suggest_user_mappings(users: list[dict]) -> list[dict]:
    """Suggest (never apply) badge -> employee mappings for unmapped terminal users with a unique exact-name match."""
    suggestions: list[dict] = []
    with db_cursor() as cur:
        for u in users[:500]:
            cur.execute(
                "SELECT 1 FROM employees WHERE device_user_id = %s UNION ALL SELECT 1 FROM device_user_map WHERE device_user_id = %s LIMIT 1",
                (u["device_user_id"], u["device_user_id"]),
            )
            if cur.fetchone():
                continue
            cur.execute(
                "SELECT id, full_name FROM employees WHERE LOWER(full_name) = LOWER(%s) AND (device_user_id IS NULL OR device_user_id = '') LIMIT 2",
                (u["name"],),
            )
            rows = cur.fetchall()
            if len(rows) == 1:
                suggestions.append({"device_user_id": u["device_user_id"], "terminal_name": u["name"], "employee_id": rows[0]["id"], "employee_name": rows[0]["full_name"]})
    return suggestions[:200]


def sync_live_k40_device(device: dict, include_users: bool = True, lock_device: bool = False) -> dict:
    """Pull live attendance punches directly from K40 over pyzk using an incremental per-device watermark."""
    from sync_agent.zk_pull import pull_punches_from_k40

    since = overlap_start(device.get("last_punch_utc"), PULL_OVERLAP_MINUTES)
    with device_session_lock(device["id"]):
        pulled = pull_punches_from_k40(
            device["ip_address"],
            port=int(device["port"] or 4370),
            comm_key=get_device_comm_key(device),
            transport=device.get("transport") or "tcp",
            since_utc=since,
            device_timezone=device.get("timezone") or "Asia/Dhaka",
            include_users=include_users,
            lock_device=lock_device,
        )
    suggestions = _suggest_user_mappings(pulled["users"]) if pulled.get("users") else []

    res = ingest_punches_chunked(
        device,
        pulled.get("punches") or [],
        clock_drift_seconds=int(pulled.get("clock_drift_seconds") or 0),
        record_count=pulled.get("record_count"),
    )
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE devices
            SET serial_number = COALESCE(NULLIF(%s, ''), serial_number),
                firmware_version = COALESCE(NULLIF(%s, ''), firmware_version),
                last_device_time = COALESCE(NULLIF(%s, ''), last_device_time),
                last_pull_at = NOW(),
                last_error = ''
            WHERE id = %s
            """,
            (pulled.get("serial_number", ""), pulled.get("firmware_version", ""), pulled.get("device_time", ""), device["id"]),
        )
    return {
        **res,
        "record_count": pulled.get("record_count", 0),
        "users_discovered": len(pulled.get("users") or []),
        "auto_mapped_users": 0,
        "suggested_mappings": suggestions,
        "clock_drift_seconds": pulled.get("clock_drift_seconds", 0),
        "device_time": pulled.get("device_time", ""),
        "serial_number": pulled.get("serial_number", ""),
    }


@attendance_bp.route("/attendance/api/devices/<int:device_id>/live-sync", methods=["POST"])
@require_module("attendance", "edit")
def api_live_k40_sync(device_id: int):
    """Trigger immediate live read-only sync from a physical ZKTeco K40 terminal via pyzk."""
    device = query_one("SELECT * FROM devices WHERE id = %s", (device_id,))
    if not device:
        return jsonify({"error": "Device not found"}), 404
    try:
        res = sync_live_k40_device(device, include_users=True)
        log_audit("device_live_sync", "device", device_id, new_data={k: v for k, v in res.items() if k != "suggested_mappings"})
        return jsonify({"ok": True, **res})
    except DeviceBusyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:
        err_str = record_device_failure(device_id, exc)
        log_audit("device_live_sync_failed", "device", device_id, new_data={"error": err_str})
        return jsonify({"ok": False, "error": err_str}), 502


def _pulse_origin_allowed(parsed) -> bool:
    """Allow-list entries are `host:port` pairs; a bare host only matches the scheme's default port."""
    allowed: set[str] = set()
    for part in os.environ.get("ZKTECO_PULSE_ALLOWED_HOSTS", "").split(","):
        part = part.strip().lower()
        if part:
            allowed.add(part)
    env_url = os.environ.get("ZKTECO_PULSE_URL", "").strip()
    if env_url:
        env_parsed = urlparse(env_url)
        if env_parsed.netloc:
            allowed.add(env_parsed.netloc.lower())
    host = (parsed.hostname or "").lower()
    default_port = 443 if parsed.scheme == "https" else 80
    try:
        port = parsed.port or default_port
    except ValueError:
        return False
    if f"{host}:{port}" in allowed:
        return True
    return host in allowed and port == default_port


def _pulse_key_may_be_sent(parsed) -> bool:
    """The bridge API key goes over plain http only to loopback/private literals unless explicitly allowed."""
    if parsed.scheme == "https" or os.environ.get(ENV_PULSE_ALLOW_HTTP_KEY, "0").strip().lower() in _TRUTHY:
        return True
    host = (parsed.hostname or "").strip("[]").lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost"
    return ip.is_loopback or ip.is_private


def _fetch_pulse_logs(bridge_url: str, headers: dict[str, str]) -> object:
    parsed = urlparse(bridge_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parsed.hostname, port, timeout=8)
    try:
        base_path = parsed.path.rstrip("/")
        conn.request("GET", f"{base_path}/api/logs?limit=250", headers=headers)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise ValueError("Pulse bridge redirects are not followed")
        body = resp.read(PULSE_MAX_RESPONSE_BYTES + 1)
        if len(body) > PULSE_MAX_RESPONSE_BYTES:
            raise ValueError("Pulse bridge response too large")
        if resp.status >= 400:
            raise ValueError(f"Pulse bridge returned HTTP {resp.status}")
        return json.loads(body.decode("utf-8"))
    finally:
        conn.close()


@attendance_bp.route("/attendance/api/devices/<int:device_id>/sync-pulse", methods=["POST"])
@require_module("attendance", "edit")
def api_sync_via_pulse_bridge(device_id: int):
    """Pull attendance logs from an operator-allow-listed ZKTeco-Pulse service on the LAN/loopback."""
    device = query_one("SELECT * FROM devices WHERE id = %s", (device_id,))
    if not device:
        return jsonify({"error": "Device not found"}), 404
    bridge_url = (device.get("pulse_bridge_url") or os.environ.get("ZKTECO_PULSE_URL", "")).strip().rstrip("/")
    if not bridge_url:
        return jsonify({"error": "pulse_bridge_url is not configured on this device (e.g. http://127.0.0.1:8080)"}), 400
    parsed = urlparse(bridge_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        return jsonify({"error": "Invalid pulse_bridge_url"}), 400
    if not _pulse_origin_allowed(parsed):
        return jsonify({"error": "Pulse bridge host is not in ZKTECO_PULSE_ALLOWED_HOSTS"}), 400

    headers = {"Accept": "application/json"}
    api_key = os.environ.get("ZKTECO_PULSE_API_KEY", "")
    if api_key and _pulse_key_may_be_sent(parsed):
        headers["X-API-Key"] = api_key
    elif api_key:
        logger.warning("ZKTECO_PULSE_API_KEY not sent to %s over plain http; use https or set ZKTECO_PULSE_ALLOW_HTTP_KEY=1", parsed.hostname)

    try:
        payload = _fetch_pulse_logs(bridge_url, headers)
        raw_logs = (payload.get("logs") or []) if isinstance(payload, dict) else payload
        if not isinstance(raw_logs, list):
            raise ValueError("Unexpected pulse bridge payload")
        punches = []
        for lg in raw_logs[:MAX_PUNCHES_PER_REQUEST]:
            if not isinstance(lg, dict):
                continue
            duid = str(lg.get("badge_number") or lg.get("device_user_id") or "").strip()
            pt = lg.get("punch_time") or lg.get("punch_time_local")
            if duid and pt:
                try:
                    state = int(lg.get("punch_state") or 0)
                except (TypeError, ValueError):
                    state = 0
                punches.append({"device_user_id": duid, "punch_time_local": str(pt).replace(" ", "T"), "raw_status": state, "source": "zk_k40"})
        res = ingest_raw_punches(device, punches, clock_drift_seconds=0)
        log_audit("device_pulse_sync", "device", device_id, new_data=res)
        return jsonify({"ok": True, **res})
    except Exception:
        logger.exception("Pulse bridge sync failed for device %s", device_id)
        return jsonify({"ok": False, "error": "Pulse bridge request failed; see server logs"}), 502


@attendance_bp.route("/attendance/api/mock-sync", methods=["POST"])
@require_module("attendance", "edit")
def api_mock_sync():
    """Run local mock K40 punch sync for testing without physical hardware (disabled unless ALLOW_MOCK_ATTENDANCE=1)."""
    if not mock_attendance_allowed():
        return jsonify({"error": "Mock attendance sync is disabled on this server"}), 404
    from sync_agent.mock_k40 import generate_mock_punches

    device = query_one("SELECT * FROM devices ORDER BY id LIMIT 1")
    if not device:
        return jsonify({"error": "No device registered"}), 404
    punches = generate_mock_punches(business_today())
    res = ingest_raw_punches(device, punches, clock_drift_seconds=0)
    log_audit("device_mock_sync", "device", device["id"], new_data=res)
    return jsonify({"ok": True, **res})


def _parse_correction_time(value, tz: ZoneInfo) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("invalid datetime") from exc
    if dt.year < 2000 or dt.year > 2100:
        raise ValueError("datetime year is out of range")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    try:
        return dt.astimezone(UTC_TZ)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("datetime is out of range") from exc


def _step_up_denied():
    """Privileged attendance mutations need a recent password proof (CLAUDE.md rule 7)."""
    from app.auth import recent_auth_ok, step_up_required_response

    if getattr(g, "current_user", None) and not recent_auth_ok():
        return step_up_required_response()
    return None


def _alert_device_token(device_id: int, name: str, action: str) -> None:
    push_notification(
        title=f"Device token {action}: {name}",
        body=f"An attendance device token was {action} for {name} (device #{device_id}). Confirm this was expected.",
        link="/attendance",
        severity="warn",
        role_code="owner",
    )


def _api_device_map_needs_approval(device_id: int, duid: str, emp_id: int) -> bool:
    """First mapping on an API device needs a second approver unless unmapped punches already belong to that employee's badge."""
    punch = query_one(
        "SELECT 1 AS ok FROM raw_punches WHERE device_id = %s AND device_user_id = %s LIMIT 1",
        (device_id, duid),
    )
    suggested = query_one("SELECT id FROM employees WHERE device_user_id = %s AND status = 'active'", (duid,))
    return not (punch and suggested and suggested["id"] == emp_id)


@attendance_bp.route("/attendance/api/corrections", methods=["POST"])
@require_module("attendance", "create")
def api_request_correction():
    """Remote check-in or missing-punch correction (Dual-Control approval)."""
    data = get_json_object()
    user = g.current_user
    own_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    if _is_attendance_manager(user) and data.get("employee_id"):
        try:
            emp_id = int(data.get("employee_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "employee_id must be an integer"}), 400
    else:
        emp_id = own_emp["id"] if own_emp else None
    if not emp_id:
        return jsonify({"error": "employee_id required"}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s AND status = 'active'", (emp_id,)):
        return jsonify({"error": "Employee not found or inactive"}), 404

    biz_tz = _business_tz()
    today = business_today()
    try:
        work_date = date.fromisoformat(str(data.get("work_date") or today.isoformat()).strip())
    except ValueError:
        return jsonify({"error": "work_date must be an ISO date (YYYY-MM-DD)"}), 400
    if work_date > today:
        return jsonify({"error": "work_date cannot be in the future"}), 400
    if (today - work_date).days > CORRECTION_MAX_BACKDAYS:
        return jsonify({"error": f"work_date is older than {CORRECTION_MAX_BACKDAYS} days"}), 400
    reason = (data.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "reason is required"}), 400
    if len(reason) > 1000:
        return jsonify({"error": "reason is too long"}), 400
    ctype = str(data.get("correction_type") or "remote_checkin").strip()
    if ctype not in _CORRECTION_TYPES:
        return jsonify({"error": f"correction_type must be one of {', '.join(_CORRECTION_TYPES)}"}), 400

    try:
        in_dt = _parse_correction_time(data.get("requested_in_utc"), biz_tz)
        out_dt = _parse_correction_time(data.get("requested_out_utc"), biz_tz)
    except ValueError:
        return jsonify({"error": "requested_in_utc / requested_out_utc must be ISO datetimes"}), 400
    if in_dt is None and out_dt is None:
        if ctype == "remote_checkin" and work_date == today:
            in_dt = utc_now()
        else:
            return jsonify({"error": "requested_in_utc or requested_out_utc is required"}), 400
    if in_dt is not None and out_dt is not None and out_dt < in_dt:
        return jsonify({"error": "requested_out_utc cannot precede requested_in_utc"}), 400
    anchor = in_dt or out_dt
    if abs((anchor.astimezone(biz_tz).date() - work_date).days) > 1:
        return jsonify({"error": "Requested times must fall on work_date"}), 400
    if in_dt is not None and out_dt is not None and (out_dt - in_dt) > timedelta(hours=24):
        return jsonify({"error": "Requested in/out span cannot exceed 24 hours"}), 400
    if max(t for t in (in_dt, out_dt) if t is not None) > utc_now() + timedelta(minutes=5):
        return jsonify({"error": "Requested times cannot be in the future"}), 400

    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM punch_corrections WHERE employee_id = %s AND work_date = %s AND status = 'pending'", (emp_id, work_date))
            if cur.fetchone():
                return jsonify({"error": "A pending correction already exists for this employee and date"}), 409
            cur.execute(
                """
                INSERT INTO punch_corrections
                    (employee_id, work_date, requested_in_utc, requested_out_utc, reason, correction_type, creator_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (emp_id, work_date, in_dt, out_dt, reason, ctype, user["id"]),
            )
            pc_id = cur.fetchone()["id"]
            approval_id = create_approval_request(
                entity_type="punch_correction",
                entity_id=pc_id,
                action_type=ctype,
                payload={
                    "employee_id": emp_id,
                    "work_date": work_date.isoformat(),
                    "correction_type": ctype,
                    "requested_in_utc": in_dt.isoformat() if in_dt else None,
                    "requested_out_utc": out_dt.isoformat() if out_dt else None,
                },
                reason=reason,
                creator_id=user["id"],
                cur=cur,
            )
    except pg_errors.UniqueViolation:
        return jsonify({"error": "A pending correction already exists for this employee and date"}), 409
    return jsonify({"ok": True, "correction_id": pc_id, "approval_id": approval_id}), 201


def apply_device_user_mapping(cur, employee_id: int, duid: str, device_id: int | None, actor_id: int | None) -> dict:
    """Apply a badge mapping and recompute affected employees' recent days (bounded)."""
    affected_emp_ids = {employee_id}
    previous_employee_id: int | None = None
    if device_id is not None:
        cur.execute("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = %s FOR UPDATE", (device_id, duid))
        row = cur.fetchone()
        if row:
            previous_employee_id = row["employee_id"]
        else:
            cur.execute("SELECT legacy_badge_fallback FROM devices WHERE id = %s", (device_id,))
            dev_row = cur.fetchone()
            row = None
            if dev_row and dev_row["legacy_badge_fallback"]:
                cur.execute("SELECT id FROM employees WHERE device_user_id = %s", (duid,))
                row = cur.fetchone()
            previous_employee_id = row["id"] if row else None
        cur.execute(
            """
            INSERT INTO device_user_map (device_id, device_user_id, employee_id, created_by)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (device_id, device_user_id) DO UPDATE SET employee_id = EXCLUDED.employee_id, created_by = EXCLUDED.created_by
            """,
            (device_id, duid, employee_id, actor_id),
        )
    else:
        cur.execute("SELECT id FROM employees WHERE device_user_id = %s AND id <> %s FOR UPDATE", (duid, employee_id))
        row = cur.fetchone()
        if row:
            previous_employee_id = row["id"]
            cur.execute("UPDATE employees SET device_user_id = NULL WHERE id = %s", (row["id"],))
        cur.execute("UPDATE employees SET device_user_id = %s WHERE id = %s", (duid, employee_id))
    if previous_employee_id:
        affected_emp_ids.add(previous_employee_id)

    since = utc_now() - timedelta(days=MAP_RECOMPUTE_DAYS)
    biz_tz_name = _business_tz().key
    if device_id is not None:
        cur.execute(
            """
            SELECT DISTINCT (COALESCE(corrected_time_utc, punch_time_utc) AT TIME ZONE %s)::date AS d
            FROM raw_punches
            WHERE device_user_id = %s AND device_id = %s AND punch_time_utc >= %s
            """,
            (biz_tz_name, duid, device_id, since),
        )
    else:
        cur.execute(
            """
            SELECT DISTINCT (COALESCE(corrected_time_utc, punch_time_utc) AT TIME ZONE %s)::date AS d
            FROM raw_punches
            WHERE device_user_id = %s AND punch_time_utc >= %s
            """,
            (biz_tz_name, duid, since),
        )
    recompute_dates: set[date] = set()
    for r in cur.fetchall():
        recompute_dates.add(r["d"])
        recompute_dates.add(r["d"] - timedelta(days=1))
        recompute_dates.add(r["d"] + timedelta(days=1))
    ordered = sorted(recompute_dates)[-MAX_MAP_RECOMPUTE_DATES:]
    for eid in sorted(affected_emp_ids):
        for d in ordered:
            recompute_attendance_day(cur, eid, d)
    return {"previous_employee_id": previous_employee_id, "recomputed_dates": len(ordered)}


@attendance_bp.route("/attendance/api/map-user", methods=["POST"])
@require_module("attendance", "edit")
def api_map_device_user():
    data = get_json_object()
    user = g.current_user
    if not _is_attendance_manager(user):
        return jsonify({"error": "Forbidden: only attendance managers can map device users"}), 403
    denied = _step_up_denied()
    if denied:
        return denied
    duid = str(data.get("device_user_id") or "").strip()
    if not duid or not _BADGE_RE.fullmatch(duid):
        return jsonify({"error": "device_user_id is required (letters, digits, . - _ only)"}), 400
    try:
        emp_id = int(data.get("employee_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "employee_id must be an integer"}), 400
    device_id = None
    if data.get("device_id") not in (None, ""):
        try:
            device_id = int(data.get("device_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "device_id must be an integer"}), 400
        mapped_device = query_one("SELECT id, legacy_badge_fallback FROM devices WHERE id = %s", (device_id,))
        if not mapped_device:
            return jsonify({"error": "Device not found"}), 404
    emp = query_one("SELECT id, device_user_id FROM employees WHERE id = %s AND status = 'active'", (emp_id,))
    if not emp:
        return jsonify({"error": "Employee not found or inactive"}), 404

    if device_id is not None:
        owner = query_one("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = %s", (device_id, duid))
        owner_id = owner["employee_id"] if owner else None
        if owner_id is None and mapped_device["legacy_badge_fallback"]:
            legacy = query_one("SELECT id FROM employees WHERE device_user_id = %s", (duid,))
            owner_id = legacy["id"] if legacy else None
        conflict = owner_id is not None and owner_id != emp_id
        if not conflict and not mapped_device["legacy_badge_fallback"] and _api_device_map_needs_approval(device_id, duid, emp_id):
            conflict = True
    else:
        owner = query_one("SELECT id FROM employees WHERE device_user_id = %s", (duid,))
        owner_id = owner["id"] if owner else None
        conflict = (owner_id is not None and owner_id != emp_id) or bool(emp["device_user_id"] and emp["device_user_id"] != duid)

    if conflict:
        if owner_id is None:
            reason = f"Map badge {duid} on device #{device_id} to employee #{emp_id} (first mapping requires a second approver)"
        else:
            reason = f"Remap badge {duid} to employee #{emp_id} (currently employee #{owner_id})"
        approval_id = create_approval_request(
            entity_type="device_user_map",
            entity_id=emp_id,
            action_type="remap_device_user",
            payload={"employee_id": emp_id, "device_user_id": duid, "device_id": device_id, "previous_employee_id": owner_id, "previous_badge": emp["device_user_id"]},
            reason=reason,
            creator_id=user["id"],
        )
        return jsonify({"ok": True, "pending_approval": True, "approval_id": approval_id}), 202

    try:
        with db_cursor(commit=True) as cur:
            info = apply_device_user_mapping(cur, emp_id, duid, device_id, user["id"])
    except pg_errors.UniqueViolation:
        return jsonify({"error": "Badge is already mapped to another employee"}), 409
    log_audit(
        "device_user_mapped",
        "employee",
        emp_id,
        old_data={"device_user_id": emp["device_user_id"], "previous_employee_id": info["previous_employee_id"]},
        new_data={"device_user_id": duid, "device_id": device_id, "recomputed_dates": info["recomputed_dates"]},
    )
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# ERP v2.0 Attendance Channels, Late Explanations, Overtime, Off-Day & Streaks (Section 4.2.3)
# ---------------------------------------------------------------------------
def _attendance_employee_scope(user: dict, employee_id: int, action: str = "view") -> dict | None:
    from app.permissions import decide

    emp = query_one("SELECT * FROM employees WHERE id = %s", (employee_id,))
    if not emp:
        return None
    if not decide(user, "attendance", action, record=emp).allowed:
        return None
    return emp


@attendance_bp.route("/attendance/api/days", methods=["GET"])
@require_module("attendance", "view")
def api_v2_attendance_days():
    from app.permissions import scope_sql as perm_scope_sql
    from app.safe_input import bounded_int

    user = g.current_user
    today = business_today()
    range_to = _query_date("to", today)
    range_from = _query_date("from", range_to - timedelta(days=REGISTER_DEFAULT_DAYS))
    limit = bounded_int(request.args.get("limit"), 1, 200, default=100)
    sc_sql, sc_params = perm_scope_sql(user, "attendance", "view", alias="ad")
    rows = query_all(
        f"""
        SELECT ad.*, e.full_name, e.employee_code
        FROM attendance_days ad
        JOIN employees e ON e.id = ad.employee_id
        WHERE ad.work_date BETWEEN %s AND %s AND {sc_sql}
        ORDER BY ad.work_date DESC, ad.id DESC
        LIMIT %s
        """,  # nosec B608  # sc_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        (range_from, range_to, *sc_params, limit),
    )
    return jsonify({"ok": True, "days": rows})


@attendance_bp.route("/attendance/api/check", methods=["POST"])
@require_module("attendance", "create")
def api_v2_web_check():
    """Browser check-in / check-out (404 when web channel is disabled)."""
    import hashlib as _hashlib
    import uuid as _uuid
    from app.attendance_engine import get_adapter
    from app.i18n import t

    chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = 'web'")
    if not chan or not chan["is_enabled"] or chan["role"] == "disabled":
        return jsonify({"error": "Web check-in channel is disabled", "code": "not_found"}), 404
    ok, err = get_adapter("web").verify(request, chan)
    if not ok:
        return jsonify({"error": err, "code": "forbidden"}), 403

    data = get_json_object()
    kind = str(data.get("kind") or "check_in").strip().lower()
    if kind not in ("check_in", "check_out"):
        return jsonify({"error": "kind must be check_in or check_out", "code": "validation_error"}), 400
    emp = query_one("SELECT id, user_id, full_name, preferred_language FROM employees WHERE user_id = %s AND status = 'active'", (g.current_user["id"],))
    if not emp:
        return jsonify({"error": "No active employee profile found", "code": "not_found"}), 404

    now_utc = utc_now()
    work_date = now_utc.astimezone(_business_tz()).date()
    ext_id = f"web:{g.current_user['id']}:{_uuid.uuid4().hex}"
    psha = _hashlib.sha256(f"{ext_id}:{kind}:{now_utc.isoformat()}".encode()).hexdigest()

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO attendance_channel_identities (
                channel_id, employee_id, external_subject, external_tenant,
                valid_from, verification_method, verified_by, is_active
            )
            VALUES (%s, %s, %s, '', %s, 'admin_link', %s, TRUE)
            ON CONFLICT DO NOTHING
            """,
            (chan["id"], emp["id"], str(g.current_user["id"]), date(2000, 1, 1), g.current_user["id"]),
        )
        cur.execute(
            """
            INSERT INTO attendance_raw_events (
                channel_id, external_event_id, external_subject, external_tenant,
                event_kind, occurred_at_utc, clock_source, raw_text,
                payload_sha256, source_ip, entered_by
            )
            VALUES (%s, %s, %s, '', %s, %s, 'server', %s, %s, %s, %s)
            RETURNING id, channel_id, external_event_id, external_subject, event_kind, occurred_at_utc, clock_source, raw_text, payload_sha256, source_ip::TEXT AS source_ip
            """,
            (chan["id"], ext_id, str(g.current_user["id"]), kind, now_utc, kind, psha, request.remote_addr or None, g.current_user["id"]),
        )
        ev = cur.fetchone()
        cur.execute("UPDATE attendance_channels SET last_event_at = NOW(), health_status = 'healthy', last_health_at = NOW() WHERE id = %s", (chan["id"],))
        day_row = recompute_attendance_day(cur, emp["id"], work_date)
        if kind == "check_out":
            from app.work_service import auto_stop_employee_timer

            auto_stop_employee_timer(cur, emp["id"], g.current_user["id"], end_at=now_utc, auto_stopped=True, reason="web_check_out")
        log_audit("web_attendance_check", "attendance_raw_event", ev["id"], new_data={"kind": kind, "work_date": work_date.isoformat()}, cur=cur)

    lang = emp.get("preferred_language") or "en"
    local_time = now_utc.astimezone(DHAKA_TZ).strftime("%H:%M")
    msg = t("att.checked_out" if kind == "check_out" else "att.checked_in", lang, time=local_time, channel="Web")
    return jsonify({"ok": True, "event": ev, "day": day_row, "message": msg}), 201


@attendance_bp.route("/attendance/api/channels", methods=["GET"])
@require_module("attendance", "manage_settings")
def api_v2_list_channels():
    rows = query_all(
        "SELECT id, channel_key, adapter_key, display_name, role, priority, trust_level, can_check_in, can_check_out, counts_as_presence, config_json, health_status, last_event_at, last_health_at, is_enabled FROM attendance_channels ORDER BY priority"
    )
    outages = query_all(
        "SELECT o.*, c.channel_key FROM attendance_channel_outages o JOIN attendance_channels c ON c.id = o.channel_id ORDER BY o.started_at DESC LIMIT 30"
    )
    return jsonify({"ok": True, "channels": rows, "outages": outages})


@attendance_bp.route("/attendance/api/channels/<int:channel_id>", methods=["PATCH"])
@require_module("attendance", "manage_settings")
@require_recent_auth
def api_v2_update_channel(channel_id: int):
    from psycopg.types.json import Jsonb
    from app.attendance_engine import store_channel_secret

    chan = query_one("SELECT * FROM attendance_channels WHERE id = %s", (channel_id,))
    if not chan:
        return jsonify({"error": "Channel not found", "code": "not_found"}), 404
    data = get_json_object()
    allowed = {"role", "priority", "is_enabled", "config_json", "secret"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400

    new_role = str(data.get("role") or chan["role"]).strip()
    if new_role not in ("primary", "corroborating", "fallback", "disabled"):
        return jsonify({"error": "Invalid channel role", "code": "validation_error"}), 400
    new_enabled = bool(data.get("is_enabled", chan["is_enabled"]))
    if new_role == "disabled":
        new_enabled = False

    # Changing the primary channel is FINANCIAL dual-control (Section 4.2.3)
    if new_role != chan["role"] and (new_role == "primary" or chan["role"] == "primary"):
        reason = f"Change attendance channel {chan['channel_key']} role {chan['role']} -> {new_role}"
        aid = create_approval_request(
            entity_type="attendance_channel",
            entity_id=channel_id,
            action_type="change_primary_channel",
            payload={"role": new_role, "is_enabled": new_enabled},
            reason=reason,
            creator_id=g.current_user["id"],
        )
        return jsonify({"ok": True, "pending_approval": True, "approval_id": aid}), 202

    priority = int(data.get("priority", chan["priority"]))
    if not (1 <= priority <= 99):
        return jsonify({"error": "priority must be between 1 and 99", "code": "validation_error"}), 400
    cfg = data.get("config_json") if isinstance(data.get("config_json"), dict) else chan["config_json"]
    sec_enc = store_channel_secret(channel_id, data["secret"]) if isinstance(data.get("secret"), dict) else chan["secret_encrypted"]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE attendance_channels
            SET role = %s, priority = %s, is_enabled = %s, config_json = %s, secret_encrypted = %s, updated_by = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id, channel_key, adapter_key, display_name, role, priority, trust_level, config_json, health_status, is_enabled
            """,
            (new_role, priority, new_enabled, Jsonb(cfg or {}), sec_enc, g.current_user["id"], channel_id),
        )
        updated = cur.fetchone()
        log_audit("attendance_channel_updated", "attendance_channel", channel_id, new_data={"role": new_role, "is_enabled": new_enabled, "priority": priority}, cur=cur)
    return jsonify({"ok": True, "channel": updated})


@attendance_bp.route("/attendance/api/identities", methods=["GET"])
@require_module("attendance", "manage_settings")
def api_v2_list_identities():
    rows = query_all(
        """
        SELECT i.*, c.channel_key, e.full_name, e.employee_code
        FROM attendance_channel_identities i
        JOIN attendance_channels c ON c.id = i.channel_id
        JOIN employees e ON e.id = i.employee_id
        ORDER BY i.id DESC LIMIT 200
        """
    )
    return jsonify({"ok": True, "identities": rows})


@attendance_bp.route("/attendance/api/identities", methods=["POST"])
@require_module("attendance", "manage_settings")
@require_recent_auth
def api_v2_create_identity():
    data = get_json_object()
    allowed = {"channel_id", "channel_key", "employee_id", "external_subject", "external_tenant", "valid_from", "verification_method"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    if data.get("channel_key"):
        chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = %s", (str(data["channel_key"]).strip(),))
    else:
        chan = query_one("SELECT * FROM attendance_channels WHERE id = %s", (int(data.get("channel_id") or 0),))
    if not chan:
        return jsonify({"error": "Attendance channel not found", "code": "not_found"}), 404
    try:
        emp_id = int(data.get("employee_id"))
        valid_from = date.fromisoformat(str(data.get("valid_from") or business_today().isoformat()))
    except (TypeError, ValueError):
        return jsonify({"error": "Valid employee_id and valid_from are required", "code": "validation_error"}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404
    subj = str(data.get("external_subject") or "").strip()
    tenant = str(data.get("external_tenant") or "").strip()
    vmethod = str(data.get("verification_method") or "admin_link").strip()
    if not subj or len(subj) > 128 or vmethod not in ("admin_link", "oauth_self_link", "otp_dm"):
        return jsonify({"error": "Valid external_subject and verification_method required", "code": "validation_error"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE attendance_channel_identities SET is_active = FALSE, deactivated_at = NOW() WHERE channel_id = %s AND employee_id = %s AND is_active = TRUE",
            (chan["id"], emp_id),
        )
        cur.execute(
            """
            INSERT INTO attendance_channel_identities (
                channel_id, employee_id, external_subject, external_tenant,
                valid_from, verification_method, verified_by, is_active
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
            RETURNING *
            """,
            (chan["id"], emp_id, subj, tenant, valid_from, vmethod, g.current_user["id"]),
        )
        ident = cur.fetchone()
        cur.execute(
            """
            SELECT DISTINCT (occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE AS d
            FROM attendance_raw_events
            WHERE channel_id = %s AND external_subject = %s
              AND (occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE >= %s
            ORDER BY d DESC LIMIT 60
            """,
            (chan["id"], subj, valid_from),
        )
        for dr in cur.fetchall():
            cur.execute(
                "INSERT INTO attendance_recompute_queue (employee_id, work_date) VALUES (%s, %s) ON CONFLICT (employee_id, work_date) DO UPDATE SET queued_at = NOW(), attempts = 0",
                (emp_id, dr["d"]),
            )
        log_audit("attendance_identity_linked", "attendance_identity", ident["id"], new_data={"channel_id": chan["id"], "employee_id": emp_id, "valid_from": valid_from.isoformat()}, cur=cur)
    return jsonify({"ok": True, "identity": ident}), 201


@attendance_bp.route("/attendance/api/outages", methods=["POST"])
@require_module("attendance", "manage_settings")
@require_recent_auth
def api_v2_declare_outage():
    data = get_json_object()
    action = str(data.get("action") or "open").strip().lower()
    if action == "close":
        oid = int(data.get("outage_id") or 0)
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE attendance_channel_outages SET ended_at = NOW() WHERE id = %s AND ended_at IS NULL RETURNING *",
                (oid,),
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Open outage not found", "code": "not_found"}), 404
            log_audit("attendance_outage_closed", "attendance_outage", oid, cur=cur)
        return jsonify({"ok": True, "outage": row})

    chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = %s", (str(data.get("channel_key") or "slack").strip(),))
    if not chan:
        return jsonify({"error": "Channel not found", "code": "not_found"}), 404
    try:
        started_at = datetime.fromisoformat(str(data.get("started_at") or utc_now().isoformat()))
        ended_at = datetime.fromisoformat(str(data["ended_at"])) if data.get("ended_at") else None
    except ValueError:
        return jsonify({"error": "Invalid outage timestamps", "code": "validation_error"}), 400
    note = str(data.get("note") or "").strip()[:500]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO attendance_channel_outages (channel_id, started_at, ended_at, detected_by, note, declared_by)
            VALUES (%s, %s, %s, 'hr_declared', %s, %s)
            RETURNING *
            """,
            (chan["id"], started_at, ended_at, note, g.current_user["id"]),
        )
        outage = cur.fetchone()
        log_audit("attendance_outage_declared", "attendance_outage", outage["id"], new_data={"channel_key": chan["channel_key"], "note": note}, cur=cur)
    return jsonify({"ok": True, "outage": outage}), 201


@attendance_bp.route("/attendance/api/holidays/emergency", methods=["POST"])
@require_module("attendance", "manage_settings")
@require_recent_auth
def api_v2_emergency_holiday():
    """Declare an after-the-fact emergency closure holiday and void unnotified_absence flags on that date."""
    data = get_json_object()
    try:
        hol_date = date.fromisoformat(str(data.get("holiday_date") or business_today().isoformat()))
    except ValueError:
        return jsonify({"error": "Valid holiday_date required", "code": "validation_error"}), 400
    name = str(data.get("holiday_name") or "Emergency Closure").strip()[:120]
    reason = str(data.get("declared_reason") or "").strip()
    if len(reason) < 10:
        return jsonify({"error": "declared_reason must be at least 10 characters", "code": "validation_error"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO holidays (holiday_date, name, declared_by, declared_reason, declared_after_fact)
            VALUES (%s, %s, %s, %s, TRUE)
            ON CONFLICT (holiday_date) DO UPDATE SET
                name = EXCLUDED.name,
                declared_by = EXCLUDED.declared_by,
                declared_reason = EXCLUDED.declared_reason,
                declared_after_fact = TRUE
            RETURNING *
            """,
            (hol_date, name, g.current_user["id"], reason),
        )
        hol = cur.fetchone()
        cur.execute(
            """
            UPDATE employee_red_flags
            SET status = 'voided', voided_by = %s, voided_reason = %s
            WHERE flag_type = 'unnotified_absence' AND work_date = %s AND status IN ('open', 'held_outage')
            """,
            (g.current_user["id"], f"Emergency holiday declared: {reason[:200]}", hol_date),
        )
        voided_cnt = cur.rowcount or 0
        cur.execute("SELECT id FROM employees WHERE status = 'active'")
        for emp_row in cur.fetchall():
            cur.execute(
                "INSERT INTO attendance_recompute_queue (employee_id, work_date) VALUES (%s, %s) ON CONFLICT (employee_id, work_date) DO UPDATE SET queued_at = NOW(), attempts = 0",
                (emp_row["id"], hol_date),
            )
        log_audit("emergency_holiday_declared", "holiday", hol["id"], new_data={"holiday_date": hol_date.isoformat(), "voided_flags": voided_cnt}, cur=cur)
    return jsonify({"ok": True, "holiday": hol, "voided_flags": voided_cnt}), 201


@attendance_bp.route("/attendance/api/late-explanations", methods=["GET", "POST"])
@require_module("attendance", "view")
def api_v2_late_explanations():
    from app.attendance_engine import submit_late_explanation
    from app.permissions import scope_sql as perm_scope_sql

    user = g.current_user
    if request.method == "GET":
        sc_sql, sc_params = perm_scope_sql(user, "attendance", "view", alias="le")
        rows = query_all(
            f"""
            SELECT le.*, e.full_name, e.employee_code
            FROM late_explanations le
            JOIN employees e ON e.id = le.employee_id
            WHERE {sc_sql}
            ORDER BY (le.status = 'pending') DESC, le.work_date DESC, le.id DESC
            LIMIT 200
            """,  # nosec B608  # sc_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
            tuple(sc_params),
        )
        return jsonify({"ok": True, "explanations": rows})

    if not has_permission(user, "attendance", "create"):
        return jsonify({"error": "Forbidden", "code": "forbidden"}), 403
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    if not emp:
        return jsonify({"error": "Employee profile required", "code": "not_found"}), 404
    data = get_json_object()
    allowed = {"work_date", "reason_code", "reason_text", "evidence_url"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    try:
        wd = date.fromisoformat(str(data.get("work_date") or ""))
    except ValueError:
        return jsonify({"error": "Valid work_date (YYYY-MM-DD) is required", "code": "validation_error"}), 400
    try:
        row = submit_late_explanation(
            emp["id"],
            wd,
            str(data.get("reason_code") or "").strip(),
            str(data.get("reason_text") or ""),
            str(data.get("evidence_url") or "").strip(),
            user["id"],
        )
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_late_day"}), 422
    except ValueError as exc:
        code = "conflict" if "already exists" in str(exc) else "validation_error"
        return jsonify({"error": str(exc), "code": code}), 409 if code == "conflict" else 400
    return jsonify({"ok": True, "explanation": row}), 201


@attendance_bp.route("/attendance/api/late-explanations/<int:exp_id>/decide", methods=["POST"])
@require_module("attendance", "approve")
@require_recent_auth
def api_v2_decide_late_explanation(exp_id: int):
    from app.attendance_engine import decide_late_explanation

    user = g.current_user
    exp = query_one("SELECT * FROM late_explanations WHERE id = %s", (exp_id,))
    if not exp or not _attendance_employee_scope(user, exp["employee_id"], "approve"):
        return jsonify({"error": "Late explanation not found", "code": "not_found"}), 404
    data = get_json_object()
    try:
        res = decide_late_explanation(
            exp_id,
            str(data.get("decision") or "").strip(),
            str(data.get("review_note") or data.get("note") or ""),
            user["id"],
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, **res})


@attendance_bp.route("/attendance/api/late-explanations/<int:exp_id>/withdraw", methods=["POST"])
@require_module("attendance", "view")
def api_v2_withdraw_late_explanation(exp_id: int):
    from app.attendance_engine import withdraw_late_explanation

    try:
        updated = withdraw_late_explanation(exp_id, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "conflict"}), 409
    return jsonify({"ok": True, "explanation": updated})


@attendance_bp.route("/attendance/api/overtime", methods=["GET"])
@require_module("attendance", "view")
def api_v2_list_overtime():
    from app.permissions import scope_sql as perm_scope_sql

    sc_sql, sc_params = perm_scope_sql(g.current_user, "attendance", "view", alias="oc")
    rows = query_all(
        f"""
        SELECT oc.*, e.full_name, e.employee_code
        FROM overtime_candidates oc
        JOIN employees e ON e.id = oc.employee_id
        WHERE {sc_sql} AND oc.status <> 'superseded'
        ORDER BY (oc.status = 'pending') DESC, oc.work_date DESC, oc.id DESC
        LIMIT 200
        """,  # nosec B608  # sc_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        tuple(sc_params),
    )
    return jsonify({"ok": True, "overtime": rows})


@attendance_bp.route("/attendance/api/overtime/<int:cand_id>/decide", methods=["POST"])
@require_module("attendance", "approve")
@require_recent_auth
def api_v2_decide_overtime(cand_id: int):
    from app.attendance_engine import decide_overtime_candidate

    user = g.current_user
    cand = query_one("SELECT * FROM overtime_candidates WHERE id = %s", (cand_id,))
    if not cand or not _attendance_employee_scope(user, cand["employee_id"], "approve"):
        return jsonify({"error": "Overtime candidate not found", "code": "not_found"}), 404
    data = get_json_object()
    try:
        approved_min = int(data["approved_minutes"]) if data.get("approved_minutes") not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"error": "approved_minutes must be an integer", "code": "validation_error"}), 400
    try:
        with db_cursor(commit=True) as cur:
            updated = decide_overtime_candidate(
                cur,
                cand_id,
                str(data.get("action") or "").strip().lower(),
                user["id"],
                approved_minutes=approved_min,
                note=str(data.get("note") or ""),
            )
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "candidate": updated})


@attendance_bp.route("/attendance/api/overtime/bulk-decide", methods=["POST"])
@require_module("attendance", "approve")
@require_recent_auth
def api_v2_bulk_decide_overtime():
    from app.attendance_engine import decide_overtime_candidate

    user = g.current_user
    data = get_json_object()
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 50:
        return jsonify({"error": "ids must be a list of 1 to 50 overtime candidate IDs", "code": "validation_error"}), 400
    action = str(data.get("action") or "approve").strip().lower()
    note = str(data.get("note") or "")
    try:
        int_ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify({"error": "ids must contain integers", "code": "validation_error"}), 400

    updated_rows = []
    with db_cursor(commit=True) as cur:
        for cid in int_ids:
            cur.execute("SELECT employee_id FROM overtime_candidates WHERE id = %s", (cid,))
            c = cur.fetchone()
            if not c or not _attendance_employee_scope(user, c["employee_id"], "approve"):
                return jsonify({"error": f"Overtime candidate {cid} not found", "code": "not_found"}), 404
            try:
                updated_rows.append(decide_overtime_candidate(cur, cid, action, user["id"], note=note))
            except PermissionError as exc:
                return jsonify({"error": str(exc), "code": "forbidden"}), 403
            except ValueError as exc:
                return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "updated": updated_rows})


@attendance_bp.route("/attendance/api/off-day-awards", methods=["GET"])
@require_module("attendance", "view")
def api_v2_list_off_day_awards():
    from app.permissions import scope_sql as perm_scope_sql

    sc_sql, sc_params = perm_scope_sql(g.current_user, "attendance", "view", alias="oa")
    rows = query_all(
        f"""
        SELECT oa.*, e.full_name, e.employee_code
        FROM off_day_work_awards oa
        JOIN employees e ON e.id = oa.employee_id
        WHERE {sc_sql} AND oa.status <> 'voided'
        ORDER BY oa.work_date DESC, oa.id DESC
        LIMIT 200
        """,  # nosec B608  # sc_sql built from static scope_sql allow-list; values bound, see docs/security/SQL_REVIEW.md
        tuple(sc_params),
    )
    return jsonify({"ok": True, "awards": rows})


@attendance_bp.route("/attendance/api/off-day-awards/<int:award_id>/verify", methods=["POST"])
@require_module("attendance", "approve")
@require_recent_auth
def api_v2_verify_off_day_award(award_id: int):
    user = g.current_user
    award = query_one("SELECT * FROM off_day_work_awards WHERE id = %s", (award_id,))
    if not award or not _attendance_employee_scope(user, award["employee_id"], "approve"):
        return jsonify({"error": "Off-day award not found", "code": "not_found"}), 404
    data = get_json_object()
    verif = str(data.get("verification") or "").strip().lower()
    if verif not in ("hr_verified", "rejected"):
        return jsonify({"error": "verification must be 'hr_verified' or 'rejected'", "code": "validation_error"}), 400
    emp = query_one("SELECT user_id FROM employees WHERE id = %s", (award["employee_id"],))
    if emp and emp["user_id"] == user["id"]:
        return jsonify({"error": "Cannot verify your own off-day work award", "code": "forbidden"}), 403
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE off_day_work_awards SET verification = %s, verified_by = %s WHERE id = %s AND status = 'accrued' RETURNING *",
            (verif, user["id"], award_id),
        )
        updated = cur.fetchone()
        if not updated:
            return jsonify({"error": "Off-day award is locked or voided", "code": "conflict"}), 409
        log_audit("off_day_award_verified", "off_day_work_award", award_id, new_data={"verification": verif}, cur=cur)
    return jsonify({"ok": True, "award": updated})


@attendance_bp.route("/attendance/api/streaks/<int:employee_id>", methods=["GET"])
@require_module("attendance", "view")
def api_v2_employee_streaks(employee_id: int):
    from app.attendance_engine import desired_late_penalties

    if not _attendance_employee_scope(g.current_user, employee_id, "view"):
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404
    today = business_today()
    with db_cursor(commit=False) as cur:
        streak = desired_late_penalties(cur, employee_id, today - timedelta(days=400), today)
    penalties = query_all(
        "SELECT * FROM late_streak_penalties WHERE employee_id = %s ORDER BY trigger_date DESC, id DESC LIMIT 100",
        (employee_id,),
    )
    return jsonify({"ok": True, "employee_id": employee_id, "counter": streak["counter"], "current_dates": [d.isoformat() for d in streak["current_dates"]], "penalties": penalties})


@attendance_bp.route("/attendance/api/v2/shadow-diff", methods=["GET"])
@require_module("attendance", "approve")
def api_v2_shadow_diff():
    """Compare legacy vs v2 attendance statuses per person per day before engine cutover (§4.9, §8.4)."""
    from calendar import monthrange
    from app.attendance_engine import generate_attendance_shadow_diff
    from app.safe_input import bounded_int

    today = business_today()
    month_key = (request.args.get("month") or "").strip()
    if month_key:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month_key):
            return jsonify({"error": "month must be YYYY-MM", "code": "validation_error"}), 400
        yy, mm = map(int, month_key.split("-", 1))
        from_d = date(yy, mm, 1)
        to_d = date(yy, mm, monthrange(yy, mm)[1])
    else:
        to_d = _query_date("to", today)
        from_d = _query_date("from", to_d.replace(day=1))
    if to_d < from_d or (to_d - from_d).days > 62:
        return jsonify({"error": "Date range must be between 0 and 62 days", "code": "validation_error"}), 400

    emp_id = bounded_int(request.args.get("employee_id"), 1, 2**31 - 1) if request.args.get("employee_id") else None
    with db_cursor(commit=False) as cur:
        report = generate_attendance_shadow_diff(cur, from_d, to_d, employee_id=emp_id)
    return jsonify({"ok": True, **report})
