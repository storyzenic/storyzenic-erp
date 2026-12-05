"""External Calendar Sync Engine: Google Calendar, ClickUp Tasks, Outlook 365, Calendly, and ICS Feeds."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import re
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context
from psycopg.types.json import Jsonb

from app.adapters import get_connection_raw, record_integration_event, safe_http_request
from app.crypto_vault import decrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.utils import utc_now

PROVIDER_COLORS = {
    "google_calendar": "#4285f4",
    "clickup": "#7b68ee",
    "outlook_365": "#0078d4",
    "calendly": "#006bff",
    "apple_ical": "#94a3b8",
    "notion": "#e2e8f0",
    "custom_ics": "#38bdf8",
}


def _ics_unescape(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_dt(raw_val: str, params_str: str) -> tuple[datetime | None, bool]:
    val = (raw_val or "").strip()
    if not val:
        return None, False
    is_date_only = "VALUE=DATE" in params_str.upper() or (len(val) == 8 and val.isdigit())
    if is_date_only:
        try:
            d = date.fromisoformat(f"{val[:4]}-{val[4:6]}-{val[6:8]}")
            return datetime.combine(d, time(9, 0), tzinfo=timezone.utc), True
        except ValueError:
            return None, True

    tz = timezone.utc
    m_tz = re.search(r"TZID=([^:;]+)", params_str, re.IGNORECASE)
    if m_tz:
        try:
            tz = ZoneInfo(m_tz.group(1).strip())
        except Exception:
            tz = timezone.utc

    if val.endswith("Z"):
        tz = timezone.utc
        val = val[:-1]
    clean = re.sub(r"[^0-9T]", "", val)
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M", "%Y%m%d"):
        try:
            dt = datetime.strptime(clean, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(timezone.utc), False
        except ValueError:
            continue
    return None, False


def parse_ics_events(ics_text: str) -> list[dict[str, Any]]:
    """Parse RFC 5545 VCALENDAR/VEVENT text into normalized UTC event dicts (zero external dependencies)."""
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text or "")
    events: list[dict[str, Any]] = []
    cur_ev: dict[str, Any] | None = None

    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if line == "BEGIN:VEVENT":
            cur_ev = {}
            continue
        if line == "END:VEVENT":
            if cur_ev and cur_ev.get("title") and cur_ev.get("start_at"):
                if not cur_ev.get("end_at"):
                    cur_ev["end_at"] = cur_ev["start_at"] + (timedelta(hours=8) if cur_ev.get("all_day") else timedelta(hours=1))
                if not cur_ev.get("external_uid"):
                    cur_ev["external_uid"] = f"ics-{cur_ev['title'][:24]}-{cur_ev['start_at'].isoformat()}"
                events.append(cur_ev)
            cur_ev = None
            continue
        if cur_ev is None or ":" not in line:
            continue

        key_part, val_part = line.split(":", 1)
        if ";" in key_part:
            prop, params = key_part.split(";", 1)
        else:
            prop, params = key_part, ""
        prop = prop.upper().strip()

        if prop == "UID":
            cur_ev["external_uid"] = val_part.strip()[:180]
        elif prop == "SUMMARY":
            cur_ev["title"] = _ics_unescape(val_part)[:240]
        elif prop == "LOCATION":
            cur_ev["location"] = _ics_unescape(val_part)[:240]
        elif prop == "DESCRIPTION":
            cur_ev["description"] = _ics_unescape(val_part)[:1000]
        elif prop == "URL":
            cur_ev["external_url"] = val_part.strip()[:500]
        elif prop == "STATUS":
            cur_ev["raw_status"] = val_part.strip().lower()[:40]
        elif prop == "DTSTART":
            dt, is_all = _parse_ics_dt(val_part, params)
            cur_ev["start_at"] = dt
            cur_ev["all_day"] = is_all
        elif prop == "DTEND":
            dt, _ = _parse_ics_dt(val_part, params)
            cur_ev["end_at"] = dt

    return events


def _upsert_external_events(provider: str, feed_id: int | None, items: list[dict[str, Any]], default_color: str) -> int:
    upserted = 0
    with db_cursor(commit=True) as cur:
        for ev in items:
            if not ev.get("start_at") or not ev.get("title"):
                continue
            cur.execute(
                """
                INSERT INTO external_calendar_events
                    (feed_id, provider, external_uid, title, start_at, end_at, all_day, location, description, external_url, color, raw_status, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (provider, external_uid) DO UPDATE SET
                    feed_id = COALESCE(EXCLUDED.feed_id, external_calendar_events.feed_id),
                    title = EXCLUDED.title,
                    start_at = EXCLUDED.start_at,
                    end_at = EXCLUDED.end_at,
                    all_day = EXCLUDED.all_day,
                    location = EXCLUDED.location,
                    description = EXCLUDED.description,
                    external_url = EXCLUDED.external_url,
                    color = EXCLUDED.color,
                    raw_status = EXCLUDED.raw_status,
                    updated_at = NOW()
                """,
                (
                    feed_id,
                    provider,
                    str(ev["external_uid"])[:180],
                    str(ev["title"])[:240],
                    ev["start_at"],
                    ev["end_at"],
                    bool(ev.get("all_day", False)),
                    str(ev.get("location") or "")[:240],
                    str(ev.get("description") or "")[:1000],
                    str(ev.get("external_url") or "")[:500],
                    default_color,
                    str(ev.get("raw_status") or "confirmed")[:40],
                ),
            )
            upserted += 1
    return upserted


def sync_external_ics_feed(feed_id: int, ics_override_text: str | None = None) -> dict[str, Any]:
    """Fetch an external Google/ClickUp/Calendly/Apple iCal HTTPS feed (SSRF-safe) and upsert events."""
    feed = query_one("SELECT * FROM calendar_external_feeds WHERE id = %s", (feed_id,))
    if not feed:
        return {"ok": False, "error": "External feed not found"}

    url = (feed.get("feed_url") or "").strip().replace("webcal://", "https://")
    try:
        if ics_override_text is not None:
            ics_text = ics_override_text
        else:
            code, raw = safe_http_request(url, method="GET", headers={"Accept": "text/calendar, text/plain"}, timeout=15)
            if code >= 400:
                raise RuntimeError(f"ICS feed returned HTTP {code}")
            ics_text = raw.decode("utf-8", errors="replace")

        parsed = parse_ics_events(ics_text)
        cnt = _upsert_external_events(feed["provider"], feed["id"], parsed, feed.get("color") or PROVIDER_COLORS.get(feed["provider"], "#38bdf8"))
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE calendar_external_feeds
                SET last_synced_at = NOW(), last_sync_status = 'ok', last_sync_message = %s, last_event_count = %s, updated_at = NOW()
                WHERE id = %s
                """,
                (f"Synced {cnt} events from {feed['provider']} feed.", cnt, feed_id),
            )
        record_integration_event(feed["provider"], "calendar.ics_sync", {"feed_id": feed_id, "count": cnt}, status="sent")
        return {"ok": True, "feed_id": feed_id, "synced": cnt, "provider": feed["provider"]}
    except Exception as exc:
        err = str(exc)[:240]
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE calendar_external_feeds
                SET last_synced_at = NOW(), last_sync_status = 'error', last_sync_message = %s, updated_at = NOW()
                WHERE id = %s
                """,
                (err, feed_id),
            )
        record_integration_event(feed["provider"], "calendar.ics_sync", {"feed_id": feed_id}, status="failed", error_message=err)
        return {"ok": False, "feed_id": feed_id, "error": err}


def _sandbox_or_testing(conn: dict[str, Any] | None) -> bool:
    testing = bool(has_app_context() and current_app.config.get("TESTING"))
    return testing or (bool(conn.get("sandbox_mode")) if conn else True)


def sync_google_calendar(actor_id: int | None = None) -> dict[str, Any]:
    """Pull upcoming events from Google Calendar API v3 (or explicit sandbox preview if unconfigured/sandbox)."""
    conn = get_connection_raw("google_calendar")
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable Google Calendar in Integrations Hub (or paste a Google iCal URL below)."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    cfg = conn.get("config_json") or {}
    cal_id = quote((cfg.get("calendar_id") or "primary").strip(), safe="")
    token = (sec.get("access_token") or "").strip()

    if not _sandbox_or_testing(conn) and token:
        now = utc_now()
        qs = urlencode({
            "singleEvents": "true",
            "orderBy": "startTime",
            "timeMin": (now - timedelta(days=14)).isoformat(),
            "timeMax": (now + timedelta(days=90)).isoformat(),
            "maxResults": 100,
        })
        code, raw = safe_http_request(
            f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events?{qs}",
            method="GET",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15,
        )
        if code >= 400:
            err = raw.decode("utf-8", "replace")[:240]
            record_integration_event("google_calendar", "calendar.pull", {"http_status": code}, status="failed", error_message=err)
            return {"ok": False, "status": "failed", "synced": 0, "error": f"Google Calendar API HTTP {code}"}

        data = json.loads(raw.decode("utf-8"))
        items: list[dict[str, Any]] = []
        for g_ev in data.get("items") or []:
            st_obj = g_ev.get("start") or {}
            en_obj = g_ev.get("end") or {}
            all_day = "date" in st_obj and "dateTime" not in st_obj
            raw_s = st_obj.get("dateTime") or st_obj.get("date")
            raw_e = en_obj.get("dateTime") or en_obj.get("date")
            if not raw_s:
                continue
            s_dt = datetime.fromisoformat(raw_s.replace("Z", "+00:00")) if "T" in raw_s else datetime.combine(date.fromisoformat(raw_s), time(9, 0), tzinfo=timezone.utc)
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=timezone.utc)
            if raw_e:
                e_dt = datetime.fromisoformat(raw_e.replace("Z", "+00:00")) if "T" in raw_e else datetime.combine(date.fromisoformat(raw_e), time(10, 0), tzinfo=timezone.utc)
                if e_dt.tzinfo is None:
                    e_dt = e_dt.replace(tzinfo=timezone.utc)
            else:
                e_dt = s_dt + timedelta(hours=1)
            items.append({
                "external_uid": g_ev.get("id") or f"gcal-{s_dt.isoformat()}",
                "title": g_ev.get("summary") or "Google Calendar Event",
                "start_at": s_dt.astimezone(timezone.utc),
                "end_at": e_dt.astimezone(timezone.utc),
                "all_day": all_day,
                "location": g_ev.get("location") or g_ev.get("hangoutLink") or "Google Calendar",
                "description": g_ev.get("description") or "",
                "external_url": g_ev.get("htmlLink") or "",
                "raw_status": g_ev.get("status") or "confirmed",
            })
        cnt = _upsert_external_events("google_calendar", None, items, PROVIDER_COLORS["google_calendar"])
        record_integration_event("google_calendar", "calendar.pull", {"synced": cnt, "simulated": False}, status="sent")
        return {"ok": True, "simulated": False, "synced": cnt, "provider": "google_calendar", "message": f"Synced {cnt} live events from Google Calendar."}

    # Explicit Sandbox Preview (no live OAuth token / sandbox_mode enabled)
    base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
    preview_items = [
        {
            "external_uid": "sz-gcal-sandbox-1",
            "title": "Google Cal: Creator Retainer Kickoff (Sandbox Preview)",
            "start_at": base.replace(hour=10),
            "end_at": base.replace(hour=11),
            "all_day": False,
            "location": "Google Meet",
            "description": "Synced via Google Calendar sandbox preview. Disable sandbox_mode + connect OAuth for live Google Workspace events.",
            "external_url": "https://calendar.google.com",
            "raw_status": "confirmed",
        }
    ]
    cnt = _upsert_external_events("google_calendar", None, preview_items, PROVIDER_COLORS["google_calendar"])
    record_integration_event("google_calendar", "calendar.pull", {"synced": cnt, "simulated": True}, status="simulated")
    return {"ok": True, "simulated": True, "synced": cnt, "provider": "google_calendar", "message": f"Synced {cnt} Google Calendar preview event (sandbox mode)."}


def sync_clickup_tasks(actor_id: int | None = None) -> dict[str, Any]:
    """Pull ClickUp workspace/list tasks with due dates into Master Calendar (live API v2 or explicit sandbox preview)."""
    conn = get_connection_raw("clickup")
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable ClickUp Tasks in Integrations Hub to sync sprint tasks."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    cfg = conn.get("config_json") or {}
    token = (sec.get("access_token") or "").strip()
    team_id = str(cfg.get("workspace_id") or "").strip()
    list_id = str(cfg.get("list_id") or "").strip()

    if not _sandbox_or_testing(conn) and token and (list_id or team_id):
        api_url = (
            f"https://api.clickup.com/api/v2/list/{quote(list_id, safe='')}/task?include_closed=false"
            if list_id
            else f"https://api.clickup.com/api/v2/team/{quote(team_id, safe='')}/task?include_closed=false"
        )
        code, raw = safe_http_request(
            api_url,
            method="GET",
            headers={"Authorization": token, "Accept": "application/json"},
            timeout=15,
        )
        if code >= 400:
            err = raw.decode("utf-8", "replace")[:240]
            record_integration_event("clickup", "tasks.pull", {"http_status": code}, status="failed", error_message=err)
            return {"ok": False, "status": "failed", "synced": 0, "error": f"ClickUp API HTTP {code}"}

        data = json.loads(raw.decode("utf-8"))
        items: list[dict[str, Any]] = []
        for task in data.get("tasks") or []:
            due_ms = task.get("due_date")
            start_ms = task.get("start_date")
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
                "external_url": task.get("url") or "https://app.clickup.com",
                "raw_status": str(st_obj.get("status") or "open"),
            })
        cnt = _upsert_external_events("clickup", None, items, PROVIDER_COLORS["clickup"])
        record_integration_event("clickup", "tasks.pull", {"synced": cnt, "simulated": False}, status="sent")
        return {"ok": True, "simulated": False, "synced": cnt, "provider": "clickup", "message": f"Synced {cnt} ClickUp tasks onto Calendar."}

    base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=2)
    preview_items = [
        {
            "external_uid": "sz-clickup-sandbox-1",
            "title": "ClickUp: Thumbnail + Retention Hook Sprint (Sandbox Preview)",
            "start_at": base.replace(hour=9),
            "end_at": base.replace(hour=12),
            "all_day": False,
            "location": "ClickUp Production List",
            "description": "Synced via ClickUp sandbox preview. Provide OAuth token + workspace/list ID in live mode for ClickUp v2 tasks.",
            "external_url": "https://app.clickup.com",
            "raw_status": "in progress",
        }
    ]
    cnt = _upsert_external_events("clickup", None, preview_items, PROVIDER_COLORS["clickup"])
    record_integration_event("clickup", "tasks.pull", {"synced": cnt, "simulated": True}, status="simulated")
    return {"ok": True, "simulated": True, "synced": cnt, "provider": "clickup", "message": f"Synced {cnt} ClickUp task preview (sandbox mode)."}


def sync_outlook_calendar(actor_id: int | None = None) -> dict[str, Any]:
    """Pull Outlook / Microsoft 365 calendar events via Graph API (or explicit sandbox preview)."""
    conn = get_connection_raw("outlook_365")
    if not conn or not conn.get("is_enabled"):
        return {"ok": False, "status": "disabled", "synced": 0, "message": "Enable Outlook / Microsoft 365 in Integrations Hub."}

    sec = decrypt_credentials(conn.get("credentials_encrypted") or "")
    token = (sec.get("access_token") or "").strip()
    if not _sandbox_or_testing(conn) and token:
        now = utc_now()
        qs = urlencode({"startDateTime": (now - timedelta(days=7)).isoformat(), "endDateTime": (now + timedelta(days=60)).isoformat(), "$top": 50})
        code, raw = safe_http_request(
            f"https://graph.microsoft.com/v1.0/me/calendarview?{qs}",
            method="GET",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15,
        )
        if code >= 400:
            return {"ok": False, "status": "failed", "synced": 0, "error": f"Microsoft Graph HTTP {code}"}
        data = json.loads(raw.decode("utf-8"))
        items: list[dict[str, Any]] = []
        for ev in data.get("value") or []:
            s_raw = (ev.get("start") or {}).get("dateTime")
            e_raw = (ev.get("end") or {}).get("dateTime")
            if not s_raw:
                continue
            s_dt = datetime.fromisoformat(s_raw.replace("Z", "+00:00"))
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=timezone.utc)
            e_dt = datetime.fromisoformat((e_raw or s_raw).replace("Z", "+00:00"))
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=timezone.utc)
            items.append({
                "external_uid": ev.get("id") or f"ms-{s_dt.isoformat()}",
                "title": f"Outlook: {ev.get('subject') or 'Meeting'}",
                "start_at": s_dt.astimezone(timezone.utc),
                "end_at": e_dt.astimezone(timezone.utc),
                "all_day": bool(ev.get("isAllDay", False)),
                "location": ((ev.get("location") or {}).get("displayName") or "Teams"),
                "description": (ev.get("bodyPreview") or "")[:400],
                "external_url": ev.get("webLink") or "",
                "raw_status": "confirmed",
            })
        cnt = _upsert_external_events("outlook_365", None, items, PROVIDER_COLORS["outlook_365"])
        record_integration_event("outlook_365", "calendar.pull", {"synced": cnt, "simulated": False}, status="sent")
        return {"ok": True, "simulated": False, "synced": cnt, "provider": "outlook_365", "message": f"Synced {cnt} Outlook 365 events."}

    base = utc_now().replace(minute=0, second=0, microsecond=0) + timedelta(days=3)
    cnt = _upsert_external_events(
        "outlook_365",
        None,
        [{
            "external_uid": "sz-outlook-sandbox-1",
            "title": "Outlook: Sponsor Review Call (Sandbox Preview)",
            "start_at": base.replace(hour=14),
            "end_at": base.replace(hour=15),
            "all_day": False,
            "location": "Microsoft Teams",
            "description": "Outlook 365 sandbox preview event.",
            "external_url": "https://outlook.office.com/calendar",
            "raw_status": "confirmed",
        }],
        PROVIDER_COLORS["outlook_365"],
    )
    record_integration_event("outlook_365", "calendar.pull", {"synced": cnt, "simulated": True}, status="simulated")
    return {"ok": True, "simulated": True, "synced": cnt, "provider": "outlook_365", "message": f"Synced {cnt} Outlook 365 preview event (sandbox mode)."}


def push_studio_event_to_provider(event_id: int, provider: str) -> dict[str, Any]:
    """Two-way push: export a StoryZenic Studio Calendar event to Google Calendar or ClickUp Task."""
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
    cfg = conn.get("config_json") or {}
    refs = dict(ev.get("external_refs_json") or {})

    if provider == "google_calendar":
        token = (sec.get("access_token") or "").strip()
        cal_id = quote((cfg.get("calendar_id") or "primary").strip(), safe="")
        if not _sandbox_or_testing(conn) and token:
            payload = {
                "summary": ev["title"],
                "location": ev.get("location_or_link") or "StoryZenic Studio",
                "description": ev.get("notes") or "",
                "start": {"dateTime": ev["start_at"].astimezone(timezone.utc).isoformat()},
                "end": {"dateTime": ev["end_at"].astimezone(timezone.utc).isoformat()},
            }
            code, raw = safe_http_request(
                f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
                method="POST",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                timeout=12,
            )
            if code >= 400:
                return {"ok": False, "error": f"Google Calendar push HTTP {code}"}
            remote = json.loads(raw.decode("utf-8"))
            refs["google_calendar_id"] = remote.get("id", "")
            refs["google_calendar_url"] = remote.get("htmlLink", "")
            simulated = False
        else:
            refs["google_calendar_id"] = f"sz-sim-gcal-{ev['id']}"
            simulated = True
    else:
        token = (sec.get("access_token") or "").strip()
        list_id = str(cfg.get("list_id") or "").strip()
        if not _sandbox_or_testing(conn) and token and list_id:
            payload = {
                "name": ev["title"],
                "description": f"{ev.get('notes') or ''}\nLocation: {ev.get('location_or_link') or 'Studio'}".strip(),
                "start_date": int(ev["start_at"].timestamp() * 1000),
                "due_date": int(ev["end_at"].timestamp() * 1000),
            }
            code, raw = safe_http_request(
                f"https://api.clickup.com/api/v2/list/{quote(list_id, safe='')}/task",
                method="POST",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": token, "Content-Type": "application/json"},
                timeout=12,
            )
            if code >= 400:
                return {"ok": False, "error": f"ClickUp push HTTP {code}"}
            remote = json.loads(raw.decode("utf-8"))
            refs["clickup_task_id"] = remote.get("id", "")
            refs["clickup_task_url"] = remote.get("url", "")
            simulated = False
        else:
            refs["clickup_task_id"] = f"sz-sim-cu-{ev['id']}"
            simulated = True

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE calendar_events SET external_refs_json = %s, updated_at = NOW() WHERE id = %s", (Jsonb(refs), event_id))
    record_integration_event(provider, "calendar.push_event", {"event_id": event_id, "simulated": simulated}, status="simulated" if simulated else "sent")
    return {"ok": True, "provider": provider, "simulated": simulated, "external_refs": refs}
