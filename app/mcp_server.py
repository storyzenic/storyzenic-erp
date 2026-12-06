"""Native StoryZenic ERP MCP Server (JSON-RPC 2.0 over /api/v1/mcp) with Token + RBAC + Rate Limit + Audit."""
from __future__ import annotations

import hashlib
import json as _json
import os
import secrets
from typing import Any, Callable

from flask import Blueprint, current_app, jsonify, request
from psycopg.types.json import Jsonb

from app.analytics_service import compute_bi_analytics
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission
from app.services.ledger import compute_trial_balance
from app.utils import d2, is_valid_external_link, today_dhaka, utc_now

mcp_bp = Blueprint("mcp_api", __name__)


def hash_mcp_token(raw_token: str) -> str:
    return hashlib.sha256(f"sz-mcp:{raw_token}".encode("utf-8")).hexdigest()


def generate_mcp_token() -> tuple[str, str, str]:
    raw = "szmcp_" + secrets.token_urlsafe(24)
    return raw, raw[:12], hash_mcp_token(raw)


MCP_TOOLS: dict[str, dict[str, Any]] = {
    "list_leads": {
        "description": "List active CRM leads visible to the authenticated token user.",
        "module": "crm",
        "action": "view",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 25}}},
    },
    "get_production_board": {
        "description": "Fetch active deliverables across the 7 production pipeline stages.",
        "module": "production",
        "action": "view",
        "inputSchema": {"type": "object", "properties": {"stage": {"type": "string"}}},
    },
    "get_sla_risks": {
        "description": "Return deliverables currently flagged at_risk or overdue.",
        "module": "production",
        "action": "view",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "get_trial_balance": {
        "description": "Return the live double-entry Trial Balance summary (BDT).",
        "module": "accounting",
        "action": "view",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "create_lead_draft": {
        "description": "Create an idempotent CRM lead draft from an external AI agent.",
        "module": "crm",
        "action": "create",
        "inputSchema": {
            "type": "object",
            "required": ["lead_name"],
            "properties": {
                "lead_name": {"type": "string"},
                "brand_name": {"type": "string"},
                "contact_email": {"type": "string"},
                "estimated_budget": {"type": "number"},
                "currency": {"type": "string", "default": "USD"},
                "idempotency_key": {"type": "string"},
            },
        },
    },
    "update_website_content": {
        "description": "Stage Website Studio draft updates (hero headline, subheadline, announcement banner) for human publish review.",
        "module": "website",
        "action": "edit",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hero_headline": {"type": "string"},
                "hero_subheadline": {"type": "string"},
                "announcement_banner": {"type": "string"},
                "note": {"type": "string"},
            },
        },
    },
    "attach_deliverable_link": {
        "description": "Attach a Drive, Dropbox, Frame.io, or Vimeo asset link to a deliverable (links-only policy).",
        "module": "production",
        "action": "edit",
        "inputSchema": {
            "type": "object",
            "required": ["deliverable_id", "link_kind", "url"],
            "properties": {
                "deliverable_id": {"type": "integer"},
                "link_kind": {"type": "string", "enum": ["raw_footage", "working_project", "review_v", "final_delivery"]},
                "version_label": {"type": "string"},
                "url": {"type": "string"},
                "access_note": {"type": "string"},
            },
        },
    },
    "get_client_style_memory": {
        "description": "Retrieve all active client editing style memory rules (hooks, pacing, fonts, color, audio).",
        "module": "clients",
        "action": "view",
        "inputSchema": {"type": "object", "required": ["client_id"], "properties": {"client_id": {"type": "integer"}}},
    },
    "append_client_style_memory": {
        "description": "Store a new client style memory rule learned from client feedback or Slack notes.",
        "module": "clients",
        "action": "edit",
        "inputSchema": {
            "type": "object",
            "required": ["client_id", "category", "rule_title", "content"],
            "properties": {
                "client_id": {"type": "integer"},
                "category": {"type": "string"},
                "rule_title": {"type": "string"},
                "content": {"type": "string"},
            },
        },
    },
    "get_editor_availability": {
        "description": "Return active Production editors with weekly capacity, allocated hours, attendance, and hardware bookings.",
        "module": "production",
        "action": "view",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "advance_deliverable_stage": {
        "description": "Transition a deliverable to another pipeline stage with SLA Client-Wait pause and revision overage checks.",
        "module": "production",
        "action": "edit",
        "inputSchema": {
            "type": "object",
            "required": ["deliverable_id", "to_stage"],
            "properties": {
                "deliverable_id": {"type": "integer"},
                "to_stage": {"type": "string"},
                "note": {"type": "string"},
            },
        },
    },
    "log_review_comment": {
        "description": "Pin a timecoded (MM:SS) review comment onto a deliverable.",
        "module": "production",
        "action": "edit",
        "inputSchema": {
            "type": "object",
            "required": ["deliverable_id", "body"],
            "properties": {
                "deliverable_id": {"type": "integer"},
                "timecode": {"type": "string"},
                "category": {"type": "string"},
                "body": {"type": "string"},
            },
        },
    },
    "get_analytics_summary": {
        "description": "Return executive BI KPIs, retainer burn health, and profitability summary.",
        "module": "bi",
        "action": "view",
        "inputSchema": {
            "type": "object",
            "properties": {"date_range": {"type": "string"}, "currency": {"type": "string"}},
        },
    },
    "list_calendar_events": {
        "description": "List unified role-scoped calendar events (studio events, SLA deadlines, gear bookings, holidays).",
        "module": "calendar",
        "action": "view",
        "inputSchema": {
            "type": "object",
            "properties": {"days_ahead": {"type": "integer", "default": 14}},
        },
    },
    "create_calendar_event": {
        "description": "Create a custom studio event (shoot, discovery call, internal review, reminder) on Master Calendar.",
        "module": "calendar",
        "action": "create",
        "inputSchema": {
            "type": "object",
            "required": ["title", "start_at"],
            "properties": {
                "title": {"type": "string"},
                "category": {"type": "string"},
                "start_at": {"type": "string"},
                "end_at": {"type": "string"},
                "location_or_link": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
}


def _authenticate_mcp_token() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None, None
    raw_token = auth[7:].strip()
    if not raw_token:
        return None, None
    tok = query_one(
        """
        SELECT t.*, u.email, u.full_name, u.status AS user_status, u.designation_id, u.client_id,
               d.code AS designation_code, d.name AS designation_name
        FROM mcp_tokens t
        JOIN users u ON u.id = t.user_id
        JOIN designations d ON d.id = u.designation_id
        WHERE t.token_hash = %s AND t.is_active = TRUE AND u.status = 'active'
          AND (t.expires_at IS NULL OR t.expires_at > (NOW() AT TIME ZONE 'UTC'))
        """,
        (hash_mcp_token(raw_token),),
    )
    if not tok:
        return None, None
    user = {
        "id": tok["user_id"],
        "email": tok["email"],
        "full_name": tok["full_name"],
        "designation_id": tok["designation_id"],
        "designation_code": tok["designation_code"],
        "designation_name": tok["designation_name"],
        "client_id": tok.get("client_id"),
    }
    return tok, user


def _check_and_record_mcp_rate_limit(token_id: int) -> bool:
    """Enforce per-token sliding 60-second rate limit; returns True if allowed, False if exceeded."""
    limit = int(current_app.config.get("MCP_RATE_LIMIT_PER_MIN") or os.environ.get("MCP_RATE_LIMIT_PER_MIN", "60") or 60)
    if limit <= 0:
        return True
    rl_key = f"mcp|{token_id}"
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - INTERVAL '60 seconds'",
            (rl_key,),
        )
        cnt = int(cur.fetchone()["c"] or 0)
        if cnt >= limit:
            return False
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (rl_key,))
    return True


def _tool_list_leads(args: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    limit = min(100, max(1, int(args.get("limit", 25))))
    rows = query_all(
        "SELECT id, lead_name, brand_name, contact_email, estimated_budget, currency, stage FROM leads ORDER BY id DESC LIMIT %s",
        (limit,),
    )
    return {"leads": [dict(r) for r in rows]}


def _tool_get_production_board(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    stage = (args.get("stage") or "").strip()
    editor_clause = ""
    params: list[Any] = []
    if user.get("designation_code") == "editor":
        emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
        editor_clause = "d.assigned_editor_id = %s"
        params.append(emp["id"] if emp else -1)
    if stage:
        cond = f"d.stage = %s AND {editor_clause}" if editor_clause else "d.stage = %s"
        rows = query_all(
            f"SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name AS client_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE {cond} ORDER BY d.due_at ASC",
            tuple([stage] + params),
        )
    else:
        cond = f"WHERE {editor_clause}" if editor_clause else ""
        rows = query_all(
            f"SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name AS client_name FROM deliverables d JOIN clients c ON c.id = d.client_id {cond} ORDER BY d.due_at ASC LIMIT 50",
            tuple(params),
        )
    return {"deliverables": [dict(r) for r in rows]}


def _tool_get_sla_risks(_args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    if user.get("designation_code") == "editor":
        emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
        rows = query_all(
            "SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name AS client_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE d.sla_status IN ('at_risk', 'overdue') AND d.stage <> 'final_delivery' AND d.assigned_editor_id = %s ORDER BY d.due_at ASC",
            (emp["id"] if emp else -1,),
        )
    else:
        rows = query_all(
            "SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, c.company_name AS client_name FROM deliverables d JOIN clients c ON c.id = d.client_id WHERE d.sla_status IN ('at_risk', 'overdue') AND d.stage <> 'final_delivery' ORDER BY d.due_at ASC"
        )
    return {"at_risk_count": len(rows), "items": [dict(r) for r in rows]}


def _tool_get_trial_balance(_args: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    tb = compute_trial_balance()
    return {
        "total_debit": tb["total_debit"],
        "total_credit": tb["total_credit"],
        "difference": tb["difference"],
        "account_count": len(tb["accounts"]),
    }


def _tool_create_lead_draft(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    lead_name = (args.get("lead_name") or "").strip()
    if not lead_name:
        raise ValueError("lead_name is required")
    idem = (args.get("idempotency_key") or "").strip() or None
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads (lead_name, brand_name, contact_email, source, estimated_budget, currency, stage, owner_id, idempotency_key)
            VALUES (%s, %s, %s, 'mcp_agent', %s, %s, 'new', %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, lead_name, brand_name, stage
            """,
            (
                lead_name,
                (args.get("brand_name") or "").strip(),
                (args.get("contact_email") or "").strip(),
                d2(args.get("estimated_budget", 0)),
                args.get("currency", "USD"),
                user["id"],
                idem,
            ),
        )
        created = cur.fetchone()
    if created:
        return {"created": True, "lead": dict(created)}
    existing = query_one("SELECT id, lead_name, brand_name, stage FROM leads WHERE idempotency_key = %s", (idem,))
    return {"created": False, "deduplicated": True, "lead": dict(existing) if existing else None}


def _tool_update_website_content(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Route MCP website edits into draft_state_json + draft revision instead of overwriting live site."""
    updates: dict[str, str] = {}
    for col in ("hero_headline", "hero_subheadline", "announcement_banner"):
        if col in args and args[col] is not None:
            updates[col] = str(args[col]).strip()
    if not updates:
        raise ValueError("Provide hero_headline, hero_subheadline, or announcement_banner")

    now = utc_now()
    note = (args.get("note") or "Staged via MCP Agent").strip()[:200]
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT draft_state_json FROM website_settings WHERE id = 1 FOR UPDATE")
        row = cur.fetchone()
        existing_draft = dict((row or {}).get("draft_state_json") or {})
        merged_draft = {**existing_draft, **updates}
        cur.execute(
            "UPDATE website_settings SET draft_state_json = %s, updated_by = %s, updated_at = %s WHERE id = 1",
            (Jsonb(merged_draft), user["id"], now),
        )
        cur.execute("SELECT COALESCE(MAX(version_number), 0) AS m FROM website_revisions")
        next_ver = int(cur.fetchone()["m"]) + 1
        cur.execute(
            "INSERT INTO website_revisions (version_number, note, snapshot_json, status, created_by) VALUES (%s, %s, %s, 'draft', %s)",
            (next_ver, note, Jsonb(merged_draft), user["id"]),
        )
    return {"draft_updated": True, "requires_publish": True, "version_number": next_ver, "draft": merged_draft}


def _tool_attach_deliverable_link(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from app.blueprints.production import can_access_deliverable

    did = int(args.get("deliverable_id") or 0)
    kind = (args.get("link_kind") or "review_v").strip()
    url = (args.get("url") or "").strip()
    if not did or not is_valid_external_link(url) or kind not in ("raw_footage", "working_project", "review_v", "final_delivery"):
        raise ValueError("Valid deliverable_id, link_kind, and http/https url required")
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (did,))
    if not deliv:
        raise ValueError("Deliverable not found")
    if not can_access_deliverable(user, deliv):
        raise PermissionError("Forbidden: deliverable is not assigned to you")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (did, kind, (args.get("version_label") or "v1").strip(), url, (args.get("access_note") or "Added via MCP").strip(), user["id"]),
        )
        lk = cur.fetchone()
    return {"attached": True, "link": dict(lk)}


def _tool_get_client_style_memory(args: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    cid = int(args.get("client_id") or 0)
    rows = query_all(
        "SELECT id, category, rule_title, content, source, updated_at FROM client_style_memory WHERE client_id = %s AND is_active = TRUE ORDER BY id DESC",
        (cid,),
    )
    return {"client_id": cid, "rules": [dict(r) for r in rows]}


def _tool_append_client_style_memory(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    cid = int(args.get("client_id") or 0)
    title = (args.get("rule_title") or "").strip()
    content = (args.get("content") or "").strip()
    cat = (args.get("category") or "editing").strip().lower()
    if cat not in ("hook", "pacing", "fonts", "color", "audio", "brand_do_dont", "editing"):
        cat = "editing"
    if not cid or not title or not content:
        raise ValueError("client_id, rule_title, and content required")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO client_style_memory (client_id, category, rule_title, content, source, created_by) VALUES (%s, %s, %s, %s, 'mcp', %s) RETURNING *",
            (cid, cat, title, content, user["id"]),
        )
        rule = cur.fetchone()
    return {"saved": True, "rule": dict(rule)}


def _tool_get_editor_availability(_args: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    rows = query_all(
        """
        SELECT e.id, e.full_name, e.weekly_capacity_hours, e.skill_tags,
               COALESCE((SELECT SUM(d.estimated_hours) FROM deliverables d WHERE d.assigned_editor_id = e.id AND d.stage <> 'final_delivery'), 0) AS allocated_hours,
               COALESCE((SELECT ad.status FROM attendance_days ad WHERE ad.employee_id = e.id AND ad.work_date = %s LIMIT 1), 'unmarked') AS today_attendance
        FROM employees e
        WHERE e.status = 'active' AND e.department = 'Production'
        ORDER BY e.full_name
        """,
        (today_dhaka(),),
    )
    return {"editors": [dict(r) for r in rows]}


def _tool_advance_deliverable_stage(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from app.blueprints.production import execute_stage_transition

    did = int(args.get("deliverable_id") or 0)
    to_stage = (args.get("to_stage") or "").strip()
    payload, code = execute_stage_transition(did, to_stage, user["id"], note=(args.get("note") or "Advanced via MCP").strip())
    if code == 403:
        raise PermissionError(payload.get("error") or "Forbidden")
    if code >= 400:
        raise ValueError(payload.get("error") or "Stage transition blocked")
    return payload


def _tool_log_review_comment(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from app.blueprints.production import can_access_deliverable, parse_timecode_sec

    did = int(args.get("deliverable_id") or 0)
    body = (args.get("body") or "").strip()
    if not did or not body:
        raise ValueError("deliverable_id and body required")
    deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (did,))
    if not deliv:
        raise ValueError("Deliverable not found")
    if not can_access_deliverable(user, deliv):
        raise PermissionError("Forbidden: deliverable is not assigned to you")
    tc_sec, tc_lbl = parse_timecode_sec(args.get("timecode") or "00:00")
    cat = (args.get("category") or "cut").strip().lower()
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO review_comments (deliverable_id, timecode_sec, timecode_label, author_type, author_id, author_name, body, category) VALUES (%s, %s, %s, 'internal', %s, %s, %s, %s) RETURNING *",
            (did, tc_sec, tc_lbl, user["id"], user["full_name"], body, cat),
        )
        c = cur.fetchone()
    return {"logged": True, "comment": dict(c)}


def _tool_get_analytics_summary(args: dict[str, Any], _user: dict[str, Any]) -> dict[str, Any]:
    return compute_bi_analytics(date_range=str(args.get("date_range") or "90d"), currency=str(args.get("currency") or "BDT"))


def _tool_list_calendar_events(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from datetime import timedelta
    from app.blueprints.calendar_mod import collect_unified_events

    now = utc_now()
    days = min(90, max(1, int(args.get("days_ahead") or 14)))
    events = collect_unified_events(user, now - timedelta(days=1), now + timedelta(days=days))
    return {"events": events, "count": len(events)}


def _tool_create_calendar_event(args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    from datetime import timedelta
    from app.blueprints.calendar_mod import CATEGORIES, _parse_dt

    title = (args.get("title") or "").strip()
    if not title:
        raise ValueError("title is required")
    now = utc_now()
    start_dt = _parse_dt(args.get("start_at"), now)
    end_dt = _parse_dt(args.get("end_at"), start_dt + timedelta(hours=1))
    cat = (args.get("category") or "studio_event").strip()
    if cat not in {c[0] for c in CATEGORIES}:
        cat = "studio_event"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO calendar_events (title, category, start_at, end_at, location_or_link, notes, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (title, cat, start_dt, end_dt, (args.get("location_or_link") or "").strip(), (args.get("notes") or "").strip(), user["id"]),
        )
        ev = cur.fetchone()
    return {"created": True, "event": dict(ev)}


_MCP_HANDLERS: dict[str, Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = {
    "list_leads": _tool_list_leads,
    "get_production_board": _tool_get_production_board,
    "get_sla_risks": _tool_get_sla_risks,
    "get_trial_balance": _tool_get_trial_balance,
    "create_lead_draft": _tool_create_lead_draft,
    "update_website_content": _tool_update_website_content,
    "attach_deliverable_link": _tool_attach_deliverable_link,
    "get_client_style_memory": _tool_get_client_style_memory,
    "append_client_style_memory": _tool_append_client_style_memory,
    "get_editor_availability": _tool_get_editor_availability,
    "advance_deliverable_stage": _tool_advance_deliverable_stage,
    "log_review_comment": _tool_log_review_comment,
    "get_analytics_summary": _tool_get_analytics_summary,
    "list_calendar_events": _tool_list_calendar_events,
    "create_calendar_event": _tool_create_calendar_event,
}


def _run_mcp_tool(tool_name: str, args: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    handler = _MCP_HANDLERS.get(tool_name)
    if not handler:
        raise KeyError(f"Unknown tool: {tool_name}")
    return handler(args, user)


@mcp_bp.route("/api/v1/mcp", methods=["POST"])
def mcp_endpoint():
    tok, user = _authenticate_mcp_token()
    payload = request.get_json(silent=True) or {}
    rpc_id = payload.get("id")
    if not tok or not user:
        return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32001, "message": "Unauthorized or invalid MCP Bearer token"}}), 401

    if not _check_and_record_mcp_rate_limit(tok["id"]):
        resp = jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32029, "message": "MCP token rate limit exceeded"}})
        resp.status_code = 429
        resp.headers["Retry-After"] = "60"
        return resp

    method = payload.get("method", "")
    params = payload.get("params") or {}

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE mcp_tokens SET last_used_at = %s WHERE id = %s", (utc_now(), tok["id"]))

    if method == "notifications/initialized" or (rpc_id is None and str(method).startswith("notifications/")):
        return ("", 204)

    if method == "initialize":
        return jsonify({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "storyzenic-erp-mcp", "version": "1.0.0"},
                "capabilities": {"tools": {}},
                "actor": {"email": user["email"], "role": user["designation_code"]},
            },
        })

    allowed_list = set(tok.get("allowed_tools") or [])

    if method == "tools/list":
        visible = []
        for name, spec in MCP_TOOLS.items():
            if name not in allowed_list:
                continue
            if has_permission(user, spec["module"], spec["action"]):
                visible.append({"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]})
        return jsonify({"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": visible}})

    if method == "tools/call":
        tname = (params.get("name") or "").strip()
        args = params.get("arguments") or {}
        spec = MCP_TOOLS.get(tname)
        if not spec:
            return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}), 404
        if tname not in allowed_list:
            return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32003, "message": f"Token scope excludes tool '{tname}'"}}), 403
        if not has_permission(user, spec["module"], spec["action"]):
            return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32003, "message": f"RBAC denied: {spec['module']}.{spec['action']}"}}), 403

        try:
            res = _run_mcp_tool(tname, args, user)
            log_audit(
                "mcp_tool_call",
                "mcp_token",
                tok["id"],
                new_data={"tool": tname, "token_prefix": tok["token_prefix"], "args_keys": sorted(list(args.keys()))},
                actor_id=user["id"],
                source="mcp",
            )
            return jsonify({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": _json.dumps(res, default=str), "json": res}],
                    "structuredContent": res,
                },
            })
        except PermissionError as exc:
            return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32003, "message": str(exc)}}), 403
        except ValueError as exc:
            return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32602, "message": str(exc)}}), 400

    return jsonify({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Unsupported MCP method: {method}"}}), 404
