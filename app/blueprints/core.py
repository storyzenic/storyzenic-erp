"""Core blueprint: Dashboard, Admin Panel, Access Rules, Approvals, Audit Log, Settings."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.approvals import DualControlViolation, create_approval_request, decide_approval, list_pending_approvals
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import ROLE_OWNER, get_user_nav_items, has_permission, require_login, require_module, require_roles
from app.utils import d2, today_dhaka, utc_now

core_bp = Blueprint("core", __name__)

DEFAULT_WIDGETS = [
    {"id": "quick_launcher", "label": "Quick Navigation & Actions", "enabled": True},
    {"id": "kpis", "label": "Studio KPI Telemetry", "enabled": True},
    {"id": "charts", "label": "Pipeline & Revenue Charts", "enabled": True},
    {"id": "activities_feed", "label": "Scheduled Activities & Chatter", "enabled": True},
    {"id": "ops_queues", "label": "Approvals, Attendance & Integrations", "enabled": True},
]


def _get_user_layout(user_id: int, nav_items: list[dict]) -> dict:
    try:
        row = query_one("SELECT widgets_json, pinned_routes_json FROM user_dashboard_layouts WHERE user_id = %s", (user_id,))
    except Exception:
        row = None
    widgets = (row.get("widgets_json") if row else None) or DEFAULT_WIDGETS
    known_ids = {w["id"] for w in widgets}
    for dw in DEFAULT_WIDGETS:
        if dw["id"] not in known_ids:
            widgets.append(dw)
    pinned = (row.get("pinned_routes_json") if row else None) or [n["route_path"] for n in nav_items[:6]]
    return {"widgets": widgets, "pinned_routes": pinned}


@core_bp.route("/")
def dashboard():
    req_host = (request.host or "").split(":")[0].lower()
    if req_host in ("storyzenic.com", "www.storyzenic.com"):
        from app.blueprints.website import public_site
        return public_site()
    if not getattr(g, "current_user", None):
        from flask import redirect, url_for
        return redirect(url_for("auth.login", next=request.path))
    user = g.current_user
    if user["designation_code"] == "client":
        from flask import redirect, url_for
        return redirect(url_for("portal.index"))
    nav_items = get_user_nav_items(user)
    layout = _get_user_layout(user["id"], nav_items)

    pending_approvals = []
    pending_count = 0
    if user["designation_code"] in (ROLE_OWNER, "accounts", "pm"):
        pending_approvals = list_pending_approvals()[:6]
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
            WHERE status IN ('sent', 'partial') AND due_date < CURRENT_DATE
            """
        )
        overdue_inv_count = int(ar_row["c"] or 0) if ar_row else 0
        overdue_ar_bdt = float(ar_row["amt"] or 0) if ar_row else 0.0

    # Production pipeline counts & editor utilization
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
        my_activities = query_all(
            """
            SELECT sa.* FROM scheduled_activities sa
            WHERE sa.status = 'open' AND (sa.assigned_to = %s OR sa.assigned_to IS NULL)
            ORDER BY sa.due_date ASC, sa.id DESC LIMIT 8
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
        # SZ-025: Filter dashboard chatter by module RBAC so editors never see finance/invoice notes
        from app.blueprints.enterprise import _CHATTER_ENTITY_MODULE

        chatter_feed = []
        for cm in raw_chatter:
            mod = _CHATTER_ENTITY_MODULE.get(cm.get("entity_type") or "")
            if mod is None or has_permission(user, mod, "view"):
                chatter_feed.append(cm)
                if len(chatter_feed) >= 8:
                    break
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

    kpis = {
        "active_leads": (query_one("SELECT COUNT(*) AS c FROM leads WHERE stage NOT IN ('won','lost')") or {}).get("c", 0),
        "active_deliverables": (query_one("SELECT COUNT(*) AS c FROM deliverables WHERE stage <> 'final_delivery'") or {}).get("c", 0),
        "at_risk_deliverables": (query_one("SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery'") or {}).get("c", 0),
        "pending_approvals": pending_count,
        "mrr_bdt": mrr_bdt,
        "mrr_usd": mrr_usd,
        "overdue_ar_bdt": overdue_ar_bdt,
        "overdue_inv_count": overdue_inv_count,
        "utilization_pct": utilization_pct,
    }
    module_counts = {
        "crm": kpis["active_leads"],
        "production": kpis["active_deliverables"],
        "clients": (query_one("SELECT COUNT(*) AS c FROM contracts WHERE status = 'active'") or {}).get("c", 0),
        "accounting": (query_one("SELECT COUNT(*) AS c FROM invoices WHERE status IN ('sent','partial')") or {}).get("c", 0),
        "admin": pending_count,
        "wiki": (query_one("SELECT COUNT(*) AS c FROM wiki_pages") or {}).get("c", 0),
        "helpdesk": (query_one("SELECT COUNT(*) AS c FROM support_tickets WHERE status <> 'closed'") or {}).get("c", 0),
        "assets": (query_one("SELECT COUNT(*) AS c FROM hardware_assets") or {}).get("c", 0),
    }
    try:
        upcoming_events = query_all(
            "SELECT id, title, category, start_at FROM calendar_events WHERE start_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '2 hours' ORDER BY start_at ASC LIMIT 4"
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
    data = request.get_json(silent=True) or {}
    widgets = data.get("widgets")
    pinned = data.get("pinned_routes")
    if widgets is None and pinned is None:
        return jsonify({"error": "Provide widgets or pinned_routes"}), 400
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
    log_audit("dashboard_layout_updated", "user_dashboard_layout", g.current_user["id"], new_data={"widgets": len(w_val)})
    return jsonify({"ok": True, "layout": {"widgets": saved["widgets_json"], "pinned_routes": saved["pinned_routes_json"]}})


@core_bp.route("/api/command/search", methods=["GET"])
@require_login
def api_command_search():
    user = g.current_user
    if user["designation_code"] == "client":
        return jsonify({"results": []})
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"results": []})
    like = f"%{q}%"
    results = []
    if has_permission(user, "crm", "view"):
        for r in query_all("SELECT id, lead_name, brand_name, stage FROM leads WHERE lead_name ILIKE %s OR brand_name ILIKE %s ORDER BY id DESC LIMIT 5", (like, like)):
            results.append({"label": f"Lead: {r['brand_name'] or r['lead_name']}", "meta": r["stage"], "href": "/crm"})
    if has_permission(user, "clients", "view"):
        for r in query_all("SELECT id, company_name FROM clients WHERE company_name ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
            results.append({"label": f"Client: {r['company_name']}", "meta": "Client", "href": "/clients"})
    if has_permission(user, "production", "view"):
        if user["designation_code"] == "editor":
            emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
            if emp:
                for r in query_all("SELECT id, title, stage FROM deliverables WHERE assigned_editor_id = %s AND title ILIKE %s ORDER BY id DESC LIMIT 5", (emp["id"], like)):
                    results.append({"label": f"Deliverable: {r['title']}", "meta": r["stage"], "href": "/production"})
        else:
            for r in query_all("SELECT id, title, stage FROM deliverables WHERE title ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
                results.append({"label": f"Deliverable: {r['title']}", "meta": r["stage"], "href": "/production"})
    if has_permission(user, "accounting", "view"):
        for r in query_all("SELECT id, invoice_number, status FROM invoices WHERE invoice_number ILIKE %s ORDER BY id DESC LIMIT 5", (like,)):
            results.append({"label": f"Invoice: {r['invoice_number']}", "meta": r["status"], "href": "/accounting"})
    if has_permission(user, "wiki", "view"):
        for r in query_all("SELECT slug, title FROM wiki_pages WHERE title ILIKE %s ORDER BY id DESC LIMIT 4", (like,)):
            results.append({"label": f"Wiki: {r['title']}", "meta": "SOP", "href": f"/wiki?page={r['slug']}"})
    # Search across custom_field_values (filtered by module RBAC)
    cf_mod_map = {"lead": ("crm", "/crm"), "client": ("clients", "/clients"), "contract": ("clients", "/clients"), "project": ("production", "/production"), "deliverable": ("production", "/production"), "asset": ("assets", "/assets"), "ticket": ("helpdesk", "/helpdesk")}
    allowed_types = [et for et, (m, _) in cf_mod_map.items() if has_permission(user, m, "view")]
    if allowed_types:
        for cf in query_all(
            "SELECT entity_type, entity_id, field_key, value_text FROM custom_field_values WHERE entity_type = ANY(%s) AND value_text ILIKE %s ORDER BY updated_at DESC LIMIT 5",
            (allowed_types, like),
        ):
            _, href = cf_mod_map[cf["entity_type"]]
            results.append({"label": f"{cf['entity_type'].title()} #{cf['entity_id']} ({cf['field_key']}): {cf['value_text'][:40]}", "meta": "Custom Field", "href": href})
    return jsonify({"results": results[:15]})


@core_bp.route("/admin")
@require_module("admin", "view")
def admin_panel():
    user = g.current_user
    employees = []
    approvals = []
    designations = query_all("SELECT * FROM designations ORDER BY id")
    if user["designation_code"] in (ROLE_OWNER, "pm", "accounts"):
        employees = query_all(
            """
            SELECT e.*, u.email AS login_email, u.status AS user_status, d.code AS designation_code, d.name AS designation_name
            FROM employees e
            LEFT JOIN users u ON u.id = e.user_id
            LEFT JOIN designations d ON d.id = u.designation_id
            ORDER BY e.id
            """
        )
        approvals = list_pending_approvals()
        from app.crypto_vault import decrypt_sensitive_field
        for e in employees:
            if e.get("bank_account_number"):
                v = decrypt_sensitive_field(str(e["bank_account_number"]))
                if user["designation_code"] not in (ROLE_OWNER, "accounts"):
                    e["bank_account_number"] = ("••••" + v[-4:]) if len(v) > 4 else "••••"
                else:
                    e["bank_account_number"] = v
            if e.get("wallet_number"):
                v = decrypt_sensitive_field(str(e["wallet_number"]))
                if user["designation_code"] not in (ROLE_OWNER, "accounts"):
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
@require_roles(ROLE_OWNER)
def admin_access():
    return render_template("admin_access.html")


@core_bp.route("/admin/api/access", methods=["GET"])
@require_roles(ROLE_OWNER)
def api_access_matrix():
    modules = query_all(
        """
        SELECT DISTINCT ON (module_key)
            module_key, module_title, module_group, route_path, icon_key, sort_order
        FROM access_rules
        ORDER BY module_key, sort_order
        """
    )
    modules.sort(key=lambda m: (m["sort_order"], m["module_title"]))
    designations = query_all("SELECT id, code, name FROM designations WHERE code <> 'owner' ORDER BY id")
    rules = query_all(
        """
        SELECT ar.*, d.code AS designation_code, u.full_name AS user_name
        FROM access_rules ar
        LEFT JOIN designations d ON d.id = ar.designation_id
        LEFT JOIN users u ON u.id = ar.user_id
        """
    )
    users = query_all(
        """
        SELECT u.id, u.full_name, d.code AS designation_code
        FROM users u JOIN designations d ON d.id = u.designation_id
        WHERE u.status = 'active' AND d.code <> 'owner'
        ORDER BY u.full_name
        """
    )
    return jsonify({"modules": modules, "designations": designations, "rules": rules, "users": users})


@core_bp.route("/admin/api/access/<module_key>", methods=["POST"])
@require_roles(ROLE_OWNER)
def api_access_update(module_key: str):
    data = request.get_json(silent=True) or {}
    meta = query_one(
        "SELECT module_title, module_group, route_path, icon_key, sort_order FROM access_rules WHERE module_key = %s LIMIT 1",
        (module_key,),
    )
    if not meta:
        return jsonify({"error": "Unknown module_key"}), 404

    desig_updates = data.get("designations") or {}
    with db_cursor(commit=True) as cur:
        for desig_code, perms in desig_updates.items():
            drow = query_one("SELECT id FROM designations WHERE code = %s", (desig_code,))
            if not drow or desig_code == ROLE_OWNER:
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
    log_audit("access_rules_updated", "access_rule", module_key, new_data=data)
    return jsonify({"ok": True})


@core_bp.route("/admin/api/profile/bank-change", methods=["POST"])
@require_login
def api_request_bank_change():
    user = g.current_user
    emp = query_one("SELECT * FROM employees WHERE user_id = %s", (user["id"],))
    if not emp:
        return jsonify({"error": "Employee record not found"}), 404
    data = request.get_json(silent=True) or {}
    payload = {
        "bank_name": data.get("bank_name"),
        "bank_account_name": data.get("bank_account_name"),
        "bank_account_number": data.get("bank_account_number"),
        "bank_routing_number": data.get("bank_routing_number"),
        "wallet_provider": data.get("wallet_provider"),
        "wallet_number": data.get("wallet_number"),
    }
    approval_id = create_approval_request(
        entity_type="employee_bank",
        entity_id=emp["id"],
        action_type="bank_detail_update",
        payload=payload,
        reason=data.get("reason") or "Bank/wallet update requested",
        creator_id=user["id"],
    )
    return jsonify({"ok": True, "approval_id": approval_id, "status": "pending"}), 201


@core_bp.route("/admin/api/approvals", methods=["GET"])
@require_module("admin", "view")
def api_approvals_list():
    return jsonify({"approvals": list_pending_approvals()})


_APPROVAL_ENTITY_MODULE = {
    "invoice": "accounting",
    "invoice_void": "accounting",
    "payment": "accounting",
    "pay_profile": "payroll",
    "pay_item": "payroll",
    "payroll_run": "payroll",
    "contract": "clients",
    "contract_version": "clients",
    "credit_adjustment": "clients",
    "attendance_day": "attendance",
    "attendance_correction": "attendance",
    "deliverable": "production",
    "revision_overage": "production",
    "employee": "admin",
    "employee_bank": "admin",
    "punch_correction": "attendance",
    "retainer_adjustment": "clients",
    "fx_settlement_override": "accounting",
}


@core_bp.route("/admin/api/approvals/<int:approval_id>/decide", methods=["POST"])
@require_login
def api_approvals_decide(approval_id: int):
    appr_row = query_one("SELECT entity_type, action_type FROM approvals WHERE id = %s", (approval_id,))
    if not appr_row:
        return jsonify({"error": "Approval request not found"}), 404
    req_mod = _APPROVAL_ENTITY_MODULE.get(appr_row["entity_type"], "admin")
    user = g.current_user
    if user["designation_code"] != ROLE_OWNER and not has_permission(user, req_mod, "approve") and not has_permission(user, "admin", "approve"):
        return jsonify({"error": f"Forbidden: {req_mod}.approve permission required"}), 403
    data = request.get_json(silent=True) or {}
    decision = data.get("decision")
    note = data.get("decision_note", "")
    try:
        updated = decide_approval(approval_id, g.current_user["id"], decision, note)
    except DualControlViolation as exc:
        return jsonify({"error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "approval": updated})


@core_bp.route("/admin/api/settings", methods=["POST"])
@require_roles(ROLE_OWNER, "accounts")
def api_settings_update():
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip()
    value = data.get("value")
    if not key:
        return jsonify({"error": "Setting key is required"}), 400
    old = query_one("SELECT value_json FROM system_settings WHERE key = %s", (key,))
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO system_settings (key, value_json, updated_by, updated_at)
            VALUES (%s, %s, %s, (NOW() AT TIME ZONE 'UTC'))
            ON CONFLICT (key) DO UPDATE SET
                value_json = EXCLUDED.value_json,
                updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at
            """,
            (key, Jsonb(value), g.current_user["id"]),
        )
    log_audit("setting_updated", "system_setting", key, old_data=old["value_json"] if old else None, new_data={"value": value})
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
@require_roles(ROLE_OWNER)
def api_admin_reset_password(uid: int):
    from app.auth import hash_password
    data = request.get_json(silent=True) or {}
    temp_pw = data.get("temp_password") or ""
    if len(temp_pw) < 10:
        return jsonify({"error": "temp_password must be at least 10 characters"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s, force_pw_change = TRUE, session_version = session_version + 1 WHERE id = %s RETURNING id, email",
            (hash_password(temp_pw), uid),
        )
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404
    log_audit("admin_password_reset", "user", uid, new_data={"force_pw_change": True})
    return jsonify({"ok": True, "user_id": uid, "force_pw_change": True})


@core_bp.route("/admin/api/users/<int:uid>/deactivate", methods=["POST"])
@require_roles(ROLE_OWNER)
def api_admin_deactivate_user(uid: int):
    """Offboard user: mark inactive, invalidate sessions via session_version, and revoke all API/bot tokens atomically."""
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
    log_audit("user_deactivated", "user", uid, new_data={"status": "inactive", "tokens_revoked": True})
    return jsonify({"ok": True, "user_id": uid, "status": "inactive", "tokens_revoked": True})
