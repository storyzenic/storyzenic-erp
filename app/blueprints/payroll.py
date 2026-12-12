"""Payroll Engine: Effective-dated Pay Profiles, Bonuses/Deductions, Payout Ceiling Guard & Payslip Snapshots."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import logging
import re

from flask import Blueprint, Response, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb
from werkzeug.utils import secure_filename

from app.approvals import (
    DualControlViolation,
    create_approval_request,
    employee_user_id,
    forbid_beneficiary_approval,
    request_fingerprint,
)
from app.audit import log_audit, push_notification
from app.auth import recent_auth_ok, require_recent_auth, step_up_required_response
from app.blueprints.accounting import MissingFXRateError, approval_threshold_bdt, post_balanced_journal, resolve_fx_rate
from app.db import db_cursor, query_all, query_one
from app.payroll_engine import (
    PayrollBlockingError,
    PayrollDraftConflict,
    create_or_rebuild_draft_run,
    disburse_v2_run,
    fetch_payslip_pdf_context,
    finalize_verified_run,
    get_run_detail,
    is_payroll_v2,
    pay_released_hold,
    verify_draft_run,
)
from app.pdf_engine import build_payslip_pdf
from app.rbac import decide, has_permission, is_superadmin_user, require_login, require_module
from app.safe_input import ValidationError
from app.settings_engine import get_setting
from app.utils import d2, get_json_object, today_dhaka

payroll_bp = Blueprint("payroll", __name__)
logger = logging.getLogger("storyzenic.payroll")

CASH_BANK_ACCOUNT_CODES = ("1010", "1020", "1030")
PAY_PROFILE_CURRENCIES = ("USD", "EUR", "GBP", "BDT")
LIST_LIMIT = 500


class PayrollConfigError(ValueError):
    """Raised when a payroll-driving setting is missing or malformed."""


def _to_int(value, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc


def check_payout_ceiling(cur, project_id: int | None, additional_bdt: Decimal) -> bool:
    """Return True if total editor pay on project exceeds its payout_ceiling_percent (project row is locked)."""
    if not project_id:
        return False
    cur.execute("SELECT * FROM projects WHERE id = %s FOR UPDATE", (project_id,))
    proj = cur.fetchone()
    if not proj or d2(proj["budget_amount"]) <= Decimal("0.00"):
        return False
    fx = resolve_fx_rate(proj["currency"], cur=cur)
    rev_bdt = d2(d2(proj["budget_amount"]) * fx)
    if rev_bdt <= Decimal("0.00"):
        return False

    cur.execute(
        "SELECT COALESCE(SUM(amount_bdt), 0) AS total_bdt FROM pay_items WHERE project_id = %s AND status <> 'voided' AND source_type IN ('project', 'bonus')",
        (project_id,),
    )
    existing_bdt = d2(cur.fetchone()["total_bdt"])
    ceiling = d2(proj["payout_ceiling_percent"] or get_setting("payroll", "payout_budget_ceiling_percent", 35.0))
    pct = ((existing_bdt + additional_bdt) / rev_bdt) * Decimal("100.00")
    return pct > ceiling


@payroll_bp.route("/payroll")
@require_module("payroll", "view")
def payroll_home():
    user = g.current_user
    emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
    company_wide = has_permission(user, "payroll", "approve") or has_permission(user, "payroll", "edit")
    if company_wide:
        profiles = query_all("SELECT pp.*, e.full_name FROM pay_profiles pp JOIN employees e ON e.id = pp.employee_id ORDER BY pp.status, pp.effective_from DESC LIMIT %s", (LIST_LIMIT,))
        items = query_all("SELECT pi.*, e.full_name, p.title AS project_title FROM pay_items pi JOIN employees e ON e.id = pi.employee_id LEFT JOIN projects p ON p.id = pi.project_id ORDER BY pi.id DESC LIMIT %s", (LIST_LIMIT,))
        payslips = query_all(
            "SELECT ps.*, e.full_name FROM payslips ps JOIN employees e ON e.id = ps.employee_id JOIN payroll_runs pr ON pr.id = ps.payroll_run_id "
            "WHERE pr.status <> 'voided' ORDER BY ps.month_key DESC, e.full_name LIMIT %s",
            (LIST_LIMIT,),
        )
        runs = query_all("SELECT * FROM payroll_runs ORDER BY month_key DESC, id DESC LIMIT %s", (LIST_LIMIT,))
    elif emp:
        profiles = query_all("SELECT pp.*, e.full_name FROM pay_profiles pp JOIN employees e ON e.id = pp.employee_id WHERE pp.employee_id = %s ORDER BY pp.effective_from DESC LIMIT %s", (emp["id"], LIST_LIMIT))
        items = query_all("SELECT pi.*, e.full_name, p.title AS project_title FROM pay_items pi JOIN employees e ON e.id = pi.employee_id LEFT JOIN projects p ON p.id = pi.project_id WHERE pi.employee_id = %s ORDER BY pi.id DESC LIMIT %s", (emp["id"], LIST_LIMIT))
        payslips = query_all(
            "SELECT ps.*, e.full_name FROM payslips ps JOIN employees e ON e.id = ps.employee_id JOIN payroll_runs pr ON pr.id = ps.payroll_run_id "
            "WHERE ps.employee_id = %s AND pr.status <> 'voided' ORDER BY ps.month_key DESC LIMIT %s",
            (emp["id"], LIST_LIMIT),
        )
        runs = []
    else:
        profiles, items, payslips, runs = [], [], [], []

    employees = query_all("SELECT id, full_name, employee_code FROM employees WHERE status = 'active' ORDER BY full_name") if company_wide else []
    projects = query_all("SELECT id, title FROM projects ORDER BY id DESC LIMIT 300") if company_wide else []
    holds = (
        query_all(
            """
            SELECT h.*, e.full_name, e.employee_code, pr.month_key
            FROM payroll_payout_holds h
            JOIN employees e ON e.id = h.employee_id
            JOIN payroll_runs pr ON pr.id = h.payroll_run_id
            ORDER BY CASE h.status WHEN 'released' THEN 0 WHEN 'held' THEN 1 ELSE 2 END, h.statutory_deadline ASC, h.id DESC
            LIMIT 200
            """
        )
        if company_wide
        else []
    )
    hr_policies = (
        query_all("SELECT id, effective_from, policy_sha256, approved_by, created_at FROM hr_policy_versions ORDER BY effective_from DESC LIMIT 20")
        if company_wide
        else []
    )
    active_draft = None
    if company_wide and runs:
        first_active = next((r for r in runs if r["status"] in ("draft", "verified")), None)
        if first_active:
            active_draft = get_run_detail(first_active["id"])
    return render_template(
        "payroll.html",
        profiles=profiles,
        items=items,
        payslips=payslips,
        runs=runs,
        employees=employees,
        projects=projects,
        holds=holds,
        hr_policies=hr_policies,
        active_draft=active_draft,
        payroll_v2=is_payroll_v2(),
    )


@payroll_bp.route("/payroll/api/profiles", methods=["POST"])
@require_module("payroll", "create")
def api_request_pay_profile():
    """Creating/updating a pay profile adds a pending effective-dated row + Dual-Control approval."""
    data = request.get_json(silent=True) or {}
    try:
        emp_id = _to_int(data.get("employee_id"), "employee_id")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return jsonify({"error": "Employee not found"}), 404
    pay_type = data.get("pay_type", "fixed")
    if pay_type not in ("fixed", "per_project", "hybrid"):
        return jsonify({"error": "Invalid pay_type"}), 400
    currency = str(data.get("currency") or "BDT").strip().upper()
    if currency not in PAY_PROFILE_CURRENCIES:
        return jsonify({"error": f"currency must be one of {', '.join(PAY_PROFILE_CURRENCIES)}"}), 400
    basis = data.get("per_project_basis") or None
    if basis not in (None, "flat", "deliverable", "minute", "percent"):
        return jsonify({"error": "Invalid per_project_basis"}), 400
    trigger = data.get("earning_trigger", "final_delivery")
    if trigger not in ("final_delivery", "client_approval"):
        return jsonify({"error": "Invalid earning_trigger"}), 400
    try:
        base_amount = d2(data.get("base_amount", 0))
        per_rate = d2(data.get("per_project_rate", 0))
        eff_from = date.fromisoformat(str(data.get("effective_from") or today_dhaka().isoformat()))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid base_amount, per_project_rate or effective_from"}), 400
    if base_amount < Decimal("0.00") or per_rate < Decimal("0.00"):
        return jsonify({"error": "base_amount and per_project_rate must not be negative"}), 400
    if eff_from > today_dhaka() + timedelta(days=366):
        return jsonify({"error": "effective_from is too far in the future"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT MAX(effective_from) AS latest FROM pay_profiles WHERE employee_id = %s AND status IN ('active', 'superseded', 'pending')",
            (emp_id,),
        )
        latest = cur.fetchone()["latest"]
        if latest is not None and eff_from < latest:
            return jsonify({"error": f"effective_from cannot be earlier than the employee's latest pay profile start ({latest}); a backdated profile would leave unpaid days"}), 409
        cur.execute(
            """
            INSERT INTO pay_profiles
                (employee_id, pay_type, base_amount, currency, attendance_affects_pay,
                 per_project_basis, per_project_rate, earning_trigger, effective_from, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
            RETURNING *
            """,
            (
                emp_id,
                pay_type,
                base_amount,
                currency,
                bool(data.get("attendance_affects_pay", True)),
                basis,
                per_rate,
                trigger,
                eff_from,
                g.current_user["id"],
            ),
        )
        prof = cur.fetchone()
        approval_id = create_approval_request(
            entity_type="pay_profile",
            entity_id=prof["id"],
            action_type="pay_profile_change",
            payload={
                "employee_id": emp_id,
                "pay_type": pay_type,
                "base_amount": str(prof["base_amount"]),
                "currency": currency,
                "per_project_basis": basis,
                "per_project_rate": str(per_rate),
                "earning_trigger": trigger,
                "attendance_affects_pay": bool(prof["attendance_affects_pay"]),
                "effective_from": eff_from.isoformat(),
            },
            reason=data.get("reason") or "Pay profile update",
            creator_id=g.current_user["id"],
            cur=cur,
        )
    return jsonify({"ok": True, "pay_profile": prof, "approval_id": approval_id}), 201


@payroll_bp.route("/payroll/api/items", methods=["POST"])
@require_module("payroll", "create")
def api_create_pay_item():
    """Add bonus, deduction, or manual project pay item with Dual-Control + Payout Ceiling Guard."""
    data = request.get_json(silent=True) or {}
    try:
        emp_id = _to_int(data.get("employee_id"), "employee_id")
        project_id = _to_int(data["project_id"], "project_id") if data.get("project_id") else None
        deliverable_id = _to_int(data["deliverable_id"], "deliverable_id") if data.get("deliverable_id") else None
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return jsonify({"error": "Employee not found"}), 404
    if project_id is not None and not query_one("SELECT id FROM projects WHERE id = %s", (project_id,)):
        return jsonify({"error": "Project not found"}), 404
    source_type = data.get("source_type", "bonus")
    if source_type not in ("salary", "project", "bonus", "deduction"):
        return jsonify({"error": "Invalid source_type"}), 400
    try:
        amt = d2(data.get("amount"))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "amount must be numeric"}), 400
    if amt <= Decimal("0.00"):
        return jsonify({"error": "Amount must be positive"}), 400
    curr = (data.get("currency") or "BDT").strip().upper()
    try:
        fx_rate = resolve_fx_rate(curr, override_rate=data.get("fx_rate_to_bdt"))
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    amt_bdt = d2(amt * fx_rate)

    ceiling_blocks = bool(get_setting("payroll", "payout_ceiling_blocks", False))
    with db_cursor(commit=True) as cur:
        ceiling_exceeded = False
        if source_type in ("project", "bonus") and project_id:
            try:
                ceiling_exceeded = check_payout_ceiling(cur, project_id, amt_bdt)
            except ValueError as exc:
                return jsonify({"error": f"Cannot verify project payout ceiling: {exc}"}), 422
            if ceiling_exceeded and ceiling_blocks:
                return jsonify({"error": f"Pay item exceeds the payout budget ceiling for project #{project_id}", "budget_flag_triggered": True}), 409
            if ceiling_exceeded:
                cur.execute(
                    """
                    INSERT INTO notifications (user_id, role_code, title, body, link, severity)
                    VALUES (NULL, 'accounts', %s, %s, '/payroll', 'danger')
                    """,
                    (
                        f"RED FLAG: Payout Ceiling Exceeded (Project #{project_id})",
                        f"Pay item of {amt_bdt} BDT exceeds project payout budget ceiling.",
                    ),
                )

        cur.execute(
            """
            INSERT INTO pay_items
                (employee_id, source_type, bonus_or_deduction_kind, project_id, deliverable_id,
                 description, amount, currency, fx_rate_to_bdt, amount_bdt, status, budget_flag_triggered, creator_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
            RETURNING *
            """,
            (
                emp_id,
                source_type,
                (data.get("kind") or "").strip()[:80],
                project_id,
                deliverable_id,
                (data.get("description") or f"{source_type} entry").strip()[:500],
                amt,
                curr,
                fx_rate,
                amt_bdt,
                ceiling_exceeded,
                g.current_user["id"],
            ),
        )
        item = cur.fetchone()
        approval_id = create_approval_request(
            entity_type="pay_item",
            entity_id=item["id"],
            action_type=f"{source_type}_approval",
            payload={"employee_id": emp_id, "amount_bdt": str(amt_bdt), "ceiling_exceeded": ceiling_exceeded, "fx_source": "override" if data.get("fx_rate_to_bdt") not in (None, "") else "auto"},
            reason=(data.get("description") or f"{source_type} approval"),
            creator_id=g.current_user["id"],
            cur=cur,
        )
    return jsonify({"ok": True, "pay_item": item, "approval_id": approval_id, "budget_flag_triggered": ceiling_exceeded}), 201


@payroll_bp.route("/payroll/api/items/<int:item_id>/approve", methods=["POST"])
@require_module("payroll", "approve")
def api_approve_pay_item(item_id: int):
    """Approve a pending pay_item (enforcing creator_id != approver_id)."""
    item = query_one("SELECT * FROM pay_items WHERE id = %s", (item_id,))
    if not item:
        return jsonify({"error": "Pay item not found"}), 404
    if item["creator_id"] == g.current_user["id"]:
        return jsonify({"error": "Dual-control violation: creator cannot approve their own pay item"}), 403
    if item["status"] != "pending":
        return jsonify({"error": f"Pay item already {item['status']}"}), 409

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, status, employee_id FROM pay_items WHERE id = %s FOR UPDATE", (item_id,))
        lk = cur.fetchone()
        if not lk or lk["status"] != "pending":
            return jsonify({"error": f"Pay item already {lk['status'] if lk else 'missing'}"}), 409
        try:
            forbid_beneficiary_approval(cur, lk["employee_id"], g.current_user["id"], "a pay item")
        except DualControlViolation as exc:
            return jsonify({"error": str(exc)}), 403
        cur.execute(
            "SELECT id FROM approvals WHERE entity_type = 'pay_item' AND entity_id = %s AND status = 'rejected' LIMIT 1",
            (item_id,),
        )
        if cur.fetchone():
            return jsonify({"error": "Cannot approve pay item: linked approval request was already rejected."}), 409
        cur.execute(
            "UPDATE pay_items SET status = 'approved', approver_id = %s, approved_at = NOW() "
            "WHERE id = %s AND status = 'pending' AND creator_id IS DISTINCT FROM %s RETURNING *",
            (g.current_user["id"], item_id, g.current_user["id"]),
        )
        updated = cur.fetchone()
        if not updated:
            return jsonify({"error": "Pay item could not be approved (dual-control or concurrent change)"}), 409
        cur.execute(
            """
            UPDATE approvals
            SET status = 'approved',
                approver_id = %s,
                decided_at = NOW(),
                decision_note = 'Approved via payroll item endpoint'
            WHERE entity_type = 'pay_item' AND entity_id = %s AND status = 'pending'
            """,
            (g.current_user["id"], item_id),
        )
        log_audit("pay_item_approved", "pay_item", item_id, new_data={"approver_id": g.current_user["id"]}, cur=cur)
    return jsonify({"ok": True, "pay_item": updated})


def _load_tax_flat_pct() -> Decimal:
    """Flat withholding percent from system_settings; raises PayrollConfigError when malformed."""
    row = query_one("SELECT value_json FROM system_settings WHERE key = 'tax_withholding_percent'")
    if not row:
        return Decimal("0")
    raw = row["value_json"]
    if not isinstance(raw, dict):
        raise PayrollConfigError("system setting tax_withholding_percent must be a JSON object with a numeric 'percent'")
    try:
        pct = Decimal(str(raw.get("percent", 0) if raw.get("percent", 0) is not None else 0))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PayrollConfigError("system setting tax_withholding_percent.percent must be numeric") from exc
    if not pct.is_finite() or pct < Decimal("0") or pct > Decimal("100"):
        raise PayrollConfigError("system setting tax_withholding_percent.percent must be between 0 and 100")
    return pct.quantize(Decimal("0.0001"))


def _annual_slab_tax(annual: Decimal, slabs: list) -> Decimal:
    ordered = sorted(
        slabs,
        key=lambda x: (x.get("up_to") is None, Decimal(str(x["up_to"])) if x.get("up_to") is not None else Decimal("0")),
    )
    prev_cap = Decimal("0")
    annual_tax = Decimal("0")
    for slab in ordered:
        raw_cap = slab.get("up_to")
        pct = Decimal(str(slab.get("percent", 0))) / Decimal("100")
        if annual <= prev_cap:
            break
        if raw_cap is None:
            taxable = annual - prev_cap
            if taxable > 0:
                annual_tax += taxable * pct
            break
        cap = Decimal(str(raw_cap))
        taxable = min(annual, cap) - prev_cap
        if taxable > 0:
            annual_tax += taxable * pct
        prev_cap = cap
    return annual_tax


ADVANCE_RECOVERY_KINDS = frozenset({"staff_advance", "staff_loan"})


def _fy_bounds(on: date) -> tuple[date, date]:
    """Bangladesh fiscal year containing `on` (1 July – 30 June)."""
    start_year = on.year if on.month >= 7 else on.year - 1
    return date(start_year, 7, 1), date(start_year + 1, 6, 30)


def _fy_one_off_bdt(cur, employee_id: int, fy_start: date, fy_end: date) -> Decimal:
    """One-off earnings already paid or accrued this fiscal year, whatever payroll run they belong to."""
    cur.execute(
        """
        SELECT COALESCE(SUM(pi.amount_bdt), 0) AS prior
        FROM pay_items pi
        LEFT JOIN payroll_runs pr ON pr.id = pi.payroll_run_id
        WHERE pi.employee_id = %s
          AND pi.source_type <> 'deduction'
          AND pi.status IN ('paid', 'accrued')
          AND (
                (pi.payroll_run_id IS NULL AND pi.status = 'paid' AND pi.paid_at >= %s AND pi.paid_at < %s)
             OR (pr.id IS NOT NULL AND pr.status <> 'voided' AND pr.month_key >= %s AND pr.month_key <= %s)
          )
        """,
        (employee_id, fy_start, fy_end + timedelta(days=1), fy_start.strftime("%Y-%m"), fy_end.strftime("%Y-%m")),
    )
    return d2(cur.fetchone()["prior"])


def _fy_one_off_tax_withheld(cur, employee_id: int, fy_start: date, fy_end: date) -> Decimal:
    """Slab tax already withheld on one-offs this fiscal year (payslip snapshots plus standalone payout journals)."""
    slabs = get_setting("payroll", "tax_slabs_bdt", []) or []
    cur.execute(
        """
        SELECT ps.snapshot_json
        FROM payslips ps
        JOIN payroll_runs pr ON pr.id = ps.payroll_run_id
        WHERE ps.employee_id = %s AND pr.status <> 'voided'
          AND pr.month_key >= %s AND pr.month_key <= %s
        """,
        (employee_id, fy_start.strftime("%Y-%m"), fy_end.strftime("%Y-%m")),
    )
    withheld = Decimal("0.00")
    for row in cur.fetchall():
        snap = row["snapshot_json"] or {}
        tax_bdt = d2(snap.get("tax_bdt") or 0)
        base = d2(snap.get("base_salary_bdt") or 0)
        regular = d2(_annual_slab_tax(base * Decimal("12"), slabs) / Decimal("12")) if slabs else Decimal("0.00")
        withheld += max(Decimal("0.00"), d2(tax_bdt - regular))
    cur.execute(
        """
        SELECT COALESCE(SUM(jl.credit_bdt - jl.debit_bdt), 0) AS tax
        FROM pay_items pi
        JOIN journal_lines jl ON jl.journal_entry_id = pi.journal_entry_id
        JOIN accounts a ON a.id = jl.account_id AND a.code = '2200'
        WHERE pi.employee_id = %s AND pi.payroll_run_id IS NULL AND pi.status = 'paid'
          AND pi.source_type <> 'deduction'
          AND pi.paid_at >= %s AND pi.paid_at < %s
        """,
        (employee_id, fy_start, fy_end + timedelta(days=1)),
    )
    return d2(withheld + d2(cur.fetchone()["tax"]))


def _single_payout_tax(cur, employee_id: int, tax_pct: Decimal, gross_bdt: Decimal) -> Decimal:
    """TDS for a one-off payout: incremental annual slab tax not already withheld this fiscal year."""
    if gross_bdt <= Decimal("0.00"):
        return Decimal("0.00")
    if tax_pct > Decimal("0"):
        return d2(gross_bdt * tax_pct / Decimal("100.00"))
    slabs = get_setting("payroll", "tax_slabs_bdt", []) or []
    if not slabs:
        return Decimal("0.00")
    today = today_dhaka()
    month_start, month_end = _month_bounds(today.strftime("%Y-%m"))
    cur.execute("SELECT * FROM employees WHERE id = %s", (employee_id,))
    emp = cur.fetchone()
    base_bdt = _employee_base_bdt(cur, emp, month_start, month_end, as_of=month_end)[0] if emp else Decimal("0.00")
    fy_start, fy_end = _fy_bounds(today)
    prior_bdt = _fy_one_off_bdt(cur, employee_id, fy_start, fy_end)
    already = _fy_one_off_tax_withheld(cur, employee_id, fy_start, fy_end)
    annual_salary = base_bdt * Decimal("12")
    target = _annual_slab_tax(annual_salary + prior_bdt + gross_bdt, slabs) - _annual_slab_tax(annual_salary, slabs)
    return max(Decimal("0.00"), d2(target - already))


def _is_advance_recovery(item: dict) -> bool:
    kind = str(item.get("bonus_or_deduction_kind") or "").strip().lower()
    return kind in ADVANCE_RECOVERY_KINDS


def _compute_bd_monthly_tax(
    monthly_base_bdt: Decimal,
    flat_pct: Decimal,
    one_off_bdt: Decimal = Decimal("0.00"),
    prior_one_off_bdt: Decimal = Decimal("0.00"),
    one_off_tax_already: Decimal = Decimal("0.00"),
) -> Decimal:
    """Monthly withholding: flat setting if >0, else progressive slabs on projected annual salary.

    One-offs already paid or accrued this fiscal year raise the slab base. This month withholds the
    regular twelfth of tax on salary plus the incremental one-off tax not already credited for the year.
    """
    if flat_pct > Decimal("0"):
        return d2((monthly_base_bdt + one_off_bdt) * (flat_pct / Decimal("100.00")))
    slabs = get_setting("payroll", "tax_slabs_bdt", []) or []
    if not slabs or (monthly_base_bdt + one_off_bdt) <= Decimal("0"):
        return Decimal("0.00")
    annual_salary = monthly_base_bdt * Decimal("12")
    regular = _annual_slab_tax(annual_salary, slabs) / Decimal("12")
    ytd_one_offs = prior_one_off_bdt + one_off_bdt
    target = (
        _annual_slab_tax(annual_salary + ytd_one_offs, slabs) - _annual_slab_tax(annual_salary, slabs)
        if ytd_one_offs > 0
        else Decimal("0")
    )
    one_off_due = max(Decimal("0.00"), target - one_off_tax_already)
    return d2(regular + one_off_due)


@payroll_bp.route("/payroll/api/items/<int:item_id>/pay", methods=["POST"])
@require_module("payroll", "approve")
def api_pay_single_item(item_id: int):
    """Disburse an approved pay item: gross expense, TDS withheld to 2200, net cash out; verified payout destination required."""
    data = request.get_json(silent=True) or {}
    cash_code = str(data.get("account_code") or "1010").strip()
    if cash_code not in CASH_BANK_ACCOUNT_CODES:
        return jsonify({"error": f"account_code must be one of {', '.join(CASH_BANK_ACCOUNT_CODES)}"}), 400
    item = query_one("SELECT * FROM pay_items WHERE id = %s", (item_id,))
    if not item:
        return jsonify({"error": "Pay item not found"}), 404
    if item["status"] != "approved":
        return jsonify({"error": "Pay item must be approved before payout"}), 409
    if item.get("source_type") == "deduction":
        return jsonify({"error": "Deduction pay items cannot be disbursed as cash payouts; apply them via monthly payroll runs."}), 400
    emp = query_one("SELECT bank_account_number, wallet_number FROM employees WHERE id = %s", (item["employee_id"],))
    if not emp or not ((emp.get("bank_account_number") or "").strip() or (emp.get("wallet_number") or "").strip()):
        return jsonify({"error": "Employee has no payout destination on file (bank account or wallet); add it via the dual-control bank change first."}), 409
    try:
        tax_pct = _load_tax_flat_pct()
    except PayrollConfigError as exc:
        return jsonify({"error": str(exc)}), 409

    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5000'")
    cash_acc = query_one("SELECT id FROM accounts WHERE code = %s AND account_type = 'ASSET'", (cash_code,))
    tds_acc = query_one("SELECT id FROM accounts WHERE code = '2200'")
    if not exp_acc or not cash_acc:
        return jsonify({"error": "Chart of accounts is missing a payroll expense or cash account"}), 409
    gross_bdt = d2(item["amount_bdt"])

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM pay_items WHERE id = %s FOR UPDATE", (item_id,))
        lk = cur.fetchone()
        if not lk or lk["status"] != "approved":
            return jsonify({"error": "Pay item is no longer in approved status"}), 409
        if employee_user_id(cur, item["employee_id"]) == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: you cannot disburse a payout to your own employee record"}), 403
        try:
            tax_bdt = min(_single_payout_tax(cur, item["employee_id"], tax_pct, gross_bdt), gross_bdt)
        except (MissingFXRateError, ValueError) as exc:
            return jsonify({"error": f"Cannot compute TDS for this payout: {exc}"}), 422
        if tax_bdt > Decimal("0.00") and not tds_acc:
            return jsonify({"error": "Chart of accounts is missing TDS payable (2200); the payout would otherwise skip withholding"}), 409
        net_bdt = d2(gross_bdt - tax_bdt)
        lines = [
            {"account_id": exp_acc["id"], "debit_bdt": gross_bdt, "credit_bdt": 0, "currency": "BDT", "amount_fx": gross_bdt, "fx_rate": 1, "memo": item["description"]},
            {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": net_bdt, "currency": "BDT", "amount_fx": net_bdt, "fx_rate": 1, "memo": item["description"]},
        ]
        if tax_bdt > Decimal("0.00"):
            lines.append({"account_id": tds_acc["id"], "debit_bdt": 0, "credit_bdt": tax_bdt, "currency": "BDT", "amount_fx": tax_bdt, "fx_rate": 1, "memo": f"TDS withheld: {item['description']}"})
        je_id = post_balanced_journal(cur, today_dhaka(), "pay_item", item_id, f"Payout: {item['description']}", lines, g.current_user["id"])
        cur.execute(
            "UPDATE pay_items SET status = 'paid', journal_entry_id = %s, paid_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s",
            (je_id, item_id),
        )
        log_audit(
            "pay_item_paid", "pay_item", item_id,
            new_data={"journal_entry_id": je_id, "amount_bdt": str(gross_bdt), "tax_bdt": str(tax_bdt), "net_bdt": str(net_bdt), "account_code": cash_code},
            cur=cur,
        )
    return jsonify({"ok": True, "journal_entry_id": je_id, "tax_bdt": str(tax_bdt), "net_bdt": str(net_bdt)})


def _month_bounds(month_key: str) -> tuple[date, date]:
    y, m = int(month_key[:4]), int(month_key[5:7])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _working_dates(cur, month_start: date, month_end: date) -> list[date]:
    weekly = str(get_setting("attendance", "weekly_holiday", "Friday") or "Friday").strip().lower()
    cur.execute("SELECT holiday_date FROM holidays WHERE holiday_date BETWEEN %s AND %s", (month_start, month_end))
    holidays = {r["holiday_date"] for r in cur.fetchall()}
    days: list[date] = []
    d = month_start
    while d <= month_end:
        if d.strftime("%A").lower() != weekly and d not in holidays:
            days.append(d)
        d += timedelta(days=1)
    return days


def _working_days(cur, month_start: date, month_end: date) -> int:
    return max(1, len(_working_dates(cur, month_start, month_end)))


def _employee_base_bdt(cur, emp: dict, month_start: date, month_end: date, as_of: date | None = None) -> tuple[Decimal, str, dict | None]:
    """Prorated base salary (BDT) from the pay profile(s) in force during the month; raises on FX problems."""
    cur.execute(
        """
        SELECT * FROM pay_profiles
        WHERE employee_id = %s AND status IN ('active', 'superseded')
          AND effective_from <= %s AND (effective_to IS NULL OR effective_to >= %s)
        ORDER BY effective_from, id
        """,
        (emp["id"], month_end, month_start),
    )
    profiles = cur.fetchall()
    if not profiles:
        return Decimal("0.00"), "none", None
    days_in_month = (month_end - month_start).days + 1
    total = Decimal("0.00")
    for idx, prof in enumerate(profiles):
        start = max(prof["effective_from"], month_start)
        end = month_end if prof["effective_to"] is None else min(prof["effective_to"], month_end)
        if idx + 1 < len(profiles):
            end = min(end, profiles[idx + 1]["effective_from"] - timedelta(days=1))
        if end < start:
            continue
        if prof["pay_type"] in ("fixed", "hybrid") and d2(prof["base_amount"]) > Decimal("0.00"):
            fx = resolve_fx_rate(prof["currency"], as_of=as_of or month_end, cur=cur)
            fraction = Decimal((end - start).days + 1) / Decimal(days_in_month)
            total += d2(prof["base_amount"]) * fx * fraction
    return d2(total), profiles[-1]["pay_type"], profiles[-1]


@payroll_bp.route("/payroll/api/runs", methods=["POST"])
@require_login
def api_create_payroll_run():
    """Run monthly payroll: creates a pre-journal draft when PAYROLL_ENGINE=v2, or legacy immediate finalization."""
    user = g.current_user
    v2_mode = is_payroll_v2()
    needed_action = "create" if v2_mode else "approve"
    if not is_superadmin_user(user) and not has_permission(user, "payroll", needed_action):
        return jsonify({"error": f"Forbidden: payroll.{needed_action} permission required"}), 403
    if v2_mode and not recent_auth_ok():
        return step_up_required_response()

    data = request.get_json(silent=True) or {}
    business_today = today_dhaka()
    month_key = (data.get("month_key") or business_today.strftime("%Y-%m")).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month_key):
        return jsonify({"error": "Invalid month_key format; expected YYYY-MM"}), 400
    month_start, month_end = _month_bounds(month_key)
    future_month = month_start > business_today
    open_month = month_start <= business_today <= month_end
    if future_month and data.get("allow_future_month") is not True:
        return jsonify({"error": "month_key is in the future; pass allow_future_month=true to run an advance payroll"}), 400
    if open_month and data.get("allow_open_month") is not True:
        return jsonify({
            "error": f"{month_key} is still in progress: absences and punches recorded later would not reduce pay and cannot be locked. "
                     "Run payroll after month end, or an Owner may pass allow_open_month=true to accept that risk.",
            "open_month": True,
        }), 400
    if open_month and not is_superadmin_user(user):
        return jsonify({
            "error": "allow_open_month pays a full month before it ends and must be requested by an Owner. Run payroll after month end.",
            "open_month": True,
        }), 403

    if v2_mode:
        try:
            with db_cursor(commit=True) as cur:
                run, rebuilt, plan = create_or_rebuild_draft_run(
                    cur,
                    month_key,
                    origin="manual",
                    actor_id=user["id"],
                    force_rebuild=bool(data.get("force_rebuild")),
                )
        except PayrollDraftConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except PayrollBlockingError as exc:
            return jsonify({"error": str(exc), "warnings": exc.warnings}), 422
        return jsonify({
            "ok": True,
            "payroll_run": run,
            "rebuilt": rebuilt,
            "warnings": plan["warnings"],
            "lines_sha256": plan["lines_sha256"],
        }), (201 if rebuilt else 200)
    try:
        tax_pct = _load_tax_flat_pct()
    except PayrollConfigError as exc:
        return jsonify({"error": str(exc)}), 409

    employees = query_all("SELECT * FROM employees WHERE status = 'active' ORDER BY id")
    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5000'")
    ppay_acc = query_one("SELECT id FROM accounts WHERE code = '2100'")
    tds_acc = query_one("SELECT id FROM accounts WHERE code = '2200'")
    ded_acc = query_one("SELECT id FROM accounts WHERE code = '1300'")
    if not exp_acc or not ppay_acc:
        return jsonify({"error": "Chart of accounts is missing payroll expense (5000) or payroll payable (2100)"}), 409

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM payroll_runs WHERE month_key = %s AND status <> 'voided' LIMIT 1", (month_key,))
        if cur.fetchone():
            return jsonify({"error": f"Payroll run for {month_key} already exists"}), 409

        working_days = _working_days(cur, month_start, month_end)
        plans: list[dict] = []
        problems: list[str] = []
        for emp in employees:
            try:
                base_bdt, pay_type, prof = _employee_base_bdt(cur, emp, month_start, month_end, as_of=month_end)
            except (MissingFXRateError, ValueError) as exc:
                problems.append(f"{emp['employee_code']}: {exc}")
                continue
            if prof and prof["attendance_affects_pay"] and base_bdt > Decimal("0.00"):
                cur.execute(
                    "SELECT COUNT(*) AS absents FROM attendance_days WHERE employee_id = %s AND work_date BETWEEN %s AND %s AND status = 'absent'",
                    (emp["id"], month_start, month_end),
                )
                absents = int(cur.fetchone()["absents"] or 0)
                if absents > 0:
                    base_bdt = max(Decimal("0.00"), d2(base_bdt - (base_bdt / Decimal(working_days)) * Decimal(absents)))
            cur.execute(
                """
                SELECT * FROM pay_items
                WHERE employee_id = %s AND status = 'approved' AND payroll_run_id IS NULL
                ORDER BY id
                FOR UPDATE
                """,
                (emp["id"],),
            )
            plans.append({"emp": emp, "base_bdt": base_bdt, "pay_type": pay_type, "items": cur.fetchall()})
        if problems:
            return jsonify({"error": "Payroll not run: " + "; ".join(problems), "employees": problems}), 422

        computed: list[dict] = []
        for plan in plans:
            emp, base_bdt, items = plan["emp"], plan["base_bdt"], plan["items"]
            additions = [i for i in items if i["source_type"] != "deduction"]
            deductions = [i for i in items if i["source_type"] == "deduction"]
            additions_bdt = sum((d2(i["amount_bdt"]) for i in additions), Decimal("0.00"))
            gross = d2(base_bdt + additions_bdt)
            if gross <= Decimal("0.00"):
                continue
            fy_start, fy_end = _fy_bounds(month_end)
            prior_one_offs = _fy_one_off_bdt(cur, emp["id"], fy_start, fy_end)
            one_off_tax_already = _fy_one_off_tax_withheld(cur, emp["id"], fy_start, fy_end) if tax_pct <= 0 else Decimal("0.00")
            tax_bdt = min(
                _compute_bd_monthly_tax(base_bdt, tax_pct, additions_bdt, prior_one_offs, one_off_tax_already),
                gross,
            )
            available = d2(gross - tax_bdt)
            applied, deferred = [], []
            applied_bdt = Decimal("0.00")
            for ded in deductions:
                amt = d2(ded["amount_bdt"])
                if (ded_acc or not _is_advance_recovery(ded)) and applied_bdt + amt <= available:
                    applied.append(ded)
                    applied_bdt = d2(applied_bdt + amt)
                else:
                    deferred.append(ded)
            net_bdt = d2(gross - tax_bdt - applied_bdt)
            computed.append({
                "emp": emp, "base_bdt": base_bdt, "pay_type": plan["pay_type"], "additions": additions, "applied": applied,
                "deferred": deferred, "additions_bdt": additions_bdt, "gross": gross, "tax_bdt": tax_bdt,
                "applied_bdt": applied_bdt, "net_bdt": net_bdt,
            })
        if not computed:
            return jsonify({"error": f"Nothing to process for {month_key}: no active pay profile or approved pay items"}), 409
        if any(c["tax_bdt"] > Decimal("0.00") for c in computed) and not tds_acc:
            return jsonify({"error": "Chart of accounts is missing TDS payable (2200)"}), 409
        attendance_warnings = _attendance_finalise_warnings(cur, month_start, month_end)
        if attendance_warnings:
            warn_title = f"Payroll attendance check {month_key}"
            cur.execute(
                "SELECT 1 FROM notifications WHERE title = %s AND created_at > NOW() - INTERVAL '12 hours' LIMIT 1",
                (warn_title,),
            )
            if not cur.fetchone():
                push_notification(
                    title=warn_title,
                    body="; ".join(attendance_warnings)[:400],
                    link="/payroll",
                    severity="warn",
                    role_code="accounts",
                    commit=False,
                )

        cur.execute(
            """
            INSERT INTO payroll_runs (month_key, run_date, total_bdt, status, created_by)
            VALUES (%s, %s, 0.00, 'finalized', %s)
            RETURNING *
            """,
            (month_key, business_today, g.current_user["id"]),
        )
        run_id = cur.fetchone()["id"]
        run_total_bdt = run_tax_bdt = run_gross_bdt = run_deduction_bdt = run_advance_bdt = Decimal("0.00")

        for c in computed:
            emp = c["emp"]
            run_gross_bdt = d2(run_gross_bdt + c["gross"])
            run_total_bdt = d2(run_total_bdt + c["net_bdt"])
            run_tax_bdt = d2(run_tax_bdt + c["tax_bdt"])
            run_deduction_bdt = d2(run_deduction_bdt + c["applied_bdt"])
            run_advance_bdt = d2(run_advance_bdt + sum((d2(i["amount_bdt"]) for i in c["applied"] if _is_advance_recovery(i)), Decimal("0.00")))
            lines: list[dict[str, str]] = []
            if c["base_bdt"] > Decimal("0.00"):
                lines.append({"kind": "earning", "description": f"Base Salary ({month_key})", "amount_bdt": str(c["base_bdt"])})
            for i in c["additions"]:
                lines.append({"kind": "earning", "description": i["description"] or i["source_type"].title(), "amount_bdt": str(d2(i["amount_bdt"]))})
            for i in c["applied"]:
                lines.append({"kind": "deduction", "description": i["description"] or "Deduction", "amount_bdt": str(d2(i["amount_bdt"]))})
            if c["tax_bdt"] > Decimal("0.00"):
                lines.append({"kind": "tax", "description": f"Income Tax / TDS ({tax_pct}% flat)" if tax_pct > 0 else "Income Tax / TDS (slab)", "amount_bdt": str(c["tax_bdt"])})
            total_ded = d2(c["tax_bdt"] + c["applied_bdt"])
            snapshot = {
                "month_key": month_key,
                "employee_code": emp["employee_code"],
                "full_name": emp["full_name"],
                "pay_type": c["pay_type"],
                "base_salary_bdt": str(c["base_bdt"]),
                "additions_bdt": str(c["additions_bdt"]),
                "deductions_bdt": str(c["applied_bdt"]),
                "tax_withholding_percent": str(tax_pct),
                "tax_bdt": str(c["tax_bdt"]),
                "net_bdt": str(c["net_bdt"]),
                "lines": lines,
                "items": [{"id": i["id"], "type": i["source_type"], "desc": i["description"], "amount_bdt": str(i["amount_bdt"])} for i in c["additions"] + c["applied"]],
                "deferred_deductions": [{"id": i["id"], "desc": i["description"], "amount_bdt": str(i["amount_bdt"])} for i in c["deferred"]],
            }
            cur.execute(
                """
                INSERT INTO payslips (payroll_run_id, employee_id, month_key, gross_bdt, deductions_bdt, net_bdt, snapshot_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (run_id, emp["id"], month_key, c["gross"], total_ded, c["net_bdt"], Jsonb(snapshot)),
            )
            consumed = [i["id"] for i in c["additions"] + c["applied"]]
            if consumed:
                cur.execute("UPDATE pay_items SET payroll_run_id = %s, status = 'accrued' WHERE id = ANY(%s)", (run_id, consumed))

        pr_lines = [
            {"account_id": exp_acc["id"], "debit_bdt": run_gross_bdt, "credit_bdt": 0, "currency": "BDT", "amount_fx": run_gross_bdt, "fx_rate": 1, "memo": f"Payroll Gross {month_key}"},
        ]
        if run_tax_bdt > Decimal("0.00"):
            pr_lines.append({"account_id": tds_acc["id"], "debit_bdt": 0, "credit_bdt": run_tax_bdt, "currency": "BDT", "amount_fx": run_tax_bdt, "fx_rate": 1, "memo": f"TDS Payable {month_key}"})
        if run_total_bdt > Decimal("0.00"):
            pr_lines.append({"account_id": ppay_acc["id"], "debit_bdt": 0, "credit_bdt": run_total_bdt, "currency": "BDT", "amount_fx": run_total_bdt, "fx_rate": 1, "memo": f"Net Payroll Payable {month_key}"})
        advance_asset_bdt = Decimal("0.00")
        if run_advance_bdt > Decimal("0.00") and ded_acc:
            cur.execute("SELECT id FROM accounts WHERE id = %s FOR UPDATE", (ded_acc["id"],))
            cur.execute(
                """
                SELECT COALESCE(SUM(jl.debit_bdt - jl.credit_bdt), 0) AS net_dr
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_entry_id
                WHERE jl.account_id = %s AND je.status = 'posted'
                """,
                (ded_acc["id"],),
            )
            capacity = max(Decimal("0.00"), d2(cur.fetchone()["net_dr"]))
            advance_asset_bdt = min(run_advance_bdt, capacity)
        if advance_asset_bdt > Decimal("0.00"):
            pr_lines.append({"account_id": ded_acc["id"], "debit_bdt": 0, "credit_bdt": advance_asset_bdt, "currency": "BDT", "amount_fx": advance_asset_bdt, "fx_rate": 1, "memo": f"Staff Advance Recovery {month_key}"})
        run_other_deduction_bdt = d2(run_deduction_bdt - advance_asset_bdt)
        if run_other_deduction_bdt > Decimal("0.00"):
            pr_lines.append({"account_id": exp_acc["id"], "debit_bdt": 0, "credit_bdt": run_other_deduction_bdt, "currency": "BDT", "amount_fx": run_other_deduction_bdt, "fx_rate": 1, "memo": f"Staff Deductions (payroll cost reduction) {month_key}"})
        je_id = post_balanced_journal(cur, month_end, "payroll_run", run_id, f"Monthly Payroll Run {month_key}", pr_lines, g.current_user["id"])

        cur.execute(
            "UPDATE payroll_runs SET total_bdt = %s, journal_entry_id = %s, finalized_at = NOW() WHERE id = %s RETURNING *",
            (run_total_bdt, je_id, run_id),
        )
        final_run = cur.fetchone()
        if open_month:
            held_days = _working_dates(cur, month_start, month_end)
            for emp_id in (c["emp"]["id"] for c in computed):
                for held in held_days:
                    cur.execute(
                        """
                        INSERT INTO attendance_days (employee_id, work_date, status, source, locked_by_payroll, locked_payroll_run_id)
                        VALUES (%s, %s, 'payroll_hold', 'payroll_hold', TRUE, %s)
                        ON CONFLICT (employee_id, work_date) DO NOTHING
                        """,
                        (emp_id, held, run_id),
                    )
        cur.execute(
            "UPDATE attendance_days SET locked_by_payroll = TRUE, locked_payroll_run_id = %s WHERE work_date BETWEEN %s AND %s AND locked_by_payroll = FALSE",
            (run_id, month_start, month_end),
        )
        log_audit(
            "payroll_run_finalized", "payroll_run", run_id,
            new_data={"month_key": month_key, "total_bdt": str(run_total_bdt), "gross_bdt": str(run_gross_bdt), "tax_bdt": str(run_tax_bdt), "future_month": future_month, "open_month": open_month},
            cur=cur,
        )
    if future_month or open_month:
        push_notification(
            title=f"{'Advance' if future_month else 'Mid-month'} payroll run created for {month_key}",
            body="A payroll run was created before the month closed; attendance recorded later is not reflected. Review before approval.",
            link="/payroll",
            severity="warn",
            role_code="owner",
        )
    body = {"ok": True, "payroll_run": final_run}
    if future_month or open_month:
        body["warning"] = "Run created before month end: later absences/punches are not reflected in this run."
    if attendance_warnings:
        body["attendance_warnings"] = attendance_warnings
    return jsonify(body), 201


def _attendance_finalise_warnings(cur, month_start: date, month_end: date) -> list[str]:
    """Warn (do not block) when devices, unmapped punches, or fresh absences make this month's attendance incomplete."""
    warnings: list[str] = []
    cur.execute(
        """
        SELECT COUNT(*) AS c FROM devices
        WHERE status IN ('offline', 'stale')
           OR last_sync_at IS NULL
           OR last_sync_at < NOW() - INTERVAL '6 hours'
        """
    )
    stale = int(cur.fetchone()["c"] or 0)
    if stale:
        warnings.append(f"{stale} attendance device(s) are offline or have not synced in 6 hours")
    cur.execute(
        """
        SELECT COUNT(*) AS c
        FROM raw_punches rp
        JOIN devices d ON d.id = rp.device_id
        WHERE (rp.punch_time_utc AT TIME ZONE 'Asia/Dhaka')::date BETWEEN %s AND %s
          AND NOT EXISTS (
                SELECT 1 FROM device_user_map m
                WHERE m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id)
          AND NOT (
                d.legacy_badge_fallback
                AND EXISTS (SELECT 1 FROM employees e WHERE e.device_user_id = rp.device_user_id))
        """,
        (month_start, month_end),
    )
    unmapped = int(cur.fetchone()["c"] or 0)
    if unmapped:
        warnings.append(f"{unmapped} unmapped punch(es) in this month are not included in attendance")
    cur.execute(
        """
        SELECT COUNT(*) AS c
        FROM attendance_days ad
        JOIN employees e ON e.id = ad.employee_id AND e.attendance_mode = 'device'
        WHERE ad.work_date BETWEEN %s AND %s
          AND ad.status = 'absent'
          AND EXISTS (
                SELECT 1 FROM devices d
                WHERE d.last_sync_at IS NOT NULL
                  AND ad.work_date > (d.last_sync_at AT TIME ZONE 'Asia/Dhaka')::date)
        """,
        (month_start, month_end),
    )
    fresh_absent = int(cur.fetchone()["c"] or 0)
    if fresh_absent:
        warnings.append(f"{fresh_absent} absent day(s) are newer than a device sync; punches may still be in transit")
    return warnings


def _approver_is_payee(cur, run_id: int) -> bool:
    """A non-superadmin approver/disburser must not be paid by the run they sign off (collusion of two people is the residual risk)."""
    from app.rbac import is_superadmin_user

    if is_superadmin_user(g.current_user):
        return False
    cur.execute(
        "SELECT 1 FROM payslips ps JOIN employees e ON e.id = ps.employee_id WHERE ps.payroll_run_id = %s AND e.user_id = %s LIMIT 1",
        (run_id, g.current_user["id"]),
    )
    return cur.fetchone() is not None


@payroll_bp.route("/payroll/api/runs/<int:run_id>", methods=["GET"])
@require_module("payroll", "view")
def api_get_payroll_run(run_id: int):
    """Return run summary, warnings, per-employee lines, and diff vs superseded run."""
    detail = get_run_detail(run_id)
    if not detail:
        return jsonify({"error": "Payroll run not found"}), 404
    user = g.current_user
    if not (is_superadmin_user(user) or has_permission(user, "payroll", "approve") or has_permission(user, "payroll", "view", scope="all")):
        emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
        if not emp:
            return jsonify({"error": "Payroll run not found"}), 404
        detail["employees"] = [e for e in detail["employees"] if e["employee_id"] == emp["id"]]
        detail["changes_since_previous"] = [c for c in detail["changes_since_previous"] if c["employee_id"] == emp["id"]]
    return jsonify({"ok": True, **detail})


@payroll_bp.route("/payroll/api/runs/<int:run_id>/rebuild", methods=["POST"])
@require_module("payroll", "create")
@require_recent_auth
def api_rebuild_payroll_run(run_id: int):
    """Rebuild an existing draft or verified payroll run cleanly by superseding it."""
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, month_key, origin, status FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
            existing = cur.fetchone()
            if not existing:
                return jsonify({"error": "Payroll run not found"}), 404
            if existing["status"] not in ("draft", "verified"):
                return jsonify({"error": f"Payroll run in status '{existing['status']}' cannot be rebuilt"}), 409
            run, rebuilt, plan = create_or_rebuild_draft_run(
                cur,
                existing["month_key"],
                origin=existing.get("origin") or "manual",
                actor_id=None if existing.get("origin") == "autodraft" else g.current_user["id"],
                force_rebuild=True,
            )
    except PayrollDraftConflict as exc:
        return jsonify({"error": str(exc)}), 409
    except PayrollBlockingError as exc:
        return jsonify({"error": str(exc), "warnings": exc.warnings}), 422
    return jsonify({"ok": True, "payroll_run": run, "rebuilt": rebuilt, "warnings": plan["warnings"], "lines_sha256": plan["lines_sha256"]})


@payroll_bp.route("/payroll/api/v3/attendance-close", methods=["POST"])
@require_module("payroll", "create")
def api_v3_close_attendance_month():
    """Close attendance month & fire month.attendance_closed -> Chain C Engine v2 draft payroll run."""
    from app.playbooks_v3 import close_attendance_month

    data = get_json_object()
    month_key = str(data.get("month_key") or "").strip()
    try:
        res = close_attendance_month(month_key, g.current_user["id"])
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(res)


@payroll_bp.route("/payroll/api/runs/<int:run_id>/verify", methods=["POST"])
@require_module("payroll", "approve")
@require_recent_auth
def api_verify_payroll_run(run_id: int):
    """CFO / HR verifies a pre-journal draft once blocking warnings are cleared."""
    try:
        with db_cursor(commit=True) as cur:
            verified = verify_draft_run(cur, run_id, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except PayrollBlockingError as exc:
        return jsonify({"error": str(exc), "warnings": exc.warnings}), 422
    except PayrollDraftConflict as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "payroll_run": verified})


@payroll_bp.route("/payroll/api/runs/<int:run_id>/approve", methods=["POST"])
@require_module("payroll", "approve")
def api_approve_payroll_run(run_id: int):
    """Dual-Control approval/finalization of a payroll run (v2 finalizes verified drafts atomically; legacy stamps approval)."""
    probe = query_one("SELECT id, status, origin, verified_by FROM payroll_runs WHERE id = %s", (run_id,))
    if not probe:
        return jsonify({"error": "Payroll run not found"}), 404

    v2_lifecycle = is_payroll_v2() or probe["status"] in ("draft", "verified") or probe.get("origin") == "autodraft"
    if v2_lifecycle:
        if not is_superadmin_user(g.current_user):
            return jsonify({"error": "Super Admin approval is required to finalize payroll"}), 403
        if not recent_auth_ok():
            return step_up_required_response()
        try:
            with db_cursor(commit=True) as cur:
                finalized = finalize_verified_run(cur, run_id, g.current_user["id"])
            return jsonify({"ok": True, "payroll_run": finalized})
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except DualControlViolation as exc:
            return jsonify({"error": str(exc)}), 403
        except PayrollBlockingError as exc:
            return jsonify({"error": str(exc), "warnings": exc.warnings}), 422
        except PayrollDraftConflict as exc:
            return jsonify({"error": str(exc)}), 409
        except (pg_errors.CheckViolation, pg_errors.RaiseException) as exc:
            return jsonify({"error": str(exc)}), 409

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
        run = cur.fetchone()
        if not run:
            return jsonify({"error": "Payroll run not found"}), 404
        if run["created_by"] == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: creator cannot approve their own payroll run"}), 403
        if run["status"] == "paid":
            return jsonify({"error": "Payroll run already paid/disbursed"}), 409
        if run["status"] != "finalized":
            return jsonify({"error": f"Payroll run is {run['status']} and cannot be approved"}), 409
        if _approver_is_payee(cur, run_id):
            return jsonify({"error": "Dual-control violation: you are paid by this payroll run and cannot approve it"}), 403
        cur.execute(
            "UPDATE payroll_runs SET approved_by = %s WHERE id = %s RETURNING *",
            (g.current_user["id"], run_id),
        )
        updated = cur.fetchone()
        log_audit("payroll_run_approved", "payroll_run", run_id, new_data={"approver_id": g.current_user["id"]}, cur=cur)
    return jsonify({"ok": True, "payroll_run": updated})


@payroll_bp.route("/payroll/api/runs/<int:run_id>/disburse", methods=["POST"])
@require_module("payroll", "approve")
def api_disburse_payroll_run(run_id: int):
    """Disburse net payroll cash (v2 skips held payslips while keeping held net in Payroll Payable 2100)."""
    data = request.get_json(silent=True) or {}
    cash_code = (data.get("account_code") or "1010").strip()
    ppay_acc = query_one("SELECT id FROM accounts WHERE code = '2100'")
    if not ppay_acc:
        return jsonify({"error": "Chart of accounts is missing payroll payable (2100)"}), 409
    cash_acc = query_one(
        "SELECT id, code, account_type FROM accounts WHERE code = %s AND account_type = 'ASSET' AND code = ANY(%s)",
        (cash_code, list(CASH_BANK_ACCOUNT_CODES)),
    )
    if not cash_acc:
        return jsonify({
            "error": f"Invalid disbursement account '{cash_code}': must be a cash or bank asset account ({', '.join(CASH_BANK_ACCOUNT_CODES)})."
        }), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
        run = cur.fetchone()
        if not run:
            return jsonify({"error": "Payroll run not found"}), 404
        is_v2_run = bool(is_payroll_v2() or run.get("verified_by") is not None or run.get("origin") == "autodraft")
        if is_v2_run and not recent_auth_ok():
            return step_up_required_response()
        if run["status"] == "paid":
            return jsonify({"error": "Payroll run already paid/disbursed"}), 409
        if run["status"] != "finalized":
            return jsonify({"error": f"Payroll run is {run['status']} and cannot be disbursed"}), 409
        if run["created_by"] == g.current_user["id"] and not run.get("approved_by"):
            return jsonify({"error": "Dual-control required: another approver must approve this payroll run first"}), 403
        if _approver_is_payee(cur, run_id):
            return jsonify({"error": "Dual-control violation: you are paid by this payroll run and cannot disburse it"}), 403
        cur.execute("SELECT COUNT(*) AS c FROM payslips WHERE payroll_run_id = %s", (run_id,))
        if run["journal_entry_id"] is None or int(cur.fetchone()["c"] or 0) == 0:
            return jsonify({"error": "Payroll run has no journal entry or payslips; nothing to disburse"}), 409
        if is_v2_run:
            updated, je_id = disburse_v2_run(cur, run, cash_acc, ppay_acc, g.current_user["id"])
            return jsonify({"ok": True, "payroll_run": updated, "disbursement_journal_entry_id": je_id})

        amt = d2(run["total_bdt"])
        je_id = None
        if amt > Decimal("0.00"):
            je_id = post_balanced_journal(
                cur,
                today_dhaka(),
                "payroll_disbursement",
                run_id,
                f"Payroll Disbursement {run['month_key']}",
                [
                    {"account_id": ppay_acc["id"], "debit_bdt": amt, "credit_bdt": 0, "currency": "BDT", "amount_fx": amt, "fx_rate": 1, "memo": f"Settle Payroll Payable {run['month_key']}"},
                    {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": amt, "currency": "BDT", "amount_fx": amt, "fx_rate": 1, "memo": f"Bank Disbursement {run['month_key']}"},
                ],
                g.current_user["id"],
            )
        cur.execute(
            """
            UPDATE payroll_runs
            SET status = 'paid', approved_by = COALESCE(approved_by, %s), disbursement_journal_entry_id = %s,
                disbursed_by = %s, disbursed_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s RETURNING *
            """,
            (g.current_user["id"] if run["created_by"] != g.current_user["id"] else run.get("approved_by"), je_id, g.current_user["id"], run_id),
        )
        updated = cur.fetchone()
        cur.execute(
            "UPDATE pay_items SET status = 'paid', paid_at = NOW() WHERE payroll_run_id = %s AND status = 'accrued'",
            (run_id,),
        )
        log_audit("payroll_run_disbursed", "payroll_run", run_id, new_data={"journal_entry_id": je_id, "amount_bdt": str(amt)}, cur=cur)
    return jsonify({"ok": True, "payroll_run": updated, "disbursement_journal_entry_id": je_id})


def _reverse_entry(cur, entry_id: int, entry_date: date, ref_type: str, ref_id: int, description: str, actor_id: int) -> int | None:
    cur.execute("SELECT * FROM journal_lines WHERE journal_entry_id = %s", (entry_id,))
    orig = cur.fetchall()
    if not orig:
        return None
    rev = [
        {
            "account_id": ol["account_id"],
            "debit_bdt": ol["credit_bdt"],
            "credit_bdt": ol["debit_bdt"],
            "currency": ol["currency"],
            "amount_fx": ol["amount_fx"],
            "fx_rate": ol["fx_rate"],
            "memo": description,
        }
        for ol in orig
    ]
    return post_balanced_journal(cur, entry_date, ref_type, ref_id, description, rev, actor_id, reversed_entry_id=entry_id)


def payroll_void_blocker(cur, run_id: int) -> str | None:
    """Why this run cannot be voided yet: money already moved on top of it would lose its counterpart."""
    cur.execute("SELECT id, status FROM payroll_payout_holds WHERE payroll_run_id = %s ORDER BY id FOR UPDATE", (run_id,))
    if any(h["status"] == "paid" for h in cur.fetchall()):
        return "A held salary of this run was already paid out separately; voiding the run would make it payable twice"
    cur.execute(
        """
        SELECT pr.month_key
        FROM late_streak_penalties p
        JOIN payroll_runs pr ON pr.id = p.reversed_in_run_id
        WHERE p.payroll_run_id = %s AND p.status = 'reversed'
        ORDER BY pr.month_key LIMIT 1
        """,
        (run_id,),
    )
    refund = cur.fetchone()
    if refund:
        return f"A late penalty deducted by this run was refunded by the {refund['month_key']} run; void that run first"
    return None


def _release_late_penalties_on_void(cur, run_id: int) -> dict[str, int]:
    """Undo what this run did to late-streak penalties. Needs sz.payroll_void (migration 062)."""
    cur.execute("SET LOCAL sz.payroll_void = '1'")
    steps = {
        # Refunds this run posted are owed again.
        "refunds_reopened": "UPDATE late_streak_penalties SET status = 'reversal_pending', reversed_in_run_id = NULL WHERE reversed_in_run_id = %s AND status = 'reversed'",
        # Deductions this run took are charged again by the next run.
        "penalties_released": "UPDATE late_streak_penalties SET status = 'accrued', payroll_run_id = NULL WHERE payroll_run_id = %s AND status = 'locked'",
        # Excused after this run deducted them: the void already gives the money back, so no refund is due.
        "penalties_dropped": "UPDATE late_streak_penalties SET status = 'voided' WHERE payroll_run_id = %s AND status = 'reversal_pending'",
    }
    counts = {}
    for key, sql in steps.items():
        cur.execute(sql, (run_id,))
        counts[key] = cur.rowcount
    return counts


def execute_payroll_run_void(cur, run_id: int, approver_id: int, reason: str) -> None:
    """Reverse accrual (+ disbursement) journals, release pay items, penalties, holds and attendance, and mark the run voided."""
    cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
    run = cur.fetchone()
    if not run:
        raise ValueError("Payroll run not found")
    if run["status"] == "voided":
        raise ValueError("Payroll run is already voided")
    if run["status"] not in ("finalized", "paid"):
        raise ValueError(f"Payroll run in status '{run['status']}' cannot be voided")
    blocker = payroll_void_blocker(cur, run_id)
    if blocker:
        raise ValueError(blocker)
    today = today_dhaka()
    label = f"Void payroll run {run['month_key']}: {reason}"
    if run.get("disbursement_journal_entry_id"):
        _reverse_entry(cur, run["disbursement_journal_entry_id"], today, "payroll_disbursement_void", run_id, label, approver_id)
    elif run["status"] == "paid":
        cur.execute(
            "SELECT id FROM journal_entries WHERE reference_type = 'payroll_disbursement' AND reference_id = %s AND reversed_entry_id IS NULL ORDER BY id DESC LIMIT 1",
            (run_id,),
        )
        legacy = cur.fetchone()
        if legacy:
            _reverse_entry(cur, legacy["id"], today, "payroll_disbursement_void", run_id, label, approver_id)
    if run.get("journal_entry_id"):
        _reverse_entry(cur, run["journal_entry_id"], today, "payroll_run_void", run_id, label, approver_id)
    from app.gamification import release_awards_on_payroll_void

    release_awards_on_payroll_void(cur, run_id, approver_id, reason)
    released = _release_late_penalties_on_void(cur, run_id)
    cur.execute("UPDATE payroll_payout_holds SET status = 'voided' WHERE payroll_run_id = %s AND status IN ('held', 'released')", (run_id,))
    released["holds_voided"] = cur.rowcount
    cur.execute(
        "UPDATE pay_items SET status = 'approved', payroll_run_id = NULL, paid_at = NULL WHERE payroll_run_id = %s AND status IN ('accrued', 'paid')",
        (run_id,),
    )
    cur.execute(
        "UPDATE overtime_candidates SET status = 'approved', payroll_run_id = NULL WHERE payroll_run_id = %s AND status = 'locked'",
        (run_id,),
    )
    cur.execute(
        "UPDATE off_day_work_awards SET status = 'accrued', payroll_run_id = NULL WHERE payroll_run_id = %s AND status = 'locked'",
        (run_id,),
    )
    cur.execute(
        """
        DELETE FROM attendance_days
        WHERE locked_payroll_run_id = %s AND status = 'payroll_hold' AND source = 'payroll_hold'
          AND first_in_utc IS NULL AND last_out_utc IS NULL
        """,
        (run_id,),
    )
    cur.execute("UPDATE attendance_days SET locked_by_payroll = FALSE, locked_payroll_run_id = NULL WHERE locked_payroll_run_id = %s", (run_id,))
    month_start, month_end = _month_bounds(run["month_key"])
    cur.execute(
        "UPDATE attendance_days SET locked_by_payroll = FALSE WHERE locked_by_payroll = TRUE AND locked_payroll_run_id IS NULL AND work_date BETWEEN %s AND %s",
        (month_start, month_end),
    )
    cur.execute(
        "UPDATE payroll_runs SET status = 'voided', voided_by = %s, voided_at = (NOW() AT TIME ZONE 'UTC'), void_reason = %s WHERE id = %s",
        (approver_id, reason, run_id),
    )
    log_audit(
        "payroll_run_voided", "payroll_run", run_id,
        old_data={"status": run["status"], "month_key": run["month_key"]},
        new_data={"status": "voided", "reason": reason, "approver_id": approver_id, **released},
        actor_id=approver_id,
        cur=cur,
    )


@payroll_bp.route("/payroll/api/runs/<int:run_id>/void-request", methods=["POST"])
@require_module("payroll", "approve")
def api_request_payroll_run_void(run_id: int):
    """Request a dual-control void of a payroll run (reversing journals are posted when another user approves)."""
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "A void reason is required"}), 400
    run = query_one("SELECT id, month_key, status FROM payroll_runs WHERE id = %s", (run_id,))
    if not run:
        return jsonify({"error": "Payroll run not found"}), 404
    if run["status"] not in ("finalized", "paid"):
        return jsonify({"error": f"Payroll run in status '{run['status']}' cannot be voided"}), 409
    with db_cursor(commit=True) as cur:
        blocker = payroll_void_blocker(cur, run_id)
    if blocker:
        return jsonify({"error": blocker}), 409
    approval_id = create_approval_request(
        entity_type="payroll_run_void",
        entity_id=run_id,
        action_type="void_payroll_run",
        payload={"month_key": run["month_key"], "reason": reason},
        reason=reason,
        creator_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "approval_id": approval_id, "status": "pending"}), 201


def _pending_tds_bdt(cur) -> Decimal:
    cur.execute(
        """
        SELECT COALESCE(SUM((payload_json->>'amount_bdt')::numeric), 0) AS pending
        FROM approvals
        WHERE entity_type = 'tds_remittance' AND status = 'pending' AND payload_json ? 'amount_bdt'
        """
    )
    return d2(cur.fetchone()["pending"])


def _tds_recent_bdt(cur, creator_id: int) -> Decimal:
    cur.execute(
        """
        SELECT COALESCE(SUM(amount_bdt), 0) AS recent
        FROM tds_remittances
        WHERE created_by = %s AND created_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours'
        """,
        (creator_id,),
    )
    return d2(cur.fetchone()["recent"])


def execute_tds_remittance(
    cur, amount: Decimal, reference: str, cash_code: str, actor_id: int, requested_by: int | None = None,
) -> tuple[dict, int]:
    """Post DR 2200 / CR cash for a TDS remittance and register its unique challan reference (row-locks account 2200)."""
    cur.execute("SELECT id FROM accounts WHERE code = '2200'")
    tds_acc = cur.fetchone()
    cur.execute("SELECT id FROM accounts WHERE code = %s AND account_type = 'ASSET'", (cash_code,))
    cash_acc = cur.fetchone()
    if not tds_acc or not cash_acc:
        return {"error": "Chart of accounts is missing TDS payable or the cash account"}, 409
    cur.execute("SELECT id FROM accounts WHERE id = %s FOR UPDATE", (tds_acc["id"],))
    cur.execute("SELECT id FROM tds_remittances WHERE lower(reference) = lower(%s)", (reference,))
    if cur.fetchone():
        return {"error": f"A TDS remittance with reference '{reference}' was already recorded"}, 409
    cur.execute(
        """
        SELECT COALESCE(SUM(jl.credit_bdt - jl.debit_bdt), 0) AS bal
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_entry_id
        WHERE jl.account_id = %s AND je.status = 'posted'
        """,
        (tds_acc["id"],),
    )
    balance = d2(cur.fetchone()["bal"])
    pending = _pending_tds_bdt(cur)
    if d2(amount + pending) > balance:
        return {
            "error": f"Remittance {amount} plus pending remittances {pending} exceeds TDS payable balance {balance}",
        }, 409
    je_id = post_balanced_journal(
        cur,
        today_dhaka(),
        "tds_remittance",
        None,
        f"TDS remittance ({reference})",
        [
            {"account_id": tds_acc["id"], "debit_bdt": amount, "credit_bdt": 0, "currency": "BDT", "amount_fx": amount, "fx_rate": 1, "memo": f"TDS remitted {reference}"},
            {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": amount, "currency": "BDT", "amount_fx": amount, "fx_rate": 1, "memo": f"TDS remitted {reference}"},
        ],
        actor_id,
    )
    cur.execute(
        """
        INSERT INTO tds_remittances (reference, amount_bdt, cash_account_code, journal_entry_id, created_by, approved_by)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (reference, amount, cash_code, je_id, requested_by or actor_id, actor_id if requested_by else None),
    )
    log_audit(
        "tds_remitted", "journal_entry", je_id,
        new_data={"amount_bdt": str(amount), "reference": reference, "balance_before": str(balance), "requested_by": requested_by},
        actor_id=actor_id,
        cur=cur,
    )
    return {"ok": True, "journal_entry_id": je_id, "balance_after": str(d2(balance - amount))}, 201


@payroll_bp.route("/payroll/api/tds/remit", methods=["POST"])
@require_module("payroll", "approve")
def api_remit_tds():
    """Remit withheld TDS to the tax authority: DR 2200 TDS Payable / CR cash or bank (unique reference; dual control above the threshold)."""
    data = request.get_json(silent=True) or {}
    cash_code = str(data.get("account_code") or "1010").strip()
    reference = (data.get("reference") or "").strip()[:120]
    try:
        amount = d2(data.get("amount_bdt"))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "amount_bdt must be numeric"}), 400
    if amount <= Decimal("0.00") or not reference:
        return jsonify({"error": "Positive amount_bdt and a challan/bank reference are required"}), 400
    if cash_code not in CASH_BANK_ACCOUNT_CODES:
        return jsonify({"error": f"account_code must be one of {', '.join(CASH_BANK_ACCOUNT_CODES)}"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM accounts WHERE code = '2200' FOR UPDATE")
        if cur.fetchone() is None:
            return jsonify({"error": "Chart of accounts is missing TDS payable (2200)"}), 409
        cur.execute("SELECT id FROM tds_remittances WHERE lower(reference) = lower(%s)", (reference,))
        if cur.fetchone():
            return jsonify({"error": f"A TDS remittance with reference '{reference}' was already recorded"}), 409
        cur.execute(
            """
            SELECT COALESCE(SUM(jl.credit_bdt - jl.debit_bdt), 0) AS bal
            FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_entry_id JOIN accounts a ON a.id = jl.account_id
            WHERE a.code = '2200' AND je.status = 'posted'
            """
        )
        balance = d2(cur.fetchone()["bal"])
        pending = _pending_tds_bdt(cur)
        if d2(amount + pending) > balance:
            return jsonify({
                "error": f"Remittance {amount} plus pending remittances {pending} exceeds TDS payable balance {balance}",
            }), 409
        recent = _tds_recent_bdt(cur, g.current_user["id"])
        threshold = approval_threshold_bdt("expense_approval_threshold_bdt")
        if amount > threshold or d2(recent + amount) > threshold:
            approval_id = create_approval_request(
                entity_type="tds_remittance",
                entity_id=None,
                action_type="tds_remit",
                payload={"amount_bdt": str(amount), "reference": reference, "account_code": cash_code},
                reason=f"TDS remittance {amount} BDT, ref {reference}",
                creator_id=g.current_user["id"],
                cur=cur,
                fingerprint=request_fingerprint("tds", reference.lower()),
            )
            return jsonify({"ok": True, "approval_required": True, "approval_id": approval_id, "status": "pending_approval"}), 202
        res, code = execute_tds_remittance(cur, amount, reference, cash_code, g.current_user["id"])
        if code >= 400:
            return jsonify(res), code
    return jsonify(res), code


@payroll_bp.route("/payroll/api/holds", methods=["GET"])
@require_module("payroll", "approve")
def api_list_payout_holds():
    """List held and released payroll payout holds with statutory deadlines."""
    rows = query_all(
        """
        SELECT h.*, e.full_name, e.employee_code, pr.month_key
        FROM payroll_payout_holds h
        JOIN employees e ON e.id = h.employee_id
        JOIN payroll_runs pr ON pr.id = h.payroll_run_id
        ORDER BY CASE h.status WHEN 'released' THEN 0 WHEN 'held' THEN 1 ELSE 2 END, h.statutory_deadline ASC, h.id DESC
        LIMIT %s
        """,
        (LIST_LIMIT,),
    )
    return jsonify({"ok": True, "holds": rows})


@payroll_bp.route("/payroll/api/holds/<int:hold_id>/pay", methods=["POST"])
@require_module("payroll", "approve")
@require_recent_auth
def api_pay_payout_hold(hold_id: int):
    """Disburse a released salary hold via its own balanced journal entry."""
    data = request.get_json(silent=True) or {}
    cash_code = (data.get("account_code") or "1010").strip()
    ppay_acc = query_one("SELECT id FROM accounts WHERE code = '2100'")
    cash_acc = query_one(
        "SELECT id, code, account_type FROM accounts WHERE code = %s AND account_type = 'ASSET' AND code = ANY(%s)",
        (cash_code, list(CASH_BANK_ACCOUNT_CODES)),
    )
    if not ppay_acc or not cash_acc:
        return jsonify({"error": f"Invalid disbursement account '{cash_code}' or missing Payroll Payable (2100)"}), 400
    try:
        with db_cursor(commit=True) as cur:
            hold, je_id = pay_released_hold(cur, hold_id, cash_acc, ppay_acc, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except DualControlViolation as exc:
        return jsonify({"error": str(exc)}), 403
    except PayrollDraftConflict as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "hold": hold, "disbursement_journal_entry_id": je_id})


@payroll_bp.route("/payroll/api/policy", methods=["GET"])
@require_module("payroll", "view")
def api_list_payroll_policies():
    """Return current and scheduled immutable HR policy versions."""
    rows = query_all(
        "SELECT id, effective_from, policy_sha256, policy_json, approval_id, created_by, approved_by, created_at "
        "FROM hr_policy_versions ORDER BY effective_from DESC LIMIT 50"
    )
    return jsonify({"ok": True, "policies": rows})


@payroll_bp.route("/payroll/payslips/<int:payslip_id>.pdf", methods=["GET"])
@require_module("payroll", "view")
def api_download_v2_payslip_pdf(payslip_id: int):
    """Scoped English-only payslip PDF download with Cache-Control: no-store (404 out of scope)."""
    ctx = fetch_payslip_pdf_context(payslip_id)
    if not ctx:
        return jsonify({"error": "Payslip not found"}), 404
    ps, emp, run, run_lines = ctx
    user = g.current_user
    can_view = False
    view_dec = decide(user, "payroll", "view")
    if is_superadmin_user(user) or has_permission(user, "payroll", "approve") or (view_dec.allowed and view_dec.scope == "all"):
        can_view = True
    else:
        viewer_emp = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
        if viewer_emp and viewer_emp["id"] == ps["employee_id"] and has_permission(user, "payroll", "view"):
            can_view = True
    if not can_view:
        return jsonify({"error": "Payslip not found"}), 404

    req_lang = request.args.get("lang")
    if req_lang is not None and req_lang.strip().lower() not in ("en", "bn", "bilingual"):
        return jsonify({"error": "lang must be en"}), 400
    pdf_bytes = build_payslip_pdf(ps, emp, run, lang="en", run_lines=run_lines)
    safe_name = secure_filename(f"payslip-{ps['month_key']}-{ps['id']}.pdf") or "payslip.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Cache-Control": "no-store",
        },
    )


api_create_payroll_run._sz_permission = ("payroll", "create")  # type: ignore[attr-defined]
