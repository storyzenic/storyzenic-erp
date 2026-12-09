"""Unified Master Studio Calendar (/calendar, /calendar/api/events, /calendar/export.ics, tokenized .ics feed)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import logging
import re
import secrets
from typing import Any
from urllib.parse import urlparse

from flask import Blueprint, Response, abort, current_app, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.calendar_sync import feed_url_hint, get_feed_url, encrypt_feed_url, safe_external_url
from app.db import db_cursor, query_all, query_one
from app.permissions import decide
from app.rbac import editor_scope_employee_id, has_permission, is_superadmin_user, require_module
from app.throttle import SharedFailureThrottle
from app.utils import DHAKA_TZ, get_json_object, utc_now

calendar_bp = Blueprint("calendar_mod", __name__)
logger = logging.getLogger("storyzenic.calendar")

MAX_QUERY_WINDOW_DAYS = 120
FEED_TOKEN_TTL_DAYS = 90
FEED_TOKEN_EXCLUDED_LAYERS = {"finance", "crm"}
FEED_TOKEN_LAYERS = {"studio", "production", "assets", "people", "external"}
FEED_VISIBILITIES = ("shared", "restricted")
PUSH_EXCLUDED_CATEGORIES = ("personal_reminder", "payment_milestone")
FEED_TOKEN_OVERLAP_DAYS = 7
LINKED_ENTITY_TYPES = ("", "deliverable", "lead", "client", "invoice")
MAX_TITLE_LEN = 240
MAX_LOCATION_LEN = 500
MAX_NOTES_LEN = 4000

feed_token_throttle = SharedFailureThrottle("feed_token", max_failures=30, window_seconds=300)

CATEGORIES = [
    ("client_shoot", "Client Shoot", "#60a5fa"),
    ("discovery_call", "Discovery Call", "#a78bfa"),
    ("internal_review", "Internal Review", "#f59e0b"),
    ("team_standup", "Team Standup", "#34d399"),
    ("payment_milestone", "Payment Milestone", "#fb7185"),
    ("personal_reminder", "Personal Reminder", "#94a3b8"),
    ("studio_event", "Studio Event", "#fff33e"),
]


def _parse_dt(val: str | None, fallback: datetime, strict: bool = False) -> datetime:
    """Parse ISO input; naive values are studio-local (Asia/Dhaka), not UTC. Invalid input raises when strict."""
    if not val:
        return fallback
    txt = str(val).strip()
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError):
        if strict:
            raise ValueError(f"Invalid datetime: {txt[:40]}") from None
        return fallback
    if dt.year < 2000 or dt.year > 2100:
        if strict:
            raise ValueError(f"Datetime year is out of range: {txt[:40]}")
        return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=DHAKA_TZ)
    try:
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        if strict:
            raise ValueError(f"Datetime is out of range: {txt[:40]}") from None
        return fallback


def _dhaka_date(dt: datetime) -> date:
    return dt.astimezone(DHAKA_TZ).date()


def _all_day_anchor(d: date) -> tuple[str, str, str]:
    """All-day items are anchored at Dhaka midnight so the Dhaka-local date equals the item date."""
    s0 = datetime.combine(d, time(0, 0), tzinfo=DHAKA_TZ)
    return s0.astimezone(timezone.utc).isoformat(), (s0 + timedelta(days=1)).astimezone(timezone.utc).isoformat(), d.isoformat()


def _safe_source_url(url: Any) -> str:
    raw = str(url or "").strip()
    if raw.startswith("/") and not raw.startswith("//") and "\\" not in raw:
        return raw
    return safe_external_url(raw)


def can_manage_integrations(user: dict[str, Any] | None) -> bool:
    if not user:
        return False
    return is_superadmin_user(user) or has_permission(user, "calendar", "manage_settings") or has_permission(user, "integrations", "edit")


def _require_integration_manager():
    if not can_manage_integrations(getattr(g, "current_user", None)):
        return jsonify({"error": "Forbidden: calendar integration management requires owner/pm or integrations.edit"}), 403
    return None


def collect_unified_events(
    user: dict[str, Any],
    start_dt: datetime,
    end_dt: datetime,
    layers: set[str] | None = None,
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Collect role-scoped unified calendar events across all ERP modules."""
    is_admin = is_superadmin_user(user)
    can_cal_appr = is_admin or has_permission(user, "calendar", "approve")
    can_hr = is_admin or has_permission(user, "attendance", "approve") or has_permission(user, "people", "approve")
    can_fin = is_admin or has_permission(user, "accounting", "view")
    scope_emp = editor_scope_employee_id(user)
    cal_own = decide(user, "calendar", "view").scope == "own" or (scope_emp is not None and not can_fin)
    use_all = not layers
    def want(k):
        return use_all or (k in layers)

    items: list[dict[str, Any]] = []
    start_d = _dhaka_date(start_dt)
    end_d = _dhaka_date(end_dt)

    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    emp_id = emp["id"] if emp else None

    # 1. Custom Studio Events (calendar_events)
    if want("studio"):
        rows = query_all(
            "SELECT ce.*, u.full_name AS creator_name FROM calendar_events ce LEFT JOIN users u ON u.id = ce.created_by WHERE ce.start_at <= %s AND ce.end_at >= %s ORDER BY ce.start_at ASC",
            (end_dt, start_dt),
        )
        for r in rows:
            if r["category"] == "personal_reminder" and r["created_by"] != user["id"]:
                continue
            if cal_own and r["category"] == "payment_milestone":
                continue
            link_url = "/"
            if r["linked_entity_type"] == "deliverable":
                link_url = "/production"
            elif r["linked_entity_type"] == "lead":
                link_url = "/crm"
            elif r["linked_entity_type"] == "client":
                link_url = "/clients"
            elif r["linked_entity_type"] == "invoice":
                link_url = "/accounting"
            ev_item = {
                "id": f"custom-{r['id']}",
                "raw_id": r["id"],
                "layer": "studio",
                "category": r["category"],
                "title": r["title"],
                "start": r["start_at"].isoformat(),
                "end": r["end_at"].isoformat(),
                "all_day": bool(r["all_day"]),
                "color": r["color"] or "#fff33e",
                "location": r["location_or_link"],
                "notes": r["notes"],
                "source_url": link_url,
                "editable": (can_cal_appr or r["created_by"] == user["id"]),
            }
            if r["all_day"]:
                ev_item["date"] = _dhaka_date(r["start_at"]).isoformat()
            items.append(ev_item)

    # 2. Deliverable Deadlines & SLA Due Dates
    if want("production") and has_permission(user, "production", "view"):
        if scope_emp is not None:
            drows = query_all(
                "SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE d.assigned_editor_id = %s AND d.due_at BETWEEN %s AND %s",
                (scope_emp, start_dt, end_dt),
            ) if scope_emp > 0 else []
        else:
            drows = query_all(
                "SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE d.due_at BETWEEN %s AND %s",
                (start_dt, end_dt),
            )
        for d in drows:
            due = d["due_at"]
            clr = "#f87171" if d["sla_status"] == "overdue" else ("#f59e0b" if d["sla_status"] == "at_risk" else "#4ade80")
            items.append({
                "id": f"deliv-{d['id']}",
                "layer": "production",
                "category": "sla_deadline",
                "title": f"SLA Due: {d['title']} ({d['company_name']})",
                "start": due.isoformat(),
                "end": (due + timedelta(hours=1)).isoformat(),
                "all_day": False,
                "color": clr,
                "location": f"Stage: {d['stage']}",
                "notes": f"SLA status: {d['sla_status'].upper()}",
                "source_url": "/production",
                "editable": False,
            })

    # 3. CRM Scheduled Activities & Follow-ups (Hidden when CRM view denied)
    if want("crm") and has_permission(user, "crm", "view"):
        arows = query_all(
            "SELECT id, entity_type, entity_id, activity_type, summary, due_date, status FROM scheduled_activities WHERE due_date BETWEEN %s AND %s ORDER BY due_date ASC",
            (start_d, end_d),
        )
        for a in arows:
            s_iso, e_iso, d_iso = _all_day_anchor(a["due_date"])
            items.append({
                "id": f"act-{a['id']}",
                "layer": "crm",
                "category": a["activity_type"],
                "title": f"{a['activity_type'].replace('_', ' ').title()}: {a['summary']}",
                "start": s_iso,
                "end": e_iso,
                "date": d_iso,
                "all_day": True,
                "color": "#a78bfa",
                "location": f"{a['entity_type']} #{a['entity_id']}",
                "notes": f"Status: {a['status']}",
                "source_url": "/crm" if a["entity_type"] in ("lead", "proposal") else "/clients",
                "editable": False,
            })

    # 4. Workstation & Hardware Bookings
    if want("assets") and has_permission(user, "assets", "view"):
        if scope_emp is not None and emp_id:
            brows = query_all(
                "SELECT ab.id, ab.project_title, ab.start_at, ab.end_at, ab.status, h.asset_tag, e.full_name FROM asset_bookings ab JOIN hardware_assets h ON h.id = ab.asset_id JOIN employees e ON e.id = ab.employee_id WHERE ab.employee_id = %s AND ab.status <> 'cancelled' AND ab.start_at <= %s AND ab.end_at >= %s",
                (emp_id, end_dt, start_dt),
            )
        else:
            brows = query_all(
                "SELECT ab.id, ab.project_title, ab.start_at, ab.end_at, ab.status, h.asset_tag, e.full_name FROM asset_bookings ab JOIN hardware_assets h ON h.id = ab.asset_id JOIN employees e ON e.id = ab.employee_id WHERE ab.status <> 'cancelled' AND ab.start_at <= %s AND ab.end_at >= %s",
                (end_dt, start_dt),
            )
        for b in brows:
            items.append({
                "id": f"book-{b['id']}",
                "layer": "assets",
                "category": "asset_booking",
                "title": f"Gear [{b['asset_tag']}]: {b['full_name']}",
                "start": b["start_at"].isoformat(),
                "end": b["end_at"].isoformat(),
                "all_day": False,
                "color": "#38bdf8",
                "location": b["project_title"] or "Edit Bay",
                "notes": f"Booking status: {b['status']}",
                "source_url": "/assets",
                "editable": False,
            })

    # 5. Leaves, Official Holidays & Weekly Holidays
    if want("people"):
        lrows = query_all(
            "SELECT lr.id, lr.leave_date, lr.leave_type, e.full_name FROM leave_requests lr JOIN employees e ON e.id = lr.employee_id WHERE lr.status = 'approved' AND lr.leave_date BETWEEN %s AND %s",
            (start_d, end_d),
        )
        for lr in lrows:
            s_iso, e_iso, d_iso = _all_day_anchor(lr["leave_date"])
            leave_label = f"Leave ({lr['leave_type']})" if can_hr else "Leave"
            items.append({
                "id": f"leave-{lr['id']}",
                "layer": "people",
                "category": "leave",
                "title": f"{leave_label}: {lr['full_name']}",
                "start": s_iso,
                "end": e_iso,
                "date": d_iso,
                "all_day": True,
                "color": "#f472b6",
                "location": "Approved Leave",
                "notes": "",
                "source_url": "/leave-calendar",
                "editable": False,
            })
        hrows = query_all("SELECT id, holiday_date, name FROM holidays WHERE holiday_date BETWEEN %s AND %s", (start_d, end_d))
        for h in hrows:
            s_iso, e_iso, d_iso = _all_day_anchor(h["holiday_date"])
            items.append({
                "id": f"hol-{h['id']}",
                "layer": "people",
                "category": "holiday",
                "title": f"Holiday: {h['name']}",
                "start": s_iso,
                "end": e_iso,
                "date": d_iso,
                "all_day": True,
                "color": "#2dd4bf",
                "location": "Studio Holiday",
                "notes": "",
                "source_url": "/leave-calendar",
                "editable": False,
            })
        from app.settings_engine import get_setting as _get_set

        default_shift = query_one("SELECT weekly_holiday FROM shifts WHERE is_default = TRUE LIMIT 1")
        _wk_hol = str((default_shift or {}).get("weekly_holiday") or _get_set("attendance", "weekly_holiday", "Friday") or "Friday").strip()
        cur_d = start_d
        limit_d = min(end_d, cur_d + timedelta(days=62))
        while cur_d <= limit_d:
            if cur_d.strftime("%A").lower() == _wk_hol.lower():
                s_iso, e_iso, d_iso = _all_day_anchor(cur_d)
                items.append({
                    "id": f"fri-{cur_d.isoformat()}",
                    "layer": "people",
                    "category": "weekly_holiday",
                    "title": f"Weekly Studio Off ({_wk_hol})",
                    "start": s_iso,
                    "end": e_iso,
                    "date": d_iso,
                    "all_day": True,
                    "color": "#64748b",
                    "location": "Asia/Dhaka",
                    "notes": "Weekly studio off-day",
                    "source_url": "/attendance",
                    "editable": False,
                })
            cur_d += timedelta(days=1)

    # 6. Finance Dates: Invoice Due Dates & Subscription Renewals
    if want("finance") and can_fin:
        irows = query_all(
            "SELECT i.id, i.invoice_number, i.due_date, i.total_amount, i.currency, c.company_name FROM invoices i JOIN clients c ON c.id = i.client_id WHERE i.status IN ('sent', 'partial') AND i.due_date BETWEEN %s AND %s",
            (start_d, end_d),
        )
        for inv in irows:
            s_iso, e_iso, d_iso = _all_day_anchor(inv["due_date"])
            items.append({
                "id": f"inv-{inv['id']}",
                "layer": "finance",
                "category": "invoice_due",
                "title": f"Invoice Due: {inv['invoice_number']} ({inv['currency']} {inv['total_amount']})",
                "start": s_iso,
                "end": e_iso,
                "date": d_iso,
                "all_day": True,
                "color": "#fb7185",
                "location": inv["company_name"],
                "notes": "Open receivable due date",
                "source_url": "/accounting",
                "editable": False,
            })
        srows = query_all(
            "SELECT id, vendor_name, renewal_date, cost, currency FROM subscriptions WHERE status = 'active' AND renewal_date BETWEEN %s AND %s",
            (start_d, end_d),
        )
        for sub in srows:
            s_iso, e_iso, d_iso = _all_day_anchor(sub["renewal_date"])
            items.append({
                "id": f"sub-{sub['id']}",
                "layer": "finance",
                "category": "subscription_renewal",
                "title": f"Sub Renewal: {sub['vendor_name']} ({sub['currency']} {sub['cost']})",
                "start": s_iso,
                "end": e_iso,
                "date": d_iso,
                "all_day": True,
                "color": "#f59e0b",
                "location": "Subscriptions Register",
                "notes": "",
                "source_url": "/accounting/subscriptions",
                "editable": False,
            })

    # 7. External Synced Events (Google Calendar, ClickUp Tasks, Outlook 365, Calendly, ICS Feeds)
    if want("external"):
        try:
            erows = query_all(
                """
                SELECT ece.*, cef.name AS feed_name
                FROM external_calendar_events ece
                LEFT JOIN calendar_external_feeds cef ON cef.id = ece.feed_id
                WHERE ece.start_at <= %s AND ece.end_at >= %s
                  AND LOWER(ece.raw_status) NOT IN ('cancelled', 'canceled')
                  AND (ece.feed_id IS NULL OR cef.is_active = TRUE)
                ORDER BY ece.start_at ASC
                """,
                (end_dt, start_dt),
            )
            for er in erows:
                is_owner = er.get("owner_user_id") is not None and er.get("owner_user_id") == user["id"]
                show_detail = can_hr or is_owner
                restricted = (er.get("visibility") or "shared") == "restricted" and not show_detail
                ext_item = {
                    "id": f"ext-{er['id']}",
                    "layer": "external",
                    "category": er["provider"],
                    "title": "Busy" if restricted else er["title"],
                    "start": er["start_at"].isoformat(),
                    "end": er["end_at"].isoformat(),
                    "all_day": bool(er["all_day"]),
                    "color": er.get("color") or "#38bdf8",
                    "location": "" if restricted else (er.get("location") or er.get("feed_name") or er["provider"].replace("_", " ").title()),
                    "notes": (er.get("description") or "") if show_detail else "",
                    "source_url": "/integrations" if restricted else (_safe_source_url(er.get("external_url")) or "/integrations"),
                    "editable": False,
                    "visibility": er.get("visibility") or "shared",
                }
                if er["all_day"]:
                    ext_item["date"] = _dhaka_date(er["start_at"]).isoformat()
                items.append(ext_item)
        except Exception:
            logger.exception("External calendar layer query failed")
            if warnings is not None:
                warnings.append("external layer unavailable")

    # 8. Scheduled CRM / Calendly / Google Meetings
    if want("meetings"):
        try:
            mrows = query_all(
                """
                SELECT m.id, m.provider, m.event_type_name, m.starts_at, m.ends_at, m.status,
                       m.host_user_id, m.lead_id, m.person_id, m.organization_id, m.join_url,
                       p.full_name AS person_name, o.name AS org_name,
                       u.full_name AS host_name, COALESCE(NULLIF(l.brand_name, ''), l.lead_name) AS lead_title
                FROM meetings m
                LEFT JOIN crm_people p ON p.id = m.person_id
                LEFT JOIN organizations o ON o.id = m.organization_id
                LEFT JOIN leads l ON l.id = m.lead_id
                LEFT JOIN users u ON u.id = m.host_user_id
                WHERE m.starts_at <= %s AND m.ends_at >= %s
                  AND m.status <> 'canceled'
                ORDER BY m.starts_at ASC
                """,
                (end_dt, start_dt),
            )
            can_crm = is_admin or can_cal_appr or has_permission(user, "crm", "view")
            for mr in mrows:
                if not can_crm and mr.get("host_user_id") != user["id"]:
                    continue
                guest = mr.get("person_name") or mr.get("org_name") or mr.get("lead_title") or "Lead"
                label = mr.get("event_type_name") or "Discovery Call"
                items.append({
                    "id": f"meeting-{mr['id']}",
                    "raw_id": mr["id"],
                    "layer": "meetings",
                    "category": mr["provider"],
                    "title": f"{label}: {guest}",
                    "start": mr["starts_at"].isoformat(),
                    "end": mr["ends_at"].isoformat(),
                    "all_day": False,
                    "color": "#006bff",
                    "location": mr.get("join_url") or "",
                    "notes": f"Host: {mr.get('host_name') or 'Unassigned'} · Status: {mr['status']}",
                    "source_url": "/crm/meetings",
                    "editable": False,
                    "status": mr["status"],
                })
        except Exception:
            logger.exception("Meetings calendar layer query failed")
            if warnings is not None:
                warnings.append("meetings layer unavailable")

    items.sort(key=lambda x: x["start"])
    return items


@calendar_bp.route("/calendar")
@require_module("calendar", "view")
def calendar_home():
    user = g.current_user
    clients = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
    deliverables = query_all("SELECT id, title FROM deliverables WHERE stage <> 'final_delivery' ORDER BY id DESC LIMIT 40")
    employees = query_all("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY full_name")
    tok_row = query_one("SELECT token_prefix, is_active, expires_at FROM calendar_feed_tokens WHERE user_id = %s", (user["id"],))
    return render_template(
        "calendar.html",
        categories=CATEGORIES,
        clients=clients,
        deliverables=deliverables,
        employees=employees,
        can_finance_layer=(is_superadmin_user(user) or has_permission(user, "accounting", "view")),
        can_crm_layer=has_permission(user, "crm", "view"),
        can_manage_integrations=can_manage_integrations(user),
        feed_token_prefix=tok_row["token_prefix"] if tok_row and tok_row["is_active"] else "",
    )


@calendar_bp.route("/calendar/api/events", methods=["GET"])
@require_module("calendar", "view")
def api_list_events():
    now = utc_now()
    try:
        start_dt = _parse_dt(request.args.get("start"), now - timedelta(days=35), strict=True)
        end_dt = _parse_dt(request.args.get("end"), now + timedelta(days=45), strict=True)
    except ValueError:
        return jsonify({"error": "start/end must be ISO datetimes"}), 400
    if end_dt < start_dt:
        return jsonify({"error": "end cannot precede start"}), 400
    if (end_dt - start_dt) > timedelta(days=MAX_QUERY_WINDOW_DAYS):
        return jsonify({"error": f"Query window cannot exceed {MAX_QUERY_WINDOW_DAYS} days"}), 400
    raw_layers = (request.args.get("layers") or "").strip()
    layers = {x.strip() for x in raw_layers.split(",") if x.strip()} if raw_layers else None
    warnings: list[str] = []
    events = collect_unified_events(g.current_user, start_dt, end_dt, layers, warnings=warnings)
    payload: dict[str, Any] = {"ok": True, "events": events, "count": len(events)}
    if warnings:
        payload["warnings"] = warnings
    return jsonify(payload)


_ASCII_DIGITS = re.compile(r"^[0-9]{1,9}$")


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _clean_text(data: dict[str, Any], key: str, max_len: int, current: str | None = None) -> tuple[str | None, str | None]:
    """Return (value, error). Missing key keeps `current`; explicit empty/null clears."""
    if key not in data:
        return current, None
    val = data.get(key)
    text = "" if val is None else str(val).strip()
    if len(text) > max_len:
        return None, f"{key} exceeds {max_len} characters"
    return text, None


@calendar_bp.route("/calendar/api/events", methods=["POST"])
@require_module("calendar", "create")
def api_create_event():
    data = get_json_object()
    raw_title = data.get("title") or ""
    if not isinstance(raw_title, str):
        return jsonify({"error": "title must be a string"}), 400
    title = raw_title.strip()
    if not title:
        return jsonify({"error": "Event title is required"}), 400
    if len(title) > MAX_TITLE_LEN:
        return jsonify({"error": f"title exceeds {MAX_TITLE_LEN} characters"}), 400
    now = utc_now()
    try:
        start_dt = _parse_dt(data.get("start_at"), now, strict=True)
        end_dt = _parse_dt(data.get("end_at"), start_dt + timedelta(hours=1), strict=True)
    except ValueError:
        return jsonify({"error": "start_at/end_at must be ISO datetimes"}), 400
    if end_dt < start_dt:
        return jsonify({"error": "end_at cannot precede start_at"}), 400
    cat = (data.get("category") or "studio_event").strip()
    valid_cats = {c[0] for c in CATEGORIES}
    if cat not in valid_cats:
        cat = "studio_event"
    default_clr = next((c[2] for c in CATEGORIES if c[0] == cat), "#fff33e")
    raw_clr = (data.get("color") or "").strip()
    if raw_clr:
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", raw_clr):
            return jsonify({"error": "Invalid hex color; expected #RRGGBB"}), 400
        clr = raw_clr
    else:
        clr = default_clr
    linked_type = (data.get("linked_entity_type") or "").strip()
    if linked_type not in LINKED_ENTITY_TYPES:
        return jsonify({"error": f"linked_entity_type must be one of {', '.join(t for t in LINKED_ENTITY_TYPES if t)}"}), 400
    linked_id = None
    if data.get("linked_entity_id") not in (None, ""):
        if not _ASCII_DIGITS.match(str(data["linked_entity_id"]).strip()):
            return jsonify({"error": "linked_entity_id must be a positive integer"}), 400
        linked_id = int(str(data["linked_entity_id"]).strip())
    location, err = _clean_text(data, "location_or_link", MAX_LOCATION_LEN, "")
    if err:
        return jsonify({"error": err}), 400
    notes, err = _clean_text(data, "notes", MAX_NOTES_LEN, "")
    if err:
        return jsonify({"error": err}), 400
    raw_attendees = data.get("attendee_ids") or []
    if not isinstance(raw_attendees, list):
        return jsonify({"error": "attendee_ids must be a list"}), 400
    requested_ids = sorted({int(str(x)) for x in raw_attendees if _ASCII_DIGITS.match(str(x).strip())})[:100]
    attendees = [r["id"] for r in query_all("SELECT id FROM employees WHERE id = ANY(%s)", (requested_ids,))] if requested_ids else []

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_events
                (title, category, start_at, end_at, all_day, linked_entity_type, linked_entity_id, attendee_ids, color, location_or_link, notes, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                title,
                cat,
                start_dt,
                end_dt,
                _parse_bool(data.get("all_day")),
                linked_type,
                linked_id,
                Jsonb(attendees),
                clr,
                location,
                notes,
                g.current_user["id"],
            ),
        )
        ev = cur.fetchone()
    log_audit("calendar_event_created", "calendar_event", ev["id"], new_data={"title": title, "category": cat})
    return jsonify({"ok": True, "event": ev}), 201


def _can_modify_event(user: dict[str, Any], row: dict[str, Any]) -> bool:
    if row["created_by"] == user["id"]:
        return True
    return row["category"] != "personal_reminder" and (is_superadmin_user(user) or has_permission(user, "calendar", "approve"))


@calendar_bp.route("/calendar/api/events/<int:ev_id>", methods=["POST", "PATCH"])
@require_module("calendar", "edit")
def api_update_event(ev_id: int):
    data = get_json_object()
    row = query_one("SELECT * FROM calendar_events WHERE id = %s", (ev_id,))
    if not row:
        return jsonify({"error": "Event not found"}), 404
    if not _can_modify_event(g.current_user, row):
        return jsonify({"error": "Forbidden: cannot modify another user's calendar event"}), 403
    raw_title = data.get("title") or row["title"]
    if not isinstance(raw_title, str):
        return jsonify({"error": "title must be a string"}), 400
    title = raw_title.strip()
    if not title or len(title) > MAX_TITLE_LEN:
        return jsonify({"error": f"title is required (max {MAX_TITLE_LEN} characters)"}), 400
    try:
        start_dt = _parse_dt(data.get("start_at"), row["start_at"], strict=True)
        end_dt = _parse_dt(data.get("end_at"), row["end_at"], strict=True)
    except ValueError:
        return jsonify({"error": "start_at/end_at must be ISO datetimes"}), 400
    if end_dt < start_dt:
        return jsonify({"error": "end_at cannot precede start_at"}), 400
    if "color" in data and (data.get("color") or "").strip():
        clr = str(data.get("color")).strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", clr):
            return jsonify({"error": "Invalid hex color; expected #RRGGBB"}), 400
    else:
        clr = row["color"]
    location, err = _clean_text(data, "location_or_link", MAX_LOCATION_LEN, row["location_or_link"])
    if err:
        return jsonify({"error": err}), 400
    notes, err = _clean_text(data, "notes", MAX_NOTES_LEN, row["notes"])
    if err:
        return jsonify({"error": err}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_events
            SET title = %s, start_at = %s, end_at = %s, color = %s, location_or_link = %s, notes = %s, updated_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (title, start_dt, end_dt, clr, location, notes, utc_now(), ev_id),
        )
        updated = cur.fetchone()
    log_audit("calendar_event_updated", "calendar_event", ev_id, new_data={"title": title})
    return jsonify({"ok": True, "event": updated})


@calendar_bp.route("/calendar/api/events/<int:ev_id>/delete", methods=["POST"])
@require_module("calendar", "edit")
def api_delete_event(ev_id: int):
    existing = query_one("SELECT id, created_by, category FROM calendar_events WHERE id = %s", (ev_id,))
    if not existing:
        return jsonify({"error": "Event not found"}), 404
    if not _can_modify_event(g.current_user, existing):
        return jsonify({"error": "Forbidden: cannot delete another user's calendar event"}), 403
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM calendar_events WHERE id = %s RETURNING id", (ev_id,))
    log_audit("calendar_event_deleted", "calendar_event", ev_id)
    return jsonify({"ok": True})


_ICS_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]")


def _ics_escape(val: str) -> str:
    text = str(val or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _ICS_CONTROL_RE.sub(" ", text)
    return (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _ics_uid_domain() -> str:
    try:
        host = urlparse(str(current_app.config.get("APP_BASE_URL") or "")).hostname
    except RuntimeError:
        host = None
    return host or "erp.invalid"


def _ics_fold(line: str) -> str:
    """RFC 5545 75-octet line folding."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    out = []
    cur = bytearray()
    limit = 75
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > limit:
            out.append(cur.decode("utf-8"))
            cur = bytearray(b" ")
            limit = 75
        cur.extend(b)
    if cur:
        out.append(cur.decode("utf-8"))
    return "\r\n".join(out)


def _build_ics(events: list[dict[str, Any]]) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//StoryZenic Digital ERP//Master Calendar//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:StoryZenic Studio Schedule",
        "X-WR-TIMEZONE:Asia/Dhaka",
    ]
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    uid_domain = _ics_uid_domain()
    for ev in events:
        s_dt = datetime.fromisoformat(ev["start"].replace("Z", "+00:00")).astimezone(timezone.utc)
        e_dt = datetime.fromisoformat(ev["end"].replace("Z", "+00:00")).astimezone(timezone.utc)
        summary = _ics_escape(ev["title"])
        loc = _ics_escape(ev.get("location") or "")
        if ev.get("all_day"):
            start_d = date.fromisoformat(ev["date"]) if ev.get("date") else _dhaka_date(s_dt)
            end_d = _dhaka_date(e_dt)
            if end_d <= start_d:
                end_d = start_d + timedelta(days=1)
            dtstart = f"DTSTART;VALUE=DATE:{start_d.strftime('%Y%m%d')}"
            dtend = f"DTEND;VALUE=DATE:{end_d.strftime('%Y%m%d')}"
        else:
            dtstart = f"DTSTART:{s_dt.strftime('%Y%m%dT%H%M%SZ')}"
            dtend = f"DTEND:{e_dt.strftime('%Y%m%dT%H%M%SZ')}"
        for ln in (
            "BEGIN:VEVENT",
            f"UID:{ev['id']}@{uid_domain}",
            f"DTSTAMP:{stamp}",
            dtstart,
            dtend,
            f"SUMMARY:{summary}",
            f"LOCATION:{loc}",
            "END:VEVENT",
        ):
            lines.append(_ics_fold(ln))
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


@calendar_bp.route("/calendar/api/integrations", methods=["GET"])
@require_module("calendar", "view")
def api_calendar_integrations():
    """Return status of Google Calendar, ClickUp, Outlook 365, Calendly + subscribed ICS feeds (URLs are never returned)."""
    denied = _require_integration_manager()
    if denied:
        return denied
    providers = ("google_calendar", "clickup", "outlook_365", "calendly", "apple_ical", "notion")
    conns = query_all(
        """
        SELECT provider, display_name, is_enabled, sandbox_mode, last_health_status, last_health_message
        FROM integration_connections
        WHERE provider = ANY(%s)
        """,
        (list(providers),),
    )
    by_p = {c["provider"]: c for c in conns}
    summaries = [
        by_p.get(p) or {"provider": p, "display_name": p.replace("_", " ").title(), "is_enabled": False, "sandbox_mode": True, "last_health_status": "unconfigured", "last_health_message": ""}
        for p in providers
    ]
    feed_rows = query_all(
        """
        SELECT id, name, provider, feed_url, feed_url_encrypted, color, sync_direction, is_active, last_synced_at,
               last_sync_status, last_sync_message, last_event_count, consecutive_failures, next_sync_at, created_at, visibility
        FROM calendar_external_feeds ORDER BY id DESC
        """
    )
    feeds = []
    for f in feed_rows:
        row = {k: v for k, v in f.items() if k not in ("feed_url", "feed_url_encrypted")}
        row["url_hint"] = feed_url_hint(get_feed_url(f))
        feeds.append(row)
    ext_count = (query_one("SELECT COUNT(*) AS c FROM external_calendar_events") or {}).get("c", 0)
    return jsonify({"ok": True, "providers": summaries, "feeds": feeds, "external_event_count": ext_count})


@calendar_bp.route("/calendar/api/feeds", methods=["POST"])
@require_module("calendar", "create")
def api_create_external_feed():
    from app.calendar_sync import PROVIDER_COLORS

    denied = _require_integration_manager()
    if denied:
        return denied
    data = get_json_object()
    name = str(data.get("name") or "").strip()
    provider = str(data.get("provider") or "custom_ics").strip().lower()
    url = str(data.get("feed_url") or "").strip()
    if provider not in PROVIDER_COLORS:
        return jsonify({"error": f"Unsupported feed provider: {provider}"}), 400
    if not name or not url or not (url.startswith("https://") or url.startswith("webcal://")):
        return jsonify({"error": "Valid feed name and https/webcal URL are required (plain http feeds are refused)"}), 400
    visibility = str(data.get("visibility") or "shared").strip().lower()
    if visibility not in FEED_VISIBILITIES:
        return jsonify({"error": "visibility must be 'shared' or 'restricted'"}), 400
    if len(url) > 500:
        return jsonify({"error": "feed_url exceeds 500 characters"}), 400
    color = (data.get("color") or "").strip() or PROVIDER_COLORS[provider]
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = PROVIDER_COLORS[provider]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_external_feeds (name, provider, feed_url, feed_url_encrypted, color, created_by, visibility)
            VALUES (%s, %s, '', %s, %s, %s, %s)
            RETURNING id, name, provider, color, sync_direction, is_active, created_at, visibility
            """,
            (name[:120], provider, encrypt_feed_url(url), color, g.current_user["id"], visibility),
        )
        feed = cur.fetchone()
    log_audit("calendar_feed_added", "calendar_external_feed", feed["id"], new_data={"name": name, "provider": provider})
    sync_res = {"queued": True} if data.get("sync_now") else None
    return jsonify({"ok": True, "feed": {**feed, "url_hint": feed_url_hint(url)}, "sync": sync_res}), 201


@calendar_bp.route("/calendar/api/feeds/<int:feed_id>/sync", methods=["POST"])
@require_module("calendar", "edit")
def api_sync_external_feed(feed_id: int):
    from app.calendar_sync import sync_external_ics_feed

    denied = _require_integration_manager()
    if denied:
        return denied
    data = get_json_object()
    override = data.get("ics_content") if current_app.config.get("TESTING") else None
    res = sync_external_ics_feed(feed_id, ics_override_text=override, force_prune=_parse_bool(data.get("confirm_prune")))
    return jsonify(res), (200 if res.get("ok") else 400)


@calendar_bp.route("/calendar/api/feeds/<int:feed_id>/toggle", methods=["POST"])
@require_module("calendar", "edit")
def api_toggle_external_feed(feed_id: int):
    denied = _require_integration_manager()
    if denied:
        return denied
    data = get_json_object()
    if "is_active" in data and data.get("is_active") is not None:
        active = _parse_bool(data.get("is_active"), True)
    else:
        active = None
    new_visibility = str(data.get("visibility") or "").strip().lower() or None
    if new_visibility is not None and new_visibility not in FEED_VISIBILITIES:
        return jsonify({"error": "visibility must be 'shared' or 'restricted'"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_external_feeds
            SET is_active = COALESCE(%s::boolean, is_active),
                next_sync_at = CASE WHEN %s::boolean IS NULL THEN next_sync_at ELSE NULL END,
                consecutive_failures = CASE WHEN %s::boolean IS NULL THEN consecutive_failures ELSE 0 END,
                visibility = COALESCE(%s, visibility),
                updated_at = NOW()
            WHERE id = %s RETURNING id, is_active, visibility
            """,
            (active, active, active, new_visibility, feed_id),
        )
        row = cur.fetchone()
        if row and new_visibility is not None:
            cur.execute("UPDATE external_calendar_events SET visibility = %s WHERE feed_id = %s", (new_visibility, feed_id))
    if not row:
        return jsonify({"error": "Feed not found"}), 404
    log_audit("calendar_feed_toggled", "calendar_external_feed", feed_id, new_data={"is_active": row["is_active"], "visibility": row["visibility"]})
    return jsonify({"ok": True, "feed": row})


@calendar_bp.route("/calendar/api/feeds/<int:feed_id>/delete", methods=["POST"])
@require_module("calendar", "edit")
def api_delete_external_feed(feed_id: int):
    denied = _require_integration_manager()
    if denied:
        return denied
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM calendar_external_feeds WHERE id = %s RETURNING id", (feed_id,))
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "Feed not found"}), 404
    log_audit("calendar_feed_deleted", "calendar_external_feed", feed_id)
    return jsonify({"ok": True})


@calendar_bp.route("/calendar/api/sync/<provider>", methods=["POST"])
@require_module("calendar", "edit")
def api_sync_calendar_provider(provider: str):
    from app.calendar_sync import sync_clickup_tasks, sync_google_calendar, sync_outlook_calendar

    denied = _require_integration_manager()
    if denied:
        return denied
    prov = provider.strip().lower()
    if prov == "google_calendar":
        res = sync_google_calendar(g.current_user["id"])
    elif prov == "clickup":
        res = sync_clickup_tasks(g.current_user["id"])
    elif prov == "outlook_365":
        res = sync_outlook_calendar(g.current_user["id"])
    else:
        return jsonify({"error": f"Unsupported calendar sync provider: {prov}"}), 400
    log_audit("calendar_provider_synced", "integration", prov, new_data={k: v for k, v in res.items() if k != "preview"})
    return jsonify(res), (200 if res.get("ok") else 400)


@calendar_bp.route("/calendar/api/events/<int:ev_id>/push/<provider>", methods=["POST"])
@require_module("calendar", "edit")
def api_push_event_external(ev_id: int, provider: str):
    from app.calendar_sync import push_studio_event_to_provider

    denied = _require_integration_manager()
    if denied:
        return denied
    row = query_one("SELECT id, created_by, category FROM calendar_events WHERE id = %s", (ev_id,))
    if not row:
        return jsonify({"error": "Event not found"}), 404
    if not _can_modify_event(g.current_user, row):
        return jsonify({"error": "Forbidden: cannot push another user's calendar event"}), 403
    if row["category"] in PUSH_EXCLUDED_CATEGORIES:
        return jsonify({"error": f"Events in category '{row['category']}' cannot be exported to external providers"}), 400
    data = get_json_object()
    res = push_studio_event_to_provider(ev_id, provider, include_notes=_parse_bool(data.get("include_notes")))
    if res.get("ok"):
        log_audit("calendar_event_pushed", "calendar_event", ev_id, new_data={"provider": provider, **res.get("external_refs", {})})
        return jsonify(res), 200
    return jsonify(res), 400


@calendar_bp.route("/calendar/export.ics")
@require_module("calendar", "view")
def export_ics():
    now = utc_now()
    events = collect_unified_events(g.current_user, now - timedelta(days=30), now + timedelta(days=90))
    return Response(
        _build_ics(events),
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=storyzenic-master-calendar.ics", "Cache-Control": "private, no-store"},
    )


@calendar_bp.route("/calendar/api/feed-token", methods=["POST"])
@require_module("calendar", "view")
def api_issue_feed_token():
    raw = "szcal_" + secrets.token_urlsafe(32)
    hashed = hashlib.sha256(f"sz-cal:{raw}".encode("utf-8")).hexdigest()
    expires = utc_now() + timedelta(days=FEED_TOKEN_TTL_DAYS)
    user = g.current_user
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT session_version, designation_id FROM users WHERE id = %s", (user["id"],))
        urow = cur.fetchone() or {}
        cur.execute(
            """
            INSERT INTO calendar_feed_tokens
                (user_id, token_hash, token_prefix, is_active, expires_at, last_used_at, issued_session_version, issued_designation_id)
            VALUES (%s, %s, 'szcal_', TRUE, %s, NULL, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                prev_token_hash = CASE WHEN calendar_feed_tokens.is_active AND (calendar_feed_tokens.expires_at IS NULL OR calendar_feed_tokens.expires_at > NOW())
                                       THEN calendar_feed_tokens.token_hash ELSE NULL END,
                prev_valid_until = CASE WHEN calendar_feed_tokens.is_active AND (calendar_feed_tokens.expires_at IS NULL OR calendar_feed_tokens.expires_at > NOW())
                                        THEN NOW() + make_interval(days => %s) ELSE NULL END,
                token_hash = EXCLUDED.token_hash, token_prefix = 'szcal_', is_active = TRUE,
                expires_at = EXCLUDED.expires_at, last_used_at = NULL,
                issued_session_version = EXCLUDED.issued_session_version, issued_designation_id = EXCLUDED.issued_designation_id
            """,
            (user["id"], hashed, expires, urow.get("session_version"), urow.get("designation_id"), FEED_TOKEN_OVERLAP_DAYS),
        )
    log_audit("calendar_feed_token_issued", "user", user["id"])
    return jsonify({
        "ok": True, "feed_url": f"/calendar/feed/{raw}.ics", "prefix": "szcal_", "expires_at": expires.isoformat(),
        "previous_url_valid_days": FEED_TOKEN_OVERLAP_DAYS,
    })


@calendar_bp.route("/calendar/api/feed-token/revoke", methods=["POST"])
@require_module("calendar", "view")
def api_revoke_feed_token():
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE calendar_feed_tokens SET is_active = FALSE, prev_token_hash = NULL, prev_valid_until = NULL WHERE user_id = %s RETURNING id",
            (g.current_user["id"],),
        )
        row = cur.fetchone()
    log_audit("calendar_feed_token_revoked", "user", g.current_user["id"])
    return jsonify({"ok": True, "revoked": bool(row)})


@calendar_bp.route("/calendar/feed/<raw_token>.ics")
def public_ics_feed(raw_token: str):
    ip = request.remote_addr or "unknown"
    if feed_token_throttle.blocked(ip):
        abort(429)
    hashed = hashlib.sha256(f"sz-cal:{raw_token.strip()}".encode("utf-8")).hexdigest()
    row = query_one(
        """
        SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
               r.archived_at AS role_archived_at, cft.id AS feed_token_id
        FROM calendar_feed_tokens cft
        JOIN users u ON u.id = cft.user_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE (cft.token_hash = %s OR (cft.prev_token_hash = %s AND cft.prev_valid_until > NOW()))
          AND cft.is_active = TRUE AND u.status = 'active'
          AND (cft.expires_at IS NULL OR cft.expires_at > NOW())
          AND (cft.issued_session_version IS NULL OR cft.issued_session_version = u.session_version)
          AND (cft.issued_designation_id IS NULL OR cft.issued_designation_id = u.designation_id)
        """,
        (hashed, hashed),
    )
    if not row or not has_permission(row, "calendar", "view"):
        feed_token_throttle.record_failure(ip)
        abort(404)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE calendar_feed_tokens SET last_used_at = NOW() WHERE id = %s AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '1 hour')",
            (row["feed_token_id"],),
        )
    now = utc_now()
    events = collect_unified_events(row, now - timedelta(days=14), now + timedelta(days=90), set(FEED_TOKEN_LAYERS))
    events = [e for e in events if e.get("category") != "personal_reminder" and e.get("visibility") != "restricted"]
    return Response(
        _build_ics(events),
        mimetype="text/calendar",
        headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex, nofollow"},
    )
