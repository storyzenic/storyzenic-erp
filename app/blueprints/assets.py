"""Hardware & Software License Assets blueprint."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from cryptography.fernet import InvalidToken
from psycopg import errors as pg_errors
from flask import Blueprint, g, jsonify, render_template, request

from app.audit import log_audit
from app.blueprints.accounting import approval_threshold_bdt, post_balanced_journal
from app.crypto_vault import _derive_fernet, mask_secret
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission, require_module
from app.utils import d2, today_dhaka

LEDGER_CASH_CODES = ("1010", "1020", "1030")

assets_bp = Blueprint("assets", __name__)

MAX_BOOKING_HOURS = 24 * 30
LICENSE_ENC_PREFIX = "enc:v1:"


def _encrypt_license_secret(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw or raw.startswith(LICENSE_ENC_PREFIX):
        return raw
    return LICENSE_ENC_PREFIX + _derive_fernet().encrypt(raw.encode("utf-8")).decode("utf-8")


def _license_display(raw: str) -> str:
    """Never render license keys / seat credentials in clear text; plaintext legacy rows are masked too."""
    if (raw or "").startswith(LICENSE_ENC_PREFIX):
        try:
            return mask_secret(_derive_fernet().decrypt(raw[len(LICENSE_ENC_PREFIX):].encode("utf-8")).decode("utf-8"))
        except (InvalidToken, ValueError):
            return "••••"
    if "@" in (raw or ""):
        return raw
    return mask_secret(raw)


@assets_bp.route("/assets")
@require_module("assets", "view")
def assets_home():
    hardware = query_all(
        """
        SELECT h.*, e.full_name AS holder_name
        FROM hardware_assets h
        LEFT JOIN employees e ON e.id = h.current_holder_id
        ORDER BY h.asset_tag
        LIMIT 500
        """
    )
    maintenance = query_all(
        """
        SELECT m.*, h.asset_tag, h.brand_model
        FROM asset_maintenance m
        JOIN hardware_assets h ON h.id = m.asset_id
        ORDER BY m.id DESC
        LIMIT 200
        """
    )
    licenses = query_all(
        """
        SELECT l.*, s.vendor_name, s.renewal_date, e.full_name AS assigned_name
        FROM licenses l
        JOIN subscriptions s ON s.id = l.subscription_id
        LEFT JOIN employees e ON e.id = l.assigned_employee_id
        ORDER BY l.id DESC
        LIMIT 500
        """
    )
    for lic in licenses:
        lic["seat_email_or_key"] = _license_display(lic["seat_email_or_key"])
    employees = query_all("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY full_name")
    subs = query_all("SELECT id, vendor_name FROM subscriptions WHERE status = 'active' ORDER BY vendor_name")
    bookings = query_all(
        """
        SELECT ab.*, h.asset_tag, h.brand_model, e.full_name AS employee_name, d.title AS deliverable_title
        FROM asset_bookings ab
        JOIN hardware_assets h ON h.id = ab.asset_id
        JOIN employees e ON e.id = ab.employee_id
        LEFT JOIN deliverables d ON d.id = ab.deliverable_id
        WHERE ab.end_at >= (NOW() - INTERVAL '30 days')
        ORDER BY ab.start_at ASC, ab.id DESC
        LIMIT 300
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


class AssetCostError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _post_asset_cost(cur, cost: Decimal, debit_code: str, cash_code: str, reference_type: str, reference_id: int, description: str) -> int:
    """Optional ledger posting of an asset cost (DR 1500 hardware / 5400 maintenance, CR cash); small amounts only, large ones go through POs."""
    if not has_permission(g.current_user, "accounting", "create"):
        raise AssetCostError("Posting asset costs to the ledger requires accounting create permission", 403)
    if cash_code not in LEDGER_CASH_CODES:
        raise AssetCostError(f"payment_account_code must be one of {', '.join(LEDGER_CASH_CODES)}", 400)
    if cost > approval_threshold_bdt("expense_approval_threshold_bdt"):
        raise AssetCostError("Amount exceeds the single-document approval threshold; record it through a vendor purchase order or an approved expense instead", 409)
    cur.execute("SELECT id FROM accounts WHERE code = %s", (debit_code,))
    debit_acc = cur.fetchone()
    cur.execute("SELECT id FROM accounts WHERE code = %s AND account_type = 'ASSET'", (cash_code,))
    cash_acc = cur.fetchone()
    if not debit_acc or not cash_acc:
        raise AssetCostError(f"Chart of accounts is missing {debit_code} or {cash_code}", 409)
    return post_balanced_journal(
        cur, today_dhaka(), reference_type, reference_id, description,
        [
            {"account_id": debit_acc["id"], "debit_bdt": cost, "credit_bdt": 0, "currency": "BDT", "amount_fx": cost, "fx_rate": 1, "memo": description},
            {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": cost, "currency": "BDT", "amount_fx": cost, "fx_rate": 1, "memo": description},
        ],
        g.current_user["id"],
    )


@assets_bp.route("/assets/api/hardware", methods=["POST"])
@require_module("assets", "create")
def api_create_hardware():
    data = request.get_json(silent=True) or {}
    tag = (data.get("asset_tag") or "").strip()
    model = (data.get("brand_model") or "").strip()
    if not tag or not model:
        return jsonify({"error": "asset_tag and brand_model required"}), 400
    try:
        cost = d2(data.get("purchase_cost_bdt", 0))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "purchase_cost_bdt must be numeric"}), 400
    if cost < 0:
        return jsonify({"error": "purchase_cost_bdt must not be negative"}), 400
    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO hardware_assets (asset_tag, category, brand_model, serial_number, purchase_cost_bdt, specs_note)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    tag[:60],
                    data.get("category", "Workstation"),
                    model,
                    (data.get("serial_number") or "").strip(),
                    cost,
                    (data.get("specs_note") or "").strip(),
                ),
            )
            hw = cur.fetchone()
            je_id = None
            if data.get("post_to_ledger") is True and cost > Decimal("0.00"):
                je_id = _post_asset_cost(
                    cur, cost, "1500", str(data.get("payment_account_code") or "1010"), "hardware_purchase", hw["id"],
                    f"Hardware purchase {tag[:60]}: {model}",
                )
                cur.execute("UPDATE hardware_assets SET journal_entry_id = %s WHERE id = %s RETURNING *", (je_id, hw["id"]))
                hw = cur.fetchone()
            log_audit("hardware_created", "hardware_asset", hw["id"], new_data={"asset_tag": tag, "purchase_cost_bdt": str(cost), "journal_entry_id": je_id}, cur=cur)
    except AssetCostError as exc:
        return jsonify({"error": str(exc)}), exc.status
    except pg_errors.UniqueViolation:
        return jsonify({"error": f"asset_tag '{tag}' already exists"}), 409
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
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id_int,)):
        return jsonify({"error": "Employee not found"}), 404
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, status, current_holder_id FROM hardware_assets WHERE id = %s FOR UPDATE", (asset_id,))
        asset = cur.fetchone()
        if not asset:
            return jsonify({"error": "Hardware asset not found"}), 404
        if action == "handover":
            if asset["status"] != "available":
                return jsonify({"error": f"Asset is '{asset['status']}' and cannot be handed over; return it first or finish maintenance"}), 409
        else:
            if asset["status"] != "assigned" or asset["current_holder_id"] != emp_id_int:
                return jsonify({"error": "Only the current holder can return an assigned asset"}), 409
        cur.execute(
            "INSERT INTO asset_assignments (asset_id, employee_id, action, condition_note, recorded_by) VALUES (%s, %s, %s, %s, %s)",
            (asset_id, emp_id_int, action, (data.get("condition_note") or "").strip(), g.current_user["id"]),
        )
        if action == "handover":
            cur.execute("UPDATE hardware_assets SET status = 'assigned', current_holder_id = %s WHERE id = %s", (emp_id_int, asset_id))
        else:
            cur.execute("UPDATE hardware_assets SET status = 'available', current_holder_id = NULL WHERE id = %s", (asset_id,))
        log_audit(f"hardware_{action}", "hardware_asset", asset_id, old_data={"status": asset["status"], "holder": asset["current_holder_id"]}, new_data={"employee_id": emp_id_int}, cur=cur)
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
    try:
        cost = d2(data.get("cost_bdt", 0))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "cost_bdt must be numeric"}), 400
    if cost < 0:
        return jsonify({"error": "cost_bdt must not be negative"}), 400
    try:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO asset_maintenance (asset_id, issue_description, cost_bdt, recorded_by) VALUES (%s, %s, %s, %s) RETURNING *",
                (asset_id, issue, cost, g.current_user["id"]),
            )
            m = cur.fetchone()
            je_id = None
            if data.get("post_to_ledger") is True and cost > Decimal("0.00"):
                je_id = _post_asset_cost(
                    cur, cost, "5400", str(data.get("payment_account_code") or "1010"), "asset_maintenance", m["id"],
                    f"Maintenance for asset #{asset_id}: {issue[:120]}",
                )
                cur.execute("UPDATE asset_maintenance SET journal_entry_id = %s WHERE id = %s RETURNING *", (je_id, m["id"]))
                m = cur.fetchone()
            log_audit("asset_maintenance_logged", "hardware_asset", asset_id, new_data={"maintenance_id": m["id"], "cost_bdt": str(cost), "journal_entry_id": je_id}, cur=cur)
    except AssetCostError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify({"ok": True, "maintenance": m}), 201


@assets_bp.route("/assets/api/licenses", methods=["POST"])
@require_module("assets", "create")
def api_assign_license():
    data = request.get_json(silent=True) or {}
    try:
        sub_id = int(data.get("subscription_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "subscription_id must be an integer"}), 400
    sub = query_one("SELECT vendor_name, seats_total FROM subscriptions WHERE id = %s", (sub_id,))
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
        cur.execute("SELECT id FROM subscriptions WHERE id = %s FOR UPDATE", (sub_id,))
        cur.execute("SELECT COUNT(*) AS c FROM licenses WHERE subscription_id = %s AND status = 'active'", (sub_id,))
        if int(cur.fetchone()["c"] or 0) >= int(sub["seats_total"] or 0):
            return jsonify({"error": f"All {sub['seats_total']} seat(s) of this subscription are already assigned"}), 409
        cur.execute(
            "INSERT INTO licenses (subscription_id, software_name, seat_email_or_key, assigned_employee_id) VALUES (%s, %s, %s, %s) RETURNING *",
            (sub_id, sub["vendor_name"], _encrypt_license_secret(data.get("seat_email_or_key") or ""), emp_id),
        )
        lic = cur.fetchone()
        log_audit("license_assigned", "license", lic["id"], new_data={"subscription_id": sub_id, "assigned_employee_id": emp_id}, cur=cur)
    lic["seat_email_or_key"] = _license_display(lic["seat_email_or_key"])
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
    if (end_dt - start_dt).total_seconds() > MAX_BOOKING_HOURS * 3600:
        return jsonify({"error": f"A booking cannot exceed {MAX_BOOKING_HOURS // 24} days"}), 400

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
            log_audit("asset_booked", "asset_booking", bk["id"], new_data={"asset_id": asset_id, "employee_id": emp_id}, cur=cur)
    except pg_errors.ExclusionViolation:
        return jsonify({"error": "Double-booking conflict: asset is already reserved during this window."}), 409
    return jsonify({"ok": True, "booking": bk}), 201


@assets_bp.route("/assets/api/bookings/<int:booking_id>/status", methods=["POST"])
@require_module("assets", "edit")
def api_update_booking_status(booking_id: int):
    data = request.get_json(silent=True) or {}
    st = data.get("status")
    if st not in ("confirmed", "in_use", "completed", "cancelled"):
        return jsonify({"error": "Invalid status"}), 400
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE asset_bookings SET status = %s WHERE id = %s RETURNING *", (st, booking_id))
            bk = cur.fetchone()
            if bk:
                log_audit("asset_booking_status", "asset_booking", booking_id, new_data={"status": st}, cur=cur)
    except pg_errors.ExclusionViolation:
        return jsonify({"error": "Double-booking conflict: reactivating this booking would overlap another reservation."}), 409
    if not bk:
        return jsonify({"error": "Booking not found"}), 404
    return jsonify({"ok": True, "booking": bk})
