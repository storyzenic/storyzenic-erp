"""People Directory, Staff Profiles, Avatars, Identity Docs & Payout Methods blueprint."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from flask import Blueprint, Response, abort, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.approvals import PendingApprovalConflict, create_approval_request, employee_user_id, request_fingerprint
from app.audit import log_audit
from app.auth import require_recent_auth
from app.crypto_vault import decrypt_sensitive_field, encrypt_sensitive_field
from app.db import db_cursor, query_all, query_one
from app.gamification import (
    contest_deliverable_cause,
    decide_points_dispute,
    get_employee_points_profile,
    get_leaderboard,
    is_gamification_active,
)
from app.people_service import (
    MAX_AVATAR_UPLOAD_BYTES,
    AvatarValidationError,
    avatar_storage_dir,
    is_employee_salary_blocked,
    reencode_avatar,
    store_avatar_file,
)
from app.permissions import decide, scope_sql
from app.rbac import has_permission, is_superadmin_user, require_login, require_module
from app.safe_input import bounded_int, clean_text, register_input_error_handlers
from app.utils import get_json_object, is_valid_external_link, today_dhaka

people_bp = Blueprint("people", __name__)
register_input_error_handlers(people_bp)

ALLOWED_DOC_TYPES = ("nid", "passport", "birth_certificate", "tin", "driving_license", "contract", "other")
ALLOWED_PAYOUT_METHODS = ("bank", "bkash", "nagad", "rocket", "cash")
ALLOWED_LANGUAGES = ("en", "bn")


def _extract_last4(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z]", "", value or "")
    return cleaned[-4:] if cleaned else ""


def _load_employee(employee_id: int) -> dict[str, Any] | None:
    return query_one(
        """
        SELECT e.*,
               d.name AS dept_name,
               jd.name AS job_title,
               r.name AS role_name,
               r.code AS role_code,
               av.sha256 AS avatar_sha256,
               mgr.full_name AS manager_name,
               u.email AS login_email,
               u.status AS user_status
        FROM employees e
        LEFT JOIN departments d ON d.id = e.department_id
        LEFT JOIN users u ON u.id = e.user_id
        LEFT JOIN designations jd ON jd.id = COALESCE(e.job_designation_id, u.designation_id)
        LEFT JOIN roles r ON r.id = u.role_id
        LEFT JOIN employee_avatars av ON av.id = e.avatar_id AND av.status = 'active'
        LEFT JOIN employees mgr ON mgr.id = e.manager_employee_id
        WHERE e.id = %s
        """,
        (employee_id,),
    )


def _can_edit_employee_or_self(user: dict[str, Any], emp: dict[str, Any]) -> bool:
    if emp.get("user_id") == user["id"]:
        return True
    return decide(user, "people", "edit", record=emp).allowed


@people_bp.route("/people")
@require_module("people", "view")
def people_directory():
    user = g.current_user
    where_sql, where_params = scope_sql(user, "people", "view", alias="e")
    dept_filter = bounded_int(request.args.get("department_id"), 1, 2_147_483_647, default=None) if request.args.get("department_id") else None
    q_filter = clean_text(request.args.get("q"), 120, keep_newlines=False)
    extra_clauses = [where_sql]
    params: list[Any] = list(where_params)
    if dept_filter is not None:
        extra_clauses.append("e.department_id = %s")
        params.append(dept_filter)
    if q_filter:
        like = "%" + re.sub(r"([%_\\])", r"\\\1", q_filter) + "%"
        extra_clauses.append("(e.full_name ILIKE %s OR e.display_name ILIKE %s OR e.employee_code ILIKE %s)")
        params.extend([like, like, like])

    final_where = " AND ".join(extra_clauses)
    employees = query_all(
        f"""
        SELECT e.*,
               COALESCE(d.name, e.department) AS dept_name,
               COALESCE(r.name, jd.name) AS role_label,
               av.sha256 AS avatar_sha256,
               u.status AS user_status
        FROM employees e
        LEFT JOIN departments d ON d.id = e.department_id
        LEFT JOIN users u ON u.id = e.user_id
        LEFT JOIN designations jd ON jd.id = COALESCE(e.job_designation_id, u.designation_id)
        LEFT JOIN roles r ON r.id = u.role_id
        LEFT JOIN employee_avatars av ON av.id = e.avatar_id AND av.status = 'active'
        WHERE {final_where}
        ORDER BY e.full_name ASC
        LIMIT 200
        """,  # nosec B608  # where predicate built from scope_sql and literal clauses; values bound, see docs/security/SQL_REVIEW.md
        tuple(params),
    )
    departments = query_all("SELECT id, name, head_employee_id, is_active FROM departments WHERE is_active = TRUE ORDER BY name")
    return render_template(
        "people.html",
        employees=employees,
        departments=departments,
        q_filter=q_filter or "",
        dept_filter=dept_filter,
        can_manage_depts=has_permission(user, "people", "manage_settings"),
    )


@people_bp.route("/people/<int:employee_id>")
@require_module("people", "view")
def people_profile(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not decide(user, "people", "view", record=emp).allowed:
        abort(404)

    is_self = emp.get("user_id") == user["id"]
    can_edit = _can_edit_employee_or_self(user, emp)
    can_edit_hr = decide(user, "people", "edit", record=emp).allowed
    can_approve = decide(user, "people", "approve", record=emp).allowed

    emp_skills = query_all(
        """
        SELECT s.id AS skill_id, s.name, s.category, es.level, es.updated_at
        FROM employee_skills es
        JOIN skills s ON s.id = es.skill_id
        WHERE es.employee_id = %s
        ORDER BY s.category, s.name
        """,
        (employee_id,),
    )
    all_skills = query_all("SELECT id, name, category FROM skills WHERE is_active = TRUE ORDER BY category, name")
    departments = query_all("SELECT id, name FROM departments WHERE is_active = TRUE ORDER BY name")
    managers = query_all("SELECT id, full_name, employee_code FROM employees WHERE id <> %s ORDER BY full_name LIMIT 200", (employee_id,))

    identity_docs = query_all(
        """
        SELECT id, doc_type, number_last4, issued_on, expires_on, document_link, status, verified_at, created_at
        FROM employee_identity_docs
        WHERE employee_id = %s
        ORDER BY (status = 'active') DESC, id DESC
        """,
        (employee_id,),
    )
    emergency_contacts = query_all(
        """
        SELECT id, full_name, relationship, phone_last4, is_primary, updated_at
        FROM employee_emergency_contacts
        WHERE employee_id = %s
        ORDER BY is_primary DESC, id DESC
        """,
        (employee_id,),
    )
    payout_methods = query_all(
        """
        SELECT id, method, account_name, provider_name, account_last4, is_primary, status, approval_id, created_at
        FROM employee_payout_methods
        WHERE employee_id = %s
        ORDER BY (status = 'active') DESC, is_primary DESC, id DESC
        """,
        (employee_id,),
    )
    recent_attendance = query_all(
        """
        SELECT work_date, first_in_utc, last_out_utc, worked_minutes, late_minutes, ot_minutes, status
        FROM attendance_days
        WHERE employee_id = %s
        ORDER BY work_date DESC
        LIMIT 14
        """,
        (employee_id,),
    )
    goals = (
        query_all(
            """
            SELECT g.id, g.title, g.category, g.status, gp.label AS period_label
            FROM goals g
            JOIN goal_periods gp ON gp.id = g.period_id
            WHERE g.owner_user_id = %s
            ORDER BY g.id DESC LIMIT 20
            """,
            (emp["user_id"],),
        )
        if emp.get("user_id")
        else []
    )

    payroll_dec = decide(user, "payroll", "view", {"employee_id": emp["id"], "user_id": emp.get("user_id")})
    salary_blocked = is_employee_salary_blocked(employee_id)
    comp_visible = bool(payroll_dec.allowed and not (salary_blocked and not (can_approve or is_superadmin_user(user))))
    red_flags = query_all(
        """
        SELECT rf.*, u.full_name AS unblocked_by_name
        FROM employee_red_flags rf
        LEFT JOIN users u ON u.id = rf.unblocked_by
        WHERE rf.employee_id = %s
        ORDER BY (rf.status IN ('open', 'held_outage')) DESC, rf.detected_at DESC, rf.id DESC
        LIMIT 30
        """,
        (employee_id,),
    ) if (is_self or can_approve or is_superadmin_user(user)) else []
    pay_profiles = (
        query_all(
            "SELECT id, pay_type, base_amount, currency, per_project_basis, per_project_rate, effective_from, status FROM pay_profiles WHERE employee_id = %s ORDER BY effective_from DESC LIMIT 10",
            (employee_id,),
        )
        if comp_visible
        else []
    )
    recent_payslips = (
        query_all(
            """
            SELECT ps.id, pr.month_key, ps.net_bdt, ps.net_bdt AS net_pay, pr.status AS run_status, ps.created_at
            FROM payslips ps
            JOIN payroll_runs pr ON pr.id = ps.payroll_run_id
            WHERE ps.employee_id = %s
            ORDER BY pr.month_key DESC LIMIT 12
            """,
            (employee_id,),
        )
        if comp_visible
        else []
    )

    tab = (request.args.get("tab") or "overview").strip().lower()
    if tab not in ("overview", "skills", "attendance", "compensation", "documents", "goals", "points"):
        tab = "overview"

    points_data = get_employee_points_profile(employee_id, user)

    return render_template(
        "people_profile.html",
        emp=emp,
        active_tab=tab,
        is_self=is_self,
        can_edit=can_edit,
        can_edit_hr=can_edit_hr,
        can_approve=can_approve,
        emp_skills=emp_skills,
        all_skills=all_skills,
        departments=departments,
        managers=managers,
        identity_docs=identity_docs,
        emergency_contacts=emergency_contacts,
        payout_methods=payout_methods,
        recent_attendance=recent_attendance,
        goals=goals,
        comp_visible=comp_visible,
        salary_blocked=salary_blocked,
        red_flags=red_flags,
        pay_profiles=pay_profiles,
        recent_payslips=recent_payslips,
        points_data=points_data,
    )


@people_bp.route("/people/api/<int:employee_id>", methods=["PATCH"])
@require_module("people", "edit")
def api_update_employee(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not decide(user, "people", "edit", record=emp).allowed:
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404

    data = get_json_object()
    allowed_keys = {"display_name", "bio", "department_id", "manager_employee_id", "workstation_label", "preferred_language"}
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400

    updates: dict[str, Any] = {}
    if "display_name" in data:
        updates["display_name"] = clean_text(data["display_name"], 120, keep_newlines=False)
    if "bio" in data:
        updates["bio"] = clean_text(data["bio"], 1000, keep_newlines=True)
    if "workstation_label" in data:
        updates["workstation_label"] = clean_text(data["workstation_label"], 100, keep_newlines=False)
    if "preferred_language" in data:
        lang = str(data["preferred_language"] or "").strip().lower()
        if lang not in ALLOWED_LANGUAGES:
            return jsonify({"error": "preferred_language must be 'en' or 'bn'", "code": "validation_error"}), 400
        updates["preferred_language"] = lang
    if "department_id" in data:
        if data["department_id"] is None:
            updates["department_id"] = None
        else:
            did = bounded_int(data["department_id"], 1, 2_147_483_647)
            if not query_one("SELECT id FROM departments WHERE id = %s AND is_active = TRUE", (did,)):
                return jsonify({"error": "Department not found", "code": "not_found"}), 404
            updates["department_id"] = did
    if "manager_employee_id" in data:
        if data["manager_employee_id"] is None:
            updates["manager_employee_id"] = None
        else:
            mid = bounded_int(data["manager_employee_id"], 1, 2_147_483_647)
            if mid == employee_id:
                return jsonify({"error": "Employee cannot be their own manager", "code": "manager_cycle"}), 422
            if not query_one("SELECT id FROM employees WHERE id = %s", (mid,)):
                return jsonify({"error": "Manager employee not found", "code": "not_found"}), 404
            updates["manager_employee_id"] = mid

    if not updates:
        return jsonify({"ok": True, "employee": emp})

    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, display_name, bio, department_id, manager_employee_id, workstation_label, preferred_language FROM employees WHERE id = %s FOR UPDATE", (employee_id,))
            before = cur.fetchone()
            set_parts = [f"{col} = %s" for col in updates]
            set_parts.append("updated_at = NOW()")
            vals = list(updates.values()) + [employee_id]
            cur.execute(
                f"UPDATE employees SET {', '.join(set_parts)} WHERE id = %s RETURNING *",  # nosec B608  # columns validated against explicit allowed_keys allow-list; values bound, see docs/security/SQL_REVIEW.md
                tuple(vals),
            )
            after = cur.fetchone()
            log_audit("employee_profile_updated", "employee", employee_id, old_data=dict(before or {}), new_data=updates, cur=cur)
    except (pg_errors.RaiseException, pg_errors.CheckViolation) as exc:
        return jsonify({"error": str(exc).splitlines()[0], "code": "manager_cycle"}), 422

    return jsonify({"ok": True, "employee": after})


@people_bp.route("/people/api/<int:employee_id>/avatar", methods=["POST"])
@require_module("people", "view")
def api_upload_avatar(employee_id: int):
    # Enforce 600 KB body cap before parsing multipart payload.
    if request.content_length and request.content_length > MAX_AVATAR_UPLOAD_BYTES:
        return jsonify({"error": "Payload too large (max 600 KB)", "code": "payload_too_large"}), 413

    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not (_can_edit_employee_or_self(user, emp) and decide(user, "people", "view", record=emp).allowed):
        return jsonify({"error": "Employee not found or forbidden", "code": "forbidden"}), 403 if emp else 404

    if len(request.files) != 1 or "avatar" not in request.files:
        return jsonify({"error": "Multipart form must contain exactly one part named 'avatar'", "code": "validation_error"}), 400
    f = request.files["avatar"]
    raw_bytes = f.stream.read(MAX_AVATAR_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_AVATAR_UPLOAD_BYTES:
        return jsonify({"error": "Avatar upload exceeds 600 KB", "code": "payload_too_large"}), 413

    try:
        webp_bytes, sha256 = reencode_avatar(raw_bytes)
        store_avatar_file(webp_bytes, sha256)
    except AvatarValidationError as exc:
        return jsonify({"error": str(exc), "code": "invalid_avatar"}), 422

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE employee_avatars SET status = 'replaced' WHERE employee_id = %s AND status = 'active'", (employee_id,))
        cur.execute(
            """
            INSERT INTO employee_avatars (employee_id, sha256, mime_type, byte_size, width_px, height_px, uploaded_by, status)
            VALUES (%s, %s, 'image/webp', %s, 512, 512, %s, 'active')
            ON CONFLICT (employee_id, sha256) DO UPDATE SET
                status = 'active',
                byte_size = EXCLUDED.byte_size,
                uploaded_by = EXCLUDED.uploaded_by
            RETURNING id
            """,
            (employee_id, sha256, len(webp_bytes), user["id"]),
        )
        avatar_id = cur.fetchone()["id"]
        cur.execute("UPDATE employees SET avatar_id = %s, updated_at = NOW() WHERE id = %s", (avatar_id, employee_id))
        log_audit("employee_avatar_updated", "employee", employee_id, new_data={"avatar_id": avatar_id, "sha256": sha256, "bytes": len(webp_bytes)}, cur=cur)

    return jsonify({"ok": True, "avatar_id": avatar_id, "sha256": sha256, "url": f"/people/avatars/{sha256}.webp"}), 201


@people_bp.route("/people/api/<int:employee_id>/avatar", methods=["DELETE"])
@require_module("people", "view")
def api_delete_avatar(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not (_can_edit_employee_or_self(user, emp) and decide(user, "people", "view", record=emp).allowed):
        return jsonify({"error": "Employee not found or forbidden", "code": "forbidden"}), 403 if emp else 404

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE employee_avatars SET status = 'removed' WHERE employee_id = %s AND status = 'active'", (employee_id,))
        cur.execute("UPDATE employees SET avatar_id = NULL, updated_at = NOW() WHERE id = %s", (employee_id,))
        log_audit("employee_avatar_removed", "employee", employee_id, cur=cur)
    return jsonify({"ok": True})


@people_bp.route("/people/avatars/<sha256>.webp")
@require_login
def serve_avatar(sha256: str):
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        abort(404)
    path = avatar_storage_dir() / f"{sha256}.webp"
    if not path.is_file():
        abort(404)
    data = path.read_bytes()
    return Response(
        data,
        mimetype="image/webp",
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@people_bp.route("/people/api/<int:employee_id>/skills", methods=["PUT"])
@require_module("people", "view")
def api_update_skills(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not decide(user, "people", "view", record=emp).allowed:
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404
    has_hr_edit = decide(user, "people", "edit", record=emp).allowed
    is_self = emp.get("user_id") == user["id"]
    if not has_hr_edit and not is_self:
        return jsonify({"error": "Forbidden", "code": "forbidden"}), 403

    data = get_json_object()
    raw_skills = data.get("skills")
    if not isinstance(raw_skills, list):
        return jsonify({"error": "skills must be an array of {skill_id, level}", "code": "validation_error"}), 400

    cleaned: list[tuple[int, int]] = []
    for entry in raw_skills:
        if not isinstance(entry, dict):
            return jsonify({"error": "Each skill item must be an object", "code": "validation_error"}), 400
        sid = bounded_int(entry.get("skill_id"), 1, 2_147_483_647)
        lvl = bounded_int(entry.get("level"), 1, 5)
        cleaned.append((sid, lvl))

    with db_cursor(commit=True) as cur:
        if has_hr_edit:
            cur.execute("DELETE FROM employee_skills WHERE employee_id = %s", (employee_id,))
            for sid, lvl in cleaned:
                cur.execute("SELECT id FROM skills WHERE id = %s AND is_active = TRUE", (sid,))
                if not cur.fetchone():
                    return jsonify({"error": f"Unknown skill #{sid}", "code": "not_found"}), 404
                cur.execute(
                    """
                    INSERT INTO employee_skills (employee_id, skill_id, level, endorsed_by, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (employee_id, skill_id) DO UPDATE SET level = EXCLUDED.level, endorsed_by = EXCLUDED.endorsed_by, updated_at = NOW()
                    """,
                    (employee_id, sid, lvl, user["id"] if not is_self else None),
                )
        else:
            # Self-edit without people.edit can only adjust levels on existing assigned skills.
            for sid, lvl in cleaned:
                cur.execute(
                    "UPDATE employee_skills SET level = %s, updated_at = NOW() WHERE employee_id = %s AND skill_id = %s",
                    (lvl, employee_id, sid),
                )
        log_audit("employee_skills_updated", "employee", employee_id, new_data={"count": len(cleaned)}, cur=cur)
    return jsonify({"ok": True})


@people_bp.route("/people/api/<int:employee_id>/identity-docs", methods=["POST"])
@require_module("people", "approve")
@require_recent_auth
def api_add_identity_doc(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not decide(user, "people", "approve", record=emp).allowed:
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404

    data = get_json_object()
    allowed_keys = {"doc_type", "number", "issued_on", "expires_on", "document_link"}
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400

    doc_type = str(data.get("doc_type") or "").strip().lower()
    if doc_type not in ALLOWED_DOC_TYPES:
        return jsonify({"error": "Invalid doc_type", "code": "validation_error"}), 400
    raw_number = clean_text(data.get("number"), 120, keep_newlines=False)
    if not raw_number:
        return jsonify({"error": "Document number is required", "code": "validation_error"}), 400

    doc_link = clean_text(data.get("document_link"), 500, keep_newlines=False)
    if doc_link and not is_valid_external_link(doc_link, require_https=True):
        return jsonify({"error": "document_link must be a valid https:// URL", "code": "validation_error"}), 400

    try:
        issued_on = date.fromisoformat(data["issued_on"]) if data.get("issued_on") else None
        expires_on = date.fromisoformat(data["expires_on"]) if data.get("expires_on") else None
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid date format; expected YYYY-MM-DD", "code": "validation_error"}), 400
    if issued_on and expires_on and expires_on <= issued_on:
        return jsonify({"error": "expires_on must be after issued_on", "code": "validation_error"}), 400

    idem_key = (request.headers.get("Idempotency-Key") or "").strip()[:128]
    encrypted_num = encrypt_sensitive_field(raw_number, force=True)
    last4 = _extract_last4(raw_number)

    with db_cursor(commit=True) as cur:
        if idem_key:
            prov = f"people_idoc:{employee_id}:{user['id']}"
            cur.execute(
                """
                INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json)
                VALUES (%s, %s, 'identity_doc', %s)
                ON CONFLICT (provider, idempotency_key) DO NOTHING
                RETURNING id
                """,
                (prov, idem_key, Jsonb({"doc_type": doc_type, "last4": last4})),
            )
            if cur.fetchone() is None:
                cur.execute(
                    "SELECT id, doc_type, number_last4, status, created_at FROM employee_identity_docs WHERE employee_id = %s AND doc_type = %s ORDER BY id DESC LIMIT 1",
                    (employee_id, doc_type),
                )
                return jsonify({"ok": True, "deduplicated": True, "identity_doc": cur.fetchone()}), 200

        if doc_type != "other":
            cur.execute(
                "UPDATE employee_identity_docs SET status = 'superseded' WHERE employee_id = %s AND doc_type = %s AND status = 'active'",
                (employee_id, doc_type),
            )
        cur.execute(
            """
            INSERT INTO employee_identity_docs
                (employee_id, doc_type, number_encrypted, number_last4, issued_on, expires_on, document_link, verified_by, verified_at, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), 'active', %s)
            RETURNING id, employee_id, doc_type, number_last4, issued_on, expires_on, document_link, status, created_at
            """,
            (employee_id, doc_type, encrypted_num, last4, issued_on, expires_on, doc_link, user["id"], user["id"]),
        )
        doc_row = cur.fetchone()
        log_audit("identity_doc_added", "employee_identity_doc", doc_row["id"], new_data={"employee_id": employee_id, "doc_type": doc_type, "last4": last4}, cur=cur)

    return jsonify({"ok": True, "identity_doc": doc_row}), 201


@people_bp.route("/people/api/<int:employee_id>/identity-docs/<int:doc_id>/reveal", methods=["GET"])
@require_module("people", "approve")
@require_recent_auth
def api_reveal_identity_doc(employee_id: int, doc_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not decide(user, "people", "approve", record=emp).allowed:
        return jsonify({"error": "Employee not found", "code": "not_found"}), 404

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT id, doc_type, number_encrypted, number_last4 FROM employee_identity_docs WHERE id = %s AND employee_id = %s",
            (doc_id, employee_id),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Identity document not found", "code": "not_found"}), 404
        plain = decrypt_sensitive_field(str(row["number_encrypted"]), strict=True)
        log_audit("identity_doc_revealed", "employee_identity_doc", doc_id, new_data={"employee_id": employee_id, "doc_type": row["doc_type"]}, cur=cur)

    resp = jsonify({"ok": True, "doc_id": doc_id, "doc_type": row["doc_type"], "number": plain})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@people_bp.route("/people/api/<int:employee_id>/payout-methods", methods=["POST"])
@require_module("people", "view")
@require_recent_auth
def api_request_payout_method(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not (_can_edit_employee_or_self(user, emp) and decide(user, "people", "view", record=emp).allowed):
        return jsonify({"error": "Forbidden", "code": "forbidden"}), 403 if emp else 404

    data = get_json_object()
    allowed_keys = {"method", "account_name", "provider_name", "account_number", "routing_number", "is_primary", "reason"}
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400

    method = str(data.get("method") or "").strip().lower()
    if method not in ALLOWED_PAYOUT_METHODS:
        return jsonify({"error": "Invalid payout method", "code": "validation_error"}), 400
    acct_name = clean_text(data.get("account_name"), 120, keep_newlines=False)
    prov_name = clean_text(data.get("provider_name"), 120, keep_newlines=False)
    acct_num = clean_text(data.get("account_number"), 120, keep_newlines=False)
    routing_num = clean_text(data.get("routing_number"), 120, keep_newlines=False)
    is_primary = bool(data.get("is_primary", True))
    reason = clean_text(data.get("reason"), 300, keep_newlines=False) or f"Add {method} payout method"

    if method != "cash" and not acct_num:
        return jsonify({"error": "account_number is required for non-cash payout methods", "code": "validation_error"}), 400

    enc_acct = encrypt_sensitive_field(acct_num, force=True) if acct_num else ""
    enc_routing = encrypt_sensitive_field(routing_num, force=True) if routing_num else ""
    last4 = _extract_last4(acct_num)
    idem_key = (request.headers.get("Idempotency-Key") or "").strip()[:128]

    try:
        with db_cursor(commit=True) as cur:
            if idem_key:
                prov = f"people_pm:{employee_id}:{user['id']}"
                cur.execute(
                    """
                    INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json)
                    VALUES (%s, %s, 'payout_method', %s)
                    ON CONFLICT (provider, idempotency_key) DO NOTHING
                    RETURNING id
                    """,
                    (prov, idem_key, Jsonb({"method": method, "last4": last4})),
                )
                if cur.fetchone() is None:
                    cur.execute(
                        "SELECT id, method, provider_name, account_name, account_last4, is_primary, status, approval_id FROM employee_payout_methods WHERE employee_id = %s ORDER BY id DESC LIMIT 1",
                        (employee_id,),
                    )
                    existing_pm = cur.fetchone()
                    return jsonify({"ok": True, "deduplicated": True, "payout_method": existing_pm, "approval_id": existing_pm["approval_id"] if existing_pm else None}), 202

            cur.execute(
                """
                INSERT INTO employee_payout_methods
                    (employee_id, method, account_name, provider_name, account_number_encrypted, account_last4, routing_number_encrypted, is_primary, status, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
                RETURNING id, employee_id, method, account_name, provider_name, account_last4, is_primary, status, created_at
                """,
                (employee_id, method, acct_name, prov_name, enc_acct, last4, enc_routing, is_primary, user["id"]),
            )
            pm = cur.fetchone()
            appr_id = create_approval_request(
                entity_type="employee_payout_method",
                entity_id=pm["id"],
                action_type="payout_method_change",
                payload={
                    "employee_id": employee_id,
                    "method": method,
                    "provider_name": prov_name,
                    "account_name": acct_name,
                    "bank_account_number": acct_num,
                    "is_primary": is_primary,
                },
                reason=reason,
                creator_id=user["id"],
                cur=cur,
            )
            cur.execute("UPDATE employee_payout_methods SET approval_id = %s WHERE id = %s", (appr_id, pm["id"]))
            pm["approval_id"] = appr_id
            log_audit(
                "payout_method_requested",
                "employee_payout_method",
                pm["id"],
                new_data={"employee_id": employee_id, "method": method, "last4": last4, "approval_id": appr_id},
                cur=cur,
            )
    except PendingApprovalConflict as exc:
        return jsonify({"error": str(exc), "code": "approval_conflict"}), 409

    return jsonify({"ok": True, "payout_method": pm, "approval_id": appr_id, "status": "pending"}), 202


@people_bp.route("/people/api/<int:employee_id>/emergency-contacts", methods=["POST"])
@require_module("people", "view")
def api_add_emergency_contact(employee_id: int):
    user = g.current_user
    emp = _load_employee(employee_id)
    if not emp or not (_can_edit_employee_or_self(user, emp) and decide(user, "people", "view", record=emp).allowed):
        return jsonify({"error": "Forbidden", "code": "forbidden"}), 403 if emp else 404

    data = get_json_object()
    allowed_keys = {"full_name", "relationship", "phone", "is_primary"}
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400

    full_name = clean_text(data.get("full_name"), 120, keep_newlines=False)
    relationship = clean_text(data.get("relationship"), 60, keep_newlines=False) or "family"
    phone = clean_text(data.get("phone"), 40, keep_newlines=False)
    is_primary = bool(data.get("is_primary", False))
    if not full_name or not phone:
        return jsonify({"error": "full_name and phone are required", "code": "validation_error"}), 400

    enc_phone = encrypt_sensitive_field(phone, force=True)
    last4 = _extract_last4(phone)

    with db_cursor(commit=True) as cur:
        if is_primary:
            cur.execute("UPDATE employee_emergency_contacts SET is_primary = FALSE WHERE employee_id = %s AND is_primary = TRUE", (employee_id,))
        cur.execute(
            """
            INSERT INTO employee_emergency_contacts
                (employee_id, full_name, relationship, phone_encrypted, phone_last4, is_primary)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, employee_id, full_name, relationship, phone_last4, is_primary, updated_at
            """,
            (employee_id, full_name, relationship, enc_phone, last4, is_primary),
        )
        ec = cur.fetchone()
        log_audit("emergency_contact_added", "employee", employee_id, new_data={"contact_id": ec["id"], "last4": last4}, cur=cur)

    return jsonify({"ok": True, "emergency_contact": ec}), 201


@people_bp.route("/people/api/departments", methods=["GET"])
@require_module("people", "view")
def api_list_departments():
    rows = query_all("SELECT id, name, head_employee_id, is_active, created_at FROM departments WHERE is_active = TRUE ORDER BY name")
    return jsonify({"ok": True, "departments": rows})


@people_bp.route("/people/api/departments", methods=["POST"])
@require_module("people", "manage_settings")
def api_create_department():
    data = get_json_object()
    name = clean_text(data.get("name"), 60, keep_newlines=False)
    if len(name) < 2:
        return jsonify({"error": "Department name must be between 2 and 60 characters", "code": "validation_error"}), 400
    head_id = bounded_int(data.get("head_employee_id"), 1, 2_147_483_647, default=None) if data.get("head_employee_id") else None
    if head_id is not None and not query_one("SELECT id FROM employees WHERE id = %s", (head_id,)):
        return jsonify({"error": "head_employee_id not found", "code": "not_found"}), 404
    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO departments (name, head_employee_id) VALUES (%s, %s) RETURNING *",
                (name, head_id),
            )
            dept = cur.fetchone()
            log_audit("department_created", "department", dept["id"], new_data={"name": name}, cur=cur)
    except pg_errors.UniqueViolation:
        return jsonify({"error": "Department already exists", "code": "conflict"}), 409
    return jsonify({"ok": True, "department": dept}), 201


# ---------------------------------------------------------------------------
# Red Flags & Salary Hold Queue (Sections 3.5 & 4.2.1)
# ---------------------------------------------------------------------------
@people_bp.route("/people/red-flags", methods=["GET"])
@require_module("people", "approve")
def people_red_flags_page():
    from app.red_flags import ABSENCE_TREATMENTS, MANUAL_FLAG_TYPES, RED_FLAG_CATEGORIES

    status_filter = clean_text(request.args.get("status") or "", 24, keep_newlines=False).lower()
    if status_filter not in ("", "open", "held_outage", "unblocked", "voided"):
        status_filter = ""
    if status_filter:
        flags = query_all(
            """
            SELECT rf.*, e.full_name, e.employee_code, e.department, u.full_name AS unblocked_by_name
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            LEFT JOIN users u ON u.id = rf.unblocked_by
            WHERE rf.status = %s
            ORDER BY rf.detected_at DESC, rf.id DESC
            LIMIT 200
            """,
            (status_filter,),
        )
    else:
        flags = query_all(
            """
            SELECT rf.*, e.full_name, e.employee_code, e.department, u.full_name AS unblocked_by_name
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            LEFT JOIN users u ON u.id = rf.unblocked_by
            ORDER BY (rf.status IN ('open', 'held_outage')) DESC, rf.detected_at DESC, rf.id DESC
            LIMIT 200
            """
        )
    employees = query_all("SELECT id, full_name, employee_code FROM employees WHERE status = 'active' ORDER BY full_name")
    return render_template(
        "red_flags.html",
        flags=flags,
        employees=employees,
        status_filter=status_filter,
        categories=RED_FLAG_CATEGORIES,
        treatments=ABSENCE_TREATMENTS,
        manual_types=MANUAL_FLAG_TYPES,
    )


@people_bp.route("/people/api/red-flags", methods=["GET"])
@require_module("people", "approve")
def api_list_red_flags():
    flags = query_all(
        """
        SELECT rf.*, e.full_name, e.employee_code
        FROM employee_red_flags rf
        JOIN employees e ON e.id = rf.employee_id
        ORDER BY (rf.status IN ('open', 'held_outage')) DESC, rf.detected_at DESC, rf.id DESC
        LIMIT 200
        """
    )
    return jsonify({"ok": True, "red_flags": flags})


@people_bp.route("/people/api/red-flags", methods=["POST"])
@require_module("people", "approve")
@require_recent_auth
def api_create_red_flag():
    from app.red_flags import create_manual_red_flag

    data = get_json_object()
    allowed = {"employee_id", "flag_type", "work_date", "blocks_salary", "reason"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    try:
        emp_id = int(data.get("employee_id"))
        wd = date.fromisoformat(str(data["work_date"])) if data.get("work_date") else None
    except (TypeError, ValueError):
        return jsonify({"error": "Valid employee_id and work_date required", "code": "validation_error"}), 400
    try:
        rf = create_manual_red_flag(
            emp_id,
            str(data.get("flag_type") or "manual_hr").strip(),
            str(data.get("reason") or ""),
            g.current_user["id"],
            work_date=wd,
            blocks_salary=bool(data.get("blocks_salary", True)),
        )
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "red_flag": rf})


# ---------------------------------------------------------------------------
# ERP v3 Phase 2: Points Leaderboard, Manual Adjustments & Cause Disputes
# ---------------------------------------------------------------------------

def _normalize_month_key(raw: str | None) -> str:
    mk = (raw or "").strip() or today_dhaka().strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mk):
        raise ValueError("month must be in YYYY-MM format")
    return mk


def _can_request_points_adjustment(user: dict[str, Any] | None) -> bool:
    if not user:
        return False
    return bool(
        is_superadmin_user(user)
        or has_permission(user, "people", "edit")
        or has_permission(user, "people", "approve")
        or has_permission(user, "production", "approve")
    )


@people_bp.route("/points", methods=["GET"])
@require_login
def points_leaderboard_page():
    user = g.current_user
    try:
        month_key = _normalize_month_key(request.args.get("month"))
    except ValueError:
        month_key = today_dhaka().strftime("%Y-%m")
    board = get_leaderboard(month_key, user)
    employees = query_all("SELECT id, full_name, employee_code FROM employees WHERE status = 'active' ORDER BY full_name")
    can_decide_disputes = is_superadmin_user(user) or has_permission(user, "people", "approve")
    open_disputes = (
        query_all(
            """
            SELECT pd.*, e.full_name AS employee_name, d.title AS deliverable_title,
                   r.cause, r.cause_set_by
            FROM point_disputes pd
            JOIN employees e ON e.id = pd.employee_id
            JOIN deliverables d ON d.id = pd.deliverable_id
            LEFT JOIN revisions r ON r.id = pd.revision_id
            WHERE pd.status = 'open'
            ORDER BY pd.created_at DESC, pd.id DESC
            LIMIT 100
            """
        )
        if can_decide_disputes
        else []
    )
    return render_template(
        "points.html",
        board=board,
        month_key=month_key,
        employees=employees,
        can_request_adjustment=_can_request_points_adjustment(user),
        can_decide_disputes=can_decide_disputes,
        open_disputes=open_disputes,
    )


@people_bp.route("/points/api/leaderboard", methods=["GET"])
@require_login
def api_points_leaderboard():
    try:
        month_key = _normalize_month_key(request.args.get("month"))
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    board = get_leaderboard(month_key, g.current_user)
    return jsonify({"ok": True, **board})


@people_bp.route("/points/api/adjustments", methods=["POST"])
@require_login
def api_request_points_adjustment():
    user = g.current_user
    if not _can_request_points_adjustment(user):
        return jsonify({"error": "Forbidden: people.edit, people.approve, or production.approve required"}), 403
    if not is_gamification_active():
        return jsonify({"error": "Gamification engine is currently off", "code": "disabled"}), 409

    data = get_json_object()
    try:
        emp_id = bounded_int(data.get("employee_id"), 1, 2**31 - 1)
    except (ValueError, TypeError):
        return jsonify({"error": "Valid employee_id is required"}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s AND status = 'active'", (emp_id,)):
        return jsonify({"error": "Active employee not found"}), 404
    with db_cursor() as cur:
        beneficiary_uid = employee_user_id(cur, emp_id)
    if beneficiary_uid == user["id"]:
        return jsonify({"error": "You cannot request a points adjustment for your own employee record", "code": "self_request"}), 403

    try:
        pts = Decimal(str(data.get("points"))).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return jsonify({"error": "points must be numeric"}), 400
    if pts == Decimal("0.00") or pts < Decimal("-500.00") or pts > Decimal("500.00"):
        return jsonify({"error": "points adjustment must be non-zero between -500 and 500"}), 400

    reason = clean_text(data.get("reason") or "", 500)
    if len(reason) < 5:
        return jsonify({"error": "A reason (5+ characters) is required"}), 400

    fp = request_fingerprint("points_adj", emp_id, str(pts), reason, user["id"])
    try:
        approval_id = create_approval_request(
            entity_type="points_adjustment",
            entity_id=emp_id,
            action_type="points_adjustment",
            payload={"employee_id": emp_id, "points": str(pts), "reason": reason},
            reason=reason,
            creator_id=user["id"],
            fingerprint=fp,
        )
    except PendingApprovalConflict as exc:
        return jsonify({"error": str(exc), "pending_approval_id": exc.approval_id}), 409
    return jsonify({"ok": True, "pending_approval_id": approval_id, "status": "pending"}), 202


@people_bp.route("/points/api/disputes", methods=["GET"])
@require_module("people", "approve")
def api_list_points_disputes():
    status_f = clean_text(request.args.get("status") or "open", 20, keep_newlines=False).lower()
    if status_f not in ("open", "reinstated", "upheld", "all"):
        status_f = "open"
    rows = query_all(
        """
        SELECT pd.*, e.full_name AS employee_name, d.title AS deliverable_title,
               r.cause, r.cause_set_by
        FROM point_disputes pd
        JOIN employees e ON e.id = pd.employee_id
        JOIN deliverables d ON d.id = pd.deliverable_id
        LEFT JOIN revisions r ON r.id = pd.revision_id
        WHERE (%s = 'all' OR pd.status = %s)
        ORDER BY pd.created_at DESC, pd.id DESC
        LIMIT 200
        """,
        (status_f, status_f),
    )
    return jsonify({"ok": True, "disputes": rows})


@people_bp.route("/points/api/disputes", methods=["POST"])
@require_login
def api_contest_points_dispute():
    if not is_gamification_active():
        return jsonify({"error": "Gamification engine is currently off", "code": "disabled"}), 409
    data = get_json_object()
    try:
        deliv_id = bounded_int(data.get("deliverable_id"), 1, 2**31 - 1)
    except (ValueError, TypeError):
        return jsonify({"error": "Valid deliverable_id is required"}), 400
    note = clean_text(data.get("note") or "", 2000)
    try:
        dispute = contest_deliverable_cause(deliv_id, g.current_user["id"], note)
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        msg = str(exc)
        status_code = 409 if "already contested" in msg else 400
        return jsonify({"error": msg, "code": "conflict" if status_code == 409 else "validation_error"}), status_code
    return jsonify({"ok": True, "dispute": dispute}), 201


@people_bp.route("/points/api/disputes/<int:dispute_id>/decide", methods=["POST"])
@require_module("people", "approve")
def api_decide_points_dispute(dispute_id: int):
    data = get_json_object()
    decision = clean_text(data.get("decision") or "", 20, keep_newlines=False)
    note = clean_text(data.get("note") or "", 1000)
    try:
        res = decide_points_dispute(dispute_id, decision, g.current_user["id"], note)
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        msg = str(exc)
        status_code = 409 if "already decided" in msg else 400
        return jsonify({"error": msg, "code": "conflict" if status_code == 409 else "validation_error"}), status_code
    return jsonify({"ok": True, **res}), 201


@people_bp.route("/people/api/red-flags/<int:flag_id>/confirm", methods=["POST"])
@require_module("people", "approve")
@require_recent_auth
def api_confirm_red_flag(flag_id: int):
    from app.red_flags import confirm_red_flag

    try:
        rf = confirm_red_flag(flag_id, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "conflict"}), 409
    return jsonify({"ok": True, "red_flag": rf})


@people_bp.route("/people/api/red-flags/<int:flag_id>/unblock", methods=["POST"])
@require_module("people", "approve")
@require_recent_auth
def api_unblock_red_flag(flag_id: int):
    from app.red_flags import unblock_red_flag

    user = g.current_user
    if not user.get("totp_enabled"):
        return jsonify({"error": "MFA enrollment is required to unblock a salary hold red flag", "code": "mfa_required"}), 403

    data = get_json_object()
    allowed = {"category", "unblock_category", "absence_treatment", "reason", "unblock_reason", "punch_correction_id"}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        return jsonify({"error": f"Unknown fields: {', '.join(unknown)}", "code": "unknown_fields"}), 400
    pc_id = bounded_int(data.get("punch_correction_id"), 1, 2_147_483_647, default=None) if data.get("punch_correction_id") else None
    try:
        res = unblock_red_flag(
            flag_id,
            user["id"],
            str(data.get("unblock_category") or data.get("category") or "").strip(),
            str(data.get("absence_treatment") or "").strip(),
            str(data.get("unblock_reason") or data.get("reason") or ""),
            punch_correction_id=pc_id,
        )
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, **res})


@people_bp.route("/people/api/red-flags/<int:flag_id>/void", methods=["POST"])
@require_module("people", "approve")
@require_recent_auth
def api_void_red_flag(flag_id: int):
    from app.red_flags import void_red_flag

    data = get_json_object()
    try:
        rf = void_red_flag(flag_id, g.current_user["id"], str(data.get("reason") or data.get("voided_reason") or ""))
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "red_flag": rf})


@people_bp.route("/people/api/red-flags/<int:flag_id>/respond", methods=["POST"])
@require_module("people", "view")
def api_respond_red_flag(flag_id: int):
    from app.red_flags import respond_red_flag

    data = get_json_object()
    try:
        rf = respond_red_flag(flag_id, g.current_user["id"], str(data.get("response") or data.get("employee_response") or ""))
    except LookupError as exc:
        return jsonify({"error": str(exc), "code": "not_found"}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "code": "forbidden"}), 403
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "validation_error"}), 400
    return jsonify({"ok": True, "red_flag": rf})
