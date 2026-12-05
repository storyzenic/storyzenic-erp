"""Hardware & Software License Assets blueprint."""
from __future__ import annotations

from psycopg import errors as pg_errors
from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.utils import d2

assets_bp = Blueprint("assets", __name__)


@assets_bp.route("/assets")
@require_module("assets", "view")
def assets_home():
    hardware = query_all(
        """
        SELECT h.*, e.full_name AS holder_name
        FROM hardware_assets h
        LEFT JOIN employees e ON e.id = h.current_holder_id
        ORDER BY h.asset_tag
        """
    )
    maintenance = query_all(
        """
        SELECT m.*, h.asset_tag, h.brand_model
        FROM asset_maintenance m
        JOIN hardware_assets h ON h.id = m.asset_id
        ORDER BY m.id DESC
        """
    )
    licenses = query_all(
        """
        SELECT l.*, s.vendor_name, s.renewal_date, e.full_name AS assigned_name
        FROM licenses l
        JOIN subscriptions s ON s.id = l.subscription_id
        LEFT JOIN employees e ON e.id = l.assigned_employee_id
        ORDER BY l.id DESC
        """
    )
    employees = query_all("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY full_name")
    subs = query_all("SELECT id, vendor_name FROM subscriptions WHERE status = 'active' ORDER BY vendor_name")
    bookings = query_all(
        """
        SELECT ab.*, h.asset_tag, h.brand_model, e.full_name AS employee_name, d.title AS deliverable_title
        FROM asset_bookings ab
        JOIN hardware_assets h ON h.id = ab.asset_id
        JOIN employees e ON e.id = ab.employee_id
        LEFT JOIN deliverables d ON d.id = ab.deliverable_id
        ORDER BY ab.start_at ASC, ab.id DESC
        """
    )
    deliverables = query_all("SELECT id, title FROM deliverables WHERE stage <> 'final_delivery' ORDER BY id DESC LIMIT 40")
    assignments = query_all(
        """
        SELECT aa.*, h.asset_tag, h.brand_model, e.full_name AS employee_name
        FROM asset_assignments aa
        JOIN hardware_assets h ON h.id = aa.asset_id
        JOIN employees e ON e.id = aa.employee_id
        ORDER BY aa.id DESC LIMIT 40
        """
    )
    return render_template(
        "assets.html",
        hardware=hardware,
        maintenance=maintenance,
        licenses=licenses,
        employees=employees,
        subs=subs,
        bookings=bookings,
        deliverables=deliverables,
        assignments=assignments,
    )


@assets_bp.route("/assets/api/hardware", methods=["POST"])
@require_module("assets", "create")
def api_create_hardware():
    data = request.get_json(silent=True) or {}
    tag = (data.get("asset_tag") or "").strip()
    model = (data.get("brand_model") or "").strip()
    if not tag or not model:
        return jsonify({"error": "asset_tag and brand_model required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO hardware_assets (asset_tag, category, brand_model, serial_number, purchase_cost_bdt, specs_note)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                tag,
                data.get("category", "Workstation"),
                model,
                (data.get("serial_number") or "").strip(),
                d2(data.get("purchase_cost_bdt", 0)),
                (data.get("specs_note") or "").strip(),
            ),
        )
        hw = cur.fetchone()
    log_audit("hardware_created", "hardware_asset", hw["id"], new_data={"asset_tag": tag})
    return jsonify({"ok": True, "hardware": hw}), 201


@assets_bp.route("/assets/api/hardware/<int:asset_id>/assign", methods=["POST"])
@require_module("assets", "edit")
def api_handover_return(asset_id: int):
    data = request.get_json(silent=True) or {}
    action = data.get("action", "handover")
    emp_id = data.get("employee_id")
    if action not in ("handover", "return") or not emp_id:
        return jsonify({"error": "action (handover|return) and employee_id required"}), 400
    try:
        emp_id_int = int(emp_id)
    except (TypeError, ValueError):
        return jsonify({"error": "employee_id must be an integer"}), 400
    if not query_one("SELECT id FROM hardware_assets WHERE id = %s", (asset_id,)):
        return jsonify({"error": "Hardware asset not found"}), 404
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id_int,)):
        return jsonify({"error": "Employee not found"}), 404
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO asset_assignments (asset_id, employee_id, action, condition_note, recorded_by) VALUES (%s, %s, %s, %s, %s)",
            (asset_id, emp_id_int, action, (data.get("condition_note") or "").strip(), g.current_user["id"]),
        )
        if action == "handover":
            cur.execute("UPDATE hardware_assets SET status = 'assigned', current_holder_id = %s WHERE id = %s", (emp_id_int, asset_id))
        else:
            cur.execute("UPDATE hardware_assets SET status = 'available', current_holder_id = NULL WHERE id = %s", (asset_id,))
    log_audit(f"hardware_{action}", "hardware_asset", asset_id, new_data={"employee_id": emp_id_int})
    return jsonify({"ok": True})


@assets_bp.route("/assets/api/hardware/<int:asset_id>/maintenance", methods=["POST"])
@require_module("assets", "create")
def api_log_maintenance(asset_id: int):
    data = request.get_json(silent=True) or {}
    issue = (data.get("issue_description") or "").strip()
    if not issue:
        return jsonify({"error": "issue_description required"}), 400
    if not query_one("SELECT id FROM hardware_assets WHERE id = %s", (asset_id,)):
        return jsonify({"error": "Hardware asset not found"}), 404
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO asset_maintenance (asset_id, issue_description, cost_bdt, recorded_by) VALUES (%s, %s, %s, %s) RETURNING *",
            (asset_id, issue, d2(data.get("cost_bdt", 0)), g.current_user["id"]),
        )
        m = cur.fetchone()
    return jsonify({"ok": True, "maintenance": m}), 201


@assets_bp.route("/assets/api/licenses", methods=["POST"])
@require_module("assets", "create")
def api_assign_license():
    data = request.get_json(silent=True) or {}
    try:
        sub_id = int(data.get("subscription_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "subscription_id must be an integer"}), 400
    sub = query_one("SELECT vendor_name FROM subscriptions WHERE id = %s", (sub_id,))
    if not sub:
        return jsonify({"error": "Subscription not found"}), 404
    emp_id = data.get("employee_id") or None
    if emp_id is not None:
        try:
            emp_id = int(emp_id)
        except (TypeError, ValueError):
            return jsonify({"error": "employee_id must be an integer"}), 400
        if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
            return jsonify({"error": "Employee not found"}), 404
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO licenses (subscription_id, software_name, seat_email_or_key, assigned_employee_id) VALUES (%s, %s, %s, %s) RETURNING *",
            (sub_id, sub["vendor_name"], (data.get("seat_email_or_key") or "").strip(), emp_id),
        )
        lic = cur.fetchone()
    return jsonify({"ok": True, "license": lic}), 201


@assets_bp.route("/assets/api/bookings", methods=["POST"])
@require_module("assets", "create")
def api_create_booking():
    """Reserve a workstation/equipment slot with overlap conflict rejection (farmerswife/Cirkus pattern)."""
    from datetime import datetime, timezone

    data = request.get_json(silent=True) or {}
    asset_id = data.get("asset_id")
    emp_id = data.get("employee_id")
    start_raw = (data.get("start_at") or "").strip()
    end_raw = (data.get("end_at") or "").strip()
    if not asset_id or not emp_id or not start_raw or not end_raw:
        return jsonify({"error": "asset_id, employee_id, start_at, and end_at are required"}), 400
    try:
        start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
    except Exception:
        return jsonify({"error": "Invalid ISO datetime format for start_at / end_at"}), 400
    if end_dt <= start_dt:
        return jsonify({"error": "end_at must be after start_at"}), 400

    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM hardware_assets WHERE id = %s FOR UPDATE", (asset_id,))
            if not cur.fetchone():
                return jsonify({"error": "Hardware asset not found"}), 404
            cur.execute(
                """
                SELECT ab.id, ab.start_at, ab.end_at, e.full_name AS holder
                FROM asset_bookings ab
                JOIN employees e ON e.id = ab.employee_id
                WHERE ab.asset_id = %s
                  AND ab.status IN ('confirmed', 'in_use')
                  AND ab.start_at < %s
                  AND ab.end_at > %s
                LIMIT 1
                """,
                (asset_id, end_dt, start_dt),
            )
            conflict = cur.fetchone()
            if conflict:
                return jsonify({
                    "error": f"Double-booking conflict: already reserved by {conflict['holder']} during this window.",
                    "conflict_booking_id": conflict["id"],
                }), 409
            cur.execute(
                """
                INSERT INTO asset_bookings (asset_id, employee_id, deliverable_id, project_title, start_at, end_at, status, notes, booked_by)
                VALUES (%s, %s, %s, %s, %s, %s, 'confirmed', %s, %s)
                RETURNING *
                """,
                (
                    asset_id,
                    emp_id,
                    data.get("deliverable_id") or None,
                    (data.get("project_title") or "").strip(),
                    start_dt,
                    end_dt,
                    (data.get("notes") or "").strip(),
                    g.current_user["id"],
                ),
            )
            bk = cur.fetchone()
    except pg_errors.ExclusionViolation:
        return jsonify({"error": "Double-booking conflict: asset is already reserved during this window."}), 409
    log_audit("asset_booked", "asset_booking", bk["id"], new_data={"asset_id": asset_id, "employee_id": emp_id})
    return jsonify({"ok": True, "booking": bk}), 201


@assets_bp.route("/assets/api/bookings/<int:booking_id>/status", methods=["POST"])
@require_module("assets", "edit")
def api_update_booking_status(booking_id: int):
    data = request.get_json(silent=True) or {}
    st = data.get("status")
    if st not in ("confirmed", "in_use", "completed", "cancelled"):
        return jsonify({"error": "Invalid status"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE asset_bookings SET status = %s WHERE id = %s RETURNING *", (st, booking_id))
        bk = cur.fetchone()
    if not bk:
        return jsonify({"error": "Booking not found"}), 404
    log_audit("asset_booking_status", "asset_booking", booking_id, new_data={"status": st})
    return jsonify({"ok": True, "booking": bk})
