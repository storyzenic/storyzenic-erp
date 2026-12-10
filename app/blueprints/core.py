"""Core blueprint: Dashboard, Admin Panel, Access Rules, Approvals, Audit Log, Settings."""
from __future__ import annotations

import re
from datetime import timedelta

from flask import Blueprint, current_app, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.approvals import (
    APPROVAL_ENTITY_MODULE,
    DualControlViolation,
    create_approval_request,
    cancel_approval,
    decide_approval,
    list_pending_approvals,
)
from app.audit import log_audit
from app.auth import issue_enrolment_code, clear_login_throttle, recent_auth_ok, require_recent_auth, step_up_required_response
from app.db import db_cursor, query_all, query_one
from app.entity_access import can_access_entity
from app.safe_input import ValidationError, clean_text
from app.permissions import decide
from app.rbac import (
    editor_scope_employee_id,
    get_user_nav_items,
    has_permission,
    is_pipeline_admin_user,
    is_superadmin_user,
    require_login,
    require_module,
    require_superadmin,
)
from app.password_policy import validate_password
from app.settings_engine import (
    is_financial_system_setting,
    validate_system_setting,
    apply_system_setting,
)
from app.utils import get_json_object, today_dhaka, utc_now

core_bp = Blueprint("core", __name__)

DEFAULT_WIDGETS = [
    {"id": "quick_launcher", "label": "Quick Navigation & Actions", "enabled": True},
    {"id": "kpis", "label": "Studio KPI Telemetry", "enabled": True},
    {"id": "charts", "label": "Pipeline & Revenue Charts", "enabled": True},
    {"id": "activities_feed", "label": "Scheduled Activities & Chatter", "enabled": True},
    {"id": "ops_queues", "label": "Approvals, Attendance & Integrations", "enabled": True},
]


_DASHBOARD_WIDGET_IDS = {w["id"] for w in DEFAULT_WIDGETS}


def _sanitize_widgets(raw) -> list[dict] | None:
    """Return a clean widget list, or None when `raw` is not a usable layout."""
    if not isinstance(raw, list) or len(raw) > 20:
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for w in raw:
        if not isinstance(w, dict):
            return None
        wid = w.get("id")
        if not isinstance(wid, str) or wid not in _DASHBOARD_WIDGET_IDS or wid in seen:
            return None
        label = w.get("label")
        default_label = next(d["label"] for d in DEFAULT_WIDGETS if d["id"] == wid)
        out.append({
            "id": wid,
            "label": label.strip()[:80] if isinstance(label, str) and label.strip() else default_label,
            "enabled": bool(w.get("enabled", True)),
        })
        seen.add(wid)
    return out


def _sanitize_pinned(raw, nav_items: list[dict] | None = None) -> list[str] | None:
    if not isinstance(raw, list) or len(raw) > 40:
        return None
    if not all(isinstance(r, str) and r.startswith("/") and len(r) <= 120 for r in raw):
        return None
    if nav_items is not None:
        allowed = {n["route_path"] for n in nav_items}
        return [r for r in raw if r in allowed]
    return list(raw)


def _get_user_layout(user_id: int, nav_items: list[dict]) -> dict:
    try:
        row = query_one("SELECT widgets_json, pinned_routes_json FROM user_dashboard_layouts WHERE user_id = %s", (user_id,))
    except Exception:
        row = None
    widgets = _sanitize_widgets(row.get("widgets_json")) if row and row.get("widgets_json") else None
    if widgets is None:
        widgets = [dict(w) for w in DEFAULT_WIDGETS]
    known_ids = {w["id"] for w in widgets}
    for dw in DEFAULT_WIDGETS:
        if dw["id"] not in known_ids:
            widgets.append(dict(dw))
    pinned = _sanitize_pinned(row.get("pinned_routes_json")) if row and row.get("pinned_routes_json") else None
    if pinned is None:
        pinned = [n["route_path"] for n in nav_items[:6]]
    return {"widgets": widgets, "pinned_routes": pinned}


@core_bp.route("/")
def dashboard():
    req_host = (request.host or "").split(":")[0].lower().rstrip(".")
    if req_host in current_app.config.get("PUBLIC_SITE_HOSTS", ()):
        from app.blueprints.website import public_site
        return public_site()
    if not getattr(g, "current_user", None):
        from flask import redirect, url_for
        return redirect(url_for("auth.login", next=request.path))
    user = g.current_user
    nav_items = get_user_nav_items(user)
    layout = _get_user_layout(user["id"], nav_items)

    pending_approvals = []
    pending_count = 0
    if is_superadmin_user(user) or has_permission(user, "inbox", "approve") or has_permission(user, "admin", "approve"):
        pending_approvals = list_pending_approvals(user)[:6]
        row = query_one("SELECT COUNT(*) AS c FROM approvals WHERE status = 'pending'")
        pending_count = row["c"] if row else 0

    show_finance = has_permission(user, "accounting", "view") or has_permission(user, "bi", "view")
    show_crm = has_permission(user, "crm", "view")
    show_prod = has_permission(user, "production", "view")
    show_att = has_permission(user, "attendance", "view")

    mrr_bdt = 0.0
    mrr_usd = 0.0
    overdue_ar_bdt = 0.0
    overdue_inv_count = 0
    if show_finance:
        fx_row = query_one("SELECT rate_to_bdt FROM fx_rates WHERE currency = 'USD' ORDER BY effective_date DESC LIMIT 1")
        usd_rate = float(fx_row["rate_to_bdt"]) if fx_row else 120.0
        mrr_row = query_one(
            """
            SELECT COALESCE(SUM(cv.monthly_fee * COALESCE((SELECT rate_to_bdt FROM fx_rates f WHERE f.currency = cv.currency ORDER BY effective_date DESC LIMIT 1), 1)), 0) AS mrr_bdt
            FROM contracts c
            JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.status = 'active' AND cv.billing_type = 'retainer'
            """
        )
        mrr_bdt = float(mrr_row["mrr_bdt"] or 0) if mrr_row else 0.0
        mrr_usd = round(mrr_bdt / max(1.0, usd_rate), 2)
        ar_row = query_one(
            """
            SELECT COUNT(*) AS c,
                   COALESCE(SUM(GREATEST(
                       total_bdt_invoice_date
                       - COALESCE((
                           SELECT SUM(p.amount_received_fx * invoices.fx_rate_to_bdt)
                           FROM payments p WHERE p.invoice_id = invoices.id AND p.status = 'posted'
                       ), 0)
                       - COALESCE((
                           SELECT SUM(cn.amount_bdt)
                           FROM credit_notes cn WHERE cn.invoice_id = invoices.id AND cn.refund_channel = 'ar_credit'
                       ), 0),
                       0
                   )), 0) AS amt
            FROM invoices
            WHERE status IN ('sent', 'partial') AND due_date < (NOW() AT TIME ZONE 'Asia/Dhaka')::date
            """
        )
        overdue_inv_count = int(ar_row["c"] or 0) if ar_row else 0
        overdue_ar_bdt = float(ar_row["amt"] or 0) if ar_row else 0.0

    # Production pipeline counts and studio utilization are production.view only (not sent to other roles).
    stage_map: dict = {}
    utilization_pct = 0.0
    if show_prod:
        stage_rows = query_all("SELECT stage, COUNT(*) AS c FROM deliverables GROUP BY stage")
        stage_map = {r["stage"]: r["c"] for r in stage_rows}
        cap_row = query_one(
            """
            SELECT COALESCE(SUM(e.weekly_capacity_hours), 0) AS cap_hrs,
                   COALESCE((SELECT SUM(d.estimated_hours) FROM deliverables d WHERE d.stage <> 'final_delivery'), 0) AS alloc_hrs
            FROM employees e WHERE e.status = 'active' AND e.department = 'Production'
            """
        )
        cap_hrs = float(cap_row["cap_hrs"] or 0) if cap_row else 0.0
        alloc_hrs = float(cap_row["alloc_hrs"] or 0) if cap_row else 0.0
        utilization_pct = round(min(100.0, (alloc_hrs / cap_hrs * 100.0)) if cap_hrs > 0 else 0.0, 1)

    # Today's attendance telemetry
    att_today = {"present": 0, "late": 0, "remote": 0, "absent": 0}
    if show_att:
        att_rows = query_all("SELECT status, COUNT(*) AS c FROM attendance_days WHERE work_date = %s GROUP BY status", (today_dhaka(),))
        for ar in att_rows:
            st = ar["status"]
            if st == "present":
                att_today["present"] = ar["c"]
            elif st == "late":
                att_today["late"] = ar["c"]
            elif st in ("remote_pending",):
                att_today["remote"] = ar["c"]
            elif st == "absent":
                att_today["absent"] = ar["c"]

    # Integration health summary
    try:
        integ_health = query_all("SELECT provider, display_name, is_enabled, last_health_status FROM integration_connections WHERE is_enabled = TRUE ORDER BY id LIMIT 6")
    except Exception:
        integ_health = []

    # My Scheduled Activities & Live Cross-Module Chatter Feed
    try:
        raw_activities = query_all(
            """
            SELECT sa.* FROM scheduled_activities sa
            WHERE sa.status = 'open' AND (sa.assigned_to = %s OR sa.assigned_to IS NULL)
            ORDER BY sa.due_date ASC, sa.id DESC LIMIT 60
            """,
            (user["id"],),
        )
        raw_chatter = query_all(
            """
            SELECT cm.*, u.full_name AS author_name
            FROM chatter_messages cm
            LEFT JOIN users u ON u.id = cm.author_id
            ORDER BY cm.created_at DESC LIMIT 40
            """
        )
        # SZ-025 / R-A-19: dashboard chatter and activities obey module RBAC and row-level scope
        from app.blueprints.enterprise import _CHATTER_ENTITY_MODULE

        def _visible(row: dict) -> bool:
            mod = _CHATTER_ENTITY_MODULE.get(row.get("entity_type") or "")
            if mod is not None and not has_permission(user, mod, "view"):
                return False
            if row.get("entity_id") is None:
                return True
            return can_access_entity(user, row.get("entity_type") or "", row["entity_id"])

        my_activities = [a for a in raw_activities if _visible(a)][:8]
        chatter_feed = [cm for cm in raw_chatter if _visible(cm)][:8]
    except Exception:
        my_activities, chatter_feed = [], []

    # Chart series (BDT revenue by client + deliverables per stage)
    rev_series = query_all(
        """
        SELECT c.company_name, COALESCE(SUM(i.total_bdt_invoice_date), 0) AS total_bdt
        FROM clients c
        LEFT JOIN invoices i ON i.client_id = c.id AND i.status <> 'voided'
        GROUP BY c.id, c.company_name
        ORDER BY total_bdt DESC LIMIT 6
        """
    ) if show_finance else []

    editor_scope = editor_scope_employee_id(user)
    if show_prod:
        if editor_scope is None:
            at_risk = (query_one("SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery'") or {}).get("c", 0)
        else:
            at_risk = (query_one("SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery' AND assigned_editor_id = %s", (editor_scope,)) or {}).get("c", 0)
        active_deliverables = (query_one("SELECT COUNT(*) AS c FROM deliverables WHERE stage <> 'final_delivery'") or {}).get("c", 0) if editor_scope is None else (
            query_one("SELECT COUNT(*) AS c FROM deliverables WHERE stage <> 'final_delivery' AND assigned_editor_id = %s", (editor_scope,)) or {}
        ).get("c", 0)
    else:
        at_risk = 0
        active_deliverables = 0
    kpis = {
        "active_leads": (query_one("SELECT COUNT(*) AS c FROM leads WHERE stage NOT IN ('won','lost')") or {}).get("c", 0) if show_crm else 0,
        "active_deliverables": active_deliverables,
        "at_risk_deliverables": at_risk,
        "pending_approvals": pending_count,
        "mrr_bdt": mrr_bdt,
        "mrr_usd": mrr_usd,
        "overdue_ar_bdt": overdue_ar_bdt,
        "overdue_inv_count": overdue_inv_count,
        "utilization_pct": utilization_pct,
    }
    def _count_if(module: str, sql: str) -> int:
        if not has_permission(user, module, "view"):
            return 0
        return (query_one(sql) or {}).get("c", 0)

    module_counts = {
        "crm": kpis["active_leads"],
        "production": kpis["active_deliverables"],
        "clients": _count_if("clients", "SELECT COUNT(*) AS c FROM contracts WHERE status = 'active'"),
        "accounting": _count_if("accounting", "SELECT COUNT(*) AS c FROM invoices WHERE status IN ('sent','partial')"),
        "admin": pending_count if has_permission(user, "admin", "view") else 0,
        "wiki": _count_if("wiki", "SELECT COUNT(*) AS c FROM wiki_pages"),
        "helpdesk": _count_if("helpdesk", "SELECT COUNT(*) AS c FROM support_tickets WHERE status <> 'closed'"),
        "assets": _count_if("assets", "SELECT COUNT(*) AS c FROM hardware_assets"),
    }
    upcoming_events = []
    if has_permission(user, "calendar", "view"):
        try:
            cal_own = decide(user, "calendar", "view").scope == "own"
            upcoming_events = query_all(
                """
                SELECT id, title, category, start_at FROM calendar_events
                WHERE start_at >= %s
                  AND (category <> 'personal_reminder' OR created_by = %s)
                  AND (NOT %s OR category <> 'payment_milestone')
                ORDER BY start_at ASC LIMIT 4
                """,
                (utc_now() - timedelta(hours=2), user["id"], cal_own),
            )
        except Exception:
            upcoming_events = []
    return render_template(
        "dashboard.html",
        nav_items=nav_items,
        layout=layout,
        kpis=kpis,
        show_finance=show_finance,
        show_crm=show_crm,
        show_prod=show_prod,
        att_today=att_today,
        pending_approvals=pending_approvals,
        integ_health=integ_health,
        my_activities=my_activities,
        chatter_feed=chatter_feed,
        stage_map=stage_map,
        rev_series=rev_series,
        module_counts=module_counts,
        upcoming_events=upcoming_events,
    )


@core_bp.route("/api/dashboard/layout", methods=["POST"])
@require_login
def api_save_dashboard_layout():
    data = get_json_object()
    widgets = data.get("widgets")
    pinned = data.get("pinned_routes")
    if widgets is None and pinned is None:
        return jsonify({"error": "Provide widgets or pinned_routes"}), 400
    if widgets is not None:
        widgets = _sanitize_widgets(widgets)
        if widgets is None:
            return jsonify({"error": "widgets must be a list of {id, label, enabled} for known widget ids"}), 400
    if pinned is not None:
        pinned = _sanitize_pinned(pinned, get_user_nav_items(g.current_user))
        if pinned is None:
            return jsonify({"error": "pinned_routes must be a list of route path strings"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT widgets_json, pinned_routes_json FROM user_dashboard_layouts WHERE user_id = %s", (g.current_user["id"],))
        existing = cur.fetchone()
        w_val = widgets if widgets is not None else ((existing["widgets_json"] if existing else None) or DEFAULT_WIDGETS)
        p_val = pinned if pinned is not None else ((existing["pinned_routes_json"] if existing else None) or [])
        cur.execute(
            """
            INSERT INTO user_dashboard_layouts (user_id, widgets_json, pinned_routes_json, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                widgets_json = EXCLUDED.widgets_json,
                pinned_routes_json = EXCLUDED.pinned_routes_json,
                updated_at = EXCLUDED.updated_at
            RETURNING widgets_json, pinned_routes_json
            """,
            (g.current_user["id"], Jsonb(w_val), Jsonb(p_val), utc_now()),
        )
        saved = cur.fetchone()
        log_audit("dashboard_layout_updated", "user_dashboard_layout", g.current_user["id"], new_data={"widgets": len(w_val)}, cur=cur)
    return jsonify({"ok": True, "layout": {"widgets": saved["widgets_json"], "pinned_routes": saved["pinned_routes_json"]}})


@core_bp.route("/api/command/search", methods=["GET"])
@require_login
def api_command_search():
    user = g.current_user
    raw_q = (request.args.get("q") or "").strip()
    prefix = ""
    q = raw_q
    if raw_q.startswith((">", "#", "@")):
        prefix = raw_q[0]
        q = raw_q[1:].strip()

    nav_items = get_user_nav_items(user)
    go_to = []
    for it in nav_items:
        title = it.get("module_title") or it.get("module_key")
        if not q or q.lower() in title.lower() or q.lower() in it.get("route_path", "").lower():
            go_to.append({"label": title, "meta": it.get("module_group") or "Page", "href": it["route_path"], "section": "Go to"})

    actions_pool = [
        ("New Task / Deliverable", "production", "create", "/production"),
        ("Start / Stop Timer", "time", "create", "/time"),
        ("My Inbox Triage", "inbox", "view", "/inbox"),
        ("Goals & OKRs", "goals", "view", "/goals"),
        ("Executive Overview", "overview", "view", "/overview"),
        ("Check In / Attendance", "attendance", "create", "/attendance"),
        ("People Directory", "people", "view", "/people"),
        ("CRM Organizations", "crm", "view", "/crm/organizations"),
        ("CRM People", "crm", "view", "/crm/people"),
        ("Sales Pipeline", "crm", "view", "/crm/pipeline"),
        ("Outreach Queue", "outreach", "view", "/outreach"),
        ("Outreach Unibox", "outreach", "view", "/outreach/inbox"),
        ("AI Command Center", "ai", "view", "/ai"),
        ("Role Builder", "settings", "manage_settings", "/settings/roles"),
        ("Settings Hub", "settings", "view", "/settings"),
        ("Approve Pending Queue", "admin", "approve", "/admin"),
    ]
    actions = [
        {"label": lbl, "meta": "Action", "href": href, "section": "Actions"}
        for lbl, mod, act, href in actions_pool
        if has_permission(user, mod, act) and (not q or q.lower() in lbl.lower())
    ]

    if len(q) < 2 and prefix not in ("@", ">"):
        sections = [
            {"title": "Go to", "items": go_to[:8]},
            {"title": "Actions", "items": actions[:6]},
        ]
        return jsonify({"results": [], "sections": [s for s in sections if s["items"]]})

    like = "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"
    results = []
    if prefix != ">" and has_permission(user, "people", "view"):
        pdec = decide(user, "people", "view")
        if pdec.scope == "all":
            p_rows = query_all(
                "SELECT id, full_name, department FROM employees WHERE (full_name ILIKE %s OR display_name ILIKE %s OR work_email ILIKE %s OR employee_code ILIKE %s) ORDER BY id DESC LIMIT 5",
                (like, like, like, like),
            )
        elif pdec.scope == "team":
            p_rows = query_all(
                "SELECT id, full_name, department FROM employees WHERE (full_name ILIKE %s OR display_name ILIKE %s OR work_email ILIKE %s OR employee_code ILIKE %s) AND (user_id = %s OR manager_employee_id = (SELECT id FROM employees WHERE user_id = %s)) ORDER BY id DESC LIMIT 5",
                (like, like, like, like, user["id"], user["id"]),
            )
        else:
            p_rows = query_all(
                "SELECT id, full_name, department FROM employees WHERE user_id = %s AND (full_name ILIKE %s OR display_name ILIKE %s OR work_email ILIKE %s OR employee_code ILIKE %s) LIMIT 5",
                (user["id"], like, like, like, like),
            )
        for r in p_rows:
            results.append({"label": f"Person: {r['full_name']}", "meta": r["department"] or "Team", "href": f"/people/{r['id']}", "section": "Records"})

    if prefix not in (">", "@") and len(q) >= 2:
        if has_permission(user, "crm", "view"):
            sees_pipeline = is_pipeline_admin_user(user)
            for r in query_all(
                "SELECT l.id, l.lead_name, l.brand_name, l.stage FROM leads l "
                "WHERE (l.lead_name ILIKE %s OR l.brand_name ILIKE %s) AND (%s OR l.owner_id = %s OR l.owner_id IS NULL) "
                "ORDER BY l.id DESC LIMIT 5",
                (like, like, sees_pipeline, user["id"]),
            ):
                results.append({"label": f"Lead: {r['brand_name'] or r['lead_name']}", "meta": r["stage"], "href": "/crm/pipeline", "section": "Records"})
            for r in query_all(
                "SELECT id, name, subscriber_tier, niche FROM organizations WHERE merged_into_id IS NULL AND (name ILIKE %s OR niche ILIKE %s OR COALESCE(primary_domain, '') ILIKE %s) ORDER BY id DESC LIMIT 5",
                (like, like, like),
            ):
                results.append({"label": f"Org: {r['name']}", "meta": r["niche"] or r["subscriber_tier"] or "Org", "href": f"/crm/organizations/{r['id']}", "section": "Records"})
            for r in query_all(
                "SELECT id, full_name, role_title FROM crm_people WHERE merged_into_id IS NULL AND (full_name ILIKE %s OR email ILIKE %s) ORDER BY id DESC LIMIT 5",
                (like, like),
            ):
                results.append({"label": f"Contact: {r['full_name']}", "meta": r["role_title"] or "CRM Person", "href": f"/crm/people/{r['id']}", "section": "Records"})
        if has_permission(user, "clients", "view"):
            for r in query_all("SELECT id, company_name FROM clients WHERE company_name ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
                results.append({"label": f"Client: {r['company_name']}", "meta": "Client", "href": "/clients", "section": "Records"})
        if has_permission(user, "production", "view"):
            scope_emp = editor_scope_employee_id(user)
            if scope_emp is not None:
                for r in query_all("SELECT id, title, stage FROM deliverables WHERE assigned_editor_id = %s AND title ILIKE %s ORDER BY id DESC LIMIT 5", (scope_emp, like)):
                    results.append({"label": f"Deliverable: {r['title']}", "meta": r["stage"], "href": "/production", "section": "Records"})
            else:
                for r in query_all("SELECT id, title, stage FROM deliverables WHERE title ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
                    results.append({"label": f"Deliverable: {r['title']}", "meta": r["stage"], "href": "/production", "section": "Records"})
        if has_permission(user, "accounting", "view"):
            for r in query_all("SELECT id, invoice_number, status FROM invoices WHERE invoice_number ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
                results.append({"label": f"Invoice: {r['invoice_number']}", "meta": r["status"], "href": "/accounting", "section": "Records"})
        if has_permission(user, "wiki", "view"):
            for r in query_all("SELECT slug, title FROM wiki_pages WHERE title ILIKE %s ORDER BY id DESC LIMIT 4", (like,)):
                results.append({"label": f"Wiki: {r['title']}", "meta": "SOP", "href": f"/wiki?page={r['slug']}", "section": "Records"})
        # Search across custom_field_values (filtered by module RBAC)
        cf_mod_map = {"lead": ("crm", "/crm"), "client": ("clients", "/clients"), "contract": ("clients", "/clients"), "project": ("production", "/production"), "deliverable": ("production", "/production"), "asset": ("assets", "/assets"), "ticket": ("helpdesk", "/helpdesk")}
        allowed_types = [et for et, (m, _) in cf_mod_map.items() if has_permission(user, m, "view")]
        if allowed_types:
            cf_scope = editor_scope_employee_id(user)
            cf_sql = (
                "SELECT entity_type, entity_id, field_key, value_text FROM custom_field_values "
                "WHERE entity_type = ANY(%s) AND value_text ILIKE %s"
            )
            cf_params: tuple = (allowed_types, like)
            if cf_scope is not None:
                cf_sql += (
                    " AND (entity_type NOT IN ('deliverable', 'project')"
                    " OR (entity_type = 'deliverable' AND entity_id IN (SELECT id FROM deliverables WHERE assigned_editor_id = %s))"
                    " OR (entity_type = 'project' AND entity_id IN (SELECT project_id FROM deliverables WHERE assigned_editor_id = %s)))"
                )
                cf_params = (allowed_types, like, cf_scope, cf_scope)
            cf_sql += (
                " AND (entity_type <> 'lead' OR %s OR entity_id IN (SELECT cfl.id FROM leads cfl WHERE cfl.owner_id = %s OR cfl.owner_id IS NULL))"
            )
            cf_params = (*cf_params, is_pipeline_admin_user(user), user["id"])
            for cf in query_all(cf_sql + " ORDER BY updated_at DESC LIMIT 5", cf_params):
                _, href = cf_mod_map[cf["entity_type"]]
                results.append({"label": f"{cf['entity_type'].title()} #{cf['entity_id']} ({cf['field_key']}): {cf['value_text'][:40]}", "meta": "Custom Field", "href": href, "section": "Records"})

    sections = []
    if prefix == ">":
        sections.append({"title": "Actions", "items": actions[:8]})
    elif prefix in ("#", "@"):
        if results:
            sections.append({"title": "Records", "items": results[:15]})
    else:
        if go_to:
            sections.append({"title": "Go to", "items": go_to[:6]})
        if results:
            sections.append({"title": "Records", "items": results[:10]})
        if actions:
            sections.append({"title": "Actions", "items": actions[:5]})
    return jsonify({"results": results[:15], "sections": sections})


@core_bp.route("/admin")
@require_module("admin", "view")
def admin_panel():
    user = g.current_user
    employees = []
    approvals = []
    designations = query_all("SELECT * FROM designations WHERE code <> 'client' ORDER BY id")
    people_dec = decide(user, "people", "view")
    can_unmask_bank = is_superadmin_user(user) or has_permission(user, "payroll", "view") or has_permission(user, "accounting", "view")
    if is_superadmin_user(user) or people_dec.scope in ("all", "team") or has_permission(user, "admin", "edit"):
        employees = query_all(
            """
            SELECT e.*, u.email AS login_email, u.status AS user_status,
                   COALESCE(r.name, d.name) AS designation_name
            FROM employees e
            LEFT JOIN users u ON u.id = e.user_id
            LEFT JOIN designations d ON d.id = u.designation_id
            LEFT JOIN roles r ON r.id = u.role_id
            ORDER BY e.id
            """
        )
        approvals = list_pending_approvals(user)
        from app.crypto_vault import decrypt_sensitive_field
        for e in employees:
            if e.get("bank_account_number"):
                v = decrypt_sensitive_field(str(e["bank_account_number"]))
                if not can_unmask_bank:
                    e["bank_account_number"] = ("••••" + v[-4:]) if len(v) > 4 else "••••"
                else:
                    e["bank_account_number"] = v
            if e.get("wallet_number"):
                v = decrypt_sensitive_field(str(e["wallet_number"]))
                if not can_unmask_bank:
                    e["wallet_number"] = ("••••" + v[-4:]) if len(v) > 4 else "••••"
                else:
                    e["wallet_number"] = v
    my_emp = query_one("SELECT * FROM employees WHERE user_id = %s", (user["id"],))
    if my_emp:
        from app.crypto_vault import decrypt_sensitive_field
        my_emp = dict(my_emp)
        if my_emp.get("bank_account_number"):
            my_emp["bank_account_number"] = decrypt_sensitive_field(str(my_emp["bank_account_number"]))
        if my_emp.get("wallet_number"):
            my_emp["wallet_number"] = decrypt_sensitive_field(str(my_emp["wallet_number"]))
    settings = query_all("SELECT * FROM system_settings ORDER BY key")
    return render_template(
        "admin.html",
        my_emp=my_emp,
        employees=employees,
        approvals=approvals,
        designations=designations,
        settings=settings,
    )


@core_bp.route("/admin/access")
@require_superadmin
def admin_access():
    return render_template("admin_access.html")


@core_bp.route("/admin/api/access", methods=["GET"])
@require_superadmin
def api_access_matrix():
    modules = query_all(
        """
        SELECT DISTINCT ON (module_key)
            module_key, module_title, module_group, route_path, icon_key, sort_order
        FROM access_rules
        WHERE module_key <> 'portal'
        ORDER BY module_key, sort_order
        """
    )
    modules.sort(key=lambda m: (m["sort_order"], m["module_title"]))
    designations = query_all("SELECT id, code, name FROM designations WHERE code NOT IN ('owner', 'client') ORDER BY id")
    rules = query_all(
        """
        SELECT ar.*, d.code AS role_code, u.full_name AS user_name
        FROM access_rules ar
        LEFT JOIN designations d ON d.id = ar.designation_id
        LEFT JOIN users u ON u.id = ar.user_id
        WHERE ar.module_key <> 'portal'
        """
    )
    users = query_all(
        """
        SELECT u.id, u.full_name, d.code AS role_code
        FROM users u JOIN designations d ON d.id = u.designation_id
        WHERE u.status = 'active' AND d.code NOT IN ('owner', 'client')
        ORDER BY u.full_name
        """
    )
    return jsonify({"modules": modules, "designations": designations, "rules": rules, "users": users})


@core_bp.route("/admin/api/access/<module_key>", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_access_update(module_key: str):
    if module_key == "portal":
        return jsonify({"error": "Client portal module is retired in v2.0"}), 410
    data = get_json_object()
    meta = query_one(
        "SELECT module_title, module_group, route_path, icon_key, sort_order FROM access_rules WHERE module_key = %s LIMIT 1",
        (module_key,),
    )
    if not meta:
        return jsonify({"error": "Unknown module_key"}), 404

    desig_updates = data.get("designations") or {}
    if not isinstance(desig_updates, dict):
        return jsonify({"error": "designations must be an object keyed by designation code"}), 400
    flags = ("can_view", "can_create", "can_edit", "can_approve")
    for desig_code, perms in desig_updates.items():
        if not isinstance(perms, dict):
            return jsonify({"error": f"Permissions for '{desig_code}' must be an object"}), 400
        if desig_code == "client" and any(perms.get(f) for f in flags):
            return jsonify({"error": "Client designation is retired and cannot be granted permissions"}), 400
    applied = []
    with db_cursor(commit=True) as cur:
        for desig_code, perms in desig_updates.items():
            drow = query_one("SELECT id FROM designations WHERE code = %s", (desig_code,))
            if not drow or desig_code in ("owner", "client"):
                continue
            cur.execute(
                """
                INSERT INTO access_rules
                    (module_key, module_title, module_group, route_path, icon_key, sort_order, designation_id, can_view, can_create, can_edit, can_approve)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (module_key, designation_id) WHERE designation_id IS NOT NULL
                DO UPDATE SET
                    can_view = EXCLUDED.can_view,
                    can_create = EXCLUDED.can_create,
                    can_edit = EXCLUDED.can_edit,
                    can_approve = EXCLUDED.can_approve
                """,
                (
                    module_key,
                    meta["module_title"],
                    meta["module_group"],
                    meta["route_path"],
                    meta["icon_key"],
                    meta["sort_order"],
                    drow["id"],
                    bool(perms.get("can_view")),
                    bool(perms.get("can_create")),
                    bool(perms.get("can_edit")),
                    bool(perms.get("can_approve")),
                ),
            )
            applied.append(desig_code)
        log_audit("access_rules_updated", "access_rule", module_key, new_data={"designations": {c: {f: bool(desig_updates[c].get(f)) for f in flags} for c in applied}}, cur=cur)
    return jsonify({"ok": True})


@core_bp.route("/admin/api/profile/bank-change", methods=["POST"])
@require_login
def api_request_bank_change():
    user = g.current_user
    emp = query_one("SELECT * FROM employees WHERE user_id = %s", (user["id"],))
    if not emp:
        return jsonify({"error": "Employee record not found"}), 404
    data = get_json_object()
    limits = {
        "bank_name": 100,
        "bank_account_name": 100,
        "bank_account_number": 64,
        "bank_routing_number": 64,
        "wallet_provider": 60,
        "wallet_number": 64,
    }
    payload: dict[str, str | None] = {}
    try:
        for field, max_len in limits.items():
            raw = data.get(field)
            if raw is not None and not isinstance(raw, str):
                raise ValidationError(f"{field} must be a string")
            text = clean_text(raw, max_len + 1, keep_newlines=False)
            if len(text) > max_len:
                raise ValidationError(f"{field} must be at most {max_len} characters")
            if text.lower().startswith("enc:v1:"):
                raise ValidationError(f"{field} must not start with the reserved prefix 'enc:v1:'")
            payload[field] = text or None
        raw_reason = data.get("reason")
        if raw_reason is not None and not isinstance(raw_reason, str):
            raise ValidationError("reason must be a string")
        reason = clean_text(raw_reason, 501, keep_newlines=False)
        if len(reason) > 500:
            raise ValidationError("reason must be at most 500 characters")
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    if not any(payload.values()):
        return jsonify({"error": "Provide at least one bank or wallet field"}), 400
    approval_id = create_approval_request(
        entity_type="employee_bank",
        entity_id=emp["id"],
        action_type="bank_detail_update",
        payload=payload,
        reason=reason or "Bank/wallet update requested",
        creator_id=user["id"],
    )
    return jsonify({"ok": True, "approval_id": approval_id, "status": "pending"}), 201


@core_bp.route("/admin/api/approvals", methods=["GET"])
@require_module("admin", "view")
def api_approvals_list():
    try:
        limit = int(request.args.get("limit", 200))
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "limit and offset must be integers"}), 400
    return jsonify({"approvals": list_pending_approvals(g.current_user, limit=limit, offset=offset)})


@core_bp.route("/admin/api/approvals/<int:approval_id>/payload", methods=["GET"])
@require_login
def api_approval_payload(approval_id: int):
    """Full (decrypted) payload for Super Admin / module approvers / accounting; every access is audited."""
    from app.crypto_vault import decrypt_sensitive_field
    from app.approvals import _SENSITIVE_AUDIT_KEYS

    row = query_one("SELECT id, entity_type, payload_json FROM approvals WHERE id = %s AND status = 'pending'", (approval_id,))
    if not row:
        return jsonify({"error": "Pending approval not found"}), 404
    mod = APPROVAL_ENTITY_MODULE.get(row["entity_type"], "admin")
    u = g.current_user
    if not (is_superadmin_user(u) or has_permission(u, mod, "approve") or has_permission(u, "accounting", "view")):
        return jsonify({"error": "Forbidden"}), 403
    if not (has_permission(u, mod, "view") or has_permission(u, mod, "approve")):
        return jsonify({"error": "Forbidden"}), 403
    payload = row["payload_json"] if isinstance(row["payload_json"], dict) else {}
    clear = {k: (decrypt_sensitive_field(str(v)) if k in _SENSITIVE_AUDIT_KEYS and v else v) for k, v in payload.items()}
    log_audit("approval_payload_viewed", row["entity_type"], approval_id)
    return jsonify({"approval_id": approval_id, "payload": clear})


_APPROVAL_ENTITY_MODULE = APPROVAL_ENTITY_MODULE

STEP_UP_APPROVAL_ENTITIES = frozenset(
    {"employee_bank", "employee_payout_method", "employee", "pay_profile", "pay_item", "payroll_run", "payroll_run_void", "system_setting", "module_settings", "fx_rate_change", "hr_policy_version", "attendance_channel"}
)


@core_bp.route("/admin/api/approvals/<int:approval_id>/decide", methods=["POST"])
@require_login
def api_approvals_decide(approval_id: int):
    appr_row = query_one("SELECT entity_type, action_type FROM approvals WHERE id = %s", (approval_id,))
    if not appr_row:
        return jsonify({"error": "Approval request not found"}), 404
    req_mod = APPROVAL_ENTITY_MODULE.get(appr_row["entity_type"], "admin")
    user = g.current_user
    if not is_superadmin_user(user) and not has_permission(user, req_mod, "approve"):
        return jsonify({"error": f"Forbidden: {req_mod}.approve permission required"}), 403
    if appr_row["entity_type"] in STEP_UP_APPROVAL_ENTITIES and not recent_auth_ok():
        return step_up_required_response()
    data = get_json_object()
    decision = data.get("decision")
    note = str(data.get("decision_note") or "")[:2000]
    try:
        updated = decide_approval(approval_id, g.current_user["id"], decision, note)
    except DualControlViolation as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "approval": updated})


@core_bp.route("/admin/api/approvals/<int:approval_id>/cancel", methods=["POST"])
@require_login
def api_approvals_cancel(approval_id: int):
    """The creator withdraws their own pending request."""
    data = get_json_object()
    note = str(data.get("note") or "")[:2000]
    try:
        updated = cancel_approval(approval_id, g.current_user["id"], note)
    except DualControlViolation as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "approval": updated})


@core_bp.route("/admin/api/settings", methods=["POST"])
@require_login
def api_settings_update():
    u = g.current_user
    if not (is_superadmin_user(u) or has_permission(u, "settings", "manage_settings") or has_permission(u, "accounting", "view")):
        return jsonify({"error": "Forbidden"}), 403
    data = get_json_object()
    key = str(data.get("key") or "").strip()
    if not key:
        return jsonify({"error": "Setting key is required"}), 400
    try:
        value = validate_system_setting(key, data.get("value"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if is_financial_system_setting(key):
        approval_id = create_approval_request(
            entity_type="system_setting",
            entity_id=None,
            action_type="setting_change",
            payload={"key": key, "value": value},
            reason=f"Financial setting change: {key}",
            creator_id=g.current_user["id"],
        )
        return jsonify({"ok": True, "pending_approval_id": approval_id, "approval_id": approval_id, "approval_required": True, "status": "pending"}), 202
    with db_cursor(commit=True) as cur:
        apply_system_setting(cur, key, value, g.current_user["id"])
    return jsonify({"ok": True})


@core_bp.route("/audit")
@require_module("audit", "view")
def audit_view():
    rows = query_all(
        """
        SELECT id, actor_email, action, entity_type, entity_id, old_data, new_data, ip_address, source, created_at
        FROM audit_log
        ORDER BY created_at DESC
        LIMIT 200
        """
    )
    return render_template("audit.html", logs=rows)


@core_bp.route("/admin/api/users/<int:uid>/reset-password", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_admin_reset_password(uid: int):
    from app.auth import hash_password, revoke_user_sessions
    data = get_json_object()
    temp_pw = data.get("temp_password") or ""
    target = query_one("SELECT email, full_name FROM users WHERE id = %s", (uid,))
    if not target:
        return jsonify({"error": "User not found"}), 404
    policy_error = validate_password(temp_pw, email=target["email"], full_name=target["full_name"])
    if policy_error:
        return jsonify({"error": f"temp_password rejected: {policy_error}"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s, force_pw_change = TRUE, session_version = session_version + 1 WHERE id = %s RETURNING id, email",
            (hash_password(temp_pw), uid),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "User not found"}), 404
        revoke_user_sessions(cur, uid)
        cur.execute("UPDATE mcp_tokens SET is_active = FALSE WHERE user_id = %s AND is_active = TRUE", (uid,))
        log_audit("admin_password_reset", "user", uid, new_data={"force_pw_change": True, "mcp_tokens_revoked": True}, cur=cur)
    return jsonify({"ok": True, "user_id": uid, "force_pw_change": True})


@core_bp.route("/admin/api/users/<int:uid>/reset-mfa", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_admin_reset_mfa(uid: int):
    """Owner-only recovery path for lost authenticators: clears TOTP + recovery codes and revokes all sessions."""
    from app.auth import revoke_user_sessions

    if uid == g.current_user["id"]:
        return jsonify({"error": "Use the MFA disable flow for your own account"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE users
            SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '',
                totp_last_used_step = 0, session_version = session_version + 1
            WHERE id = %s RETURNING id
            """,
            (uid,),
        )
        if not cur.fetchone():
            return jsonify({"error": "User not found"}), 404
        cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (uid,))
        revoke_user_sessions(cur, uid)
        cur.execute("UPDATE mcp_tokens SET is_active = FALSE WHERE user_id = %s AND is_active = TRUE", (uid,))
        enrolment_code = issue_enrolment_code(cur, uid)
        log_audit(
            "mfa_reset_by_admin", "user", uid,
            new_data={"totp_enabled": False, "sessions_revoked": True, "mcp_tokens_revoked": True, "enrolment_code_issued": True},
            cur=cur,
        )
    return jsonify({"ok": True, "user_id": uid, "totp_enabled": False, "enrolment_code": enrolment_code, "enrolment_code_valid_hours": 24})


@core_bp.route("/admin/api/users/<int:uid>/clear-login-throttle", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_admin_clear_login_throttle(uid: int):
    """Owner action: lift login/MFA/re-auth throttling for one account (e.g. after a lockout attack)."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT email FROM users WHERE id = %s", (uid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "User not found"}), 404
        cleared = clear_login_throttle(cur, uid, row["email"])
        log_audit("login_throttle_cleared", "user", uid, new_data={"rows_cleared": cleared}, cur=cur)
    return jsonify({"ok": True, "user_id": uid, "rows_cleared": cleared})


@core_bp.route("/admin/api/users/<int:uid>/deactivate", methods=["POST"])
@require_superadmin
@require_recent_auth
def api_admin_deactivate_user(uid: int):
    """Offboard user: mark inactive, invalidate sessions via session_version, and revoke all API/bot tokens atomically."""
    from app.auth import revoke_user_sessions

    if uid == g.current_user["id"]:
        return jsonify({"error": "Cannot deactivate your own owner account"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE users SET status = 'inactive', session_version = session_version + 1 WHERE id = %s RETURNING id, email",
            (uid,),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "User not found"}), 404
        cur.execute("UPDATE mcp_tokens SET is_active = FALSE WHERE user_id = %s", (uid,))
        cur.execute("UPDATE telegram_user_links SET is_active = FALSE WHERE user_id = %s", (uid,))
        cur.execute("UPDATE slack_user_links SET is_active = FALSE WHERE user_id = %s", (uid,))
        cur.execute("UPDATE calendar_feed_tokens SET is_active = FALSE WHERE user_id = %s", (uid,))
        revoke_user_sessions(cur, uid)
        log_audit("user_deactivated", "user", uid, new_data={"status": "inactive", "tokens_revoked": True}, cur=cur)
    return jsonify({"ok": True, "user_id": uid, "status": "inactive", "tokens_revoked": True})


# ---------------------------------------------------------------------------
# My Inbox (/inbox, /inbox/api/items, /inbox/api/notifications/read)
# ---------------------------------------------------------------------------
def _encode_inbox_cursor(created_at_iso: str, item_key: str) -> str:
    import base64
    raw = f"{created_at_iso}|{item_key}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_inbox_cursor(cursor: str) -> tuple[str, str] | None:
    import base64
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_str, item_key = raw.split("|", 1)
        return ts_str, item_key
    except Exception:
        return None


def _collect_inbox_items(user: dict) -> list[dict]:
    """Build personal triage inbox filtered strictly by decide() and dual-control rules."""
    from app.approvals import APPROVAL_ENTITY_MODULE
    from app.blueprints.enterprise import _CHATTER_ENTITY_MODULE

    uid = int(user["id"])
    items: list[dict] = []

    def _ts_str(val) -> str:
        if hasattr(val, "isoformat"):
            return val.isoformat()
        return str(val or "")

    # 1. Pending approvals the user can decide (never maker's own request)
    app_rows = query_all(
        """
        SELECT a.id, a.entity_type, a.entity_id, a.reason AS summary, a.action_type, a.creator_id, a.created_at,
               u.full_name AS requester_name
        FROM approvals a
        LEFT JOIN users u ON u.id = a.creator_id
        WHERE a.status = 'pending' AND a.creator_id <> %s
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT 80
        """,
        (uid,),
    )
    for row in app_rows:
        mod = APPROVAL_ENTITY_MODULE.get(row["entity_type"])
        if not mod or not decide(user, mod, "approve").allowed:
            continue
        if row["entity_id"] and not can_access_entity(user, row["entity_type"], int(row["entity_id"])):
            continue
        items.append(
            {
                "item_key": f"approval:{row['id']}",
                "kind": "approval",
                "title": row["summary"] or f"{row['entity_type']} #{row['entity_id']}",
                "meta": f"Requested by {row.get('requester_name') or 'User'} ({row['action_type']})",
                "href": "/admin",
                "severity": "warn",
                "created_at": _ts_str(row["created_at"]),
                "entity_type": row["entity_type"],
                "entity_id": row["entity_id"],
            }
        )

    # 2. Late explanations, overtime candidates, and off-day awards
    if decide(user, "attendance", "approve").allowed:
        for row in query_all(
            """
            SELECT le.id, le.reason_code, le.submitted_at, e.full_name
            FROM late_explanations le
            JOIN employees e ON e.id = le.employee_id
            WHERE le.status = 'pending' AND e.user_id <> %s
            ORDER BY le.submitted_at DESC LIMIT 40
            """,
            (uid,),
        ):
            items.append(
                {
                    "item_key": f"late_exp:{row['id']}",
                    "kind": "late_explanation",
                    "title": f"Late explanation: {row['full_name']}",
                    "meta": f"Reason: {row['reason_code']}",
                    "href": "/attendance?tab=exceptions",
                    "severity": "warn",
                    "created_at": _ts_str(row["submitted_at"]),
                }
            )
        for row in query_all(
            """
            SELECT oc.id, oc.work_date, oc.eligible_minutes AS minutes_overtime, oc.created_at, e.full_name
            FROM overtime_candidates oc
            JOIN employees e ON e.id = oc.employee_id
            WHERE oc.status = 'pending' AND e.user_id <> %s
            ORDER BY oc.created_at DESC LIMIT 40
            """,
            (uid,),
        ):
            items.append(
                {
                    "item_key": f"overtime:{row['id']}",
                    "kind": "overtime",
                    "title": f"Overtime candidate: {row['full_name']} ({row['minutes_overtime']}m)",
                    "meta": f"Date: {row['work_date']}",
                    "href": "/attendance?tab=exceptions",
                    "severity": "info",
                    "created_at": _ts_str(row["created_at"]),
                }
            )
        for row in query_all(
            """
            SELECT oa.id, oa.work_date, oa.created_at, e.full_name
            FROM off_day_work_awards oa
            JOIN employees e ON e.id = oa.employee_id
            WHERE oa.verification = 'pending' AND e.user_id <> %s
            ORDER BY oa.created_at DESC LIMIT 40
            """,
            (uid,),
        ):
            items.append(
                {
                    "item_key": f"off_day:{row['id']}",
                    "kind": "off_day_award",
                    "title": f"Off-day award: {row['full_name']}",
                    "meta": f"Work date: {row['work_date']}",
                    "href": "/attendance?tab=exceptions",
                    "severity": "info",
                    "created_at": _ts_str(row["created_at"]),
                }
            )

    # 3. Red flags (people.approve)
    if decide(user, "people", "approve").allowed:
        for row in query_all(
            """
            SELECT rf.id, rf.flag_type, rf.status, rf.detected_at, e.full_name
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            WHERE rf.status IN ('open', 'held_outage') AND e.user_id <> %s
            ORDER BY rf.detected_at DESC LIMIT 40
            """,
            (uid,),
        ):
            items.append(
                {
                    "item_key": f"red_flag:{row['id']}",
                    "kind": "red_flag",
                    "title": f"Red flag ({row['status']}): {row['full_name']}",
                    "meta": row["flag_type"],
                    "href": "/people/red-flags",
                    "severity": "danger",
                    "created_at": _ts_str(row["detected_at"]),
                }
            )

    # 4. Payroll runs awaiting verify or approve (respecting dual control)
    can_verify_pay = decide(user, "payroll", "verify").allowed
    can_approve_pay = decide(user, "payroll", "approve").allowed
    if can_verify_pay or can_approve_pay:
        for row in query_all(
            """
            SELECT id, month_key, status, verified_by, created_at
            FROM payroll_runs
            WHERE status IN ('draft', 'verified')
            ORDER BY created_at DESC LIMIT 20
            """
        ):
            if row["status"] == "draft" and can_verify_pay:
                items.append(
                    {
                        "item_key": f"payroll_verify:{row['id']}",
                        "kind": "payroll",
                        "title": f"Payroll {row['month_key']} ready to verify",
                        "meta": "Status: draft",
                        "href": f"/payroll?run_id={row['id']}",
                        "severity": "warn",
                        "created_at": _ts_str(row["created_at"]),
                    }
                )
            elif row["status"] == "verified" and can_approve_pay and row.get("verified_by") != uid:
                items.append(
                    {
                        "item_key": f"payroll_approve:{row['id']}",
                        "kind": "payroll",
                        "title": f"Payroll {row['month_key']} awaiting approval",
                        "meta": "Status: verified",
                        "href": f"/payroll?run_id={row['id']}",
                        "severity": "warn",
                        "created_at": _ts_str(row["created_at"]),
                    }
                )

    # 5. Phase 5 queues (guarded until migration 050 is applied)
    if decide(user, "ai", "approve").allowed:
        has_ai = (query_one("SELECT to_regclass('public.ai_jobs') AS t") or {}).get("t")
        if has_ai:
            for row in query_all(
                """
                SELECT id, job_type, entity_kind, entity_id, created_at
                FROM ai_jobs
                WHERE status IN ('awaiting_review', 'fallback_done')
                ORDER BY created_at DESC LIMIT 40
                """
            ):
                items.append(
                    {
                        "item_key": f"ai_job:{row['id']}",
                        "kind": "ai_job",
                        "title": f"AI review: {row['job_type']}",
                        "meta": f"{row['entity_kind']} #{row['entity_id']}",
                        "href": f"/ai?job_id={row['id']}",
                        "severity": "info",
                        "created_at": _ts_str(row["created_at"]),
                    }
                )

    if decide(user, "outreach", "approve").allowed:
        has_outreach = (query_one("SELECT to_regclass('public.outreach_drafts') AS t") or {}).get("t")
        if has_outreach:
            for row in query_all(
                """
                SELECT id, subject, created_at
                FROM outreach_drafts
                WHERE status = 'pending_review'
                ORDER BY created_at DESC LIMIT 40
                """
            ):
                items.append(
                    {
                        "item_key": f"outreach_draft:{row['id']}",
                        "kind": "outreach_draft",
                        "title": f"Outreach draft: {row['subject'] or '(no subject)'}",
                        "meta": "Pending review",
                        "href": "/outreach?tab=queue",
                        "severity": "info",
                        "created_at": _ts_str(row["created_at"]),
                    }
                )

    # 6. Chatter mentions of the current user
    full_name = (user.get("full_name") or "").strip()
    if full_name:
        mention_pat = f"%@{full_name}%"
        for row in query_all(
            """
            SELECT cm.id, cm.entity_type, cm.entity_id, cm.body, cm.created_at, u.full_name AS author_name
            FROM chatter_messages cm
            LEFT JOIN users u ON u.id = cm.author_id
            WHERE cm.body ILIKE %s AND (cm.author_id IS NULL OR cm.author_id <> %s)
            ORDER BY cm.created_at DESC LIMIT 30
            """,
            (mention_pat, uid),
        ):
            mod = _CHATTER_ENTITY_MODULE.get(row.get("entity_type") or "")
            if mod is not None and not decide(user, mod, "view").allowed:
                continue
            if row.get("entity_id") and not can_access_entity(user, row["entity_type"], int(row["entity_id"])):
                continue
            items.append(
                {
                    "item_key": f"mention:{row['id']}",
                    "kind": "mention",
                    "title": f"Mentioned by {row.get('author_name') or 'Teammate'}",
                    "meta": (row.get("body") or "")[:120],
                    "href": "/production" if row["entity_type"] == "deliverable" else "/",
                    "severity": "info",
                    "created_at": _ts_str(row["created_at"]),
                }
            )

    # 7. Own unread notifications
    for row in query_all(
        """
        SELECT id, title, body, link, severity, created_at
        FROM notifications
        WHERE user_id = %s AND is_read = FALSE
        ORDER BY created_at DESC, id DESC LIMIT 60
        """,
        (uid,),
    ):
        items.append(
            {
                "item_key": f"notif:{row['id']}",
                "kind": "notification",
                "notification_id": row["id"],
                "title": row["title"],
                "meta": row["body"] or "",
                "href": row["link"] or "/inbox",
                "severity": row["severity"] or "info",
                "created_at": _ts_str(row["created_at"]),
            }
        )

    items.sort(key=lambda it: (it.get("created_at") or "", it.get("item_key") or ""), reverse=True)
    return items


@core_bp.route("/inbox")
@require_module("inbox", "view")
def inbox_home():
    from app.gamification import get_leaderboard, is_gamification_active

    items = _collect_inbox_items(g.current_user)
    points_widget = None
    if is_gamification_active():
        lb = get_leaderboard(today_dhaka().strftime("%Y-%m"), g.current_user)
        points_widget = {"month_key": lb["month_key"], "rows": lb["rows"][:5]}
    return render_template("inbox.html", items=items, nav_items=get_user_nav_items(g.current_user), points_widget=points_widget)


@core_bp.route("/inbox/api/items")
@require_module("inbox", "view")
def api_inbox_items():
    limit = min(max(int(request.args.get("limit") or 50), 1), 200)
    cursor_raw = (request.args.get("cursor") or "").strip()
    items = _collect_inbox_items(g.current_user)
    decoded = _decode_inbox_cursor(cursor_raw)
    if decoded:
        ts_cut, key_cut = decoded
        items = [it for it in items if (it.get("created_at") or "", it.get("item_key") or "") < (ts_cut, key_cut)]
    page_items = items[:limit]
    next_cursor = None
    if len(items) > limit and page_items:
        last = page_items[-1]
        next_cursor = _encode_inbox_cursor(last.get("created_at") or "", last.get("item_key") or "")
    return jsonify({"ok": True, "items": page_items, "next_cursor": next_cursor})


@core_bp.route("/inbox/api/notifications/read", methods=["POST"])
@require_module("inbox", "view")
def api_inbox_mark_notifications_read():
    data = get_json_object()
    mark_all = bool(data.get("all"))
    ids = data.get("ids") or []
    uid = int(g.current_user["id"])
    with db_cursor(commit=True) as cur:
        if mark_all:
            cur.execute("UPDATE notifications SET is_read = TRUE WHERE user_id = %s AND is_read = FALSE", (uid,))
            updated = cur.rowcount
        else:
            clean_ids = [int(x) for x in ids if isinstance(x, int) and not isinstance(x, bool) and x > 0]
            if not clean_ids:
                return jsonify({"error": "Provide ids list or all=true"}), 400
            cur.execute(
                "UPDATE notifications SET is_read = TRUE WHERE user_id = %s AND id = ANY(%s) AND is_read = FALSE",
                (uid, clean_ids),
            )
            updated = cur.rowcount
    return jsonify({"ok": True, "marked_read": updated})
