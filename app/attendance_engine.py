"""ERP v2.0 Multi-Channel Attendance Reconciler, Channel Adapters, Late Streak, Overtime & Off-Day Engines."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import parse_qs

from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.crypto_vault import encrypt_credentials
from app.db import db_cursor, query_one
from app.i18n import t
from app.policy import get_policy
from app.safe_input import as_dict, clean_text
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, UTC_TZ, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.attendance_engine")

_VALID_MODES = ("legacy", "shadow", "v2")
_LATE_REASONS = (
    "traffic",
    "transport",
    "health",
    "family",
    "weather_or_hartal",
    "client_call",
    "device_or_channel_issue",
    "other",
)
_DEFAULT_SHIFT_MINUTES = 540
_MAX_SCAN_HISTORY_DAYS = 400


def attendance_engine_mode() -> str:
    """Return active attendance engine flag: 'legacy', 'shadow', or 'v2'."""
    mode = os.environ.get("ATTENDANCE_ENGINE", "legacy").strip().lower()
    return mode if mode in _VALID_MODES else "legacy"


def _payload_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Channel Adapter Contract (Section 3.1.4)
# ---------------------------------------------------------------------------
class ChannelAdapter:
    """Uniform adapter contract for Slack, Telegram, Web, and Manual attendance channels."""

    channel_key: str = ""

    def verify(self, req: Any, channel_row: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    def subject(self, payload: dict[str, Any], channel_row: dict[str, Any]) -> tuple[str, str]:
        return "", ""

    def parse(self, req: Any, channel_row: dict[str, Any]) -> list[dict[str, Any]]:
        return []


def _match_attendance_text(text: str, cfg: dict[str, Any]) -> str | None:
    """Case-insensitive whole-token matching against keywords_in/out and /leave, /wfh commands."""
    raw = (text or "").strip()
    if not raw:
        return None
    normalized = " ".join(raw.split()).lower()
    first_tok = normalized.split(" ", 1)[0]

    commands = [str(c).strip().lower() for c in (cfg.get("commands") or ["/in", "/out", "/leave", "/wfh"])]
    if first_tok == "/in" and "/in" in commands:
        return "check_in"
    if first_tok == "/out" and "/out" in commands:
        return "check_out"
    if first_tok == "/leave" and "/leave" in commands:
        return "leave_notice"
    if first_tok == "/wfh" and "/wfh" in commands:
        return "wfh_notice"

    kw_in = [" ".join(str(k).split()).lower() for k in (cfg.get("keywords_in") or ["in", "checkin", "check in"])]
    kw_out = [" ".join(str(k).split()).lower() for k in (cfg.get("keywords_out") or ["out", "checkout", "check out"])]
    if normalized in kw_in:
        return "check_in"
    if normalized in kw_out:
        return "check_out"
    return None


def _parse_slack_ts(ts_raw: Any) -> datetime:
    try:
        epoch = float(str(ts_raw).strip())
        return datetime.fromtimestamp(epoch, tz=UTC_TZ)
    except (TypeError, ValueError, OSError):
        return utc_now()


class SlackAdapter(ChannelAdapter):
    """Slack Events API and slash command intake adapter."""

    channel_key = "slack"

    def verify(self, req: Any, channel_row: dict[str, Any]) -> tuple[bool, str]:
        from app.adapters import webhook_secret_for
        from app.blueprints.integrations import _slack_signature_valid, _timestamp_fresh

        secret = webhook_secret_for("slack", "SLACK_SIGNING_SECRET", ("signing_secret",))
        if not secret:
            return False, "Slack signing secret is not configured"
        ts = req.headers.get("X-Slack-Request-Timestamp", "")
        sig = req.headers.get("X-Slack-Signature", "")
        if not _timestamp_fresh(ts):
            return False, "Missing or stale Slack timestamp"
        raw = req.get_data()
        if not _slack_signature_valid(secret, ts, raw, sig):
            return False, "Invalid Slack signature"
        return True, ""

    def subject(self, payload: dict[str, Any], channel_row: dict[str, Any]) -> tuple[str, str]:
        ev = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        team = clean_text(payload.get("team_id") or ev.get("team") or "", 64, keep_newlines=False)
        uid = clean_text(ev.get("user") or payload.get("user_id") or "", 128, keep_newlines=False)
        return team, uid

    def parse(self, req: Any, channel_row: dict[str, Any]) -> list[dict[str, Any]]:
        cfg = as_dict(channel_row.get("config_json"))
        raw_bytes = req.get_data()
        content_type = (req.content_type or "").lower()
        data: dict[str, Any] = {}
        is_slash = False

        if "application/x-www-form-urlencoded" in content_type or req.form:
            form_dict = req.form.to_dict(flat=True) if req.form else {}
            if not form_dict and raw_bytes:
                qs = parse_qs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                form_dict = {k: v[0] for k, v in qs.items() if v}
            data = form_dict
            is_slash = "command" in data
        else:
            parsed = req.get_json(silent=True)
            data = parsed if isinstance(parsed, dict) else {}

        cfg_team = clean_text(cfg.get("team_id") or os.environ.get("SLACK_TEAM_ID") or "", 64, keep_newlines=False)
        ev_team = clean_text(data.get("team_id") or "", 64, keep_newlines=False)
        if cfg_team and ev_team and ev_team != cfg_team:
            raise PermissionError("Slack workspace mismatch")

        source_ip = clean_text(req.remote_addr or "", 64, keep_newlines=False) or None

        if is_slash:
            cmd = clean_text(data.get("command") or "", 32, keep_newlines=False)
            text = clean_text(data.get("text") or "", 400, keep_newlines=False)
            full_text = f"{cmd} {text}".strip()
            kind = _match_attendance_text(full_text, cfg)
            if not kind:
                return []
            ext_id = clean_text(data.get("trigger_id") or f"slash:{uuid.uuid4().hex}", 200, keep_newlines=False)
            subj = clean_text(data.get("user_id") or "", 128, keep_newlines=False)
            if not subj:
                return []
            return [{
                "external_event_id": ext_id,
                "external_subject": subj,
                "external_tenant": ev_team,
                "event_kind": kind,
                "occurred_at_utc": utc_now(),
                "clock_source": "provider",
                "raw_text": full_text[:500],
                "payload_sha256": _payload_sha256(data),
                "source_ip": source_ip,
                "thread_ts": None,
                "channel_ref": clean_text(data.get("channel_id") or "", 64, keep_newlines=False),
            }]

        ev = data.get("event") if isinstance(data.get("event"), dict) else {}
        if not ev or ev.get("type") != "message":
            return []

        cfg_chan = clean_text(cfg.get("channel_id") or "", 64, keep_newlines=False)
        ev_chan = clean_text(ev.get("channel") or "", 64, keep_newlines=False)
        if cfg_chan and ev_chan != cfg_chan:
            return []
        if ev.get("bot_id"):
            return []

        subtype = clean_text(ev.get("subtype") or "", 40, keep_newlines=False)
        # Handle deleted messages as explicit retract events (Section 3.1.4 step 2)
        if subtype == "message_deleted":
            prev = ev.get("previous_message") if isinstance(ev.get("previous_message"), dict) else {}
            deleted_ts = clean_text(ev.get("deleted_ts") or prev.get("ts") or "", 64, keep_newlines=False)
            subj = clean_text(prev.get("user") or ev.get("user") or "", 128, keep_newlines=False)
            if not deleted_ts or not subj:
                return []
            ext_id = clean_text(data.get("event_id") or f"del:{deleted_ts}", 200, keep_newlines=False)
            return [{
                "external_event_id": ext_id,
                "external_subject": subj,
                "external_tenant": ev_team,
                "event_kind": "retract",
                "deleted_message_ts": deleted_ts,
                "occurred_at_utc": _parse_slack_ts(ev.get("event_ts") or ev.get("ts")),
                "clock_source": "provider",
                "raw_text": clean_text(prev.get("text") or "", 500, keep_newlines=False),
                "payload_sha256": _payload_sha256(data),
                "source_ip": source_ip,
                "thread_ts": deleted_ts,
                "channel_ref": ev_chan,
            }]

        if subtype:  # Ignore edits (message_changed), joins, etc.
            return []
        # Ignore thread replies
        if ev.get("thread_ts") and ev.get("thread_ts") != ev.get("ts"):
            return []

        text = clean_text(ev.get("text") or "", 500, keep_newlines=False)
        kind = _match_attendance_text(text, cfg)
        if not kind:
            return []

        subj = clean_text(ev.get("user") or "", 128, keep_newlines=False)
        msg_ts = clean_text(ev.get("ts") or ev.get("event_ts") or "", 64, keep_newlines=False)
        ext_id = clean_text(data.get("event_id") or f"msg:{msg_ts}", 200, keep_newlines=False)
        if not subj or not ext_id:
            return []

        return [{
            "external_event_id": ext_id,
            "external_subject": subj,
            "external_tenant": ev_team,
            "event_kind": kind,
            "message_ts": msg_ts,
            "occurred_at_utc": _parse_slack_ts(ev.get("event_ts") or ev.get("ts")),
            "clock_source": "provider",
            "raw_text": text,
            "payload_sha256": _payload_sha256(data),
            "source_ip": source_ip,
            "thread_ts": msg_ts,
            "channel_ref": ev_chan,
        }]


class TelegramAdapter(ChannelAdapter):
    """Telegram webhook attendance adapter (/in, /out, /leave, /wfh)."""

    channel_key = "telegram"

    def verify(self, req: Any, channel_row: dict[str, Any]) -> tuple[bool, str]:
        from app.adapters import webhook_secret_for

        secret = webhook_secret_for("telegram", "TELEGRAM_WEBHOOK_SECRET", ("webhook_secret", "bot_token"))
        if not secret:
            return False, "Telegram webhook secret not configured"
        hdr = req.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hdr or not hmac.compare_digest(secret.encode("utf-8"), hdr.encode("utf-8")):
            return False, "Invalid Telegram webhook token"
        return True, ""

    def subject(self, payload: dict[str, Any], channel_row: dict[str, Any]) -> tuple[str, str]:
        msg = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        frm = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        return "", clean_text(str(frm.get("id") or ""), 128, keep_newlines=False)

    def parse(self, req: Any, channel_row: dict[str, Any]) -> list[dict[str, Any]]:
        data = req.get_json(silent=True)
        if not isinstance(data, dict):
            return []
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        if not msg:
            return []
        text = clean_text(msg.get("text") or "", 500, keep_newlines=False)
        cfg = as_dict(channel_row.get("config_json"))
        kind = _match_attendance_text(text, cfg)
        if not kind:
            return []
        frm = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        uid = clean_text(str(frm.get("id") or ""), 128, keep_newlines=False)
        update_id = data.get("update_id") or msg.get("message_id")
        if not uid or update_id is None:
            return []
        try:
            ts = datetime.fromtimestamp(float(msg.get("date")), tz=UTC_TZ)
        except (TypeError, ValueError, OSError):
            ts = utc_now()
        return [{
            "external_event_id": f"tg:{update_id}",
            "external_subject": uid,
            "external_tenant": "",
            "event_kind": kind,
            "occurred_at_utc": ts,
            "clock_source": "provider",
            "raw_text": text,
            "payload_sha256": _payload_sha256(data),
            "source_ip": clean_text(req.remote_addr or "", 64, keep_newlines=False) or None,
        }]


class WebAdapter(ChannelAdapter):
    """Browser check-in/out adapter (optional allowed_cidrs restriction)."""

    channel_key = "web"

    def verify(self, req: Any, channel_row: dict[str, Any]) -> tuple[bool, str]:
        cfg = as_dict(channel_row.get("config_json"))
        cidrs = cfg.get("allowed_cidrs") or []
        if cidrs:
            remote_raw = (req.remote_addr or "").strip()
            try:
                addr = ipaddress.ip_address(remote_raw)
            except ValueError:
                return False, "Client IP is not permitted for web check-in"
            matched = False
            for c in cidrs:
                try:
                    if addr in ipaddress.ip_network(str(c).strip(), strict=False):
                        matched = True
                        break
                except ValueError:
                    continue
            if not matched:
                return False, "Client IP is outside allowed_cidrs for web check-in"
        return True, ""


_ADAPTERS: dict[str, ChannelAdapter] = {
    "slack": SlackAdapter(),
    "telegram": TelegramAdapter(),
    "web": WebAdapter(),
    "manual": ChannelAdapter(),
}


def get_adapter(adapter_key: str) -> ChannelAdapter:
    return _ADAPTERS.get(adapter_key) or ChannelAdapter()


# ---------------------------------------------------------------------------
# Reconciler Core (Section 3.1.2)
# ---------------------------------------------------------------------------
def _canonical_reconcile_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def _parse_local_hhmm(work_date: date, hhmm: str, tz) -> datetime:
    hr_s, min_s = str(hhmm).strip().split(":", 1)
    return datetime.combine(work_date, time(int(hr_s), int(min_s)), tzinfo=tz).astimezone(UTC_TZ)


def _fetch_k40_events(cur: Any, employee_id: int, emp: dict[str, Any] | None, win_start: datetime, win_end: datetime, mock_ok: bool) -> list[dict[str, Any]]:
    duid = (emp["device_user_id"] if emp else None) or ""
    cur.execute(
        """
        SELECT rp.id, COALESCE(rp.corrected_time_utc, rp.punch_time_utc) AS punch_time_utc, rp.source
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
        ORDER BY 2 ASC, 1 ASC
        """,
        (
            win_start - timedelta(days=1),
            win_end + timedelta(days=1),
            win_start,
            win_end,
            mock_ok,
            duid,
            employee_id,
            employee_id,
        ),
    )
    return cur.fetchall()


def _fetch_channel_events(
    cur: Any,
    employee_id: int,
    work_date: date,
    win_start: datetime,
    win_end: datetime,
    biz_tz,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Return (accepted_events_in_window, ignored_outside_window, identity_unverified)."""
    day_lo = datetime.combine(work_date, time(0, 0), tzinfo=biz_tz).astimezone(UTC_TZ) - timedelta(hours=6)
    day_hi = datetime.combine(work_date + timedelta(days=1), time(6, 0), tzinfo=biz_tz).astimezone(UTC_TZ)
    cur.execute(
        """
        SELECT e.id, e.channel_id, e.event_kind, e.occurred_at_utc, e.clock_source,
               c.channel_key, c.role AS channel_role, c.priority AS channel_priority, c.trust_level,
               i.valid_from, i.created_at AS identity_created_at
        FROM attendance_raw_events e
        JOIN attendance_channels c ON c.id = e.channel_id
        JOIN attendance_channel_identities i
          ON i.channel_id = e.channel_id
         AND (i.external_tenant = e.external_tenant OR i.external_tenant = '')
         AND i.external_subject = e.external_subject
         AND i.employee_id = %s
         AND i.valid_from <= (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE
         AND (i.valid_to IS NULL OR (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE <= i.valid_to)
        WHERE c.is_enabled = TRUE AND c.role <> 'disabled'
          AND e.event_kind IN ('check_in', 'check_out', 'presence')
          AND e.occurred_at_utc >= %s AND e.occurred_at_utc <= %s
          AND NOT EXISTS (SELECT 1 FROM attendance_raw_events r WHERE r.retracts_event_id = e.id)
        ORDER BY e.occurred_at_utc ASC, e.id ASC
        """,
        (employee_id, min(win_start, day_lo), max(win_end, day_hi)),
    )
    rows = cur.fetchall()
    in_window: list[dict[str, Any]] = []
    outside_primary = False
    identity_unverified = False
    for r in rows:
        ts = r["occurred_at_utc"]
        id_created_date = r["identity_created_at"].astimezone(biz_tz).date() if r.get("identity_created_at") else work_date
        if id_created_date > work_date:
            identity_unverified = True
        if win_start <= ts <= win_end:
            in_window.append(r)
        elif (ts.astimezone(biz_tz).date() == work_date) and r["channel_role"] == "primary":
            outside_primary = True
    return in_window, outside_primary, identity_unverified


def _resolve_channel_meta(cur: Any, first_in: datetime | None, claimed_in_ev: dict | None, door_first: datetime | None, chan_events: list[dict], corr_in: datetime | None) -> tuple[str | None, str | None, str]:
    in_key = None
    out_key = None
    src = "schedule"
    if corr_in is not None:
        in_key = "manual"
        src = "correction"
    elif claimed_in_ev:
        in_key = claimed_in_ev["channel_key"]
        src = in_key
    elif door_first is not None:
        in_key = "zk_k40"
        src = "zk_k40"
    elif chan_events:
        in_key = chan_events[0]["channel_key"]
        src = in_key
    return in_key, out_key, src


def reconcile_day(
    cur: Any,
    employee_id: int,
    work_date: date,
    shift_tz=None,
    *,
    write_db: bool = True,
) -> dict[str, Any]:
    """Deterministic v2 attendance reconciler (Section 3.1.2). Preserves advisory lock & payroll lock guard."""
    from app.blueprints.attendance import (
        _business_tz,
        _get_employee_shift,
        _punch_window_utc,
        _setting_int,
        _shift_local_bounds,
        mock_attendance_allowed,
    )

    biz_tz = _business_tz()
    cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (employee_id, work_date.toordinal()))

    cur.execute("SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = %s", (employee_id, work_date))
    existing_day = cur.fetchone()

    cur.execute("SELECT * FROM employees WHERE id = %s", (employee_id,))
    emp = cur.fetchone()
    pol_wrap = get_policy(cur, work_date)
    P = pol_wrap["policy"]
    policy_version_id = pol_wrap["id"]

    shift = _get_employee_shift(cur, employee_id, work_date)
    cur.execute("SELECT * FROM holidays WHERE holiday_date = %s", (work_date,))
    holiday = cur.fetchone()
    cur.execute(
        "SELECT * FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status = 'approved' LIMIT 1",
        (employee_id, work_date),
    )
    leave = cur.fetchone()

    weekly_hol = (shift["weekly_holiday"] if shift and shift["weekly_holiday"] else None) or str(P["office"].get("weekly_holiday") or "Friday")
    is_weekend = work_date.strftime("%A").lower() == weekly_hol.lower()
    day_off = "on_leave" if leave else ("holiday" if holiday else ("weekend" if is_weekend else None))

    local_start, local_end = _shift_local_bounds(shift, work_date, biz_tz)
    sched_start_utc = local_start.astimezone(UTC_TZ)
    sched_end_utc = local_end.astimezone(UTC_TZ)
    win_start, win_end = _punch_window_utc(cur, employee_id, work_date, shift, biz_tz)

    mock_ok = mock_attendance_allowed()
    raw_door = _fetch_k40_events(cur, employee_id, emp, win_start, win_end, mock_ok)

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

    door_events: list[dict[str, Any]] = []
    for p in raw_door:
        if not door_events or (p["punch_time_utc"] - door_events[-1]["punch_time_utc"]).total_seconds() > merge_min * 60:
            door_events.append(p)

    chan_events, ignored_outside_win, identity_unverified = _fetch_channel_events(cur, employee_id, work_date, win_start, win_end, biz_tz)

    cur.execute(
        """
        SELECT id, requested_in_utc, requested_out_utc, correction_type
        FROM punch_corrections
        WHERE employee_id = %s AND work_date = %s AND status = 'approved'
        ORDER BY id ASC
        """,
        (employee_id, work_date),
    )
    corrections = cur.fetchall()

    # Check primary channel & outages overlapping shift start window
    cur.execute("SELECT id, channel_key FROM attendance_channels WHERE role = 'primary' AND is_enabled = TRUE LIMIT 1")
    primary_chan = cur.fetchone()
    outage_ids: list[int] = []
    if primary_chan:
        cur.execute(
            """
            SELECT id FROM attendance_channel_outages
            WHERE channel_id = %s
              AND started_at <= %s
              AND (ended_at IS NULL OR ended_at >= %s)
            ORDER BY id ASC
            """,
            (primary_chan["id"], sched_start_utc + timedelta(hours=1), sched_start_utc - timedelta(minutes=30)),
        )
        outage_ids = [r["id"] for r in cur.fetchall()]

    emp_status = (emp.get("status") if emp else "active") or "active"
    emp_start = emp.get("start_date") if emp else None
    expected_working_day = bool(day_off is None and emp_status == "active" and (emp_start is None or work_date >= emp_start))
    off_day_kind = "friday" if day_off == "weekend" else ("holiday" if day_off == "holiday" else None)

    canonical_in = {
        "policy_id": policy_version_id,
        "shift_id": shift["id"] if shift else None,
        "leave_id": leave["id"] if leave else None,
        "holiday_id": holiday["id"] if holiday else None,
        "expected_working_day": expected_working_day,
        "door": [[d["id"], d["punch_time_utc"].isoformat()] for d in door_events],
        "chan": [[c["id"], c["occurred_at_utc"].isoformat(), c["event_kind"]] for c in chan_events],
        "corr": [[c["id"], c["correction_type"], c["requested_in_utc"].isoformat() if c["requested_in_utc"] else None, c["requested_out_utc"].isoformat() if c["requested_out_utc"] else None] for c in corrections],
        "outages": outage_ids,
        "outside_win": ignored_outside_win,
        "id_unverified": identity_unverified,
        "attendance_mode": (emp.get("attendance_mode") if emp else "device") or "device",
        "primary_channel_id": primary_chan["id"] if primary_chan else None,
    }
    in_sha256 = _canonical_reconcile_hash(canonical_in)

    if write_db and existing_day and existing_day.get("inputs_sha256") == in_sha256 and existing_day.get("reconciled_at") is not None:
        return existing_day

    if write_db and existing_day and existing_day.get("locked_by_payroll"):
        if existing_day.get("inputs_sha256") != in_sha256:
            log_audit(
                "attendance_post_lock_input_changed",
                "attendance_day",
                existing_day["id"],
                old_data={"inputs_sha256": existing_day.get("inputs_sha256")},
                new_data={"inputs_sha256": in_sha256, "work_date": work_date.isoformat()},
                cur=cur,
            )
        return existing_day

    primary_events = [e for e in chan_events if e["channel_role"] == "primary"]
    fallback_events = [e for e in chan_events if e["channel_role"] != "primary"]

    corr_override_in = corr_override_out = None
    extra_corr_times: list[datetime] = []
    for corr in corrections:
        if corr["correction_type"] in ("time_fix", "channel_conflict"):
            if corr["requested_in_utc"]:
                corr_override_in = corr["requested_in_utc"]
            if corr["requested_out_utc"]:
                corr_override_out = corr["requested_out_utc"]
        else:
            if corr["requested_in_utc"]:
                extra_corr_times.append(corr["requested_in_utc"])
            if corr["requested_out_utc"]:
                extra_corr_times.append(corr["requested_out_utc"])

    primary_ins = [e for e in primary_events if e["event_kind"] == "check_in"]
    primary_outs = [e for e in primary_events if e["event_kind"] == "check_out"]
    claimed_in_ev = primary_ins[0] if primary_ins else None
    claimed_out_ev = primary_outs[-1] if primary_outs else None
    claimed_in = claimed_in_ev["occurred_at_utc"] if claimed_in_ev else None
    claimed_out = claimed_out_ev["occurred_at_utc"] if claimed_out_ev else None

    door_first = door_events[0]["punch_time_utc"] if door_events else None
    door_last = door_events[-1]["punch_time_utc"] if door_events else None

    fb_ins = [e for e in fallback_events if e["event_kind"] in ("check_in", "presence")]
    fb_outs = [e for e in fallback_events if e["event_kind"] in ("check_out", "presence")]
    fb_in = fb_ins[0]["occurred_at_utc"] if fb_ins else None
    fb_out = fb_outs[-1]["occurred_at_utc"] if fb_outs else None

    out_candidates = [t for t in (claimed_out, door_last, fb_out, *extra_corr_times) if t is not None]

    if corr_override_in is not None:
        first_in = corr_override_in
    elif claimed_in is not None:
        first_in = claimed_in
    elif door_first is not None:
        first_in = door_first
    elif fb_in is not None:
        first_in = fb_in
    elif extra_corr_times:
        first_in = min(extra_corr_times)
    else:
        first_in = None

    last_out_worked = corr_override_out or (max(out_candidates) if out_candidates else first_in)
    office_day = ((emp.get("attendance_mode") if emp else "device") == "device") and day_off is None

    conflict_flags: list[str] = []
    state: str | None = None

    door_guard_min = int(P["reconcile"]["door_guard_minutes"])
    skew_tol_min = int(P["reconcile"]["skew_tolerance_minutes"])
    require_corr = bool(P["reconcile"].get("require_corroboration_on_office_days", False))

    if office_day and corr_override_in is None and claimed_in and door_first and (door_first - claimed_in) > timedelta(minutes=door_guard_min):
        conflict_flags.append("door_after_checkin")
        lateness_basis = door_first
        state = "conflict"
    else:
        lateness_basis = first_in

    last_out_ot_basis = door_last if (office_day and door_last and corr_override_out is None) else last_out_worked

    if claimed_out and door_last and door_last > claimed_out:
        conflict_flags.append("checkout_before_last_door")

    if primary_chan and claimed_in is None and door_first is not None:
        conflict_flags.append("missing_primary")

    if claimed_in and door_first and "door_after_checkin" not in conflict_flags:
        if abs((claimed_in - door_first).total_seconds()) > skew_tol_min * 60:
            conflict_flags.append("multi_channel_skew")

    if ignored_outside_win:
        conflict_flags.append("outside_window")
    if identity_unverified:
        conflict_flags.append("identity_unverified")

    if outage_ids and not claimed_in and not door_first:
        conflict_flags.append("channel_outage")
        state = "pending_review"

    in_channel_key, _, legacy_src = _resolve_channel_meta(cur, first_in, claimed_in_ev, door_first, chan_events, corr_override_in or (extra_corr_times[0] if extra_corr_times else None))
    out_channel_key = None
    if corr_override_out:
        out_channel_key = "manual"
    elif claimed_out_ev and last_out_worked == claimed_out:
        out_channel_key = claimed_out_ev["channel_key"]
    elif door_last and last_out_worked == door_last:
        out_channel_key = "zk_k40"
    elif fb_outs and last_out_worked == fb_out:
        out_channel_key = fb_outs[-1]["channel_key"]

    only_self_reported = bool(chan_events) and not door_events and not corrections and all(e["trust_level"] == "self_reported" for e in chan_events)
    only_primary_no_door = office_day and claimed_in is not None and not door_events and not corrections

    if state is None:
        if corrections:
            state = "manual"
        elif (only_primary_no_door and require_corr) or only_self_reported:
            state = "uncorroborated"
            if "uncorroborated" not in conflict_flags:
                conflict_flags.append("uncorroborated")
        else:
            state = "verified"

    # Preserve canonical conflict flag order & deduplicate
    seen_f: set[str] = set()
    conflict_flags = [f for f in conflict_flags if not (f in seen_f or seen_f.add(f))]

    # Status, worked_minutes, late_minutes, legacy ot_minutes
    has_checkout_evidence = (len(door_events) > 1) or (claimed_out_ev is not None) or bool(fb_outs) or bool(extra_corr_times)
    if first_in is None:
        status = day_off or "absent"
        first_in = last_out_worked = None
        worked_min = late_min = ot_min = post_shift_min = detected_post_shift_min = 0
        src = "schedule"
    else:
        # Keep exact door-only source semantics for K40 golden parity
        if not chan_events and not corrections and door_events:
            src = door_events[0]["source"]
        elif legacy_src:
            src = legacy_src

        worked_min = max(0, int(((last_out_worked - first_in).total_seconds()) // 60)) if last_out_worked else 0

        if day_off:
            status = day_off
            late_min = 0
            ot_min = 0 if day_off == "on_leave" else worked_min
            post_shift_min = max(0, worked_min - _DEFAULT_SHIFT_MINUTES)
            detected_post_shift_min = post_shift_min
        else:
            if shift and not shift.get("is_default", True) and shift.get("grace_minutes") is not None:
                grace_min = int(shift["grace_minutes"])
            else:
                grace_min = int(P["late"]["grace_minutes"])
            late_sec = (lateness_basis - sched_start_utc).total_seconds()
            late_min = max(0, int(late_sec // 60)) if late_sec > grace_min * 60 else 0

            shift_len_min = max(0, int((sched_end_utc - sched_start_utc).total_seconds() // 60))
            thr_hours = shift["ot_threshold_hours"] if shift and shift["ot_threshold_hours"] is not None else None
            ot_thresh_min = int(float(thr_hours) * 60) if thr_hours is not None else (shift_len_min or int(float(get_setting("attendance", "ot_threshold_hours", 9.0)) * 60))
            ot_worked_min = max(0, int(((last_out_worked - max(first_in, sched_start_utc)).total_seconds()) // 60))
            ot_min = max(0, ot_worked_min - ot_thresh_min)

            ot_start_after = max(sched_end_utc, _parse_local_hhmm(work_date, P["overtime"]["start_after_local"], biz_tz))
            post_shift_min = max(0, int(((last_out_ot_basis - ot_start_after).total_seconds()) // 60)) if last_out_ot_basis else 0
            detected_post_shift_min = max(0, int(((last_out_worked - ot_start_after).total_seconds()) // 60)) if last_out_worked else 0

            half_day_min = int(float(shift["half_day_hours"] if shift else get_setting("attendance", "half_day_hours", 4.5)) * 60)
            missing_out_grace = _setting_int("attendance", "missing_out_grace_minutes", 120)
            if not has_checkout_evidence and not corrections and utc_now() > sched_end_utc + timedelta(minutes=missing_out_grace):
                status = "missing_out"
            elif has_checkout_evidence and worked_min > 0 and worked_min < half_day_min and not corrections:
                status = "half_day"
            elif late_min > 0:
                status = "late"
            else:
                status = "present"

    computed = {
        "employee_id": employee_id,
        "work_date": work_date,
        "shift_id": shift["id"] if shift else None,
        "first_in_utc": first_in,
        "last_out_utc": last_out_worked,
        "worked_minutes": worked_min,
        "ot_minutes": ot_min,
        "late_minutes": late_min,
        "status": status,
        "source": src,
        "expected_working_day": expected_working_day,
        "in_channel_key": in_channel_key,
        "out_channel_key": out_channel_key,
        "verification_state": state,
        "conflict_flags": conflict_flags,
        "post_shift_minutes": post_shift_min,
        "off_day_kind": off_day_kind,
        "policy_version_id": policy_version_id,
        "inputs_sha256": in_sha256,
    }
    if not write_db:
        return computed

    cur.execute(
        """
        INSERT INTO attendance_days (
            employee_id, work_date, shift_id, first_in_utc, last_out_utc,
            worked_minutes, ot_minutes, late_minutes, status, source,
            expected_working_day, in_channel_key, out_channel_key,
            verification_state, conflict_flags, post_shift_minutes,
            off_day_kind, policy_version_id, reconciled_at, inputs_sha256
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)
        ON CONFLICT (employee_id, work_date) DO UPDATE SET
            shift_id = EXCLUDED.shift_id,
            first_in_utc = EXCLUDED.first_in_utc,
            last_out_utc = EXCLUDED.last_out_utc,
            worked_minutes = EXCLUDED.worked_minutes,
            ot_minutes = EXCLUDED.ot_minutes,
            late_minutes = EXCLUDED.late_minutes,
            status = EXCLUDED.status,
            source = EXCLUDED.source,
            expected_working_day = EXCLUDED.expected_working_day,
            in_channel_key = EXCLUDED.in_channel_key,
            out_channel_key = EXCLUDED.out_channel_key,
            verification_state = EXCLUDED.verification_state,
            conflict_flags = EXCLUDED.conflict_flags,
            post_shift_minutes = EXCLUDED.post_shift_minutes,
            off_day_kind = EXCLUDED.off_day_kind,
            policy_version_id = EXCLUDED.policy_version_id,
            reconciled_at = NOW(),
            inputs_sha256 = EXCLUDED.inputs_sha256,
            updated_at = NOW()
        WHERE attendance_days.locked_by_payroll = FALSE
        RETURNING *
        """,
        (
            employee_id,
            work_date,
            shift["id"] if shift else None,
            first_in,
            last_out_worked,
            worked_min,
            ot_min,
            late_min,
            status,
            src,
            expected_working_day,
            in_channel_key,
            out_channel_key,
            state,
            conflict_flags,
            post_shift_min,
            off_day_kind,
            policy_version_id,
            in_sha256,
        ),
    )
    row = cur.fetchone()
    if not row:
        cur.execute("SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = %s", (employee_id, work_date))
        return cur.fetchone()

    # Step 22 fan-out in exact order inside same transaction
    sync_late_streak_penalties(cur, employee_id)
    has_id_verified = any(e["trust_level"] == "identity_verified" for e in chan_events)
    has_door = bool(door_events)
    sync_overtime_and_off_day(
        cur,
        row,
        pol_wrap,
        detected_post_shift_minutes=detected_post_shift_min,
        has_verified_evidence=(has_door or has_id_verified or bool(corrections)),
    )
    from app.red_flags import resolve_red_flag_on_activity

    resolve_red_flag_on_activity(
        cur,
        employee_id,
        work_date,
        has_presence=bool(first_in or chan_events or door_events),
    )
    return row


def shadow_compare_day(cur: Any, employee_id: int, work_date: date, legacy_row: dict[str, Any]) -> dict[str, Any]:
    """Run v2 reconciler read-only under a SAVEPOINT and log mismatches without mutating DB."""
    cur.execute("SAVEPOINT sp_att_shadow")
    v2_row = reconcile_day(cur, employee_id, work_date, write_db=False)
    cur.execute("RELEASE SAVEPOINT sp_att_shadow")
    diffs = {}
    for field in ("first_in_utc", "last_out_utc", "worked_minutes", "late_minutes", "status"):
        lv = legacy_row.get(field)
        vv = v2_row.get(field)
        if lv != vv:
            diffs[field] = {"legacy": str(lv), "v2": str(vv)}
    if diffs:
        log_audit(
            "attendance_shadow_mismatch",
            "attendance_day",
            legacy_row.get("id") or 0,
            old_data={k: v["legacy"] for k, v in diffs.items()},
            new_data={k: v["v2"] for k, v in diffs.items()},
            cur=cur,
        )
    return {"diffs": diffs, "v2": v2_row}


# ---------------------------------------------------------------------------
# Late Streak Engine (Section 3.2)
# ---------------------------------------------------------------------------
def desired_late_penalties(cur: Any, employee_id: int, scan_from: date, scan_to: date) -> dict[str, Any]:
    """Compute desired late streak penalties and current open streak counter over counted days."""
    cur.execute(
        """
        SELECT ad.id, ad.work_date, ad.status, ad.late_minutes, ad.expected_working_day,
               EXISTS (
                   SELECT 1 FROM late_explanations le
                   WHERE le.attendance_day_id = ad.id AND le.status = 'excused'
               ) AS is_excused
        FROM attendance_days ad
        WHERE ad.employee_id = %s AND ad.work_date >= %s AND ad.work_date <= %s
        ORDER BY ad.work_date ASC
        """,
        (employee_id, scan_from, scan_to),
    )
    days = cur.fetchall()
    policy_cache: dict[date, dict[str, Any]] = {}
    counter = 0
    dates: list[date] = []
    penalties: list[dict[str, Any]] = []

    for d in days:
        wd = d["work_date"]
        st = d["status"]
        ewd = d["expected_working_day"]
        # Skip non-expected days, Fridays, holidays, and leave days unless policy breaks on leave
        if ewd is False or st in ("holiday", "weekend"):
            continue
        pol_wrap = get_policy(cur, wd, cache=policy_cache)
        P = pol_wrap["policy"]
        late_cfg = P["late"]
        if st == "on_leave":
            if late_cfg.get("leave_breaks_streak", False):
                counter = 0
                dates = []
            continue
        if late_cfg.get("penalty_mode") != "deduct":
            counter = 0
            dates = []
            continue
        is_late = int(d.get("late_minutes") or 0) > 0 and not bool(d.get("is_excused")) and st != "absent"
        if is_late:
            counter += 1
            dates.append(wd)
            if counter >= int(late_cfg["streak_length"]):
                penalties.append({
                    "trigger_date": wd,
                    "streak_dates": list(dates),
                    "penalty_days": Decimal(str(late_cfg["penalty_days"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                    "policy_version_id": pol_wrap["id"],
                })
                counter = 0
                dates = []
        elif st == "absent" and not late_cfg.get("absence_breaks_streak", True):
            continue
        else:
            counter = 0
            dates = []

    return {"counter": counter, "current_dates": dates, "desired": penalties}


def sync_late_streak_penalties(cur: Any, employee_id: int, scan_to: date | None = None) -> dict[str, Any]:
    """Reconcile desired vs stored late_streak_penalties for one employee (Section 3.2.3)."""
    cur.execute("SELECT start_date FROM employees WHERE id = %s", (employee_id,))
    emp = cur.fetchone()
    today = today_dhaka()
    floor = today - timedelta(days=_MAX_SCAN_HISTORY_DAYS)
    scan_from = max(emp["start_date"], floor) if (emp and emp.get("start_date")) else floor
    if scan_to is None:
        cur.execute("SELECT MAX(work_date) AS mx FROM attendance_days WHERE employee_id = %s", (employee_id,))
        mx = cur.fetchone()
        max_wd = mx["mx"] if mx and mx.get("mx") else today
        scan_to = max(today, max_wd)

    computed = desired_late_penalties(cur, employee_id, scan_from, scan_to)
    desired_by_trigger = {p["trigger_date"]: p for p in computed["desired"]}

    cur.execute(
        """
        SELECT * FROM late_streak_penalties
        WHERE employee_id = %s AND status IN ('accrued', 'locked', 'reversal_pending', 'reversed')
        ORDER BY trigger_date ASC, id ASC
        """,
        (employee_id,),
    )
    stored = cur.fetchall()
    live_matched_triggers: set[date] = set()

    for row in stored:
        trig = row["trigger_date"]
        des = desired_by_trigger.get(trig)
        st = row["status"]
        same_dates = bool(des and list(row["streak_dates"]) == des["streak_dates"] and Decimal(str(row["penalty_days"])) == des["penalty_days"])
        if st == "accrued":
            if same_dates:
                live_matched_triggers.add(trig)
            else:
                cur.execute(
                    "UPDATE late_streak_penalties SET status = 'voided', status_reason = %s WHERE id = %s AND status = 'accrued'",
                    ("recomputed: explanation or attendance changed", row["id"]),
                )
        elif st == "locked":
            if same_dates:
                live_matched_triggers.add(trig)
            else:
                cur.execute(
                    "UPDATE late_streak_penalties SET status = 'reversal_pending', status_reason = %s WHERE id = %s AND status = 'locked'",
                    ("recomputed: retroactive excuse or attendance change", row["id"]),
                )
        elif st in ("reversal_pending", "reversed"):
            # Row remains until next run refunds it; prevent duplicate insertion under uq_lsp_live_trigger
            live_matched_triggers.add(trig)

    for trig, des in sorted(desired_by_trigger.items()):
        if trig in live_matched_triggers:
            continue
        cur.execute(
            """
            INSERT INTO late_streak_penalties (employee_id, streak_dates, trigger_date, penalty_days, policy_version_id, status)
            VALUES (%s, %s, %s, %s, %s, 'accrued')
            ON CONFLICT DO NOTHING
            """,
            (employee_id, des["streak_dates"], trig, des["penalty_days"], des["policy_version_id"]),
        )

    return computed


# ---------------------------------------------------------------------------
# Overtime Candidates & Off-Day Work Awards (Section 3.4)
# ---------------------------------------------------------------------------
def _floor_cap_ot(raw_minutes: int, rounding_min: int, max_per_day: int) -> int:
    if raw_minutes <= 0:
        return 0
    r = max(1, int(rounding_min))
    floored = (raw_minutes // r) * r
    return min(floored, int(max_per_day))


def _sync_single_ot_candidate(
    cur: Any,
    day_row: dict[str, Any],
    kind: str,
    detected_min: int,
    eligible_raw_min: int,
    pol_wrap: dict[str, Any],
) -> None:
    P = pol_wrap["policy"]
    ot_cfg = P["overtime"]
    eligible_min = _floor_cap_ot(eligible_raw_min, ot_cfg["rounding_minutes"], ot_cfg["max_minutes_per_day"])
    min_req = int(ot_cfg["min_minutes"])

    cur.execute(
        """
        SELECT * FROM overtime_candidates
        WHERE attendance_day_id = %s AND kind = %s AND status IN ('below_threshold', 'pending', 'approved', 'locked')
        LIMIT 1
        """,
        (day_row["id"], kind),
    )
    live = cur.fetchone()
    if live and live["status"] == "locked":
        return

    if eligible_min <= 0 and detected_min <= 0:
        if live:
            cur.execute(
                "UPDATE overtime_candidates SET status = 'superseded' WHERE id = %s",
                (live["id"],),
            )
        return

    target_status = "below_threshold" if eligible_min < min_req else "pending"
    if live:
        if live["eligible_minutes"] == eligible_min and live["detected_minutes"] == max(0, detected_min):
            if live["status"] == "approved":
                return
            if live["status"] == target_status:
                return
        cur.execute("UPDATE overtime_candidates SET status = 'superseded' WHERE id = %s", (live["id"],))

    cur.execute(
        """
        INSERT INTO overtime_candidates (
            attendance_day_id, employee_id, work_date, kind,
            detected_minutes, eligible_minutes, policy_version_id, status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        (
            day_row["id"],
            day_row["employee_id"],
            day_row["work_date"],
            kind,
            max(0, int(detected_min)),
            eligible_min,
            pol_wrap["id"],
            target_status,
        ),
    )


def sync_overtime_and_off_day(
    cur: Any,
    day_row: dict[str, Any],
    pol_wrap: dict[str, Any],
    *,
    detected_post_shift_minutes: int = 0,
    has_verified_evidence: bool = True,
) -> None:
    """Create/update overtime_candidates and off_day_work_awards in the reconciler fan-out."""
    P = pol_wrap["policy"]
    att_id = day_row["id"]
    ewd = bool(day_row.get("expected_working_day"))
    off_kind = day_row.get("off_day_kind")

    if ewd:
        # Void any stale accrued off-day award if the day flipped to a working day
        cur.execute(
            "UPDATE off_day_work_awards SET status = 'voided' WHERE attendance_day_id = %s AND status = 'accrued'",
            (att_id,),
        )
        cur.execute(
            "UPDATE overtime_candidates SET status = 'superseded' WHERE attendance_day_id = %s AND kind = 'off_day_excess' AND status IN ('below_threshold', 'pending', 'approved')",
            (att_id,),
        )
        _sync_single_ot_candidate(
            cur,
            day_row,
            "post_shift",
            detected_post_shift_minutes,
            int(day_row.get("post_shift_minutes") or 0),
            pol_wrap,
        )
        return

    # Supersede post_shift OT if day flipped off-day
    cur.execute(
        "UPDATE overtime_candidates SET status = 'superseded' WHERE attendance_day_id = %s AND kind = 'post_shift' AND status IN ('below_threshold', 'pending', 'approved')",
        (att_id,),
    )

    worked = int(day_row.get("worked_minutes") or 0)
    od_cfg = P["off_day"]
    full_min = int(od_cfg["full_day_min_minutes"])
    half_min = int(od_cfg["half_day_min_minutes"])

    cur.execute(
        "SELECT * FROM off_day_work_awards WHERE attendance_day_id = %s AND status IN ('accrued', 'locked') LIMIT 1",
        (att_id,),
    )
    live_od = cur.fetchone()
    if live_od and live_od["status"] == "locked":
        return

    if not off_kind or worked < half_min:
        if live_od:
            cur.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE id = %s AND status = 'accrued'", (live_od["id"],))
        cur.execute(
            "UPDATE overtime_candidates SET status = 'superseded' WHERE attendance_day_id = %s AND kind = 'off_day_excess' AND status IN ('below_threshold', 'pending', 'approved')",
            (att_id,),
        )
        return

    frac = Decimal("1.00") if worked >= full_min else Decimal("0.50")
    lunch_mode = od_cfg["lunch_mode"]
    lunch_amt = Decimal(str(od_cfg["lunch_amount_bdt"])) if (lunch_mode == "fixed" and od_cfg.get("lunch_amount_bdt") is not None) else Decimal("0.00")
    verif = "auto_verified" if has_verified_evidence else "pending"

    if live_od:
        if live_od["verification"] == "hr_verified" and Decimal(str(live_od["day_fraction"])) == frac:
            verif = "hr_verified"
        if live_od["verification"] == "rejected" and live_od["worked_minutes"] == worked:
            verif = "rejected"
        if (
            Decimal(str(live_od["day_fraction"])) == frac
            and live_od["worked_minutes"] == worked
            and live_od["verification"] == verif
            and live_od["off_day_kind"] == off_kind
        ):
            pass
        else:
            cur.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE id = %s AND status = 'accrued'", (live_od["id"],))
            live_od = None

    if not live_od:
        cur.execute(
            """
            INSERT INTO off_day_work_awards (
                attendance_day_id, employee_id, work_date, off_day_kind, worked_minutes,
                day_fraction, pay_multiplier, pay_mode, lunch_mode, lunch_amount_bdt,
                verification, policy_version_id, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'accrued')
            ON CONFLICT DO NOTHING
            """,
            (
                att_id,
                day_row["employee_id"],
                day_row["work_date"],
                off_kind,
                worked,
                frac,
                Decimal(str(od_cfg["pay_multiplier"])),
                od_cfg["pay_mode"],
                lunch_mode,
                lunch_amt,
                verif,
                pol_wrap["id"],
            ),
        )

    if od_cfg.get("excess_minutes_to_overtime", True) and frac == Decimal("1.00") and worked > _DEFAULT_SHIFT_MINUTES:
        excess = worked - _DEFAULT_SHIFT_MINUTES
        _sync_single_ot_candidate(cur, day_row, "off_day_excess", excess, excess, pol_wrap)
    else:
        cur.execute(
            "UPDATE overtime_candidates SET status = 'superseded' WHERE attendance_day_id = %s AND kind = 'off_day_excess' AND status IN ('below_threshold', 'pending', 'approved')",
            (att_id,),
        )


# ---------------------------------------------------------------------------
# Late Explanations, Overtime Approvals, Channels, Outages, Identities APIs
# ---------------------------------------------------------------------------
def submit_late_explanation(employee_id: int, work_date: date, reason_code: str, reason_text: str, evidence_url: str, actor_user_id: int) -> dict[str, Any]:
    """Create (or resubmit after unexcused) a late explanation for a late attendance day."""
    if reason_code not in _LATE_REASONS:
        raise ValueError(f"reason_code must be one of {', '.join(_LATE_REASONS)}")
    text = (reason_text or "").strip()
    if len(text) < 10 or len(text) > 2000:
        raise ValueError("reason_text must be between 10 and 2000 characters")
    if evidence_url and not evidence_url.lower().startswith("https://"):
        raise ValueError("evidence_url must start with https://")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = %s FOR UPDATE", (employee_id, work_date))
        day = cur.fetchone()
        if not day or int(day.get("late_minutes") or 0) <= 0:
            raise LookupError("No late minutes recorded on that date")
        cur.execute(
            "SELECT * FROM late_explanations WHERE attendance_day_id = %s AND status IN ('pending', 'excused', 'unexcused') LIMIT 1 FOR UPDATE",
            (day["id"],),
        )
        cur_le = cur.fetchone()
        supersedes_id = None
        if cur_le:
            if cur_le["status"] in ("pending", "excused"):
                raise ValueError(f"A {cur_le['status']} explanation already exists for {work_date.isoformat()}")
            # Allow employee re-submission when prior row was 'unexcused'
            supersedes_id = cur_le["id"]
            cur.execute("UPDATE late_explanations SET status = 'superseded' WHERE id = %s", (cur_le["id"],))
        cur.execute(
            """
            INSERT INTO late_explanations (
                attendance_day_id, employee_id, work_date, reason_code, reason_text,
                evidence_url, submitted_by, status, supersedes_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)
            RETURNING *
            """,
            (day["id"], employee_id, work_date, reason_code, text, evidence_url, actor_user_id, supersedes_id),
        )
        row = cur.fetchone()
        log_audit("late_explanation_submitted", "late_explanation", row["id"], new_data={"work_date": work_date.isoformat(), "reason_code": reason_code}, actor_id=actor_user_id, cur=cur)
        return row


def decide_late_explanation(explanation_id: int, decision: str, note: str, reviewer_id: int) -> dict[str, Any]:
    """Excuse or reject a late explanation; triggers late streak rescan."""
    if decision not in ("excused", "unexcused"):
        raise ValueError("decision must be 'excused' or 'unexcused'")
    clean_note = (note or "").strip()
    if decision == "unexcused" and len(clean_note) < 5:
        raise ValueError("review_note must be at least 5 characters when marking unexcused")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM late_explanations WHERE id = %s FOR UPDATE", (explanation_id,))
        row = cur.fetchone()
        if not row:
            raise LookupError("Late explanation not found")
        cur.execute("SELECT user_id FROM employees WHERE id = %s", (row["employee_id"],))
        emp = cur.fetchone()
        if emp and emp["user_id"] == reviewer_id:
            raise PermissionError("Cannot review your own late explanation")

        if row["status"] == "pending":
            cur.execute(
                """
                UPDATE late_explanations
                SET status = %s, reviewed_by = %s, reviewed_at = NOW(), review_note = %s
                WHERE id = %s
                RETURNING *
                """,
                (decision, reviewer_id, clean_note, explanation_id),
            )
            updated = cur.fetchone()
        elif row["status"] in ("excused", "unexcused"):
            # Re-review inserts a new row per state diagram 3.2.5
            cur.execute("UPDATE late_explanations SET status = 'superseded' WHERE id = %s", (explanation_id,))
            cur.execute(
                """
                INSERT INTO late_explanations (
                    attendance_day_id, employee_id, work_date, reason_code, reason_text,
                    evidence_url, submitted_by, submitted_at, status, reviewed_by, reviewed_at,
                    review_note, supersedes_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s, %s)
                RETURNING *
                """,
                (
                    row["attendance_day_id"],
                    row["employee_id"],
                    row["work_date"],
                    row["reason_code"],
                    row["reason_text"],
                    row["evidence_url"],
                    row["submitted_by"],
                    row["submitted_at"],
                    decision,
                    reviewer_id,
                    clean_note,
                    explanation_id,
                ),
            )
            updated = cur.fetchone()
        else:
            raise ValueError(f"Cannot decide explanation in status '{row['status']}'")

        streak = sync_late_streak_penalties(cur, row["employee_id"])
        log_audit(
            "late_explanation_decided",
            "late_explanation",
            updated["id"],
            old_data={"status": row["status"]},
            new_data={"status": decision, "review_note": clean_note},
            actor_id=reviewer_id,
            cur=cur,
        )
        return {"explanation": updated, "streak": streak}


def withdraw_late_explanation(explanation_id: int, actor_user_id: int) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM late_explanations WHERE id = %s FOR UPDATE", (explanation_id,))
        row = cur.fetchone()
        if not row:
            raise LookupError("Late explanation not found")
        if row["submitted_by"] != actor_user_id:
            raise PermissionError("Only the submitter can withdraw a late explanation")
        if row["status"] != "pending":
            raise ValueError("Only pending late explanations can be withdrawn")
        cur.execute("UPDATE late_explanations SET status = 'withdrawn' WHERE id = %s RETURNING *", (explanation_id,))
        updated = cur.fetchone()
        log_audit("late_explanation_withdrawn", "late_explanation", explanation_id, actor_id=actor_user_id, cur=cur)
        return updated


def decide_overtime_candidate(cur: Any, candidate_id: int, action: str, approver_id: int, approved_minutes: int | None = None, note: str = "") -> dict[str, Any]:
    """Approve or reject one overtime candidate inside the caller's transaction."""
    if action not in ("approve", "reject"):
        raise ValueError("action must be 'approve' or 'reject'")
    cur.execute("SELECT * FROM overtime_candidates WHERE id = %s FOR UPDATE", (candidate_id,))
    cand = cur.fetchone()
    if not cand:
        raise LookupError("Overtime candidate not found")
    if cand["status"] != "pending":
        raise ValueError(f"Overtime candidate is '{cand['status']}', not pending")
    cur.execute("SELECT user_id FROM employees WHERE id = %s", (cand["employee_id"],))
    emp = cur.fetchone()
    if emp and emp["user_id"] == approver_id:
        raise PermissionError("Cannot approve or reject your own overtime")

    clean_note = (note or "").strip()
    if action == "reject":
        if not clean_note:
            raise ValueError("note is required when rejecting overtime")
        cur.execute(
            """
            UPDATE overtime_candidates
            SET status = 'rejected', decided_by = %s, decided_at = NOW(), decision_note = %s
            WHERE id = %s RETURNING *
            """,
            (approver_id, clean_note, candidate_id),
        )
        updated = cur.fetchone()
    else:
        mins = int(cand["eligible_minutes"]) if approved_minutes is None else int(approved_minutes)
        if mins <= 0 or mins > int(cand["eligible_minutes"]):
            raise ValueError(f"approved_minutes must be between 1 and {cand['eligible_minutes']}")
        pol = get_policy(cur, cand["work_date"])["policy"]
        mult = Decimal(str(pol["overtime"]["multiplier"]))
        cur.execute(
            """
            UPDATE overtime_candidates
            SET status = 'approved', approved_minutes = %s, multiplier = %s,
                decided_by = %s, decided_at = NOW(), decision_note = %s
            WHERE id = %s RETURNING *
            """,
            (mins, mult, approver_id, clean_note, candidate_id),
        )
        updated = cur.fetchone()
    log_audit("overtime_decided", "overtime_candidate", candidate_id, new_data={"action": action, "approved_minutes": updated.get("approved_minutes")}, actor_id=approver_id, cur=cur)
    return updated


def apply_approved_channel_change(cur: Any, channel_id: int, payload: dict[str, Any], approver_id: int, approval_id: int) -> dict[str, Any]:
    """Promote/re-role an attendance channel after dual-control approval (primary change)."""
    cur.execute("SELECT * FROM attendance_channels WHERE id = %s FOR UPDATE", (channel_id,))
    chan = cur.fetchone()
    if not chan:
        raise ValueError("Attendance channel not found")
    new_role = str(payload.get("role") or chan["role"])
    new_enabled = bool(payload.get("is_enabled", chan["is_enabled"]))
    if new_role == "primary" and new_enabled:
        cur.execute(
            "UPDATE attendance_channels SET role = 'corroborating', updated_at = NOW(), updated_by = %s WHERE role = 'primary' AND is_enabled = TRUE AND id <> %s",
            (approver_id, channel_id),
        )
    cur.execute(
        """
        UPDATE attendance_channels
        SET role = %s, is_enabled = %s, updated_by = %s, updated_at = NOW()
        WHERE id = %s
        RETURNING *
        """,
        (new_role, new_enabled, approver_id, channel_id),
    )
    updated = cur.fetchone()
    log_audit("attendance_channel_role_changed", "attendance_channel", channel_id, new_data={"role": new_role, "is_enabled": new_enabled, "approval_id": approval_id}, actor_id=approver_id, cur=cur)
    return updated


def ingest_slack_attendance_events(req: Any) -> tuple[dict[str, Any], int]:
    """Process Slack Events API / slash payload synchronously within Slack's 3s budget."""
    raw = req.get_data()
    try:
        parsed_json = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        parsed_json = {}

    if isinstance(parsed_json, dict) and parsed_json.get("type") == "url_verification":
        chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = 'slack'")
        ok, err = get_adapter("slack").verify(req, chan or {})
        if not ok:
            return {"error": err, "code": "unauthorized"}, 401
        return {"challenge": parsed_json.get("challenge") or ""}, 200

    chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = 'slack'")
    if not chan:
        return {"error": "Slack channel is not configured", "code": "not_found"}, 404
    adapter = get_adapter("slack")
    ok, err = adapter.verify(req, chan)
    if not ok:
        return {"error": err, "code": "unauthorized"}, 401

    if not chan["is_enabled"] or chan["role"] == "disabled":
        return {"ok": True, "ignored": "channel_disabled"}, 200

    try:
        events = adapter.parse(req, chan)
    except PermissionError as exc:
        return {"error": str(exc), "code": "forbidden"}, 403

    if not events:
        return {"ok": True, "ignored": "non_attendance"}, 200

    recorded = 0
    deduplicated = 0
    replies: list[dict[str, Any]] = []
    outbox_msgs: list[tuple[str, str, dict[str, Any]]] = []

    with db_cursor(commit=True) as cur:
        for ev in events:
            retract_id = None
            if ev["event_kind"] == "retract":
                del_ts = ev.get("deleted_message_ts") or ""
                cur.execute(
                    """
                    SELECT id, occurred_at_utc FROM attendance_raw_events
                    WHERE channel_id = %s AND external_subject = %s
                      AND event_kind <> 'retract'
                      AND (external_event_id = %s OR occurred_at_utc = %s)
                    ORDER BY id DESC LIMIT 1
                    """,
                    (chan["id"], ev["external_subject"], f"msg:{del_ts}", _parse_slack_ts(del_ts)),
                )
                orig = cur.fetchone()
                if not orig:
                    continue
                retract_id = orig["id"]
                recompute_day = orig["occurred_at_utc"].astimezone(DHAKA_TZ).date()
            else:
                recompute_day = ev["occurred_at_utc"].astimezone(DHAKA_TZ).date()

            cur.execute(
                """
                INSERT INTO attendance_raw_events (
                    channel_id, external_event_id, external_subject, external_tenant,
                    event_kind, occurred_at_utc, clock_source, raw_text,
                    payload_sha256, source_ip, retracts_event_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id, external_event_id) DO NOTHING
                RETURNING id, occurred_at_utc
                """,
                (
                    chan["id"],
                    ev["external_event_id"],
                    ev["external_subject"],
                    ev["external_tenant"],
                    ev["event_kind"],
                    ev["occurred_at_utc"],
                    ev["clock_source"],
                    ev["raw_text"],
                    ev["payload_sha256"],
                    ev.get("source_ip"),
                    retract_id,
                ),
            )
            ins = cur.fetchone()
            if not ins:
                deduplicated += 1
                continue
            recorded += 1
            cur.execute("UPDATE attendance_channels SET last_event_at = NOW(), health_status = 'healthy', last_health_at = NOW() WHERE id = %s", (chan["id"],))

            # Resolve identity at insert time only to decide enqueue & reply language
            cur.execute(
                """
                SELECT i.employee_id, e.preferred_language
                FROM attendance_channel_identities i
                JOIN employees e ON e.id = i.employee_id
                WHERE i.channel_id = %s AND i.is_active = TRUE
                  AND i.external_subject = %s
                  AND (i.external_tenant = %s OR i.external_tenant = '')
                  AND i.valid_from <= %s AND (i.valid_to IS NULL OR %s <= i.valid_to)
                ORDER BY (i.external_tenant = %s) DESC LIMIT 1
                """,
                (chan["id"], ev["external_subject"], ev["external_tenant"], recompute_day, recompute_day, ev["external_tenant"]),
            )
            ident = cur.fetchone()
            lang = ident["preferred_language"] if ident else "en"
            local_time = ev["occurred_at_utc"].astimezone(DHAKA_TZ).strftime("%H:%M")

            if not ident:
                msg = t("att.unlinked", lang, channel="Slack")
                replies.append({"event_id": ins["id"], "linked": False, "message": msg})
                outbox_msgs.append(("slack.attendance_reply", f"slack-att:{ins['id']}", {"channel": ev.get("channel_ref") or "", "thread_ts": ev.get("thread_ts"), "text": msg, "slack_user_id": ev["external_subject"]}))
                continue

            emp_id = ident["employee_id"]
            if ev["event_kind"] in ("leave_notice", "wfh_notice"):
                if ev["event_kind"] == "leave_notice":
                    cur.execute(
                        """
                        INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status, notified_at, notified_via, source_event_id)
                        SELECT %s, %s, 'casual', %s, 'pending', %s, 'slack', %s
                        WHERE NOT EXISTS (SELECT 1 FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status IN ('pending', 'approved'))
                        """,
                        (emp_id, recompute_day, ev["raw_text"] or "Slack /leave", ev["occurred_at_utc"], ins["id"], emp_id, recompute_day),
                    )
                    msg = t("att.leave_logged", lang, date=recompute_day.isoformat())
                else:
                    msg = t("att.wfh_logged", lang, date=recompute_day.isoformat())
                replies.append({"event_id": ins["id"], "linked": True, "message": msg})
                outbox_msgs.append(("slack.attendance_reply", f"slack-att:{ins['id']}", {"channel": ev.get("channel_ref") or "", "thread_ts": ev.get("thread_ts"), "text": msg}))
            else:
                cur.execute(
                    """
                    INSERT INTO attendance_recompute_queue (employee_id, work_date)
                    VALUES (%s, %s)
                    ON CONFLICT (employee_id, work_date) DO UPDATE SET queued_at = NOW(), attempts = 0
                    """,
                    (emp_id, recompute_day),
                )
                msg_key = "att.retracted" if ev["event_kind"] == "retract" else ("att.checked_out" if ev["event_kind"] == "check_out" else "att.checked_in")
                msg = t(msg_key, lang, time=local_time, channel="Slack", date=recompute_day.isoformat())
                replies.append({"event_id": ins["id"], "linked": True, "message": msg})
                outbox_msgs.append(("slack.attendance_reply", f"slack-att:{ins['id']}", {"channel": ev.get("channel_ref") or "", "thread_ts": ev.get("thread_ts"), "text": msg}))

            cur.execute(
                """
                INSERT INTO integration_events (provider, event_type, status, idempotency_key, payload_json)
                VALUES ('slack', %s, 'queued', %s, %s)
                ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                """,
                (outbox_msgs[-1][0], outbox_msgs[-1][1], Jsonb(outbox_msgs[-1][2])),
            )

    return {"ok": True, "recorded": recorded, "deduplicated": deduplicated, "replies": replies}, 200


def run_attendance_channel_health() -> dict[str, Any]:
    """Worker core step: evaluate channel health & detect primary channel outages by event gap."""
    today = today_dhaka()
    now_utc = utc_now()
    checked = 0
    degraded = 0
    with db_cursor(commit=True) as cur:
        pol = get_policy(cur, today)["policy"]
        cur.execute("SELECT * FROM attendance_channels WHERE is_enabled = TRUE ORDER BY priority ASC")
        channels = cur.fetchall()
        start_utc = _parse_local_hhmm(today, pol["office"]["start"], DHAKA_TZ)
        cutoff_utc = _parse_local_hhmm(today, pol["absence"]["unnotified_cutoff_local"], DHAKA_TZ)
        is_fri = today.strftime("%A").lower() == str(pol["office"].get("weekly_holiday") or "Friday").lower()
        cur.execute("SELECT 1 FROM holidays WHERE holiday_date = %s", (today,))
        is_hol = bool(cur.fetchone())

        for c in channels:
            checked += 1
            ckey = c["channel_key"]
            status = c["health_status"]
            if ckey == "zk_k40":
                cur.execute("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status = 'offline') AS down FROM devices")
                drow = cur.fetchone()
                if drow and drow["total"] > 0 and drow["down"] == drow["total"]:
                    status = "down"
                elif drow and drow["down"] > 0:
                    status = "degraded"
                elif drow and drow["total"] > 0:
                    status = "healthy"
            elif c["role"] == "primary" and not is_fri and not is_hol and start_utc <= now_utc <= cutoff_utc + timedelta(hours=2):
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM attendance_raw_events WHERE channel_id = %s AND occurred_at_utc >= %s",
                    (c["id"], start_utc - timedelta(hours=1)),
                )
                cnt = cur.fetchone()["cnt"]
                cur.execute("SELECT COUNT(*) AS active_emps FROM employees WHERE status = 'active'")
                emps = cur.fetchone()["active_emps"]
                if emps >= 5 and cnt == 0 and now_utc >= start_utc + timedelta(minutes=60):
                    status = "down"
                    degraded += 1
                    cur.execute(
                        """
                        INSERT INTO attendance_channel_outages (channel_id, started_at, detected_by, note)
                        SELECT %s, %s, 'event_gap', %s
                        WHERE NOT EXISTS (SELECT 1 FROM attendance_channel_outages WHERE channel_id = %s AND ended_at IS NULL)
                        """,
                        (c["id"], start_utc, "Automatic event-gap outage detected past shift start", c["id"]),
                    )
            cur.execute("UPDATE attendance_channels SET health_status = %s, last_health_at = NOW() WHERE id = %s", (status, c["id"]))
    return {"checked": checked, "degraded": degraded}


def store_channel_secret(channel_id: int, secret_obj: dict[str, Any]) -> str:
    return encrypt_credentials(secret_obj)


def generate_attendance_shadow_diff(
    cur: Any,
    from_date: date,
    to_date: date,
    *,
    employee_id: int | None = None,
) -> dict[str, Any]:
    """Compare stored/legacy attendance_days against v2 reconcile_day(write_db=False) per person per day."""
    cur.execute(
        """
        SELECT ad.*, e.full_name, e.employee_code
        FROM attendance_days ad
        JOIN employees e ON e.id = ad.employee_id
        WHERE ad.work_date BETWEEN %s AND %s
          AND (%s::int IS NULL OR ad.employee_id = %s::int)
        ORDER BY ad.work_date ASC, e.full_name ASC, ad.employee_id ASC
        """,
        (from_date, to_date, employee_id, employee_id),
    )
    rows = cur.fetchall()

    # Load logged shadow mismatches in range for audit cross-reference
    cur.execute(
        """
        SELECT entity_id, old_data, new_data, created_at
        FROM audit_log
        WHERE action = 'attendance_shadow_mismatch' AND entity_type = 'attendance_day'
          AND created_at >= %s
        ORDER BY id DESC
        LIMIT 500
        """,
        (datetime.combine(from_date, time(0, 0), tzinfo=DHAKA_TZ).astimezone(UTC_TZ),),
    )
    audit_by_day_id = {str(r["entity_id"]): r for r in cur.fetchall()}

    compared: list[dict[str, Any]] = []
    diffs_only: list[dict[str, Any]] = []
    unexplained_count = 0

    for row in rows:
        eid = int(row["employee_id"])
        wd = row["work_date"]
        cur.execute("SAVEPOINT sp_att_shadow_rpt")
        try:
            v2_row = reconcile_day(cur, eid, wd, write_db=False)
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT sp_att_shadow_rpt")
            cur.execute("RELEASE SAVEPOINT sp_att_shadow_rpt")

        field_diffs: dict[str, dict[str, str]] = {}
        for field in ("status", "first_in_utc", "last_out_utc", "worked_minutes", "late_minutes"):
            lv = row.get(field)
            vv = v2_row.get(field)
            if lv != vv:
                field_diffs[field] = {"legacy": str(lv), "v2": str(vv)}

        flags = list(v2_row.get("conflict_flags") or [])
        verif = v2_row.get("verification_state") or "verified"
        explained_reasons: list[str] = []
        if flags:
            explained_reasons.append(f"v2 flags: {', '.join(flags)}")
        if verif in ("conflict", "pending_review", "uncorroborated", "manual"):
            explained_reasons.append(f"verification_state={verif}")
        if row.get("source") == "reconcile_v2":
            explained_reasons.append("already reconciled by v2")

        has_diff = bool(field_diffs)
        explained = (not has_diff) or bool(explained_reasons)
        if has_diff and not explained:
            unexplained_count += 1

        entry = {
            "attendance_day_id": int(row["id"]),
            "employee_id": eid,
            "employee_code": row["employee_code"],
            "full_name": row["full_name"],
            "work_date": wd.isoformat(),
            "legacy_status": row.get("status"),
            "v2_status": v2_row.get("status"),
            "legacy_worked_minutes": int(row.get("worked_minutes") or 0),
            "v2_worked_minutes": int(v2_row.get("worked_minutes") or 0),
            "legacy_late_minutes": int(row.get("late_minutes") or 0),
            "v2_late_minutes": int(v2_row.get("late_minutes") or 0),
            "v2_verification_state": verif,
            "conflict_flags": flags,
            "has_diff": has_diff,
            "explained": explained,
            "explanation": "; ".join(explained_reasons) if explained_reasons else (
                "Logged in audit_log" if str(row["id"]) in audit_by_day_id and not has_diff else ""
            ),
            "diffs": field_diffs,
        }
        compared.append(entry)
        if has_diff:
            diffs_only.append(entry)

    return {
        "mode": attendance_engine_mode(),
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "total_days_checked": len(compared),
        "matched_count": len(compared) - len(diffs_only),
        "diff_count": len(diffs_only),
        "unexplained_diff_count": unexplained_count,
        "ready_for_cutover": unexplained_count == 0,
        "diffs": diffs_only,
        "rows": compared,
    }
