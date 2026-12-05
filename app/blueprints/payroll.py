"""Payroll Engine: Effective-dated Pay Profiles, Bonuses/Deductions, Payout Ceiling Guard & Payslip Snapshots."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
import uuid

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.approvals import create_approval_request, decide_approval, DualControlViolation
from app.audit import log_audit, push_notification
from app.blueprints.accounting import MissingFXRateError, post_balanced_journal, resolve_fx_rate
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.settings_engine import get_setting
from app.utils import d2

payroll_bp = Blueprint("payroll", __name__)

CASH_BANK_ACCOUNT_CODES = ("1010", "1020", "1030")


def check_payout_ceiling(cur, project_id: int | None, additional_bdt: Decimal) -> bool:
    """Return True if total editor pay on project exceeds its payout_ceiling_percent."""
    if not project_id:
        return False
    cur.execute("SELECT * FROM projects WHERE id = %s", (project_id,))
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
    if user["designation_code"] == "editor" and emp:
        profiles = query_all("SELECT pp.*, e.full_name FROM pay_profiles pp JOIN employees e ON e.id = pp.employee_id WHERE pp.employee_id = %s ORDER BY pp.effective_from DESC", (emp["id"],))
        items = query_all("SELECT pi.*, e.full_name, p.title AS project_title FROM pay_items pi JOIN employees e ON e.id = pi.employee_id LEFT JOIN projects p ON p.id = pi.project_id WHERE pi.employee_id = %s ORDER BY pi.id DESC", (emp["id"],))
        payslips = query_all("SELECT ps.*, e.full_name FROM payslips ps JOIN employees e ON e.id = ps.employee_id WHERE ps.employee_id = %s ORDER BY ps.month_key DESC", (emp["id"],))
        runs = []
    else:
        profiles = query_all("SELECT pp.*, e.full_name FROM pay_profiles pp JOIN employees e ON e.id = pp.employee_id ORDER BY pp.status, pp.effective_from DESC")
        items = query_all("SELECT pi.*, e.full_name, p.title AS project_title FROM pay_items pi JOIN employees e ON e.id = pi.employee_id LEFT JOIN projects p ON p.id = pi.project_id ORDER BY pi.id DESC")
        payslips = query_all("SELECT ps.*, e.full_name FROM payslips ps JOIN employees e ON e.id = ps.employee_id ORDER BY ps.month_key DESC, e.full_name")
        runs = query_all("SELECT * FROM payroll_runs ORDER BY month_key DESC")

    employees = query_all("SELECT id, full_name, employee_code FROM employees WHERE status = 'active' ORDER BY full_name")
    projects = query_all("SELECT id, title FROM projects ORDER BY id DESC")
    return render_template(
        "payroll.html",
        profiles=profiles,
        items=items,
        payslips=payslips,
        runs=runs,
        employees=employees,
        projects=projects,
    )


@payroll_bp.route("/payroll/api/profiles", methods=["POST"])
@require_module("payroll", "create")
def api_request_pay_profile():
    """Creating/updating a pay profile adds a pending effective-dated row + Dual-Control approval."""
    data = request.get_json(silent=True) or {}
    emp_id = data.get("employee_id")
    if not query_one("SELECT id FROM employees WHERE id = %s", (emp_id,)):
        return jsonify({"error": "Employee not found"}), 404
    pay_type = data.get("pay_type", "fixed")
    if pay_type not in ("fixed", "per_project", "hybrid"):
        return jsonify({"error": "Invalid pay_type"}), 400

    with db_cursor(commit=True) as cur:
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
                d2(data.get("base_amount", 0)),
                data.get("currency", "BDT"),
                bool(data.get("attendance_affects_pay", True)),
                data.get("per_project_basis") or None,
                d2(data.get("per_project_rate", 0)),
                data.get("earning_trigger", "final_delivery"),
                data.get("effective_from") or date.today().isoformat(),
                g.current_user["id"],
            ),
        )
        prof = cur.fetchone()

    approval_id = create_approval_request(
        entity_type="pay_profile",
        entity_id=prof["id"],
        action_type="pay_profile_change",
        payload={"employee_id": emp_id, "pay_type": pay_type, "base_amount": str(prof["base_amount"])},
        reason=data.get("reason") or "Pay profile update",
        creator_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "pay_profile": prof, "approval_id": approval_id}), 201


@payroll_bp.route("/payroll/api/items", methods=["POST"])
@require_module("payroll", "create")
def api_create_pay_item():
    """Add bonus, deduction, or manual project pay item with Dual-Control + Payout Ceiling Guard."""
    data = request.get_json(silent=True) or {}
    emp_id = data.get("employee_id")
    source_type = data.get("source_type", "bonus")
    if source_type not in ("salary", "project", "bonus", "deduction"):
        return jsonify({"error": "Invalid source_type"}), 400
    amt = d2(data.get("amount"))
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
    project_id = data.get("project_id") or None

    with db_cursor(commit=True) as cur:
        ceiling_exceeded = False
        if source_type in ("project", "bonus") and project_id:
            ceiling_exceeded = check_payout_ceiling(cur, int(project_id), amt_bdt)
            if ceiling_exceeded:
                push_notification(
                    title=f"RED FLAG: Payout Ceiling Exceeded (Project #{project_id})",
                    body=f"Pay item of {amt_bdt} BDT exceeds project payout budget ceiling.",
                    link="/payroll",
                    severity="danger",
                    role_code="accounts",
                    commit=False,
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
                (data.get("kind") or "").strip(),
                project_id,
                data.get("deliverable_id") or None,
                (data.get("description") or f"{source_type} entry").strip(),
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
        payload={"employee_id": emp_id, "amount_bdt": str(amt_bdt), "ceiling_exceeded": ceiling_exceeded},
        reason=(data.get("description") or f"{source_type} approval"),
        creator_id=g.current_user["id"],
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
        cur.execute("SELECT id, status FROM pay_items WHERE id = %s FOR UPDATE", (item_id,))
        lk = cur.fetchone()
        if not lk or lk["status"] != "pending":
            return jsonify({"error": f"Pay item already {lk['status'] if lk else 'missing'}"}), 409
        cur.execute(
            "SELECT id FROM approvals WHERE entity_type = 'pay_item' AND entity_id = %s AND status = 'rejected' LIMIT 1",
            (item_id,),
        )
        if cur.fetchone():
            return jsonify({"error": "Cannot approve pay item: linked approval request was already rejected."}), 409
        cur.execute(
            "UPDATE pay_items SET status = 'approved', approver_id = %s, approved_at = NOW() WHERE id = %s AND status = 'pending' AND creator_id <> %s RETURNING *",
            (g.current_user["id"], item_id, g.current_user["id"]),
        )
        updated = cur.fetchone()
        if updated:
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


@payroll_bp.route("/payroll/api/items/<int:item_id>/pay", methods=["POST"])
@require_module("payroll", "approve")
def api_pay_single_item(item_id: int):
    """Disburse an approved pay item and post balanced journal entry."""
    item = query_one("SELECT * FROM pay_items WHERE id = %s", (item_id,))
    if not item:
        return jsonify({"error": "Pay item not found"}), 404
    if item["status"] != "approved":
        return jsonify({"error": "Pay item must be approved before payout"}), 409
    if item.get("source_type") == "deduction":
        return jsonify({"error": "Deduction pay items cannot be disbursed as cash payouts; apply them via monthly payroll runs."}), 400

    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5000'")
    cash_acc = query_one("SELECT id FROM accounts WHERE code = '1010'")
    amt_bdt = d2(item["amount_bdt"])

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT status FROM pay_items WHERE id = %s FOR UPDATE", (item_id,))
        lk = cur.fetchone()
        if not lk or lk["status"] != "approved":
            return jsonify({"error": "Pay item is no longer in approved status"}), 409
        je_id = post_balanced_journal(
            cur,
            date.today(),
            "pay_item",
            item_id,
            f"Payout: {item['description']}",
            [
                {"account_id": exp_acc["id"], "debit_bdt": amt_bdt, "credit_bdt": 0, "currency": "BDT", "amount_fx": amt_bdt, "fx_rate": 1, "memo": item["description"]},
                {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": amt_bdt, "currency": "BDT", "amount_fx": amt_bdt, "fx_rate": 1, "memo": item["description"]},
            ],
            g.current_user["id"],
        )
        cur.execute(
            "UPDATE pay_items SET status = 'paid', journal_entry_id = %s, paid_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s",
            (je_id, item_id),
        )
    log_audit("pay_item_paid", "pay_item", item_id, new_data={"journal_entry_id": je_id, "amount_bdt": str(amt_bdt)})
    return jsonify({"ok": True, "journal_entry_id": je_id})


def _compute_bd_monthly_tax(monthly_gross_bdt: Decimal, flat_pct: Decimal) -> Decimal:
    """Compute monthly withholding using flat setting if >0, else progressive module_settings.payroll.tax_slabs_bdt."""
    if flat_pct > Decimal("0.00"):
        return d2(monthly_gross_bdt * (flat_pct / Decimal("100.00")))
    from app.settings_engine import get_setting
    slabs = get_setting("payroll", "tax_slabs_bdt", []) or []
    if not slabs:
        return Decimal("0.00")
    annual = monthly_gross_bdt * Decimal("12")
    prev_cap = Decimal("0")
    annual_tax = Decimal("0")
    ordered = sorted(
        slabs,
        key=lambda x: (x.get("up_to") is None, Decimal(str(x["up_to"])) if x.get("up_to") is not None else Decimal("0")),
    )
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
    return d2(annual_tax / Decimal("12"))


@payroll_bp.route("/payroll/api/runs", methods=["POST"])
@require_module("payroll", "approve")
def api_create_payroll_run():
    """Run monthly payroll: groups active fixed/hybrid salaries + approved pay_items into immutable payslip snapshots & journal."""
    data = request.get_json(silent=True) or {}
    month_key = (data.get("month_key") or date.today().strftime("%Y-%m")).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month_key):
        return jsonify({"error": "Invalid month_key format; expected YYYY-MM"}), 400
    if query_one("SELECT id FROM payroll_runs WHERE month_key = %s", (month_key,)):
        return jsonify({"error": f"Payroll run for {month_key} already exists"}), 409

    tax_setting = query_one("SELECT value_json FROM system_settings WHERE key = 'tax_withholding_percent'")
    tax_pct = d2((tax_setting["value_json"] or {}).get("percent", 0)) if tax_setting else Decimal("0.00")

    employees = query_all("SELECT * FROM employees WHERE status = 'active' ORDER BY id")
    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5000'")
    ppay_acc = query_one("SELECT id FROM accounts WHERE code = '2100'")
    tds_acc = query_one("SELECT id FROM accounts WHERE code = '2200'")
    ded_acc = query_one("SELECT id FROM accounts WHERE code = '1300'")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO payroll_runs (month_key, run_date, total_bdt, status, created_by)
            VALUES (%s, CURRENT_DATE, 0.00, 'finalized', %s)
            RETURNING *
            """,
            (month_key, g.current_user["id"]),
        )
        run = cur.fetchone()
        run_id = run["id"]
        run_total_bdt = Decimal("0.00")
        run_tax_bdt = Decimal("0.00")
        run_gross_bdt = Decimal("0.00")
        run_deduction_bdt = Decimal("0.00")

        for emp in employees:
            cur.execute(
                """
                SELECT * FROM pay_profiles
                WHERE employee_id = %s AND status = 'active'
                ORDER BY effective_from DESC LIMIT 1
                """,
                (emp["id"],),
            )
            prof = cur.fetchone()
            base_bdt = Decimal("0.00")
            if prof and prof["pay_type"] in ("fixed", "hybrid") and d2(prof["base_amount"]) > Decimal("0.00"):
                try:
                    fx = resolve_fx_rate(prof["currency"], cur=cur)
                except MissingFXRateError as exc:
                    return jsonify({"error": str(exc)}), 422
                base_bdt = d2(d2(prof["base_amount"]) * fx)

                # If attendance affects pay, deduct unexcused absent days (count / 30)
                if prof["attendance_affects_pay"]:
                    cur.execute(
                        """
                        SELECT COUNT(*) AS absents FROM attendance_days
                        WHERE employee_id = %s AND to_char(work_date, 'YYYY-MM') = %s AND status = 'absent'
                        """,
                        (emp["id"], month_key),
                    )
                    absents = cur.fetchone()["absents"] or 0
                    if absents > 0:
                        base_bdt = max(Decimal("0.00"), d2(base_bdt - (base_bdt / Decimal("30.00")) * Decimal(absents)))

            cur.execute(
                """
                SELECT * FROM pay_items
                WHERE employee_id = %s AND status = 'approved' AND payroll_run_id IS NULL
                FOR UPDATE
                """,
                (emp["id"],),
            )
            emp_items = cur.fetchall()
            additions_bdt = sum(d2(i["amount_bdt"]) for i in emp_items if i["source_type"] != "deduction")
            deductions_bdt = sum(d2(i["amount_bdt"]) for i in emp_items if i["source_type"] == "deduction")

            gross = d2(base_bdt + additions_bdt)
            if gross <= Decimal("0.00") and deductions_bdt <= Decimal("0.00"):
                continue

            tax_bdt = _compute_bd_monthly_tax(gross, tax_pct)
            total_ded = d2(deductions_bdt + tax_bdt)
            net_bdt = max(Decimal("0.00"), d2(gross - total_ded))
            effective_tax = min(tax_bdt, gross)
            applied_ded = max(Decimal("0.00"), d2(gross - effective_tax - net_bdt))
            run_gross_bdt = d2(run_gross_bdt + gross)
            run_total_bdt = d2(run_total_bdt + net_bdt)
            run_tax_bdt = d2(run_tax_bdt + effective_tax)
            run_deduction_bdt = d2(run_deduction_bdt + applied_ded)

            lines: list[dict[str, str]] = []
            if base_bdt > Decimal("0.00"):
                lines.append({"kind": "earning", "description": f"Base Salary ({month_key})", "amount_bdt": str(base_bdt)})
            for i in emp_items:
                lines.append({
                    "kind": "deduction" if i["source_type"] == "deduction" else "earning",
                    "description": i["description"] or i["source_type"].title(),
                    "amount_bdt": str(d2(i["amount_bdt"])),
                })
            if effective_tax > Decimal("0.00"):
                lines.append({"kind": "tax", "description": f"Income Tax / TDS ({tax_pct}%)", "amount_bdt": str(effective_tax)})

            snapshot = {
                "month_key": month_key,
                "employee_code": emp["employee_code"],
                "full_name": emp["full_name"],
                "pay_type": prof["pay_type"] if prof else "none",
                "base_salary_bdt": str(base_bdt),
                "additions_bdt": str(additions_bdt),
                "deductions_bdt": str(deductions_bdt),
                "tax_withholding_percent": str(tax_pct),
                "tax_bdt": str(effective_tax),
                "net_bdt": str(net_bdt),
                "lines": lines,
                "items": [{"id": i["id"], "type": i["source_type"], "desc": i["description"], "amount_bdt": str(i["amount_bdt"])} for i in emp_items],
            }
            cur.execute(
                """
                INSERT INTO payslips (payroll_run_id, employee_id, month_key, gross_bdt, deductions_bdt, net_bdt, snapshot_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (run_id, emp["id"], month_key, gross, total_ded, net_bdt, Jsonb(snapshot)),
            )
            if emp_items:
                item_ids = [i["id"] for i in emp_items]
                cur.execute(
                    "UPDATE pay_items SET payroll_run_id = %s, status = 'accrued' WHERE id = ANY(%s)",
                    (run_id, item_ids),
                )

        je_id = None
        if ded_acc:
            total_exp_debit = run_gross_bdt
        else:
            total_exp_debit = d2(run_total_bdt + run_tax_bdt)
        if total_exp_debit > Decimal("0.00"):
            pr_lines = [
                {"account_id": exp_acc["id"], "debit_bdt": total_exp_debit, "credit_bdt": 0, "currency": "BDT", "amount_fx": total_exp_debit, "fx_rate": 1, "memo": f"Payroll Gross {month_key}"},
            ]
            payable_credit = run_total_bdt
            if run_tax_bdt > Decimal("0.00"):
                if tds_acc:
                    pr_lines.append({"account_id": tds_acc["id"], "debit_bdt": 0, "credit_bdt": run_tax_bdt, "currency": "BDT", "amount_fx": run_tax_bdt, "fx_rate": 1, "memo": f"TDS Payable {month_key}"})
                else:
                    payable_credit = d2(payable_credit + run_tax_bdt)
            if payable_credit > Decimal("0.00"):
                pr_lines.append({"account_id": ppay_acc["id"], "debit_bdt": 0, "credit_bdt": payable_credit, "currency": "BDT", "amount_fx": payable_credit, "fx_rate": 1, "memo": f"Net Payroll Payable {month_key}"})
            if ded_acc and run_deduction_bdt > Decimal("0.00"):
                pr_lines.append({"account_id": ded_acc["id"], "debit_bdt": 0, "credit_bdt": run_deduction_bdt, "currency": "BDT", "amount_fx": run_deduction_bdt, "fx_rate": 1, "memo": f"Staff Deduction Recovery {month_key}"})
            je_id = post_balanced_journal(
                cur,
                date.today(),
                "payroll_run",
                run_id,
                f"Monthly Payroll Run {month_key}",
                pr_lines,
                g.current_user["id"],
            )

        cur.execute(
            "UPDATE payroll_runs SET total_bdt = %s, journal_entry_id = %s, finalized_at = NOW() WHERE id = %s RETURNING *",
            (run_total_bdt, je_id, run_id),
        )
        final_run = cur.fetchone()

    log_audit("payroll_run_finalized", "payroll_run", run_id, new_data={"month_key": month_key, "total_bdt": str(run_total_bdt)})
    return jsonify({"ok": True, "payroll_run": final_run}), 201


@payroll_bp.route("/payroll/api/runs/<int:run_id>/approve", methods=["POST"])
@require_module("payroll", "approve")
def api_approve_payroll_run(run_id: int):
    """Dual-Control approval of a payroll run before cash disbursement."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
        run = cur.fetchone()
        if not run:
            return jsonify({"error": "Payroll run not found"}), 404
        if run["created_by"] == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: creator cannot approve their own payroll run"}), 403
        if run["status"] == "paid":
            return jsonify({"error": "Payroll run already paid/disbursed"}), 409
        cur.execute(
            "UPDATE payroll_runs SET approved_by = %s WHERE id = %s RETURNING *",
            (g.current_user["id"], run_id),
        )
        updated = cur.fetchone()
    log_audit("payroll_run_approved", "payroll_run", run_id, new_data={"approver_id": g.current_user["id"]})
    return jsonify({"ok": True, "payroll_run": updated})


@payroll_bp.route("/payroll/api/runs/<int:run_id>/disburse", methods=["POST"])
@require_module("payroll", "approve")
def api_disburse_payroll_run(run_id: int):
    """Disburse net payroll cash: DR 2100 Payroll Payable / CR 1010 Bank (or chosen cash/bank asset account)."""
    data = request.get_json(silent=True) or {}
    cash_code = (data.get("account_code") or "1010").strip()
    ppay_acc = query_one("SELECT id FROM accounts WHERE code = '2100'")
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
        if run["status"] == "paid":
            return jsonify({"error": "Payroll run already paid/disbursed"}), 409
        if run["created_by"] == g.current_user["id"] and not run.get("approved_by"):
            return jsonify({"error": "Dual-control required: another approver must approve this payroll run first"}), 403
        amt = d2(run["total_bdt"])
        je_id = None
        if amt > Decimal("0.00"):
            je_id = post_balanced_journal(
                cur,
                date.today(),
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
            "UPDATE payroll_runs SET status = 'paid', approved_by = COALESCE(approved_by, %s) WHERE id = %s RETURNING *",
            (g.current_user["id"] if run["created_by"] != g.current_user["id"] else run.get("approved_by"), run_id),
        )
        updated = cur.fetchone()
        cur.execute(
            "UPDATE pay_items SET status = 'paid', paid_at = NOW() WHERE payroll_run_id = %s AND status = 'accrued'",
            (run_id,),
        )
    log_audit("payroll_run_disbursed", "payroll_run", run_id, new_data={"journal_entry_id": je_id, "amount_bdt": str(amt)})
    return jsonify({"ok": True, "payroll_run": updated, "disbursement_journal_entry_id": je_id})
