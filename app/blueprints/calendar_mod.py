"""Unified Master Studio Calendar (/calendar, /calendar/api/events, /calendar/export.ics, tokenized .ics feed)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import re
import secrets
from typing import Any

from flask import Blueprint, Response, abort, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import ROLE_OWNER, has_permission, require_module
from app.utils import utc_now

calendar_bp = Blueprint("calendar_mod", __name__)

CATEGORIES = [
    ("client_shoot", "Client Shoot", "#60a5fa"),
    ("discovery_call", "Discovery Call", "#a78bfa"),
    ("internal_review", "Internal Review", "#f59e0b"),
    ("team_standup", "Team Standup", "#34d399"),
    ("payment_milestone", "Payment Milestone", "#fb7185"),
    ("personal_reminder", "Personal Reminder", "#94a3b8"),
    ("studio_event", "Studio Event", "#fff33e"),
]


def _parse_dt(val: str | None, fallback: datetime) -> datetime:
    if not val:
        return fallback
    txt = str(val).strip()
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return fallback


def collect_unified_events(user: dict[str, Any], start_dt: datetime, end_dt: datetime, layers: set[str] | None = None) -> list[dict[str, Any]]:
    """Collect role-scoped unified calendar events across all ERP modules."""
    role = user.get("designation_code", "editor")
    use_all = not layers
    want = lambda k: use_all or (k in layers)
    items: list[dict[str, Any]] = []

    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    emp_id = emp["id"] if emp else None

    # 1. Custom Studio Events (calendar_events)
    if want("studio"):
        rows = query_all(
            "SELECT ce.*, u.full_name AS creator_name FROM calendar_events ce WHERE ce.start_at <= %s AND ce.end_at >= %s ORDER BY ce.start_at ASC",
            (end_dt, start_dt),
        ) if False else query_all(
            "SELECT ce.*, u.full_name AS creator_name FROM calendar_events ce LEFT JOIN users u ON u.id = ce.created_by WHERE ce.start_at <= %s AND ce.end_at >= %s ORDER BY ce.start_at ASC",
            (end_dt, start_dt),
        )
        for r in rows:
            if r["category"] == "personal_reminder" and r["created_by"] != user["id"]:
                continue
            if role == "editor" and r["category"] == "payment_milestone":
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
            items.append({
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
                "editable": (role in (ROLE_OWNER, "pm") or r["created_by"] == user["id"]),
            })

    # 2. Deliverable Deadlines & SLA Due Dates
    if want("production") and (role in (ROLE_OWNER, "pm", "editor") or has_permission(user, "production", "view")):
        if role == "editor":
            drows = query_all(
                "SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE d.assigned_editor_id = %s AND d.due_at BETWEEN %s AND %s",
                (emp_id, start_dt, end_dt),
            ) if emp_id else []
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

    # 3. CRM Scheduled Activities & Follow-ups (Hidden from Editors)
    if want("crm") and role in (ROLE_OWNER, "pm", "bd"):
        arows = query_all(
            "SELECT id, entity_type, entity_id, activity_type, summary, due_date, status FROM scheduled_activities WHERE due_date BETWEEN %s AND %s ORDER BY due_date ASC",
            (start_dt.date(), end_dt.date()),
        )
        for a in arows:
            d0 = datetime.combine(a["due_date"], time(10, 0), tzinfo=timezone.utc)
            items.append({
                "id": f"act-{a['id']}",
                "layer": "crm",
                "category": a["activity_type"],
                "title": f"{a['activity_type'].replace('_', ' ').title()}: {a['summary']}",
                "start": d0.isoformat(),
                "end": (d0 + timedelta(hours=1)).isoformat(),
                "all_day": True,
                "color": "#a78bfa",
                "location": f"{a['entity_type']} #{a['entity_id']}",
                "notes": f"Status: {a['status']}",
                "source_url": "/crm" if a["entity_type"] in ("lead", "proposal") else "/clients",
                "editable": False,
            })

    # 4. Workstation & Hardware Bookings
    if want("assets") and role in (ROLE_OWNER, "pm", "accounts", "editor"):
        if role == "editor" and emp_id:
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

    # 5. Leaves, Official Holidays & Friday Weekly Holidays
    if want("people"):
        lrows = query_all(
            "SELECT lr.id, lr.leave_date, lr.leave_type, e.full_name FROM leave_requests lr JOIN employees e ON e.id = lr.employee_id WHERE lr.status = 'approved' AND lr.leave_date BETWEEN %s AND %s",
            (start_dt.date(), end_dt.date()),
        )
        for lr in lrows:
            d0 = datetime.combine(lr["leave_date"], time(9, 0), tzinfo=timezone.utc)
            items.append({
                "id": f"leave-{lr['id']}",
                "layer": "people",
                "category": "leave",
                "title": f"Leave ({lr['leave_type']}): {lr['full_name']}",
                "start": d0.isoformat(),
                "end": (d0 + timedelta(hours=8)).isoformat(),
                "all_day": True,
                "color": "#f472b6",
                "location": "Approved Leave",
                "notes": "",
                "source_url": "/leave-calendar",
                "editable": False,
            })
        hrows = query_all("SELECT id, holiday_date, name FROM holidays WHERE holiday_date BETWEEN %s AND %s", (start_dt.date(), end_dt.date()))
        for h in hrows:
            d0 = datetime.combine(h["holiday_date"], time(9, 0), tzinfo=timezone.utc)
            items.append({
                "id": f"hol-{h['id']}",
                "layer": "people",
                "category": "holiday",
                "title": f"Holiday: {h['name']}",
                "start": d0.isoformat(),
                "end": (d0 + timedelta(hours=8)).isoformat(),
                "all_day": True,
                "color": "#2dd4bf",
                "location": "Studio Holiday",
                "notes": "",
                "source_url": "/leave-calendar",
                "editable": False,
            })
        # Programmatic Friday weekly holidays inside window (limit 60 days safety)
        from app.settings_engine import get_setting as _get_set
        _wk_hol = str(_get_set("attendance", "weekly_holiday", "Friday") or "Friday").strip()
        cur_d = start_dt.date()
        limit_d = min(end_dt.date(), cur_d + timedelta(days=62))
        while cur_d <= limit_d:
            if cur_d.strftime("%A").lower() == _wk_hol.lower():
                d0 = datetime.combine(cur_d, time(9, 0), tzinfo=timezone.utc)
                items.append({
                    "id": f"fri-{cur_d.isoformat()}",
                    "layer": "people",
                    "category": "weekly_holiday",
                    "title": f"Weekly Studio Off ({_wk_hol})",
                    "start": d0.isoformat(),
                    "end": (d0 + timedelta(hours=8)).isoformat(),
                    "all_day": True,
                    "color": "#64748b",
                    "location": "Asia/Dhaka",
                    "notes": "Weekly studio off-day",
                    "source_url": "/attendance",
                    "editable": False,
                })
            cur_d += timedelta(days=1)

    # 6. Finance Dates: Invoice Due Dates & Subscription Renewals (STRICTLY Owner & Accounts only!)
    if want("finance") and role in (ROLE_OWNER, "accounts"):
        irows = query_all(
            "SELECT i.id, i.invoice_number, i.due_date, i.total_amount, i.currency, c.company_name FROM invoices i JOIN clients c ON c.id = i.client_id WHERE i.status IN ('sent', 'partial') AND i.due_date BETWEEN %s AND %s",
            (start_dt.date(), end_dt.date()),
        )
        for inv in irows:
            d0 = datetime.combine(inv["due_date"], time(11, 0), tzinfo=timezone.utc)
            items.append({
                "id": f"inv-{inv['id']}",
                "layer": "finance",
                "category": "invoice_due",
                "title": f"Invoice Due: {inv['invoice_number']} ({inv['currency']} {inv['total_amount']})",
                "start": d0.isoformat(),
                "end": (d0 + timedelta(hours=1)).isoformat(),
                "all_day": True,
                "color": "#fb7185",
                "location": inv["company_name"],
                "notes": "Open receivable due date",
                "source_url": "/accounting",
                "editable": False,
            })
        srows = query_all(
            "SELECT id, vendor_name, renewal_date, cost, currency FROM subscriptions WHERE status = 'active' AND renewal_date BETWEEN %s AND %s",
            (start_dt.date(), end_dt.date()),
        )
        for sub in srows:
            d0 = datetime.combine(sub["renewal_date"], time(11, 0), tzinfo=timezone.utc)
            items.append({
                "id": f"sub-{sub['id']}",
                "layer": "finance",
                "category": "subscription_renewal",
                "title": f"Sub Renewal: {sub['vendor_name']} ({sub['currency']} {sub['cost']})",
                "start": d0.isoformat(),
                "end": (d0 + timedelta(hours=1)).isoformat(),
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
                ORDER BY ece.start_at ASC
                """,
                (end_dt, start_dt),
            )
            for er in erows:
                items.append({
                    "id": f"ext-{er['id']}",
                    "layer": "external",
                    "category": er["provider"],
                    "title": er["title"],
                    "start": er["start_at"].isoformat(),
                    "end": er["end_at"].isoformat(),
                    "all_day": bool(er["all_day"]),
                    "color": er.get("color") or "#38bdf8",
                    "location": er.get("location") or er.get("feed_name") or er["provider"].replace("_", " ").title(),
                    "notes": er.get("description") or "",
                    "source_url": er.get("external_url") or "/integrations",
                    "editable": False,
                })
        except Exception:
            pass

    items.sort(key=lambda x: x["start"])
    return items


@calendar_bp.route("/calendar")
@require_module("calendar", "view")
def calendar_home():
    user = g.current_user
    role = user.get("designation_code", "editor")
    clients = query_all("SELECT id, company_name FROM clients ORDER BY company_name")
    deliverables = query_all("SELECT id, title FROM deliverables WHERE stage <> 'final_delivery' ORDER BY id DESC LIMIT 40")
    employees = query_all("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY full_name")
    tok_row = query_one("SELECT token_prefix, is_active FROM calendar_feed_tokens WHERE user_id = %s", (user["id"],))
    return render_template(
        "calendar.html",
        categories=CATEGORIES,
        clients=clients,
        deliverables=deliverables,
        employees=employees,
        can_finance_layer=(role in (ROLE_OWNER, "accounts")),
        can_crm_layer=(role in (ROLE_OWNER, "pm", "bd")),
        feed_token_prefix=tok_row["token_prefix"] if tok_row and tok_row["is_active"] else "",
    )


@calendar_bp.route("/calendar/api/events", methods=["GET"])
@require_module("calendar", "view")
def api_list_events():
    now = utc_now()
    start_dt = _parse_dt(request.args.get("start"), now - timedelta(days=35))
    end_dt = _parse_dt(request.args.get("end"), now + timedelta(days=45))
    raw_layers = (request.args.get("layers") or "").strip()
    layers = {x.strip() for x in raw_layers.split(",") if x.strip()} if raw_layers else None
    events = collect_unified_events(g.current_user, start_dt, end_dt, layers)
    return jsonify({"ok": True, "events": events, "count": len(events)})


@calendar_bp.route("/calendar/api/events", methods=["POST"])
@require_module("calendar", "create")
def api_create_event():
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Event title is required"}), 400
    now = utc_now()
    start_dt = _parse_dt(data.get("start_at"), now)
    end_dt = _parse_dt(data.get("end_at"), start_dt + timedelta(hours=1))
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
    attendees = [int(x) for x in (data.get("attendee_ids") or []) if str(x).isdigit()]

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
                bool(data.get("all_day", False)),
                (data.get("linked_entity_type") or "").strip(),
                int(data["linked_entity_id"]) if data.get("linked_entity_id") else None,
                Jsonb(attendees),
                clr,
                (data.get("location_or_link") or "").strip(),
                (data.get("notes") or "").strip(),
                g.current_user["id"],
            ),
        )
        ev = cur.fetchone()
    log_audit("calendar_event_created", "calendar_event", ev["id"], new_data={"title": title, "category": cat})
    return jsonify({"ok": True, "event": ev}), 201


@calendar_bp.route("/calendar/api/events/<int:ev_id>", methods=["POST", "PATCH"])
@require_module("calendar", "edit")
def api_update_event(ev_id: int):
    data = request.get_json(silent=True) or {}
    row = query_one("SELECT * FROM calendar_events WHERE id = %s", (ev_id,))
    if not row:
        return jsonify({"error": "Event not found"}), 404
    role = g.current_user.get("designation_code")
    if row["created_by"] != g.current_user["id"] and (row["category"] == "personal_reminder" or role not in (ROLE_OWNER, "pm")):
        return jsonify({"error": "Forbidden: cannot modify another user's calendar event"}), 403
    title = (data.get("title") or row["title"]).strip()
    start_dt = _parse_dt(data.get("start_at"), row["start_at"])
    end_dt = _parse_dt(data.get("end_at"), row["end_at"])
    if "color" in data and (data.get("color") or "").strip():
        clr = str(data.get("color")).strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", clr):
            return jsonify({"error": "Invalid hex color; expected #RRGGBB"}), 400
    else:
        clr = row["color"]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE calendar_events
            SET title = %s, start_at = %s, end_at = %s, color = %s, location_or_link = %s, notes = %s, updated_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (title, start_dt, end_dt, clr, (data.get("location_or_link") or row["location_or_link"]).strip(), (data.get("notes") or row["notes"]).strip(), utc_now(), ev_id),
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
    role = g.current_user.get("designation_code")
    if existing["created_by"] != g.current_user["id"] and (existing["category"] == "personal_reminder" or role not in (ROLE_OWNER, "pm")):
        return jsonify({"error": "Forbidden: cannot delete another user's calendar event"}), 403
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM calendar_events WHERE id = %s RETURNING id", (ev_id,))
    log_audit("calendar_event_deleted", "calendar_event", ev_id)
    return jsonify({"ok": True})


def _ics_escape(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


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
    for ev in events:
        s_dt = datetime.fromisoformat(ev["start"].replace("Z", "+00:00")).astimezone(timezone.utc)
        e_dt = datetime.fromisoformat(ev["end"].replace("Z", "+00:00")).astimezone(timezone.utc)
        summary = _ics_escape(ev["title"])
        loc = _ics_escape(ev.get("location") or "")
        if ev.get("all_day"):
            dtstart = f"DTSTART;VALUE=DATE:{s_dt.strftime('%Y%m%d')}"
            end_d = e_dt.date() if e_dt.date() > s_dt.date() else (s_dt.date() + timedelta(days=1))
            dtend = f"DTEND;VALUE=DATE:{end_d.strftime('%Y%m%d')}"
        else:
            dtstart = f"DTSTART:{s_dt.strftime('%Y%m%dT%H%M%SZ')}"
            dtend = f"DTEND:{e_dt.strftime('%Y%m%dT%H%M%SZ')}"
        for ln in (
            "BEGIN:VEVENT",
            f"UID:{ev['id']}@storyzenic.com",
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
    """Return status of Google Calendar, ClickUp, Outlook 365, Calendly + subscribed ICS feeds."""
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
    feeds = query_all("SELECT * FROM calendar_external_feeds ORDER BY id DESC")
    ext_count = (query_one("SELECT COUNT(*) AS c FROM external_calendar_events") or {}).get("c", 0)
    return jsonify({"ok": True, "providers": summaries, "feeds": feeds, "external_event_count": ext_count})


@calendar_bp.route("/calendar/api/feeds", methods=["POST"])
@require_module("calendar", "create")
def api_create_external_feed():
    from app.calendar_sync import PROVIDER_COLORS, sync_external_ics_feed

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    provider = (data.get("provider") or "custom_ics").strip().lower()
    url = (data.get("feed_url") or "").strip()
    if provider not in PROVIDER_COLORS:
        return jsonify({"error": f"Unsupported feed provider: {provider}"}), 400
    if not name or not url or not (url.startswith("https://") or url.startswith("http://") or url.startswith("webcal://")):
        return jsonify({"error": "Valid feed name and http(s)/webcal URL are required"}), 400
    color = (data.get("color") or "").strip() or PROVIDER_COLORS[provider]
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = PROVIDER_COLORS[provider]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_external_feeds (name, provider, feed_url, color, created_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name[:120], provider, url[:500], color, g.current_user["id"]),
        )
        feed = cur.fetchone()
    log_audit("calendar_feed_added", "calendar_external_feed", feed["id"], new_data={"name": name, "provider": provider})
    sync_res = None
    if data.get("sync_now"):
        sync_res = sync_external_ics_feed(feed["id"])
    return jsonify({"ok": True, "feed": feed, "sync": sync_res}), 201


@calendar_bp.route("/calendar/api/feeds/<int:feed_id>/sync", methods=["POST"])
@require_module("calendar", "edit")
def api_sync_external_feed(feed_id: int):
    from app.calendar_sync import sync_external_ics_feed

    data = request.get_json(silent=True) or {}
    res = sync_external_ics_feed(feed_id, ics_override_text=data.get("ics_content"))
    return jsonify(res), (200 if res.get("ok") else 400)


@calendar_bp.route("/calendar/api/feeds/<int:feed_id>/delete", methods=["POST"])
@require_module("calendar", "edit")
def api_delete_external_feed(feed_id: int):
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

    prov = provider.strip().lower()
    if prov == "google_calendar":
        res = sync_google_calendar(g.current_user["id"])
    elif prov == "clickup":
        res = sync_clickup_tasks(g.current_user["id"])
    elif prov == "outlook_365":
        res = sync_outlook_calendar(g.current_user["id"])
    else:
        return jsonify({"error": f"Unsupported calendar sync provider: {prov}"}), 400
    log_audit("calendar_provider_synced", "integration", prov, new_data=res)
    return jsonify(res), (200 if res.get("ok") else 400)


@calendar_bp.route("/calendar/api/events/<int:ev_id>/push/<provider>", methods=["POST"])
@require_module("calendar", "edit")
def api_push_event_external(ev_id: int, provider: str):
    from app.calendar_sync import push_studio_event_to_provider

    res = push_studio_event_to_provider(ev_id, provider)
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
        headers={"Content-Disposition": "attachment; filename=storyzenic-master-calendar.ics"},
    )


@calendar_bp.route("/calendar/api/feed-token", methods=["POST"])
@require_module("calendar", "view")
def api_issue_feed_token():
    raw = "szcal_" + secrets.token_urlsafe(20)
    hashed = hashlib.sha256(f"sz-cal:{raw}".encode("utf-8")).hexdigest()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_feed_tokens (user_id, token_hash, token_prefix, is_active)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (user_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, token_prefix = EXCLUDED.token_prefix, is_active = TRUE
            """,
            (g.current_user["id"], hashed, raw[:12]),
        )
    log_audit("calendar_feed_token_issued", "user", g.current_user["id"])
    return jsonify({"ok": True, "feed_url": f"/calendar/feed/{raw}.ics", "prefix": raw[:12]})


@calendar_bp.route("/calendar/feed/<raw_token>.ics")
def public_ics_feed(raw_token: str):
    hashed = hashlib.sha256(f"sz-cal:{raw_token.strip()}".encode("utf-8")).hexdigest()
    row = query_one(
        """
        SELECT u.*, d.code AS designation_code
        FROM calendar_feed_tokens cft
        JOIN users u ON u.id = cft.user_id
        JOIN designations d ON d.id = u.designation_id
        WHERE cft.token_hash = %s AND cft.is_active = TRUE AND u.status = 'active'
        """,
        (hashed,),
    )
    if not row:
        abort(404)
    now = utc_now()
    events = collect_unified_events(row, now - timedelta(days=14), now + timedelta(days=90))
    return Response(_build_ics(events), mimetype="text/calendar")
