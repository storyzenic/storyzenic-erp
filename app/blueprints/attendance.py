"""ZKTeco K40 Attendance Integration, Push Endpoint, Unmapped Queue & Midnight-Crossing Shift Engine."""
from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, g, jsonify, render_template, request

from app.approvals import create_approval_request
from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, UTC_TZ, today_dhaka, utc_now

attendance_bp = Blueprint("attendance", __name__)


def hash_device_token(raw_token: str) -> str:
    salt = os.environ.get("DEVICE_PUSH_SHARED_SALT", "dev-salt")
    return hashlib.sha256(f"{salt}:{raw_token}".encode("utf-8")).hexdigest()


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


def recompute_attendance_day(cur, employee_id: int, work_date: date, shift_tz: ZoneInfo = DHAKA_TZ) -> dict:
    """Compute daily attendance from raw_punches using shift rules (including midnight-crossing shifts)."""
    cur.execute("SELECT * FROM employees WHERE id = %s", (employee_id,))
    emp = cur.fetchone()
    shift = _get_employee_shift(cur, employee_id, work_date)

    # Check approved leave or holiday or weekly holiday
    cur.execute("SELECT * FROM holidays WHERE holiday_date = %s", (work_date,))
    holiday = cur.fetchone()
    cur.execute(
        "SELECT * FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved' LIMIT 1",
        (employee_id, work_date),
    )
    leave = cur.fetchone()

    weekly_hol = (shift["weekly_holiday"] if shift and shift["weekly_holiday"] else None) or str(get_setting("attendance", "weekly_holiday", "Friday"))
    weekday_name = work_date.strftime("%A")
    is_weekend = weekday_name.lower() == weekly_hol.lower()

    # Build shift UTC search window
    st_time: time = shift["start_time"] if shift else time(10, 0)
    en_time: time = shift["end_time"] if shift else time(19, 0)
    crosses = bool(shift and shift["crosses_midnight"])

    local_start = datetime.combine(work_date, st_time, tzinfo=shift_tz)
    local_end = datetime.combine(work_date + timedelta(days=1 if crosses else 0), en_time, tzinfo=shift_tz)
    window_start_utc = (local_start - timedelta(hours=4)).astimezone(UTC_TZ)
    window_end_utc = (local_end + timedelta(hours=6)).astimezone(UTC_TZ)

    punches = []
    if emp and emp["device_user_id"]:
        cur.execute(
            """
            SELECT punch_time_utc, source FROM raw_punches
            WHERE device_user_id = %s AND punch_time_utc >= %s AND punch_time_utc <= %s
            ORDER BY punch_time_utc ASC
            """,
            (emp["device_user_id"], window_start_utc, window_end_utc),
        )
        punches = cur.fetchall()

    # Merge duplicate punches within configurable window (default 2 minutes)
    cur.execute("SELECT value_json FROM system_settings WHERE key = 'duplicate_punch_merge_minutes'")
    merge_row = cur.fetchone()
    merge_min = int((merge_row["value_json"] or {}).get("minutes", get_setting("attendance", "duplicate_punch_merge_minutes", 2))) if merge_row else int(get_setting("attendance", "duplicate_punch_merge_minutes", 2))

    deduped = []
    for p in punches:
        if not deduped or (p["punch_time_utc"] - deduped[-1]["punch_time_utc"]).total_seconds() > merge_min * 60:
            deduped.append(p)

    if not deduped:
        if leave:
            status = "on_leave"
        elif holiday:
            status = "holiday"
        elif is_weekend:
            status = "weekend"
        else:
            status = "absent"
        first_in, last_out = None, None
        worked_min, late_min, ot_min = 0, 0, 0
        src = "schedule"
    else:
        first_in = deduped[0]["punch_time_utc"]
        last_out = deduped[-1]["punch_time_utc"]
        worked_min = max(0, int((last_out - first_in).total_seconds() // 60))

        grace_min = int(shift["grace_minutes"] if shift else get_setting("attendance", "grace_minutes", 15))
        sched_start_utc = local_start.astimezone(UTC_TZ)
        late_sec = (first_in - sched_start_utc).total_seconds()
        late_min = max(0, int(late_sec // 60)) if late_sec > grace_min * 60 else 0

        ot_thresh_min = int(float(shift["ot_threshold_hours"] if shift else get_setting("attendance", "ot_threshold_hours", 9.0)) * 60)
        ot_min = max(0, worked_min - ot_thresh_min)

        half_day_min = int(float(shift["half_day_hours"] if shift else get_setting("attendance", "half_day_hours", 4.5)) * 60)
        if len(deduped) == 1 and work_date < today_dhaka():
            status = "missing_out"
        elif worked_min > 0 and len(deduped) > 1 and worked_min < half_day_min:
            status = "half_day"
        elif late_min > 0:
            status = "late"
        else:
            status = "present"
        src = deduped[0]["source"]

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
            updated_at = (NOW() AT TIME ZONE 'UTC')
        WHERE attendance_days.locked_by_payroll = FALSE
        RETURNING *
        """,
        (employee_id, work_date, shift["id"] if shift else None, first_in, last_out, worked_min, ot_min, late_min, status, src),
    )
    return cur.fetchone()


def ingest_raw_punches(device: dict, punches: list[dict], clock_drift_seconds: int = 0, record_count: int | None = None) -> dict:
    """Shared ingestion pipeline for both local pyzk pull and HTTPS LAN Sync Agent push."""
    tz_name = device.get("timezone") or "Asia/Dhaka"
    dev_tz = ZoneInfo(tz_name)
    inserted = 0
    duplicates = 0
    unmapped_users: set[str] = set()
    affected_emp_dates: set[tuple[int, date]] = set()

    with db_cursor(commit=True) as cur:
        for p in punches:
            duid = str(p.get("device_user_id") or p.get("badge_number") or "").strip()
            raw_ts = p.get("punch_time_local") or p.get("punch_time")
            if not duid or not raw_ts:
                continue
            dt_local = datetime.fromisoformat(raw_ts) if isinstance(raw_ts, str) else raw_ts
            if dt_local.tzinfo is not None:
                dt_utc = dt_local.astimezone(UTC_TZ)
                dt_local_naive = dt_local.astimezone(dev_tz).replace(tzinfo=None)
            else:
                dt_local_naive = dt_local
                dt_utc = dt_local.replace(tzinfo=dev_tz).astimezone(UTC_TZ)
            if clock_drift_seconds:
                dt_utc = dt_utc - timedelta(seconds=clock_drift_seconds)
                dt_local_naive = dt_local_naive - timedelta(seconds=clock_drift_seconds)

            raw_src = str(p.get("source") or "zk_k40").strip().lower()
            punch_src = raw_src if raw_src in ("zk_k40", "mock", "manual", "remote") else "zk_k40"
            cur.execute(
                """
                INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, raw_status, source)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (device_id, device_user_id, punch_time_utc) DO NOTHING
                RETURNING id
                """,
                (device["id"], duid, dt_utc, dt_local_naive, int(p.get("raw_status", p.get("punch_state", 0)) or 0), punch_src),
            )
            if cur.fetchone():
                inserted += 1
            else:
                duplicates += 1

            cur.execute("SELECT id FROM employees WHERE device_user_id = %s", (duid,))
            emp = cur.fetchone()
            if not emp:
                unmapped_users.add(duid)
            else:
                local_d = dt_local_naive.date()
                affected_emp_dates.add((emp["id"], local_d))
                # Also recompute previous date in case this morning punch belongs to an overnight shift
                affected_emp_dates.add((emp["id"], local_d - timedelta(days=1)))

        for emp_id, wdate in sorted(affected_emp_dates):
            day_rec = recompute_attendance_day(cur, emp_id, wdate, dev_tz)
            if day_rec and day_rec["status"] == "late":
                from app.automation_engine import trigger_automations
                trigger_automations(
                    "attendance.late",
                    {"entity_type": "employee", "entity_id": emp_id, "employee_id": emp_id, "work_date": wdate.isoformat(), "late_minutes": day_rec["late_minutes"]},
                    idempotency_key_base=f"att.late:{emp_id}:{wdate.isoformat()}",
                )

        drift_warn = abs(clock_drift_seconds) > 120
        new_status = "warning" if drift_warn else "online"
        cur.execute(
            """
            UPDATE devices
            SET last_sync_at = (NOW() AT TIME ZONE 'UTC'),
                last_record_count = COALESCE(%s, last_record_count + %s),
                clock_drift_seconds = %s,
                status = %s
            WHERE id = %s
            """,
            (record_count, inserted, clock_drift_seconds, new_status, device["id"]),
        )
        if drift_warn:
            push_notification(
                title=f"Clock Drift Warning: {device['name']}",
                body=f"Device clock drift is {clock_drift_seconds}s (>120s threshold).",
                link="/attendance",
                severity="warn",
                role_code="pm",
                commit=False,
            )

    return {
        "inserted": inserted,
        "duplicates": duplicates,
        "unmapped_user_ids": sorted(unmapped_users),
        "recomputed_days": len(affected_emp_dates),
        "clock_drift_warning": abs(clock_drift_seconds) > 120,
    }


@attendance_bp.route("/api/v1/attendance/push", methods=["POST"])
def api_push_punches():
    """Token-authenticated endpoint for the standalone LAN Sync Agent (sync_agent/agent.py)."""
    token = request.headers.get("X-Device-Token", "").strip()
    if not token:
        return jsonify({"error": "Missing X-Device-Token"}), 401
    token_hash = hash_device_token(token)
    device = query_one("SELECT * FROM devices WHERE api_token_hash = %s", (token_hash,))
    if not device:
        return jsonify({"error": "Invalid device token"}), 403

    data = request.get_json(silent=True) or {}
    punches = data.get("punches") or []
    drift = int(data.get("clock_drift_seconds", 0))
    rec_cnt = data.get("record_count")
    res = ingest_raw_punches(device, punches, clock_drift_seconds=drift, record_count=rec_cnt)
    log_audit("device_sync_push", "device", device["id"], new_data=res, source="sync_agent")
    return jsonify({"ok": True, **res})


@attendance_bp.route("/api/v1/webhooks/zkteco-pulse", methods=["POST"])
def webhook_zkteco_pulse():
    """Signed webhook receiver for ZKTeco-Pulse push events (attendance.punches_synced)."""
    import hmac as _hmac

    raw = request.get_data()
    dev_token = request.headers.get("X-Device-Token", "").strip()
    sig_hdr = request.headers.get("X-ZKTeco-Signature", "").strip()
    device = None
    if dev_token:
        device = query_one("SELECT * FROM devices WHERE api_token_hash = %s", (hash_device_token(dev_token),))

    secret = os.environ.get("ZKTECO_PULSE_WEBHOOK_SECRET", "").strip()
    if sig_hdr:
        if not secret:
            return jsonify({"error": "ZKTECO_PULSE_WEBHOOK_SECRET is not configured"}), 503
        expected = "sha256=" + _hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if not _hmac.compare_digest(expected, sig_hdr):
            return jsonify({"error": "Invalid ZKTeco webhook signature"}), 401
        if not device:
            dev_name = request.headers.get("X-Device-Name", "").strip()
            device = (
                query_one("SELECT * FROM devices WHERE name = %s", (dev_name,)) if dev_name else None
            ) or query_one("SELECT * FROM devices ORDER BY id LIMIT 1")
    elif not device:
        return jsonify({"error": "Valid X-ZKTeco-Signature or X-Device-Token required"}), 401

    if not device:
        return jsonify({"error": "No target attendance device configured in ERP"}), 404

    data = request.get_json(silent=True) or {}
    punches = data.get("punches") or []
    res = ingest_raw_punches(device, punches, clock_drift_seconds=int(data.get("clock_drift_seconds", 0) or 0))
    log_audit("zkteco_pulse_webhook_push", "device", device["id"], new_data=res, source="zkteco_pulse")
    return jsonify({"ok": True, **res})


@attendance_bp.route("/attendance")
@require_module("attendance", "view")
def attendance_home():
    user = g.current_user
    emp = query_one("SELECT * FROM employees WHERE user_id = %s", (user["id"],))
    devices = query_all("SELECT * FROM devices ORDER BY id")
    shifts = query_all("SELECT * FROM shifts ORDER BY id")
    if user["designation_code"] == "editor" and emp:
        days = query_all(
            "SELECT ad.*, e.full_name, s.name AS shift_name FROM attendance_days ad JOIN employees e ON e.id = ad.employee_id LEFT JOIN shifts s ON s.id = ad.shift_id WHERE ad.employee_id = %s ORDER BY ad.work_date DESC LIMIT 60",
            (emp["id"],),
        )
        corrections = query_all(
            "SELECT pc.*, e.full_name FROM punch_corrections pc JOIN employees e ON e.id = pc.employee_id WHERE pc.employee_id = %s ORDER BY pc.id DESC",
            (emp["id"],),
        )
    else:
        days = query_all(
            "SELECT ad.*, e.full_name, s.name AS shift_name FROM attendance_days ad JOIN employees e ON e.id = ad.employee_id LEFT JOIN shifts s ON s.id = ad.shift_id ORDER BY ad.work_date DESC, e.full_name LIMIT 100"
        )
        corrections = query_all(
            "SELECT pc.*, e.full_name FROM punch_corrections pc JOIN employees e ON e.id = pc.employee_id ORDER BY pc.id DESC LIMIT 50"
        )

    unmapped = query_all(
        """
        SELECT rp.device_user_id, COUNT(*) AS punch_count, MAX(rp.punch_time_utc) AS last_seen
        FROM raw_punches rp
        LEFT JOIN employees e ON e.device_user_id = rp.device_user_id
        WHERE e.id IS NULL
        GROUP BY rp.device_user_id
        ORDER BY last_seen DESC
        """
    )
    employees = query_all("SELECT id, full_name, device_user_id FROM employees WHERE status = 'active' ORDER BY full_name")
    holidays = query_all("SELECT * FROM holidays ORDER BY holiday_date DESC LIMIT 20")
    return render_template(
        "attendance.html",
        devices=devices,
        shifts=shifts,
        days=days,
        corrections=corrections,
        unmapped=unmapped,
        employees=employees,
        holidays=holidays,
    )


@attendance_bp.route("/attendance/api/devices", methods=["GET", "POST"])
@require_module("attendance", "edit")
def api_upsert_device():
    """Register or update a live physical ZKTeco K40 device and optionally its ZKTeco-Pulse bridge URL."""
    if request.method == "GET":
        rows = query_all(
            "SELECT id, name, ip_address, port, comm_key, timezone, transport, pulse_bridge_url, serial_number, firmware_version, last_sync_at, last_record_count, device_capacity, clock_drift_seconds, last_device_time, last_error, status FROM devices ORDER BY id"
        )
        return jsonify({"ok": True, "devices": rows})

    import secrets as _secrets

    data = request.get_json(silent=True) or {}
    dev_id = data.get("id")
    name = (data.get("name") or "").strip()
    ip_addr = (data.get("ip_address") or "").strip()
    if not name or not ip_addr:
        return jsonify({"error": "Device name and ip_address are required"}), 400
    try:
        port = int(data.get("port", 4370))
        comm_key = int(data.get("comm_key", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "port and comm_key must be integers"}), 400
    if not (1 <= port <= 65535):
        return jsonify({"error": "port must be between 1 and 65535"}), 400
    transport = (data.get("transport") or "tcp").strip().lower()
    if transport not in ("tcp", "udp"):
        return jsonify({"error": "transport must be 'tcp' or 'udp'"}), 400
    tz_name = (data.get("timezone") or "Asia/Dhaka").strip()
    try:
        ZoneInfo(tz_name)
    except Exception:
        return jsonify({"error": f"Invalid timezone: {tz_name}"}), 400
    pulse_url = (data.get("pulse_bridge_url") or "").strip()
    if pulse_url and not (pulse_url.startswith("http://") or pulse_url.startswith("https://")):
        return jsonify({"error": "pulse_bridge_url must start with http:// or https://"}), 400

    raw_token = (data.get("device_token") or "").strip()
    issued_token = None
    if dev_id:
        with db_cursor(commit=True) as cur:
            if raw_token:
                cur.execute(
                    """
                    UPDATE devices
                    SET name = %s, ip_address = %s, port = %s, comm_key = %s, timezone = %s,
                        transport = %s, pulse_bridge_url = %s, api_token_hash = %s
                    WHERE id = %s
                    RETURNING id, name, ip_address, port, comm_key, timezone, transport, pulse_bridge_url, status
                    """,
                    (name, ip_addr, port, comm_key, tz_name, transport, pulse_url, hash_device_token(raw_token), int(dev_id)),
                )
            else:
                cur.execute(
                    """
                    UPDATE devices
                    SET name = %s, ip_address = %s, port = %s, comm_key = %s, timezone = %s,
                        transport = %s, pulse_bridge_url = %s
                    WHERE id = %s
                    RETURNING id, name, ip_address, port, comm_key, timezone, transport, pulse_bridge_url, status
                    """,
                    (name, ip_addr, port, comm_key, tz_name, transport, pulse_url, int(dev_id)),
                )
            row = cur.fetchone()
        if not row:
            return jsonify({"error": "Device not found"}), 404
        log_audit("device_updated", "device", row["id"], new_data={"name": name, "ip": ip_addr, "port": port})
        return jsonify({"ok": True, "device": row})

    if not raw_token:
        issued_token = "szk40_" + _secrets.token_urlsafe(18)
        raw_token = issued_token
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO devices (name, ip_address, port, comm_key, timezone, transport, pulse_bridge_url, api_token_hash, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'online')
            ON CONFLICT (name) DO UPDATE SET
                ip_address = EXCLUDED.ip_address,
                port = EXCLUDED.port,
                comm_key = EXCLUDED.comm_key,
                timezone = EXCLUDED.timezone,
                transport = EXCLUDED.transport,
                pulse_bridge_url = EXCLUDED.pulse_bridge_url
            RETURNING id, name, ip_address, port, comm_key, timezone, transport, pulse_bridge_url, status
            """,
            (name, ip_addr, port, comm_key, tz_name, transport, pulse_url, hash_device_token(raw_token)),
        )
        row = cur.fetchone()
    log_audit("device_registered", "device", row["id"], new_data={"name": name, "ip": ip_addr, "port": port})
    resp = {"ok": True, "device": row}
    if issued_token:
        resp["device_token"] = issued_token
    return jsonify(resp), 201


@attendance_bp.route("/attendance/api/devices/<int:device_id>/test", methods=["POST"])
@require_module("attendance", "edit")
def api_test_k40_device(device_id: int):
    """Live TCP/UDP hardware connectivity check against a ZKTeco K40 terminal."""
    from sync_agent.zk_pull import probe_k40_device

    device = query_one("SELECT * FROM devices WHERE id = %s", (device_id,))
    if not device:
        return jsonify({"error": "Device not found"}), 404

    try:
        info = probe_k40_device(
            device["ip_address"],
            port=int(device["port"] or 4370),
            comm_key=int(device.get("comm_key") or 0),
            transport=device.get("transport") or "tcp",
            timeout=6,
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
    except Exception as exc:
        err_str = str(exc)[:240]
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET status = 'offline', last_error = %s WHERE id = %s", (err_str, device_id))
        log_audit("device_probe_failed", "device", device_id, new_data={"error": err_str})
        return jsonify({"ok": False, "status": "offline", "error": err_str}), 502


def sync_live_k40_device(device: dict, include_users: bool = True) -> dict:
    """Pull live attendance punches (and optionally map users) directly from K40 over pyzk."""
    from sync_agent.zk_pull import pull_punches_from_k40

    pulled = pull_punches_from_k40(
        device["ip_address"],
        port=int(device["port"] or 4370),
        comm_key=int(device.get("comm_key") or 0),
        transport=device.get("transport") or "tcp",
        since_utc=None,
        device_timezone=device.get("timezone") or "Asia/Dhaka",
        include_users=include_users,
    )
    auto_mapped = 0
    if pulled.get("users"):
        with db_cursor(commit=True) as cur:
            for u in pulled["users"]:
                cur.execute("SELECT id FROM employees WHERE device_user_id = %s", (u["device_user_id"],))
                if cur.fetchone():
                    continue
                cur.execute(
                    "SELECT id FROM employees WHERE LOWER(full_name) = LOWER(%s) AND (device_user_id IS NULL OR device_user_id = '') LIMIT 1",
                    (u["name"],),
                )
                matched = cur.fetchone()
                if matched:
                    cur.execute("UPDATE employees SET device_user_id = %s WHERE id = %s", (u["device_user_id"], matched["id"]))
                    auto_mapped += 1

    res = ingest_raw_punches(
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
                last_error = ''
            WHERE id = %s
            """,
            (pulled.get("serial_number", ""), pulled.get("firmware_version", ""), pulled.get("device_time", ""), device["id"]),
        )
    return {
        **res,
        "record_count": pulled.get("record_count", 0),
        "users_discovered": len(pulled.get("users") or []),
        "auto_mapped_users": auto_mapped,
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
        log_audit("device_live_sync", "device", device_id, new_data=res)
        return jsonify({"ok": True, **res})
    except Exception as exc:
        err_str = str(exc)[:240]
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET status = 'offline', last_error = %s WHERE id = %s", (err_str, device_id))
        log_audit("device_live_sync_failed", "device", device_id, new_data={"error": err_str})
        return jsonify({"ok": False, "error": err_str}), 502


@attendance_bp.route("/attendance/api/devices/<int:device_id>/sync-pulse", methods=["POST"])
@require_module("attendance", "edit")
def api_sync_via_pulse_bridge(device_id: int):
    """Pull attendance logs from an operator-configured ZKTeco-Pulse service on the LAN/loopback."""
    import json as _json
    import urllib.request as _ureq
    from urllib.parse import urlparse as _urlparse

    device = query_one("SELECT * FROM devices WHERE id = %s", (device_id,))
    if not device:
        return jsonify({"error": "Device not found"}), 404
    bridge_url = (device.get("pulse_bridge_url") or os.environ.get("ZKTECO_PULSE_URL", "")).strip().rstrip("/")
    if not bridge_url:
        return jsonify({"error": "pulse_bridge_url is not configured on this device (e.g. http://127.0.0.1:8080)"}), 400
    parsed = _urlparse(bridge_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return jsonify({"error": "Invalid pulse_bridge_url"}), 400

    api_key = (request.get_json(silent=True) or {}).get("api_key") or os.environ.get("ZKTECO_PULSE_API_KEY", "")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key

    try:
        # Optional live pull via ZKTeco-Pulse HTTP API (LAN bridge only)
        logs_url = f"{bridge_url}/api/logs?limit=250"
        req = _ureq.Request(logs_url, headers=headers, method="GET")  # nosec B310 - scheme validated http/https above for configured LAN K40 bridge
        with _ureq.urlopen(req, timeout=8) as resp:  # nosec B310
            payload = _json.loads(resp.read().decode("utf-8"))
        raw_logs = payload.get("logs") or payload if isinstance(payload, dict) else (payload or [])
        punches = []
        for lg in raw_logs:
            duid = str(lg.get("badge_number") or lg.get("device_user_id") or "").strip()
            pt = lg.get("punch_time") or lg.get("punch_time_local")
            if duid and pt:
                punches.append({
                    "device_user_id": duid,
                    "punch_time_local": str(pt).replace(" ", "T"),
                    "raw_status": int(lg.get("punch_state") or 0),
                    "source": "zk_k40",
                })
        res = ingest_raw_punches(device, punches, clock_drift_seconds=0)
        log_audit("device_pulse_sync", "device", device_id, new_data=res)
        return jsonify({"ok": True, "bridge_url": bridge_url, **res})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:240]}), 502


@attendance_bp.route("/attendance/api/mock-sync", methods=["POST"])
@require_module("attendance", "edit")
def api_mock_sync():
    """Run local mock K40 punch sync for testing without physical hardware."""
    from sync_agent.mock_k40 import generate_mock_punches

    device = query_one("SELECT * FROM devices ORDER BY id LIMIT 1")
    if not device:
        return jsonify({"error": "No device registered"}), 404
    punches = generate_mock_punches(today_dhaka())
    res = ingest_raw_punches(device, punches, clock_drift_seconds=0)
    return jsonify({"ok": True, **res})


@attendance_bp.route("/attendance/api/corrections", methods=["POST"])
@require_module("attendance", "create")
def api_request_correction():
    """Remote check-in or missing-punch correction (Dual-Control approval)."""
    data = request.get_json(silent=True) or {}
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    role = g.current_user.get("designation_code")
    own_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    emp_id = data.get("employee_id") if role in ("owner", "pm", "accounts") and data.get("employee_id") else (own_emp["id"] if own_emp else None) or (emp["id"] if emp else None)
    if not emp_id:
        return jsonify({"error": "employee_id required"}), 400
    work_date = data.get("work_date") or today_dhaka().isoformat()
    reason = (data.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "reason is required"}), 400
    ctype = data.get("correction_type", "remote_checkin")
    in_ts = data.get("requested_in_utc") or utc_now().isoformat()
    out_ts = data.get("requested_out_utc") or None

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO punch_corrections
                (employee_id, work_date, requested_in_utc, requested_out_utc, reason, correction_type, creator_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (emp_id, work_date, in_ts, out_ts, reason, ctype, g.current_user["id"]),
        )
        pc_id = cur.fetchone()["id"]

    approval_id = create_approval_request(
        entity_type="punch_correction",
        entity_id=pc_id,
        action_type=ctype,
        payload={"employee_id": emp_id, "work_date": work_date},
        reason=reason,
        creator_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "correction_id": pc_id, "approval_id": approval_id}), 201


@attendance_bp.route("/attendance/api/map-user", methods=["POST"])
@require_module("attendance", "edit")
def api_map_device_user():
    data = request.get_json(silent=True) or {}
    role = g.current_user.get("designation_code")
    own_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (g.current_user["id"],))
    emp_id = data.get("employee_id") if role in ("owner", "pm", "accounts") and data.get("employee_id") else (own_emp["id"] if own_emp else None)
    duid = str(data.get("device_user_id") or "").strip()
    if not emp_id or not duid:
        return jsonify({"error": "employee_id and device_user_id required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE employees SET device_user_id = %s WHERE id = %s", (duid, emp_id))
        cur.execute("SELECT DISTINCT DATE(punch_time_local) AS d FROM raw_punches WHERE device_user_id = %s", (duid,))
        recompute_dates: set[date] = set()
        for r in cur.fetchall():
            recompute_dates.add(r["d"])
            recompute_dates.add(r["d"] - timedelta(days=1))
        for d in sorted(recompute_dates):
            recompute_attendance_day(cur, int(emp_id), d)
    log_audit("device_user_mapped", "employee", emp_id, new_data={"device_user_id": duid})
    return jsonify({"ok": True})
