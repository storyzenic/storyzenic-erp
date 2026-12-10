"""ERP v3 Phase 3 Scheduling Service: Calendly webhooks, Meetings, Prep/Outcome tasks & Workload capacity hook."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
import hashlib
import hmac
import json
import logging
import os
import time as time_module
from typing import Any, Callable

from flask import jsonify
from psycopg.types.json import Jsonb

from app.adapters import get_connection_raw, record_integration_event, webhook_secret_for
from app.audit import log_audit, push_notification
from app.crm_journey import recompute_lead_score, record_touchpoint
from app.db import db_cursor, query_all
from app.lead_intake import (
    _find_open_deal,
    _find_or_create_org,
    _find_or_create_person,
    _owner_employee_id,
    find_rule,
    pick_assignee,
)
from app.mcp_server import _untrusted
from app.safe_input import ValidationError, clean_email, clean_text, safe_http_url
from app.utils import DHAKA_TZ, d2, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.scheduling")

_VALID_WEBHOOK_MODES = ("off", "on")
CALENDLY_REPLAY_WINDOW_SEC = 180
MEETING_STATUSES = ("scheduled", "canceled", "no_show", "completed")
OUTCOME_CHOICES = ("completed", "no_show", "canceled", "follow_up")


def calendly_webhooks_mode() -> str:
    mode = os.environ.get("CALENDLY_WEBHOOKS", "off").strip().lower()
    return mode if mode in _VALID_WEBHOOK_MODES else "off"


def calendly_webhooks_enabled() -> bool:
    return calendly_webhooks_mode() == "on"


def require_calendly_webhooks(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return 404 when CALENDLY_WEBHOOKS is off so the disabled webhook surface stays inert."""

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not calendly_webhooks_enabled():
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        return fn(*args, **kwargs)

    return wrapper


def configured_calendly_url() -> str:
    """Return the configured public Calendly scheduling URL (https:// only), or '' if unconfigured."""
    try:
        conn = get_connection_raw("calendly")
    except Exception:  # noqa: BLE001 - public /site must remain renderable if DB row absent
        return ""
    cfg = (conn.get("config_json") or {}) if conn else {}
    raw = str(cfg.get("scheduling_url") or "").strip()
    if raw.lower().startswith("https://"):
        return safe_http_url(raw)[:500]
    return ""


def _https_url_or_empty(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt.lower().startswith("https://"):
        return ""
    return safe_http_url(txt)[:500]


def _parse_iso_utc(raw: Any, fallback: datetime | None = None) -> datetime | None:
    if not raw:
        return fallback
    txt = str(raw).strip()
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_calendly_signature_header(header: str) -> tuple[int, str] | None:
    """Parse `Calendly-Webhook-Signature: t=<unix>,v1=<hex>` into (timestamp, v1_hex)."""
    if not header or not isinstance(header, str):
        return None
    parts: dict[str, str] = {}
    for seg in header.split(","):
        if "=" not in seg:
            continue
        k, v = seg.strip().split("=", 1)
        parts[k.strip().lower()] = v.strip()
    t_raw = parts.get("t", "")
    v1_raw = parts.get("v1", "")
    if not t_raw.isdigit() or not v1_raw:
        return None
    try:
        ts = int(t_raw)
    except ValueError:
        return None
    return ts, v1_raw


def verify_calendly_signature(
    raw_body: bytes,
    sig_header: str,
    signing_key: str,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Constant-time HMAC-SHA256 verification over `<t>.<raw_body>` with a 3-minute replay window."""
    if not signing_key:
        return False, "signing_key_missing"
    parsed = parse_calendly_signature_header(sig_header)
    if not parsed:
        return False, "invalid_signature_header"
    ts, v1_hex = parsed
    ref_now = time_module.time() if now_ts is None else float(now_ts)
    if abs(ref_now - ts) > CALENDLY_REPLAY_WINDOW_SEC:
        return False, "stale_timestamp"
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected = hmac.new(signing_key.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.lower(), v1_hex.lower()):
        return False, "signature_mismatch"
    return True, "ok"


def _extract_answers(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw = payload.get("questions_and_answers") or []
    out: list[dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw[:30]:
            if not isinstance(item, dict):
                continue
            q = clean_text(item.get("question") or "", 200, keep_newlines=False)
            a = clean_text(item.get("answer") or "", 1000)
            if q or a:
                out.append({"question": q, "answer": a})
    return out


def _extract_utm(payload: dict[str, Any]) -> dict[str, str]:
    trk = payload.get("tracking") if isinstance(payload.get("tracking"), dict) else {}
    out: dict[str, str] = {}
    for k in ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "salesforce_uuid"):
        v = trk.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = clean_text(v, 200, keep_newlines=False)
    return out


def _answer_matching(answers: list[dict[str, str]], *keywords: str) -> str:
    for item in answers:
        q = item.get("question", "").lower()
        if any(kw in q for kw in keywords) and item.get("answer"):
            return item["answer"]
    return ""


def _extract_channel_url(payload: dict[str, Any], answers: list[dict[str, str]]) -> str:
    direct = _https_url_or_empty(payload.get("channel_url"))
    if direct:
        return direct
    for item in answers:
        ans = item.get("answer", "").strip()
        if ("youtube.com/" in ans.lower() or "youtu.be/" in ans.lower()) and ans.lower().startswith("https://"):
            u = _https_url_or_empty(ans)
            if u:
                return u
    return ""


def _extract_receipt_resource(event_type: str, payload_obj: dict[str, Any], raw_body: bytes) -> str:
    for candidate in (
        payload_obj.get("uri"),
        (payload_obj.get("scheduled_event") or {}).get("uri") if isinstance(payload_obj.get("scheduled_event"), dict) else None,
        payload_obj.get("invitee") if isinstance(payload_obj.get("invitee"), str) else None,
        (payload_obj.get("invitee") or {}).get("uri") if isinstance(payload_obj.get("invitee"), dict) else None,
        payload_obj.get("uuid"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return hashlib.sha256(raw_body).hexdigest()


def _resolve_host_user_id(cur: Any, scheduled_event: dict[str, Any], on_day: date) -> tuple[int | None, int | None]:
    """Map host email from Calendly event memberships to active ERP user, else assignment_rules round-robin."""
    memberships = scheduled_event.get("event_memberships") or scheduled_event.get("hosts") or []
    if isinstance(memberships, list):
        for m in memberships:
            if not isinstance(m, dict):
                continue
            raw_email = m.get("user_email") or m.get("email") or ""
            email = clean_email(raw_email) if isinstance(raw_email, str) else None
            if email:
                cur.execute("SELECT id FROM users WHERE lower(email) = lower(%s) AND status = 'active' LIMIT 1", (email,))
                u = cur.fetchone()
                if u:
                    return int(u["id"]), None

    for mod, src in (("scheduling", "calendly"), ("meetings", "calendly"), ("crm", "calendly"), ("crm", "website")):
        rule = find_rule(cur, mod, src)
        if rule:
            chosen = pick_assignee(cur, rule, on_day=on_day)
            if chosen is not None:
                return chosen, int(rule["id"])
    return None, None


def _build_meeting_prep_brief(
    invitee_name: str,
    event_type_name: str,
    starts_at: datetime,
    answers: list[dict[str, str]],
    org: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build deterministic approve-first AI prep brief with _untrusted() wrapped inputs (zero external HTTP)."""
    safe_answers = [
        {
            "question": _untrusted(a.get("question") or "", 200),
            "answer": _untrusted(a.get("answer") or "", 500),
        }
        for a in answers
    ]
    yt_stats: dict[str, Any] | None = None
    if org and (org.get("channel_url") or org.get("subscriber_count") is not None):
        yt_stats = {
            "channel_url": _untrusted(org.get("channel_url") or "", 300),
            "subscriber_count": org.get("subscriber_count"),
            "subscriber_tier": org.get("subscriber_tier") or "unknown",
            "upload_cadence_per_month": float(org["upload_cadence_per_month"]) if org.get("upload_cadence_per_month") is not None else None,
        }
    dhaka_str = starts_at.astimezone(DHAKA_TZ).strftime("%Y-%m-%d %I:%M %p Asia/Dhaka")
    lines = [
        f"Call: {event_type_name or 'Discovery Call'} with {invitee_name}",
        f"When: {dhaka_str}",
    ]
    if yt_stats:
        subs = yt_stats["subscriber_count"]
        sub_txt = f"{subs:,}" if isinstance(subs, int) else "unknown"
        lines.append(f"YouTube Tier: {yt_stats['subscriber_tier']} ({sub_txt} subscribers)")
    if answers:
        lines.append("Booking Answers:")
        for a in answers[:10]:
            lines.append(f"- {a['question']}: {a['answer']}")
    return {
        "approval_required": True,
        "summary_text": "\n".join(lines),
        "untrusted_answers": safe_answers,
        "youtube_stats": yt_stats,
    }


def _queue_approve_first_ai_job(lead_id: int | None, job_type: str, context_label: str) -> tuple[int | None, str | None]:
    """Queue and run deterministic approve-first AI draft in /ai (zero HTTP calls, never auto-sent)."""
    if not lead_id:
        return None, None
    try:
        from app.ai_center import process_one_ai_job, queue_ai_job

        job = queue_ai_job(None, job_type, "lead", int(lead_id))  # type: ignore[arg-type]
        if job.get("status") == "queued":
            processed = process_one_ai_job(int(job["id"]))
            if processed.get("id"):
                job = processed
        return (int(job["id"]) if job.get("id") else None), (str(job.get("status") or "") or None)
    except Exception:  # noqa: BLE001 - scheduling commit must survive AI issues
        logger.warning("AI job (%s) failed for lead %s (%s)", job_type, lead_id, context_label, exc_info=True)
        return None, None


def _upsert_calendly_link(cur: Any, external_id: str, container_id: str, meeting_id: int) -> None:
    if not external_id:
        return
    cur.execute(
        """
        INSERT INTO external_object_links
            (provider, external_id, external_container_id, entity_kind, entity_id, last_direction, last_synced_at, sync_state)
        VALUES ('calendly', %s, %s, 'meeting', %s, 'pull', NOW(), 'linked')
        ON CONFLICT (provider, external_id) DO UPDATE SET
            external_container_id = EXCLUDED.external_container_id,
            entity_id = EXCLUDED.entity_id,
            last_direction = 'pull',
            last_synced_at = NOW(),
            sync_state = 'linked'
        """,
        (external_id[:200], container_id[:200], meeting_id),
    )


def _find_meeting_for_event(cur: Any, *, event_uri: str = "", invitee_uri: str = "", email: str = "") -> dict[str, Any] | None:
    if invitee_uri:
        cur.execute(
            """
            SELECT m.* FROM external_object_links eol
            JOIN meetings m ON m.id = eol.entity_id
            WHERE eol.provider = 'calendly' AND eol.external_id = %s AND eol.entity_kind = 'meeting'
            LIMIT 1
            """,
            (invitee_uri[:200],),
        )
        row = cur.fetchone()
        if row:
            return row
    if event_uri:
        cur.execute(
            "SELECT * FROM meetings WHERE provider = 'calendly' AND external_uri = %s LIMIT 1",
            (event_uri[:500],),
        )
        row = cur.fetchone()
        if row:
            return row
    if email:
        cur.execute(
            """
            SELECT m.* FROM meetings m
            JOIN crm_people p ON p.id = m.person_id
            WHERE p.email_lower = lower(%s) AND m.provider = 'calendly'
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT 1
            """,
            (email,),
        )
        return cur.fetchone()
    return None


def _move_meeting_tasks(cur: Any, old_meeting_id: int, new_meeting_id: int, starts_at: datetime, ends_at: datetime) -> int:
    prep_due = starts_at - timedelta(hours=2)
    reminder_at = starts_at - timedelta(minutes=15)
    outcome_due = ends_at + timedelta(minutes=30)
    cur.execute(
        """
        UPDATE internal_tasks
        SET meeting_id = %s,
            due_at = %s,
            due_on = %s,
            reminder_at = %s,
            updated_at = NOW()
        WHERE meeting_id = %s AND task_kind = 'meeting_prep' AND status IN ('todo', 'in_progress', 'blocked')
        """,
        (new_meeting_id, prep_due, prep_due.astimezone(DHAKA_TZ).date(), reminder_at, old_meeting_id),
    )
    moved = cur.rowcount or 0
    cur.execute(
        """
        UPDATE internal_tasks
        SET meeting_id = %s,
            due_at = %s,
            due_on = %s,
            updated_at = NOW()
        WHERE meeting_id = %s AND task_kind = 'meeting_outcome' AND status IN ('todo', 'in_progress', 'blocked')
        """,
        (new_meeting_id, outcome_due, outcome_due.astimezone(DHAKA_TZ).date(), old_meeting_id),
    )
    moved += cur.rowcount or 0
    return moved


def _handle_invitee_created(cur: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], int | None]:
    sched = payload.get("scheduled_event") if isinstance(payload.get("scheduled_event"), dict) else {}
    answers = _extract_answers(payload)
    utm = _extract_utm(payload)

    raw_email = payload.get("email") or _answer_matching(answers, "email")
    email = clean_email(raw_email) if isinstance(raw_email, str) else None
    if not email:
        raise ValidationError("Calendly invitee.created requires a valid email")

    name = clean_text(payload.get("name") or _answer_matching(answers, "name") or email.split("@")[0], 200, keep_newlines=False)
    company = clean_text(payload.get("company") or _answer_matching(answers, "company", "brand", "studio", "organization"), 120, keep_newlines=False)
    channel_url = _extract_channel_url(payload, answers)

    starts_at = _parse_iso_utc(sched.get("start_time") or payload.get("start_time"), utc_now()) or utc_now()
    ends_at = _parse_iso_utc(sched.get("end_time") or payload.get("end_time"), starts_at + timedelta(minutes=30))
    if ends_at is None or ends_at < starts_at:
        ends_at = starts_at + timedelta(minutes=30)

    event_type_name = clean_text(sched.get("name") or payload.get("event_type_name") or "Discovery Call", 200, keep_newlines=False)
    invitee_uri = clean_text(payload.get("uri") or "", 500, keep_newlines=False)
    event_uri = clean_text(sched.get("uri") or invitee_uri, 500, keep_newlines=False)
    loc_obj = sched.get("location") if isinstance(sched.get("location"), dict) else {}
    join_url = _https_url_or_empty(loc_obj.get("join_url") or payload.get("join_url"))
    cancel_url = _https_url_or_empty(payload.get("cancel_url"))
    reschedule_url = _https_url_or_empty(payload.get("reschedule_url"))

    person_id, person_created = _find_or_create_person(cur, {"name": name, "email": email})
    host_user_id, rule_id = _resolve_host_user_id(cur, sched, starts_at.astimezone(DHAKA_TZ).date())
    org_id, org_created = _find_or_create_org(cur, {"email": email, "company": company}, person_id, host_user_id)

    org_row = None
    if org_id is not None:
        cur.execute("SELECT * FROM organizations WHERE id = %s", (org_id,))
        org_row = cur.fetchone()
        if channel_url and org_row and not org_row.get("channel_url"):
            cur.execute("UPDATE organizations SET channel_url = %s, updated_at = NOW() WHERE id = %s", (channel_url, org_id))
            org_row["channel_url"] = channel_url

    deal = _find_open_deal(cur, person_id, email)
    reused_deal = deal is not None
    if deal is None:
        cur.execute(
            """
            INSERT INTO leads
                (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, stage, owner_id,
                 idempotency_key, notes, email_unverified, utm_source, utm_campaign, organization_id, primary_person_id)
            VALUES (%s, %s, %s, %s, 'calendly', %s, 'discovery', %s, %s, %s, TRUE, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            (
                name[:200],
                (company or name)[:200],
                email,
                channel_url,
                event_type_name[:120],
                host_user_id,
                f"cal:{(invitee_uri or event_uri)[:110]}",
                "",
                utm.get("utm_source", "")[:200],
                utm.get("utm_campaign", "")[:200],
                org_id,
                person_id,
            ),
        )
        deal = cur.fetchone()
        if deal is None:
            cur.execute("SELECT * FROM leads WHERE idempotency_key = %s FOR UPDATE", (f"cal:{(invitee_uri or event_uri)[:110]}",))
            deal = cur.fetchone()
            reused_deal = True
        else:
            cur.execute(
                "INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action) VALUES (%s, NULL, 'discovery', NULL, %s)",
                (deal["id"], f"Prep: call with {name}"[:300]),
            )
    else:
        if deal.get("owner_id"):
            host_user_id = host_user_id or int(deal["owner_id"])
        updates: list[str] = []
        params: list[Any] = []
        if deal.get("stage") == "new":
            updates.append("stage = 'discovery'")
            updates.append("stage_entered_at = NOW()")
            cur.execute(
                "INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action) VALUES (%s, 'new', 'discovery', NULL, %s)",
                (deal["id"], f"Prep: call with {name}"[:300]),
            )
        if deal.get("organization_id") is None and org_id is not None:
            updates.append("organization_id = %s")
            params.append(org_id)
        if deal.get("primary_person_id") is None:
            updates.append("primary_person_id = %s")
            params.append(person_id)
        if deal.get("owner_id") is None and host_user_id is not None:
            updates.append("owner_id = %s")
            params.append(host_user_id)
        if updates:
            cur.execute(
                f"UPDATE leads SET {', '.join(updates)}, updated_at = NOW() WHERE id = %s",  # nosec B608  # fixed column literals; values bound, see docs/security/SQL_REVIEW.md
                (*params, deal["id"]),
            )
    lead_id = int(deal["id"])

    # Reschedule linkage (handles either arrival order of canceled + created)
    rescheduled_from_id: int | None = None
    old_invitee_uri = clean_text(payload.get("old_invitee") or "", 500, keep_newlines=False)
    if old_invitee_uri:
        old_m = _find_meeting_for_event(cur, invitee_uri=old_invitee_uri)
        if old_m:
            rescheduled_from_id = int(old_m["id"])
    if rescheduled_from_id is None and payload.get("rescheduled"):
        cur.execute(
            """
            SELECT id FROM meetings
            WHERE person_id = %s AND provider = 'calendly' AND status = 'canceled'
              AND NOT EXISTS (SELECT 1 FROM meetings m2 WHERE m2.rescheduled_from_id = meetings.id)
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (person_id,),
        )
        old_m = cur.fetchone()
        if old_m:
            rescheduled_from_id = int(old_m["id"])

    title = f"{event_type_name}: {name}"[:240]
    cur.execute(
        """
        INSERT INTO meetings
            (provider, external_uri, title, event_type_name, starts_at, ends_at, status,
             host_user_id, lead_id, person_id, organization_id, join_url, cancel_url, reschedule_url,
             answers_json, utm_json, rescheduled_from_id)
        VALUES ('calendly', %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (provider, external_uri) DO UPDATE SET
            title = EXCLUDED.title,
            starts_at = EXCLUDED.starts_at,
            ends_at = EXCLUDED.ends_at,
            status = 'scheduled',
            host_user_id = COALESCE(EXCLUDED.host_user_id, meetings.host_user_id),
            lead_id = COALESCE(EXCLUDED.lead_id, meetings.lead_id),
            person_id = COALESCE(EXCLUDED.person_id, meetings.person_id),
            organization_id = COALESCE(EXCLUDED.organization_id, meetings.organization_id),
            join_url = CASE WHEN EXCLUDED.join_url <> '' THEN EXCLUDED.join_url ELSE meetings.join_url END,
            cancel_url = CASE WHEN EXCLUDED.cancel_url <> '' THEN EXCLUDED.cancel_url ELSE meetings.cancel_url END,
            reschedule_url = CASE WHEN EXCLUDED.reschedule_url <> '' THEN EXCLUDED.reschedule_url ELSE meetings.reschedule_url END,
            answers_json = EXCLUDED.answers_json,
            utm_json = EXCLUDED.utm_json,
            rescheduled_from_id = COALESCE(EXCLUDED.rescheduled_from_id, meetings.rescheduled_from_id),
            updated_at = NOW()
        RETURNING *
        """,
        (
            event_uri or invitee_uri,
            title,
            event_type_name,
            starts_at,
            ends_at,
            host_user_id,
            lead_id,
            person_id,
            org_id,
            join_url,
            cancel_url,
            reschedule_url,
            Jsonb(answers),
            Jsonb(utm),
            rescheduled_from_id,
        ),
    )
    meeting = cur.fetchone()
    meeting_id = int(meeting["id"])
    _upsert_calendly_link(cur, invitee_uri or event_uri, event_uri, meeting_id)

    prep_brief = _build_meeting_prep_brief(name, event_type_name, starts_at, answers, org_row)
    moved_tasks = _move_meeting_tasks(cur, rescheduled_from_id, meeting_id, starts_at, ends_at) if rescheduled_from_id else 0

    emp_id = _owner_employee_id(cur, host_user_id)
    prep_due = starts_at - timedelta(hours=2)
    reminder_at = starts_at - timedelta(minutes=15)
    outcome_due = ends_at + timedelta(minutes=30)

    prep_task_id: int | None = None
    outcome_task_id: int | None = None
    if moved_tasks == 0:
        cur.execute(
            """
            INSERT INTO internal_tasks
                (title, description_md, status, priority, assignee_employee_id, due_on, due_at, reminder_at, lead_id, meeting_id, task_kind)
            VALUES (%s, %s, 'todo', 2, %s, %s, %s, %s, %s, %s, 'meeting_prep')
            RETURNING id
            """,
            (
                f"Prep: call with {name}"[:300],
                prep_brief["summary_text"][:20000],
                emp_id,
                prep_due.astimezone(DHAKA_TZ).date(),
                prep_due,
                reminder_at,
                lead_id,
                meeting_id,
            ),
        )
        prep_task_id = int(cur.fetchone()["id"])

        cur.execute(
            """
            INSERT INTO internal_tasks
                (title, description_md, status, priority, assignee_employee_id, due_on, due_at, lead_id, meeting_id, task_kind)
            VALUES (%s, %s, 'todo', 2, %s, %s, %s, %s, %s, 'meeting_outcome')
            RETURNING id
            """,
            (
                f"Log call outcome: {name}"[:300],
                f"Record outcome, next step, deal value, and next follow-up date for meeting #{meeting_id}.",
                emp_id,
                outcome_due.astimezone(DHAKA_TZ).date(),
                outcome_due,
                lead_id,
                meeting_id,
            ),
        )
        outcome_task_id = int(cur.fetchone()["id"])

    if not reused_deal:
        recompute_lead_score(lead_id, cur=cur)
    record_touchpoint(
        lead_id,
        None,
        "meeting_scheduled",
        f"Scheduled {event_type_name}",
        f"{starts_at.astimezone(DHAKA_TZ):%Y-%m-%d %H:%M} Asia/Dhaka",
        metadata={"meeting_id": meeting_id, "provider": "calendly", "rescheduled_from_id": rescheduled_from_id},
        actor_id=host_user_id,
        cur=cur,
    )
    log_audit(
        "meeting_scheduled",
        "meeting",
        meeting_id,
        new_data={"provider": "calendly", "lead_id": lead_id, "person_id": person_id, "host_user_id": host_user_id, "rule_id": rule_id},
        actor_id=host_user_id,
        cur=cur,
    )
    return {
        "event": "invitee.created",
        "meeting_id": meeting_id,
        "lead_id": lead_id,
        "person_id": person_id,
        "person_created": person_created,
        "organization_id": org_id,
        "organization_created": org_created,
        "host_user_id": host_user_id,
        "rescheduled_from_id": rescheduled_from_id,
        "moved_tasks": moved_tasks,
        "prep_task_id": prep_task_id,
        "outcome_task_id": outcome_task_id,
        "prep_brief": prep_brief,
        "starts_at": starts_at.isoformat(),
    }, lead_id


def _handle_invitee_canceled(cur: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], int | None]:
    sched = payload.get("scheduled_event") if isinstance(payload.get("scheduled_event"), dict) else {}
    invitee_uri = clean_text(payload.get("uri") or "", 500, keep_newlines=False)
    event_uri = clean_text(sched.get("uri") or "", 500, keep_newlines=False)
    email = clean_email(payload.get("email")) if isinstance(payload.get("email"), str) else None
    is_reschedule = bool(payload.get("rescheduled")) or bool(payload.get("new_invitee"))
    new_invitee_uri = clean_text(payload.get("new_invitee") or "", 500, keep_newlines=False)

    meeting = _find_meeting_for_event(cur, event_uri=event_uri, invitee_uri=invitee_uri, email=email or "")
    if not meeting:
        return {"event": "invitee.canceled", "matched": False}, None

    mid = int(meeting["id"])
    lead_id = int(meeting["lead_id"]) if meeting.get("lead_id") else None
    host_user_id = int(meeting["host_user_id"]) if meeting.get("host_user_id") else None
    emp_id = _owner_employee_id(cur, host_user_id)

    cur.execute("UPDATE meetings SET status = 'canceled', updated_at = NOW() WHERE id = %s", (mid,))

    moved_to_id: int | None = None
    followup_task_id: int | None = None
    if is_reschedule:
        if new_invitee_uri:
            new_m = _find_meeting_for_event(cur, invitee_uri=new_invitee_uri)
            if new_m and int(new_m["id"]) != mid:
                moved_to_id = int(new_m["id"])
                cur.execute(
                    "UPDATE meetings SET rescheduled_from_id = COALESCE(rescheduled_from_id, %s), updated_at = NOW() WHERE id = %s",
                    (mid, moved_to_id),
                )
                _move_meeting_tasks(cur, mid, moved_to_id, new_m["starts_at"], new_m["ends_at"])
    else:
        cur.execute(
            """
            UPDATE internal_tasks SET status = 'cancelled', updated_at = NOW()
            WHERE meeting_id = %s AND task_kind IN ('meeting_prep', 'meeting_outcome') AND status IN ('todo', 'in_progress', 'blocked')
            """,
            (mid,),
        )
        due_d = today_dhaka() + timedelta(days=1)
        due_dt = datetime.combine(due_d, time(11, 0), tzinfo=DHAKA_TZ).astimezone(timezone.utc)
        invitee_label = clean_text(payload.get("name") or meeting.get("title") or "prospect", 180, keep_newlines=False)
        cur.execute(
            """
            INSERT INTO internal_tasks
                (title, description_md, status, priority, assignee_employee_id, due_on, due_at, lead_id, meeting_id, task_kind)
            VALUES (%s, %s, 'todo', 2, %s, %s, %s, %s, %s, 'meeting_followup')
            RETURNING id
            """,
            (
                f"Follow up on cancellation: {invitee_label}"[:300],
                f"Meeting #{mid} was canceled. Review the approve-first follow-up draft in AI Queue.",
                emp_id,
                due_d,
                due_dt,
                lead_id,
                mid,
            ),
        )
        followup_task_id = int(cur.fetchone()["id"])

    if lead_id:
        record_touchpoint(
            lead_id,
            None,
            "meeting_rescheduled" if is_reschedule else "meeting_canceled",
            "Meeting rescheduled" if is_reschedule else "Meeting canceled",
            clean_text(((payload.get("cancellation") or {}) if isinstance(payload.get("cancellation"), dict) else {}).get("reason") or "", 200),
            metadata={"meeting_id": mid, "moved_to_id": moved_to_id},
            actor_id=host_user_id,
            cur=cur,
        )
    log_audit(
        "meeting_canceled",
        "meeting",
        mid,
        new_data={"rescheduled": is_reschedule, "moved_to_id": moved_to_id, "followup_task_id": followup_task_id},
        actor_id=host_user_id,
        cur=cur,
    )
    return {
        "event": "invitee.canceled",
        "matched": True,
        "meeting_id": mid,
        "rescheduled": is_reschedule,
        "moved_to_id": moved_to_id,
        "followup_task_id": followup_task_id,
        "needs_ai_followup": not is_reschedule,
    }, lead_id


def _handle_no_show(cur: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], int | None]:
    inv = payload.get("invitee")
    invitee_uri = inv if isinstance(inv, str) else (inv.get("uri") if isinstance(inv, dict) else "")
    sched = payload.get("scheduled_event") if isinstance(payload.get("scheduled_event"), dict) else {}
    event_uri = clean_text(sched.get("uri") or "", 500, keep_newlines=False)
    email = clean_email(payload.get("email") or (inv.get("email") if isinstance(inv, dict) else "")) or ""

    meeting = _find_meeting_for_event(cur, event_uri=event_uri, invitee_uri=invitee_uri, email=email)
    if not meeting:
        return {"event": "invitee_no_show.created", "matched": False}, None

    mid = int(meeting["id"])
    lead_id = int(meeting["lead_id"]) if meeting.get("lead_id") else None
    host_user_id = int(meeting["host_user_id"]) if meeting.get("host_user_id") else None
    emp_id = _owner_employee_id(cur, host_user_id)

    cur.execute(
        "UPDATE meetings SET status = 'no_show', no_show_count = no_show_count + 1, updated_at = NOW() WHERE id = %s RETURNING no_show_count",
        (mid,),
    )
    m_ns = int(cur.fetchone()["no_show_count"])
    lead_ns = 0
    if lead_id:
        cur.execute(
            "UPDATE leads SET no_show_count = no_show_count + 1, updated_at = NOW() WHERE id = %s RETURNING no_show_count",
            (lead_id,),
        )
        lead_ns = int(cur.fetchone()["no_show_count"])

    due_d = today_dhaka() + timedelta(days=1)
    due_dt = datetime.combine(due_d, time(11, 0), tzinfo=DHAKA_TZ).astimezone(timezone.utc)
    cur.execute(
        """
        INSERT INTO internal_tasks
            (title, description_md, status, priority, assignee_employee_id, due_on, due_at, lead_id, meeting_id, task_kind)
        VALUES (%s, %s, 'todo', 2, %s, %s, %s, %s, %s, 'meeting_followup')
        RETURNING id
        """,
        (
            f"Follow up on no-show: {meeting.get('title') or 'Call'}"[:300],
            f"Prospect did not attend meeting #{mid}. Review the approve-first rebooking draft in AI Queue.",
            emp_id,
            due_d,
            due_dt,
            lead_id,
            mid,
        ),
    )
    task_id = int(cur.fetchone()["id"])
    if lead_id:
        record_touchpoint(
            lead_id,
            None,
            "meeting_no_show",
            "Meeting no-show recorded",
            f"Deal no-show count: {lead_ns}",
            metadata={"meeting_id": mid, "no_show_count": lead_ns},
            actor_id=host_user_id,
            cur=cur,
        )
    log_audit("meeting_no_show", "meeting", mid, new_data={"meeting_no_show_count": m_ns, "lead_no_show_count": lead_ns}, cur=cur)
    return {
        "event": "invitee_no_show.created",
        "matched": True,
        "meeting_id": mid,
        "lead_id": lead_id,
        "no_show_count": lead_ns or m_ns,
        "followup_task_id": task_id,
        "needs_ai_followup": True,
    }, lead_id


def _handle_routing_form_submission(cur: Any, payload: dict[str, Any]) -> tuple[dict[str, Any], int | None]:
    answers = _extract_answers(payload)
    utm = _extract_utm(payload)
    sub = payload.get("submitter") if isinstance(payload.get("submitter"), dict) else {}
    raw_email = payload.get("email") or sub.get("email") or _answer_matching(answers, "email")
    email = clean_email(raw_email) if isinstance(raw_email, str) else None
    if not email:
        raise ValidationError("routing_form_submission.created requires a valid email")

    name = clean_text(payload.get("name") or sub.get("name") or _answer_matching(answers, "name") or email.split("@")[0], 200, keep_newlines=False)
    company = clean_text(payload.get("company") or _answer_matching(answers, "company", "brand", "studio", "organization"), 120, keep_newlines=False)
    channel_url = _extract_channel_url(payload, answers)

    person_id, person_created = _find_or_create_person(cur, {"name": name, "email": email})
    owner_id, _ = _resolve_host_user_id(cur, {}, today_dhaka())
    org_id, org_created = _find_or_create_org(cur, {"email": email, "company": company}, person_id, owner_id)
    deal = _find_open_deal(cur, person_id, email)
    reused_deal = deal is not None
    sub_uri = clean_text(payload.get("uri") or email, 110, keep_newlines=False)
    if deal is None:
        cur.execute(
            """
            INSERT INTO leads
                (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, stage, owner_id,
                 idempotency_key, notes, email_unverified, utm_source, utm_campaign, organization_id, primary_person_id)
            VALUES (%s, %s, %s, %s, 'calendly_routing', 'Routing Form', 'new', %s, %s, %s, TRUE, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            (
                name[:200],
                (company or name)[:200],
                email,
                channel_url,
                owner_id,
                f"calrf:{sub_uri}",
                json.dumps(answers)[:2000],
                utm.get("utm_source", "")[:200],
                utm.get("utm_campaign", "")[:200],
                org_id,
                person_id,
            ),
        )
        deal = cur.fetchone()
        if deal is None:
            cur.execute("SELECT * FROM leads WHERE idempotency_key = %s", (f"calrf:{sub_uri}",))
            deal = cur.fetchone()
            reused_deal = True
    lead_id = int(deal["id"])
    if not reused_deal:
        recompute_lead_score(lead_id, cur=cur)
    record_touchpoint(
        lead_id,
        None,
        "routing_form_submitted",
        "Calendly routing form submitted",
        json.dumps(answers)[:200],
        metadata={"utm": utm},
        actor_id=owner_id,
        cur=cur,
    )
    log_audit("routing_form_submitted", "lead", lead_id, new_data={"person_id": person_id, "organization_id": org_id}, cur=cur)
    return {
        "event": "routing_form_submission.created",
        "lead_id": lead_id,
        "person_id": person_id,
        "person_created": person_created,
        "organization_id": org_id,
        "organization_created": org_created,
        "owner_id": owner_id,
    }, lead_id


def handle_calendly_webhook(
    raw_body: bytes,
    sig_header: str,
    *,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], int]:
    """Verify Calendly webhook signature, enforce receipt idempotency, and execute event effects."""
    if not calendly_webhooks_enabled():
        return {"error": "Not found", "code": "not_found"}, 404

    signing_key = webhook_secret_for("calendly", "CALENDLY_WEBHOOK_SIGNING_KEY", ("webhook_signing_key", "signing_secret", "webhook_secret"))
    ok_sig, reason = verify_calendly_signature(raw_body, sig_header, signing_key, now_ts=now_ts)
    if not ok_sig:
        return {"error": f"Invalid Calendly webhook signature ({reason})"}, 401

    try:
        envelope = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"error": "Invalid JSON body"}, 400
    if not isinstance(envelope, dict):
        return {"error": "JSON payload must be an object"}, 400

    event_type = clean_text(envelope.get("event") or "", 80, keep_newlines=False)
    payload_obj = envelope.get("payload")
    if not event_type or not isinstance(payload_obj, dict):
        return {"error": "event and payload object are required"}, 400

    payload_sha = hashlib.sha256(raw_body).hexdigest()
    resource_uri = _extract_receipt_resource(event_type, payload_obj, raw_body)
    receipt_key = f"{event_type}:{resource_uri}"[:300]

    lead_id: int | None = None
    result: dict[str, Any] = {"ok": True, "event": event_type, "deduplicated": False}

    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO webhook_receipts (provider, receipt_key, payload_sha256)
                VALUES ('calendly', %s, %s)
                ON CONFLICT (provider, receipt_key) DO NOTHING
                RETURNING id
                """,
                (receipt_key, payload_sha),
            )
            if not cur.fetchone():
                return {"ok": True, "deduplicated": True, "event": event_type}, 200

            if event_type == "invitee.created":
                res, lead_id = _handle_invitee_created(cur, payload_obj)
            elif event_type == "invitee.canceled":
                res, lead_id = _handle_invitee_canceled(cur, payload_obj)
            elif event_type == "invitee_no_show.created":
                res, lead_id = _handle_no_show(cur, payload_obj)
            elif event_type == "routing_form_submission.created":
                res, lead_id = _handle_routing_form_submission(cur, payload_obj)
            else:
                res = {"event": event_type, "ignored": True}
            result.update(res)
    except ValidationError as exc:
        return {"error": str(exc)}, 400

    if event_type == "invitee.created" and lead_id:
        ai_job_id, ai_status = _queue_approve_first_ai_job(lead_id, "outreach_draft", "meeting_prep")
        result["ai_job_id"] = ai_job_id
        result["ai_job_status"] = ai_status
        host_uid = result.get("host_user_id")
        if host_uid:
            try:
                starts_dt = _parse_iso_utc(result.get("starts_at"), utc_now()) or utc_now()
                push_notification(
                    title="New meeting booked",
                    body=f"Call at {starts_dt.astimezone(DHAKA_TZ):%d %b %I:%M %p} (Asia/Dhaka)",
                    link="/crm/meetings",
                    severity="info",
                    user_id=int(host_uid),
                )
            except Exception:  # noqa: BLE001 - best-effort notification after commit
                logger.warning("Failed to send meeting notification", exc_info=True)
    elif result.get("needs_ai_followup") and lead_id:
        ai_job_id, ai_status = _queue_approve_first_ai_job(lead_id, "followup_draft", event_type)
        result["ai_job_id"] = ai_job_id
        result["ai_job_status"] = ai_status

    record_integration_event("calendly", f"webhook.{event_type}", {"meeting_id": result.get("meeting_id"), "lead_id": lead_id}, status="sent")
    return result, 200


def log_meeting_outcome(meeting_id: int, actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """Record call outcome, next step, deal value, and next follow-up date; completes outcome task."""
    outcome = clean_text(data.get("outcome") or "completed", 30, keep_newlines=False).lower()
    if outcome not in OUTCOME_CHOICES:
        raise ValidationError(f"outcome must be one of {', '.join(OUTCOME_CHOICES)}")
    next_step = clean_text(data.get("next_step") or "", 300, keep_newlines=False)
    notes = clean_text(data.get("notes") or "", 2000)

    next_date: date | None = None
    if data.get("next_date"):
        try:
            next_date = date.fromisoformat(str(data["next_date"])[:10])
        except ValueError as exc:
            raise ValidationError("next_date must be YYYY-MM-DD") from exc

    value_dec: Decimal | None = None
    if data.get("value") not in (None, ""):
        try:
            value_dec = d2(data["value"])
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValidationError("value must be numeric") from exc
        if value_dec < Decimal("0"):
            raise ValidationError("value must be non-negative")

    new_status = "no_show" if outcome == "no_show" else ("canceled" if outcome == "canceled" else "completed")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM meetings WHERE id = %s FOR UPDATE", (meeting_id,))
        mtg = cur.fetchone()
        if not mtg:
            raise LookupError("Meeting not found")

        cur.execute(
            """
            UPDATE meetings
            SET status = %s,
                outcome_status = %s,
                outcome_notes = %s,
                outcome_logged_at = NOW(),
                outcome_logged_by = %s,
                no_show_count = CASE WHEN %s = 'no_show' AND status <> 'no_show' THEN no_show_count + 1 ELSE no_show_count END,
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (new_status, outcome, notes, actor_id, new_status, meeting_id),
        )
        updated = cur.fetchone()

        cur.execute(
            """
            UPDATE internal_tasks
            SET status = 'done', completed_at = NOW(), updated_at = NOW()
            WHERE meeting_id = %s AND task_kind = 'meeting_outcome' AND status <> 'done'
            """,
            (meeting_id,),
        )

        lead_id = mtg.get("lead_id")
        if lead_id:
            if value_dec is not None:
                cur.execute("UPDATE leads SET estimated_budget = %s, updated_at = NOW() WHERE id = %s", (value_dec, lead_id))
            if new_status == "no_show" and mtg.get("status") != "no_show":
                cur.execute("UPDATE leads SET no_show_count = no_show_count + 1, updated_at = NOW() WHERE id = %s", (lead_id,))
            if next_step or next_date:
                cur.execute(
                    """
                    INSERT INTO scheduled_activities
                        (entity_type, entity_id, activity_type, summary, note, due_date, assigned_to, created_by)
                    VALUES ('lead', %s, 'follow_up', %s, %s, %s, %s, %s)
                    """,
                    (
                        lead_id,
                        next_step or f"Follow up after {mtg.get('event_type_name') or 'call'}",
                        notes[:500],
                        next_date or (today_dhaka() + timedelta(days=2)),
                        mtg.get("host_user_id") or actor_id,
                        actor_id,
                    ),
                )
            record_touchpoint(
                int(lead_id),
                None,
                "meeting_outcome",
                f"Call outcome: {outcome}",
                next_step or notes[:200],
                metadata={"meeting_id": meeting_id, "value": str(value_dec) if value_dec is not None else None},
                actor_id=actor_id,
                cur=cur,
            )
        log_audit("meeting_outcome_logged", "meeting", meeting_id, new_data={"outcome": outcome, "next_step": next_step}, actor_id=actor_id, cur=cur)
        return updated


def get_employee_meeting_minutes_by_day(
    emp_ids: list[int],
    start_date: date,
    end_date: date,
) -> dict[tuple[int, date], float]:
    """Workload capacity hook: sum scheduled meeting minutes per (employee_id, Dhaka date)."""
    if not emp_ids:
        return {}
    rows = query_all("SELECT id, user_id FROM employees WHERE id = ANY(%s) AND user_id IS NOT NULL", (emp_ids,))
    user_to_emp = {int(r["user_id"]): int(r["id"]) for r in rows}
    if not user_to_emp:
        return {}
    win_start = datetime.combine(start_date, time.min, tzinfo=DHAKA_TZ).astimezone(timezone.utc)
    win_end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=DHAKA_TZ).astimezone(timezone.utc)
    meetings = query_all(
        """
        SELECT host_user_id, starts_at, ends_at
        FROM meetings
        WHERE host_user_id = ANY(%s)
          AND status = 'scheduled'
          AND starts_at < %s AND ends_at > %s
        """,
        (list(user_to_emp.keys()), win_end, win_start),
    )
    out: dict[tuple[int, date], float] = {}
    for m in meetings:
        eid = user_to_emp.get(int(m["host_user_id"]))
        if not eid:
            continue
        m_s = m["starts_at"].astimezone(DHAKA_TZ)
        m_e = m["ends_at"].astimezone(DHAKA_TZ)
        cur_day = max(start_date, m_s.date())
        last_day = min(end_date, m_e.date())
        while cur_day <= last_day:
            d_s = max(m_s, datetime.combine(cur_day, time.min, tzinfo=DHAKA_TZ))
            d_e = min(m_e, datetime.combine(cur_day + timedelta(days=1), time.min, tzinfo=DHAKA_TZ))
            mins = max(0.0, (d_e - d_s).total_seconds() / 60.0)
            if mins > 0:
                out[(eid, cur_day)] = out.get((eid, cur_day), 0.0) + mins
            cur_day += timedelta(days=1)
    return out
