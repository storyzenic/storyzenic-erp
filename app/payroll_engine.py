"""Deterministic Payroll Engine v2: Pre-Journal Drafts, Payout Holds, Dual-Control Finalization & Escalation."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import logging
import os
from typing import Any

from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.gamification import (
    get_employee_month_points_for_payroll,
    is_gamification_payroll_enabled,
    mark_awards_counted_in_run,
)
from app.i18n import t
from app.policy import get_policy
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, d2, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.payroll_v2")

PAYROLL_ADVISORY_LOCK_NS = 41080


class PayrollDraftConflict(ValueError):
    """Raised on 409 state / hash conflicts in payroll v2 lifecycle."""


class PayrollBlockingError(ValueError):
    """Raised on 422 blocking warnings during verify / finalize."""

    def __init__(self, message: str, warnings: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.warnings = warnings or []


def is_payroll_v2() -> bool:
    return os.environ.get("PAYROLL_ENGINE", "legacy").strip().lower() == "v2"


def _q2(val: Decimal | str | int | float) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _q4(val: Decimal | str | int | float) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_statutory_deadline(cur: Any, month_end: date) -> date:
    """Return the 7th expected working day after month_end (Bangladesh Labour Act s.123)."""
    pol_wrap = get_policy(cur, month_end)
    weekly = str((pol_wrap["policy"].get("office") or {}).get("weekly_holiday") or "Friday").strip().lower()
    cur.execute(
        "SELECT holiday_date FROM holidays WHERE holiday_date > %s AND holiday_date <= %s",
        (month_end, month_end + timedelta(days=60)),
    )
    holidays = {r["holiday_date"] for r in cur.fetchall()}
    cur_d = month_end + timedelta(days=1)
    working_seen = 0
    while working_seen < 7:
        if cur_d.strftime("%A").lower() != weekly and cur_d not in holidays:
            working_seen += 1
            if working_seen == 7:
                return cur_d
        cur_d += timedelta(days=1)
    return cur_d


def _divisor_for_month(cur: Any, P: dict[str, Any], month_start: date, month_end: date) -> Decimal:
    from app.blueprints.payroll import _working_days

    sal = P.get("salary") or {}
    mode = str(sal.get("daily_rate_divisor_mode") or "fixed_30")
    if mode == "calendar_days":
        return Decimal((month_end - month_start).days + 1)
    if mode == "working_days":
        return Decimal(max(1, _working_days(cur, month_start, month_end)))
    if mode == "custom":
        custom = sal.get("daily_rate_divisor_custom")
        if custom is None or Decimal(str(custom)) <= Decimal("0"):
            raise PayrollBlockingError("Custom daily rate divisor is not configured")
        return Decimal(str(custom))
    return Decimal("30")


def _reverse_lookup_penalty_amount(cur: Any, penalty_row: dict[str, Any], fallback_daily: Decimal) -> Decimal:
    """Look up the exact amount deducted on the original locked payroll_run_lines row."""
    prev_run_id = penalty_row.get("payroll_run_id")
    if prev_run_id:
        cur.execute(
            """
            SELECT amount_bdt FROM payroll_run_lines
            WHERE payroll_run_id = %s AND employee_id = %s AND component = 'late_penalty'
              AND %s = ANY(source_ids)
            ORDER BY id DESC LIMIT 1
            """,
            (prev_run_id, penalty_row["employee_id"], int(penalty_row["id"])),
        )
        hit = cur.fetchone()
        if hit:
            return _q2(hit["amount_bdt"])
    return _q2(fallback_daily * Decimal(str(penalty_row.get("penalty_days") or 1)))


def _component_desc(component: str, *, extra_en: str = "", extra_bn: str = "") -> tuple[str, str]:
    en = t(f"pay.{component}", "en")
    bn = t(f"pay.{component}", "bn")
    if extra_en:
        en = f"{en} ({extra_en})"
    if extra_bn:
        bn = f"{bn} ({extra_bn})"
    return en, bn


def compute_lines_sha256(lines: list[dict[str, Any]]) -> str:
    canonical = [
        {
            "employee_id": int(ln["employee_id"]),
            "seq": int(ln["seq"]),
            "component": ln["component"],
            "kind": ln["kind"],
            "quantity": str(_q4(ln["quantity"])),
            "unit": ln["unit"],
            "rate_bdt": str(_q4(ln["rate_bdt"])),
            "multiplier": str(_q4(ln["multiplier"])),
            "amount_bdt": str(_q2(ln["amount_bdt"])),
            "source_table": ln.get("source_table") or "",
            "source_ids": [int(x) for x in (ln.get("source_ids") or [])],
        }
        for ln in sorted(lines, key=lambda x: (int(x["employee_id"]), int(x["seq"])))
    ]
    return _canonical_sha256(canonical)


def compute_month_plan(cur: Any, month_key: str) -> dict[str, Any]:
    """Deterministically compute v2 payroll lines, warnings, salary holds, and hashes for month_key."""
    from app.blueprints.accounting import MissingFXRateError, resolve_fx_rate
    from app.blueprints.payroll import (
        PayrollConfigError,
        _compute_bd_monthly_tax,
        _employee_base_bdt,
        _fy_bounds,
        _fy_one_off_bdt,
        _fy_one_off_tax_withheld,
        _is_advance_recovery,
        _load_tax_flat_pct,
        _month_bounds,
    )

    month_start, month_end = _month_bounds(month_key)
    pol_wrap = get_policy(cur, month_end)
    P = pol_wrap["policy"]
    policy_version_id = int(pol_wrap["id"])

    warnings: list[dict[str, Any]] = []
    try:
        tax_pct = _load_tax_flat_pct()
    except PayrollConfigError as exc:
        warnings.append({"code": "invalid_tax_config", "blocking": True, "message": str(exc)})
        tax_pct = Decimal("0")

    slabs = get_setting("payroll", "tax_slabs_bdt", []) or []
    cur.execute("SELECT id FROM accounts WHERE code = '5000'")
    exp_acc = cur.fetchone()
    cur.execute("SELECT id FROM accounts WHERE code = '2100'")
    ppay_acc = cur.fetchone()
    cur.execute("SELECT id FROM accounts WHERE code = '2200'")
    tds_acc = cur.fetchone()
    cur.execute("SELECT id FROM accounts WHERE code = '1300'")
    ded_acc = cur.fetchone()
    if not exp_acc or not ppay_acc:
        warnings.append({"code": "missing_gl_accounts", "blocking": True, "message": "Chart of accounts missing 5000 or 2100"})

    # Month-wide unresolved attendance blockers
    cur.execute(
        """
        SELECT ad.employee_id, e.full_name, ad.work_date, ad.verification_state
        FROM attendance_days ad
        JOIN employees e ON e.id = ad.employee_id
        WHERE ad.work_date BETWEEN %s AND %s
          AND ad.verification_state IN ('conflict', 'pending_review')
        ORDER BY ad.work_date, ad.employee_id
        """,
        (month_start, month_end),
    )
    unresolved_att = cur.fetchall()
    for row in unresolved_att:
        warnings.append({
            "code": "attendance_conflict_or_pending",
            "blocking": True,
            "employee_id": row["employee_id"],
            "message": f"{row['full_name']} on {row['work_date']}: verification_state={row['verification_state']}",
        })

    cur.execute(
        """
        SELECT rf.id, rf.employee_id, e.full_name, rf.work_date
        FROM employee_red_flags rf
        JOIN employees e ON e.id = rf.employee_id
        WHERE rf.status = 'held_outage'
          AND (rf.work_date IS NULL OR rf.work_date BETWEEN %s AND %s)
        ORDER BY rf.id
        """,
        (month_start, month_end),
    )
    for row in cur.fetchall():
        warnings.append({
            "code": "held_outage_red_flag",
            "blocking": True,
            "employee_id": row["employee_id"],
            "red_flag_id": row["id"],
            "message": f"Outage-held red flag #{row['id']} for {row['full_name']} ({row['work_date']})",
        })

    # Non-blocking month-wide pending queues
    cur.execute(
        "SELECT COUNT(*) AS c FROM late_explanations WHERE status = 'pending' AND work_date BETWEEN %s AND %s",
        (month_start, month_end),
    )
    pend_le = int(cur.fetchone()["c"] or 0)
    if pend_le:
        warnings.append({"code": "pending_late_explanations", "blocking": False, "count": pend_le, "message": f"{pend_le} pending late explanation(s) will roll to next draft"})

    cur.execute(
        "SELECT COUNT(*) AS c FROM overtime_candidates WHERE status = 'pending' AND work_date BETWEEN %s AND %s",
        (month_start, month_end),
    )
    pend_ot = int(cur.fetchone()["c"] or 0)
    if pend_ot:
        warnings.append({"code": "pending_overtime_candidates", "blocking": False, "count": pend_ot, "message": f"{pend_ot} pending overtime candidate(s) excluded until approved"})

    cur.execute(
        "SELECT COUNT(*) AS c FROM off_day_work_awards WHERE status = 'accrued' AND verification = 'pending' AND work_date BETWEEN %s AND %s",
        (month_start, month_end),
    )
    pend_od = int(cur.fetchone()["c"] or 0)
    if pend_od:
        warnings.append({"code": "pending_off_day_awards", "blocking": False, "count": pend_od, "message": f"{pend_od} pending off-day award(s) excluded until verified"})

    # Current open salary holds
    cur.execute(
        "SELECT employee_id, ARRAY_AGG(id ORDER BY id) AS flag_ids FROM employee_red_flags WHERE status = 'open' AND blocks_salary = TRUE GROUP BY employee_id"
    )
    held_map: dict[int, list[int]] = {int(r["employee_id"]): [int(x) for x in (r["flag_ids"] or [])] for r in cur.fetchall()}

    D = _divisor_for_month(cur, P, month_start, month_end)
    cur.execute(
        """
        SELECT e.*, d.name AS designation_title
        FROM employees e
        LEFT JOIN users u ON u.id = e.user_id
        LEFT JOIN designations d ON d.id = u.designation_id
        WHERE e.status = 'active'
          AND (e.start_date IS NULL OR e.start_date <= %s)
        ORDER BY e.id
        """,
        (month_end,),
    )
    employees = cur.fetchall()

    emp_bundles: list[dict[str, Any]] = []
    all_lines: list[dict[str, Any]] = []
    input_fingerprint_rows: list[dict[str, Any]] = []
    total_gross = Decimal("0.00")
    total_net = Decimal("0.00")
    total_held_net = Decimal("0.00")
    total_ded = Decimal("0.00")
    total_tax = Decimal("0.00")
    total_advance = Decimal("0.00")

    for emp in employees:
        eid = int(emp["id"])
        try:
            base_bdt, pay_type, prof = _employee_base_bdt(cur, emp, month_start, month_end, as_of=month_end)
            fx_rate_used = str(resolve_fx_rate(prof["currency"], as_of=month_end, cur=cur)) if prof else "1"
        except (MissingFXRateError, ValueError) as exc:
            warnings.append({"code": "missing_fx_rate", "blocking": True, "employee_id": eid, "message": f"{emp['employee_code']}: {exc}"})
            base_bdt, pay_type, prof, fx_rate_used = Decimal("0.00"), "none", None, "error"

        cur.execute(
            "SELECT * FROM pay_items WHERE employee_id = %s AND status = 'approved' AND payroll_run_id IS NULL ORDER BY id",
            (eid,),
        )
        pay_items = cur.fetchall()

        cur.execute(
            """
            SELECT ad.id, ad.work_date, ad.status, ad.expected_working_day, ad.reconciled_at
            FROM attendance_days ad
            WHERE ad.employee_id = %s AND ad.work_date BETWEEN %s AND %s
            ORDER BY ad.work_date
            """,
            (eid, month_start, month_end),
        )
        att_rows = cur.fetchall()

        cur.execute(
            """
            SELECT id, leave_date FROM leave_requests
            WHERE employee_id = %s AND leave_date BETWEEN %s AND %s AND status = 'approved' AND leave_type = 'unpaid'
            ORDER BY leave_date, id
            """,
            (eid, month_start, month_end),
        )
        unpaid_leaves = cur.fetchall()

        cur.execute(
            """
            SELECT * FROM late_streak_penalties
            WHERE employee_id = %s AND status = 'accrued' AND trigger_date <= %s
            ORDER BY trigger_date, id
            """,
            (eid, month_end),
        )
        accrued_penalties = cur.fetchall()

        cur.execute(
            """
            SELECT * FROM late_streak_penalties
            WHERE employee_id = %s AND status = 'reversal_pending'
            ORDER BY trigger_date, id
            """,
            (eid,),
        )
        reversal_penalties = cur.fetchall()

        cur.execute(
            """
            SELECT oc.*, pv.policy_json
            FROM overtime_candidates oc
            JOIN hr_policy_versions pv ON pv.id = oc.policy_version_id
            WHERE oc.employee_id = %s AND oc.work_date BETWEEN %s AND %s AND oc.status = 'approved'
            ORDER BY oc.work_date, oc.id
            """,
            (eid, month_start, month_end),
        )
        ot_rows = cur.fetchall()

        cur.execute(
            """
            SELECT oa.*, pv.policy_json
            FROM off_day_work_awards oa
            JOIN hr_policy_versions pv ON pv.id = oa.policy_version_id
            WHERE oa.employee_id = %s AND oa.work_date BETWEEN %s AND %s
              AND oa.status = 'accrued' AND oa.verification IN ('auto_verified', 'hr_verified')
            ORDER BY oa.work_date, oa.id
            """,
            (eid, month_start, month_end),
        )
        od_rows = cur.fetchall()

        month_points = get_employee_month_points_for_payroll(cur, eid, month_key) if is_gamification_payroll_enabled() else None
        points_incentive = month_points["incentive"] if month_points else None
        points_award_ids: list[int] = month_points["award_ids"] if month_points else []

        needs_salary_rate = bool(ot_rows or od_rows or accrued_penalties or reversal_penalties)
        if prof is None:
            if needs_salary_rate:
                warnings.append({"code": "missing_pay_profile", "blocking": True, "employee_id": eid, "message": f"{emp['employee_code']} ({emp['full_name']}) has salary-based activity but no active pay profile"})
                continue
            if not pay_items and not points_incentive:
                continue

        # Exclude days unblocked as converted_to_paid_leave / not_absent
        cur.execute(
            """
            SELECT ad.id, ad.work_date
            FROM attendance_days ad
            WHERE ad.employee_id = %s AND ad.work_date BETWEEN %s AND %s
              AND ad.expected_working_day = TRUE AND ad.status = 'absent'
              AND NOT EXISTS (
                  SELECT 1 FROM employee_red_flags rf
                  WHERE rf.employee_id = ad.employee_id AND rf.work_date = ad.work_date
                    AND rf.status = 'unblocked' AND rf.absence_treatment IN ('converted_to_paid_leave', 'not_absent')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM leave_requests lr
                  WHERE lr.employee_id = ad.employee_id AND lr.leave_date = ad.work_date
                    AND lr.status = 'approved'
              )
            ORDER BY ad.work_date
            """,
            (eid, month_start, month_end),
        )
        absent_rows = cur.fetchall()

        input_fingerprint_rows.append({
            "employee_id": eid,
            "prof_id": prof["id"] if prof else None,
            "base_bdt": str(base_bdt),
            "fx": fx_rate_used,
            "att": [[a["id"], a["status"], str(a["reconciled_at"])] for a in att_rows],
            "abs": [a["id"] for a in absent_rows],
            "unpaid_leave": [l["id"] for l in unpaid_leaves],
            "pen": [[p["id"], p["status"], str(p["penalty_days"])] for p in accrued_penalties],
            "rev": [[p["id"], p["status"]] for p in reversal_penalties],
            "ot": [[o["id"], o["approved_minutes"], str(o["multiplier"])] for o in ot_rows],
            "od": [[o["id"], str(o["day_fraction"]), o["verification"], str(o["lunch_amount_bdt"])] for o in od_rows],
            "pi": [[i["id"], i["source_type"], str(i["amount_bdt"])] for i in pay_items],
            "pts_ids": points_award_ids,
            "pts_inc": {
                "award_ids": points_incentive["award_ids"],
                "total_points": str(points_incentive["total_points"]),
                "amount_bdt": str(points_incentive["amount_bdt"]),
            } if points_incentive else None,
            "held": held_map.get(eid, []),
        })

        daily = (base_bdt / D) if base_bdt > Decimal("0") else Decimal("0.00")
        emp_lines: list[dict[str, Any]] = []

        def add_line(
            component: str,
            kind: str,
            quantity: Decimal,
            unit: str,
            rate_bdt: Decimal,
            multiplier: Decimal,
            amount_bdt: Decimal,
            desc_en: str,
            desc_bn: str,
            source_table: str = "",
            source_ids: list[int] | None = None,
            *,
            _lines: list[dict[str, Any]] = emp_lines,
            _eid: int = eid,
        ) -> None:
            amt = _q2(amount_bdt)
            if amt <= Decimal("0.00"):
                return
            _lines.append({
                "employee_id": _eid,
                "seq": len(_lines) + 1,
                "component": component,
                "kind": kind,
                "quantity": _q4(quantity),
                "unit": unit,
                "rate_bdt": _q4(rate_bdt),
                "multiplier": _q4(multiplier),
                "amount_bdt": amt,
                "description_en": desc_en[:240],
                "description_bn": desc_bn[:240],
                "source_table": source_table,
                "source_ids": [int(x) for x in (source_ids or [])],
            })

        # 1. Base Salary
        if base_bdt > Decimal("0.00"):
            en, bn = _component_desc("base_salary", extra_en=month_key, extra_bn=month_key)
            add_line("base_salary", "earning", Decimal("1"), "month", base_bdt, Decimal("1"), base_bdt, en, bn, "pay_profiles", [prof["id"]])

        # 2. Overtime (approved candidates in M, using each candidate's policy version)
        for ot in ot_rows:
            c_P = ot.get("policy_json") or P
            c_ot = c_P.get("overtime") or {}
            c_sal = c_P.get("salary") or {}
            wage_base = str(c_ot.get("wage_base") or "gross_monthly")
            hb = Decimal(str(c_ot.get("hourly_basis_hours") or "8.00"))
            W = base_bdt if wage_base == "gross_monthly" else (base_bdt * Decimal(str(c_sal.get("basic_percent") or 100)) / Decimal("100"))
            hourly = (W / D / hb) if (W > Decimal("0") and hb > Decimal("0")) else Decimal("0")
            hours = Decimal(int(ot["approved_minutes"])) / Decimal("60")
            mult = Decimal(str(ot["multiplier"]))
            amt = _q2(hourly * hours * mult)
            en = t("pay.overtime", "en", minutes=ot["approved_minutes"]) + f" ({ot['work_date']})"
            bn = t("pay.overtime", "bn", minutes=ot["approved_minutes"]) + f" ({ot['work_date']})"
            add_line("overtime", "earning", hours, "hour", hourly, mult, amt, en, bn, "overtime_candidates", [ot["id"]])

        # 3. Off-Day Premium & Lunch (verified awards in M)
        for od in od_rows:
            a_P = od.get("policy_json") or P
            a_od = a_P.get("off_day") or {}
            if od.get("lunch_mode") == "fixed" and a_od.get("lunch_amount_bdt") is None:
                warnings.append({
                    "code": "missing_lunch_amount",
                    "blocking": True,
                    "employee_id": eid,
                    "award_id": od["id"],
                    "message": f"Fixed lunch amount is not set in HR policy for off-day award #{od['id']} ({od['work_date']})",
                })
            pm = Decimal(str(od["pay_multiplier"]))
            k = pm if od["pay_mode"] == "additional" else max(Decimal("0"), pm - Decimal("1"))
            frac = Decimal(str(od["day_fraction"]))
            prem_amt = _q2(daily * frac * k)
            kind_lbl = str(od["off_day_kind"]).title()
            en = t("pay.off_day_premium", "en", kind=f"{kind_lbl}, {od['pay_mode']} {od['work_date']}")
            bn = t("pay.off_day_premium", "bn", kind=f"{od['pay_mode']} {od['work_date']}")
            add_line("off_day_premium", "earning", frac, "day", daily, k, prem_amt, en, bn, "off_day_work_awards", [od["id"]])

            lunch_amt = _q2(od.get("lunch_amount_bdt") or "0.00")
            if lunch_amt > Decimal("0.00"):
                len_s, lbn_s = _component_desc("off_day_lunch", extra_en=str(od["work_date"]), extra_bn=str(od["work_date"]))
                add_line("off_day_lunch", "earning", Decimal("1"), "item", lunch_amt, Decimal("1"), lunch_amt, len_s, lbn_s, "off_day_work_awards", [od["id"]])

        # 4. Late Penalty Reversal (retroactively excused locked penalties)
        for lp in reversal_penalties:
            rev_amt = _reverse_lookup_penalty_amount(cur, lp, daily)
            en = t("pay.late_penalty_reversal", "en", dates=str(lp["trigger_date"]))
            bn = t("pay.late_penalty_reversal", "bn", dates=str(lp["trigger_date"]))
            add_line("late_penalty_reversal", "earning", Decimal(str(lp["penalty_days"])), "day", rev_amt, Decimal("1"), rev_amt, en, bn, "late_streak_penalties", [lp["id"]])

        # 5. Approved Pay Item Additions
        additions = [i for i in pay_items if i["source_type"] != "deduction"]
        deductions = [i for i in pay_items if i["source_type"] == "deduction"]
        for item in additions:
            amt = _q2(item["amount_bdt"])
            desc = item["description"] or item["source_type"].title()
            add_line("pay_item_addition", "earning", Decimal("1"), "item", amt, Decimal("1"), amt, desc, t("pay.pay_item_addition", "bn"), "pay_items", [item["id"]])

        # 5b. Gamification Points Incentive (GAMIFICATION_ENGINE=on)
        if points_incentive:
            inc_amt = _q2(points_incentive["amount_bdt"])
            pts_bn = str(points_incentive["total_points"])
            add_line(
                "pay_item_addition",
                "earning",
                Decimal("1"),
                "item",
                inc_amt,
                Decimal("1"),
                inc_amt,
                points_incentive["payslip_desc"],
                t("pay.points_incentive", "bn", points=pts_bn),
                "pay_items",
                [],
            )

        # 6. Unnotified Absence Deduction
        if prof and prof["attendance_affects_pay"] and absent_rows and daily > Decimal("0.00"):
            ab_cnt = Decimal(len(absent_rows))
            ab_amt = _q2(daily * ab_cnt)
            en, bn = _component_desc("absence_deduction", extra_en=f"{len(absent_rows)}d", extra_bn=f"{len(absent_rows)}")
            add_line("absence_deduction", "deduction", ab_cnt, "day", daily, Decimal("1"), ab_amt, en, bn, "attendance_days", [r["id"] for r in absent_rows])

        # 7. Unpaid Leave Deduction
        if prof and prof["attendance_affects_pay"] and unpaid_leaves and daily > Decimal("0.00"):
            ul_cnt = Decimal(len(unpaid_leaves))
            ul_amt = _q2(daily * ul_cnt)
            en, bn = _component_desc("unpaid_leave_deduction", extra_en=f"{len(unpaid_leaves)}d", extra_bn=f"{len(unpaid_leaves)}")
            add_line("unpaid_leave_deduction", "deduction", ul_cnt, "day", daily, Decimal("1"), ul_amt, en, bn, "leave_requests", [r["id"] for r in unpaid_leaves])

        # 8. Late Streak Penalties (accrued on or before month_end)
        for lp in accrued_penalties:
            pdays = Decimal(str(lp["penalty_days"]))
            p_amt = _q2(daily * pdays)
            dates_txt = ", ".join(str(d) for d in (lp.get("streak_dates") or [lp["trigger_date"]]))
            en = t("pay.late_penalty", "en", dates=dates_txt)
            bn = t("pay.late_penalty", "bn", dates=dates_txt)
            add_line("late_penalty", "deduction", pdays, "day", daily, Decimal("1"), p_amt, en, bn, "late_streak_penalties", [lp["id"]])

        # 9. Approved Pay Item Deductions & Advance Recovery
        for item in deductions:
            amt = _q2(item["amount_bdt"])
            is_adv = _is_advance_recovery(item)
            comp = "advance_recovery" if is_adv else "pay_item_deduction"
            desc = item["description"] or ("Advance Recovery" if is_adv else "Deduction")
            bn_lbl = t(f"pay.{comp}", "bn")
            add_line(comp, "deduction", Decimal("1"), "item", amt, Decimal("1"), amt, desc, bn_lbl, "pay_items", [item["id"]])

        if not emp_lines:
            continue

        gross_bdt = _q2(sum((l["amount_bdt"] for l in emp_lines if l["kind"] == "earning"), Decimal("0.00")))
        ded_only_bdt = _q2(sum((l["amount_bdt"] for l in emp_lines if l["kind"] == "deduction"), Decimal("0.00")))
        non_base_earnings = _q2(gross_bdt - base_bdt) if gross_bdt >= base_bdt else Decimal("0.00")

        fy_start, fy_end = _fy_bounds(month_end)
        prior_one_offs = _fy_one_off_bdt(cur, eid, fy_start, fy_end)
        already_one_off_tax = _fy_one_off_tax_withheld(cur, eid, fy_start, fy_end) if tax_pct <= 0 else Decimal("0.00")
        tax_bdt = min(
            _compute_bd_monthly_tax(base_bdt, tax_pct, non_base_earnings, prior_one_offs, already_one_off_tax),
            gross_bdt,
        )
        if tax_bdt > Decimal("0.00"):
            if not tds_acc:
                warnings.append({"code": "missing_tds_account", "blocking": True, "employee_id": eid, "message": "Chart of accounts is missing TDS payable (2200)"})
            tax_en = f"{t('pay.tax', 'en')} ({tax_pct}% flat)" if tax_pct > 0 else f"{t('pay.tax', 'en')} (slab)"
            add_line("tax", "tax", Decimal("1"), "month", tax_bdt, Decimal("1"), tax_bdt, tax_en, t("pay.tax", "bn"), "", [])

        total_emp_ded = _q2(ded_only_bdt + tax_bdt)
        raw_net = _q2(gross_bdt - total_emp_ded)
        if raw_net < Decimal("0.00"):
            warnings.append({
                "code": "negative_net",
                "blocking": True,
                "employee_id": eid,
                "net_bdt": str(raw_net),
                "message": f"{emp['full_name']} has negative net ({raw_net} BDT); defer deductions before verification",
            })
        net_bdt = max(Decimal("0.00"), raw_net)
        is_held = eid in held_map
        emp_lines_sha = compute_lines_sha256(emp_lines)

        all_lines.extend(emp_lines)
        total_gross = _q2(total_gross + gross_bdt)
        total_ded = _q2(total_ded + ded_only_bdt)
        total_tax = _q2(total_tax + tax_bdt)
        total_net = _q2(total_net + net_bdt)
        if is_held:
            total_held_net = _q2(total_held_net + net_bdt)
        total_advance = _q2(
            total_advance + sum((l["amount_bdt"] for l in emp_lines if l["component"] == "advance_recovery"), Decimal("0.00"))
        )

        emp_bundles.append({
            "employee": emp,
            "pay_type": pay_type,
            "base_bdt": base_bdt,
            "gross_bdt": gross_bdt,
            "deductions_only_bdt": ded_only_bdt,
            "tax_bdt": tax_bdt,
            "total_deductions_bdt": total_emp_ded,
            "net_bdt": net_bdt,
            "lines": emp_lines,
            "lines_sha256": emp_lines_sha,
            "payout_held": is_held,
            "red_flag_ids": held_map.get(eid, []),
            "pay_items": pay_items,
            "accrued_penalties": accrued_penalties,
            "reversal_penalties": reversal_penalties,
            "ot_rows": ot_rows,
            "od_rows": od_rows,
            "points_incentive": points_incentive,
            "points_award_ids": points_award_ids,
        })

    if not emp_bundles and not any(w.get("blocking") for w in warnings):
        warnings.append({"code": "nothing_to_process", "blocking": True, "message": f"Nothing to process for {month_key}: no active pay profiles or payable items"})

    inputs_sha256 = _canonical_sha256({
        "month_key": month_key,
        "policy_version_id": policy_version_id,
        "tax_pct": str(tax_pct),
        "slabs": slabs,
        "employees": input_fingerprint_rows,
        "unresolved_att": [[r["employee_id"], str(r["work_date"]), r["verification_state"]] for r in unresolved_att],
    })
    run_lines_sha256 = compute_lines_sha256(all_lines)

    return {
        "month_key": month_key,
        "month_start": month_start,
        "month_end": month_end,
        "policy_version_id": policy_version_id,
        "policy": P,
        "tax_pct": tax_pct,
        "inputs_sha256": inputs_sha256,
        "lines_sha256": run_lines_sha256,
        "gross_bdt": total_gross,
        "deductions_only_bdt": total_ded,
        "tax_bdt": total_tax,
        "total_bdt": total_net,
        "held_net_bdt": total_held_net,
        "advance_bdt": total_advance,
        "warnings": warnings,
        "has_blocking": any(w.get("blocking") for w in warnings),
        "employees": emp_bundles,
        "all_lines": all_lines,
        "accounts": {"exp": exp_acc, "ppay": ppay_acc, "tds": tds_acc, "ded": ded_acc},
    }


def create_or_rebuild_draft_run(
    cur: Any,
    month_key: str,
    *,
    origin: str = "manual",
    actor_id: int | None = None,
    force_rebuild: bool = False,
) -> tuple[dict[str, Any], bool, dict[str, Any]]:
    """Create a v2 draft run or supersede an existing draft/verified run when inputs changed.

    Returns (run_row, rebuilt_bool, plan_dict).
    """
    if origin not in ("manual", "autodraft"):
        raise ValueError("origin must be 'manual' or 'autodraft'")
    cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (PAYROLL_ADVISORY_LOCK_NS, month_key))

    cur.execute(
        "SELECT * FROM payroll_runs WHERE month_key = %s AND status NOT IN ('voided', 'superseded') ORDER BY id DESC LIMIT 1 FOR UPDATE",
        (month_key,),
    )
    existing = cur.fetchone()
    if existing and existing["status"] in ("finalized", "paid"):
        raise PayrollDraftConflict(f"Payroll run for {month_key} is already {existing['status']}")

    plan = compute_month_plan(cur, month_key)
    if not plan["employees"] and any(w["code"] == "nothing_to_process" for w in plan["warnings"]):
        raise PayrollDraftConflict(f"Nothing to process for {month_key}: no active pay profiles or payable items")

    if existing and existing["inputs_sha256"] == plan["inputs_sha256"] and not force_rebuild:
        return existing, False, plan

    supersedes_id = None
    if existing:
        supersedes_id = existing["id"]
        cur.execute(
            "UPDATE pay_items SET status = 'voided' WHERE payroll_run_id = %s AND bonus_or_deduction_kind = 'points_incentive' AND status IN ('pending', 'approved')",
            (supersedes_id,),
        )
        cur.execute(
            "UPDATE payroll_runs SET status = 'superseded' WHERE id = %s AND status IN ('draft', 'verified')",
            (supersedes_id,),
        )

    business_today = today_dhaka()
    cur.execute(
        """
        INSERT INTO payroll_runs (
            month_key, run_date, gross_bdt, total_bdt, held_net_bdt, status,
            origin, policy_version_id, supersedes_run_id, computed_at, inputs_sha256,
            warnings_json, created_by
        )
        VALUES (%s, %s, %s, %s, %s, 'draft', %s, %s, %s, NOW(), %s, %s, %s)
        RETURNING *
        """,
        (
            month_key,
            business_today,
            plan["gross_bdt"],
            plan["total_bdt"],
            plan["held_net_bdt"],
            origin,
            plan["policy_version_id"],
            supersedes_id,
            plan["inputs_sha256"],
            Jsonb(plan["warnings"]),
            actor_id,
        ),
    )
    run = cur.fetchone()
    run_id = run["id"]

    for ln in plan["all_lines"]:
        cur.execute(
            """
            INSERT INTO payroll_run_lines (
                payroll_run_id, employee_id, seq, component, kind, quantity, unit,
                rate_bdt, multiplier, amount_bdt, description_en, description_bn,
                source_table, source_ids
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                ln["employee_id"],
                ln["seq"],
                ln["component"],
                ln["kind"],
                ln["quantity"],
                ln["unit"],
                ln["rate_bdt"],
                ln["multiplier"],
                ln["amount_bdt"],
                ln["description_en"],
                ln["description_bn"],
                ln["source_table"],
                ln["source_ids"],
            ),
        )

    for bundle in plan["employees"]:
        pinc = bundle.get("points_incentive")
        if pinc:
            cur.execute(
                """
                INSERT INTO pay_items (
                    employee_id, source_type, bonus_or_deduction_kind, description,
                    amount, currency, fx_rate_to_bdt, amount_bdt, status,
                    creator_id, payroll_run_id
                )
                VALUES (%s, 'bonus', 'points_incentive', %s, %s, 'BDT', 1.0000, %s, 'pending', %s, %s)
                """,
                (
                    bundle["employee"]["id"],
                    pinc["pay_item_desc"],
                    pinc["amount_bdt"],
                    pinc["amount_bdt"],
                    actor_id,
                    run_id,
                ),
            )

    log_audit(
        "payroll_draft_rebuilt" if supersedes_id else "payroll_draft_created",
        "payroll_run",
        run_id,
        old_data={"supersedes_run_id": supersedes_id} if supersedes_id else None,
        new_data={"month_key": month_key, "origin": origin, "total_bdt": str(plan["total_bdt"]), "inputs_sha256": plan["inputs_sha256"]},
        actor_id=actor_id,
        cur=cur,
    )
    return run, True, plan


def verify_draft_run(cur: Any, run_id: int, actor_id: int) -> dict[str, Any]:
    """Verify a draft payroll run after confirming zero blocking warnings and fresh input hash."""
    cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
    run = cur.fetchone()
    if not run:
        raise LookupError("Payroll run not found")
    if run["status"] != "draft":
        raise PayrollDraftConflict(f"Payroll run is '{run['status']}', expected 'draft'")

    plan = compute_month_plan(cur, run["month_key"])
    if plan["has_blocking"]:
        blocking = [w for w in plan["warnings"] if w.get("blocking")]
        raise PayrollBlockingError("Cannot verify payroll run while blocking warnings exist", blocking)
    if plan["inputs_sha256"] != run.get("inputs_sha256"):
        raise PayrollDraftConflict("Payroll inputs changed since draft build; rebuild the draft before verifying")

    cur.execute(
        """
        UPDATE payroll_runs
        SET status = 'verified', verified_by = %s, verified_at = NOW(), warnings_json = %s
        WHERE id = %s AND status = 'draft'
        RETURNING *
        """,
        (actor_id, Jsonb(plan["warnings"]), run_id),
    )
    updated = cur.fetchone()
    log_audit(
        "payroll_run_verified",
        "payroll_run",
        run_id,
        new_data={"verified_by": actor_id, "month_key": run["month_key"]},
        actor_id=actor_id,
        cur=cur,
    )
    return updated


def finalize_verified_run(
    cur: Any,
    run_id: int,
    actor_id: int,
    *,
    step_hook=None,
) -> dict[str, Any]:
    """Execute the 8-step atomic finalization transaction (Section 3.3.5)."""
    from app.approvals import DualControlViolation
    from app.blueprints.payroll import _working_dates, post_balanced_journal

    def hook(step: int) -> None:
        if step_hook is not None:
            step_hook(step)

    # Step 1: Lock run row, verify verified status, dual-control, and input hash freshness
    cur.execute("SELECT * FROM payroll_runs WHERE id = %s FOR UPDATE", (run_id,))
    run = cur.fetchone()
    if not run:
        raise LookupError("Payroll run not found")
    if run["status"] != "verified":
        raise PayrollDraftConflict(f"Payroll run is '{run['status']}', expected 'verified'")
    if run.get("verified_by") is None:
        raise DualControlViolation("Dual-control violation: run has no verifier")
    if run.get("verified_by") == actor_id:
        raise DualControlViolation("Dual-control violation: verifier cannot finalize their own run")
    if run.get("origin") == "manual" and run.get("created_by") == actor_id:
        raise DualControlViolation("Dual-control violation: creator cannot approve their own payroll run")

    plan = compute_month_plan(cur, run["month_key"])
    if plan["has_blocking"]:
        raise PayrollBlockingError("Blocking warnings appeared since verification", [w for w in plan["warnings"] if w.get("blocking")])
    if plan["inputs_sha256"] != run.get("inputs_sha256"):
        raise PayrollDraftConflict("Inputs changed since verification; rebuild required")
    hook(1)

    month_start, month_end = plan["month_start"], plan["month_end"]
    business_today = today_dhaka()
    open_month = month_start <= business_today <= month_end
    if is_gamification_payroll_enabled() and business_today <= month_end:
        # Points pay per calendar month (D5): work completed after an early finalize would never reach any payroll.
        raise PayrollDraftConflict(
            f"Points are part of payroll, so {run['month_key']} can be finalized only after {month_end.isoformat()}, when its points are complete"
        )

    # Step 2: Lock attendance_days in M
    if open_month:
        held_days = _working_dates(cur, month_start, month_end)
        for bundle in plan["employees"]:
            eid = bundle["employee"]["id"]
            for hd in held_days:
                cur.execute(
                    """
                    INSERT INTO attendance_days (employee_id, work_date, status, source, locked_by_payroll, locked_payroll_run_id)
                    VALUES (%s, %s, 'payroll_hold', 'payroll_hold', TRUE, %s)
                    ON CONFLICT (employee_id, work_date) DO NOTHING
                    """,
                    (eid, hd, run_id),
                )
    cur.execute(
        "UPDATE attendance_days SET locked_by_payroll = TRUE, locked_payroll_run_id = %s WHERE work_date BETWEEN %s AND %s AND locked_by_payroll = FALSE",
        (run_id, month_start, month_end),
    )
    hook(2)

    # Step 3: Lock penalties, overtime candidates, off-day awards & pay items; reverse refunded penalties
    for bundle in plan["employees"]:
        pen_ids = [p["id"] for p in bundle["accrued_penalties"]]
        if pen_ids:
            cur.execute(
                "UPDATE late_streak_penalties SET status = 'locked', payroll_run_id = %s WHERE id = ANY(%s) AND status = 'accrued'",
                (run_id, pen_ids),
            )
        rev_ids = [p["id"] for p in bundle["reversal_penalties"]]
        if rev_ids:
            cur.execute(
                "UPDATE late_streak_penalties SET status = 'reversed', reversed_in_run_id = %s WHERE id = ANY(%s) AND status = 'reversal_pending'",
                (run_id, rev_ids),
            )
        ot_ids = [o["id"] for o in bundle["ot_rows"]]
        if ot_ids:
            cur.execute(
                "UPDATE overtime_candidates SET status = 'locked', payroll_run_id = %s WHERE id = ANY(%s) AND status = 'approved'",
                (run_id, ot_ids),
            )
        od_ids = [o["id"] for o in bundle["od_rows"]]
        if od_ids:
            cur.execute(
                "UPDATE off_day_work_awards SET status = 'locked', payroll_run_id = %s WHERE id = ANY(%s) AND status = 'accrued'",
                (run_id, od_ids),
            )
        pi_ids = [i["id"] for i in bundle["pay_items"]]
        if pi_ids:
            cur.execute(
                "UPDATE pay_items SET status = 'accrued', payroll_run_id = %s WHERE id = ANY(%s) AND status = 'approved'",
                (run_id, pi_ids),
            )
        pinc = bundle.get("points_incentive")
        if pinc:
            cur.execute(
                """
                UPDATE pay_items
                SET status = 'accrued', approver_id = %s, approved_at = NOW()
                WHERE payroll_run_id = %s AND employee_id = %s
                  AND bonus_or_deduction_kind = 'points_incentive' AND status = 'pending'
                """,
                (actor_id, run_id, bundle["employee"]["id"]),
            )
        # Stamp every considered award of the month, sub-tier included, so points never roll over (D5, ADR-051).
        considered_ids = bundle.get("points_award_ids") or (pinc["award_ids"] if pinc else [])
        if considered_ids:
            mark_awards_counted_in_run(cur, considered_ids, run_id, run["month_key"], actor_id)
    hook(3)

    # Step 4: Insert immutable payslips rows
    for bundle in plan["employees"]:
        emp = bundle["employee"]
        snap_lines = [
            {
                "seq": ln["seq"],
                "component": ln["component"],
                "kind": ln["kind"],
                "quantity": str(ln["quantity"]),
                "unit": ln["unit"],
                "rate_bdt": str(ln["rate_bdt"]),
                "multiplier": str(ln["multiplier"]),
                "amount_bdt": str(ln["amount_bdt"]),
                "description": ln["description_en"],
                "description_en": ln["description_en"],
                "description_bn": ln["description_bn"],
            }
            for ln in bundle["lines"]
        ]
        snapshot = {
            "month_key": run["month_key"],
            "employee_code": emp["employee_code"],
            "full_name": emp["full_name"],
            "pay_type": bundle["pay_type"],
            "base_salary_bdt": str(bundle["base_bdt"]),
            "deductions_bdt": str(bundle["deductions_only_bdt"]),
            "tax_withholding_percent": str(plan["tax_pct"]),
            "tax_bdt": str(bundle["tax_bdt"]),
            "net_bdt": str(bundle["net_bdt"]),
            "payout_held": bool(bundle["payout_held"]),
            "lines_sha256": bundle["lines_sha256"],
            "lines": snap_lines,
        }
        # Payslips are strictly English-only regardless of UI preferred_language
        doc_lang = "en"
        cur.execute(
            """
            INSERT INTO payslips (
                payroll_run_id, employee_id, month_key, gross_bdt, deductions_bdt,
                net_bdt, snapshot_json, payout_held, lines_sha256, document_language
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                emp["id"],
                run["month_key"],
                bundle["gross_bdt"],
                bundle["total_deductions_bdt"],
                bundle["net_bdt"],
                Jsonb(snapshot),
                bool(bundle["payout_held"]),
                bundle["lines_sha256"],
                doc_lang,
            ),
        )
    hook(4)

    # Step 5: Insert payroll_payout_holds with 7th working day statutory deadline
    held_bundles = [b for b in plan["employees"] if b["payout_held"]]
    if held_bundles:
        deadline = compute_statutory_deadline(cur, month_end)
        for b in held_bundles:
            cur.execute(
                """
                INSERT INTO payroll_payout_holds (payroll_run_id, employee_id, red_flag_ids, held_net_bdt, statutory_deadline, status)
                VALUES (%s, %s, %s, %s, %s, 'held')
                """,
                (run_id, b["employee"]["id"], b["red_flag_ids"], b["net_bdt"], deadline),
            )
    hook(5)

    # Step 6: Post accrual journal (balanced; held net stays in 2100 Salaries Payable)
    accs = plan["accounts"]
    exp_acc, ppay_acc, tds_acc, ded_acc = accs["exp"], accs["ppay"], accs["tds"], accs["ded"]
    run_gross = plan["gross_bdt"]
    run_tax = plan["tax_bdt"]
    run_net = plan["total_bdt"]
    run_adv = plan["advance_bdt"]

    je_lines: list[dict[str, Any]] = []
    if run_gross > Decimal("0.00"):
        je_lines.append({"account_id": exp_acc["id"], "debit_bdt": run_gross, "credit_bdt": 0, "currency": "BDT", "amount_fx": run_gross, "fx_rate": 1, "memo": f"Payroll Gross {run['month_key']}"})
    if run_tax > Decimal("0.00") and tds_acc:
        je_lines.append({"account_id": tds_acc["id"], "debit_bdt": 0, "credit_bdt": run_tax, "currency": "BDT", "amount_fx": run_tax, "fx_rate": 1, "memo": f"TDS Payable {run['month_key']}"})
    if run_net > Decimal("0.00"):
        je_lines.append({"account_id": ppay_acc["id"], "debit_bdt": 0, "credit_bdt": run_net, "currency": "BDT", "amount_fx": run_net, "fx_rate": 1, "memo": f"Net Payroll Payable {run['month_key']}"})

    advance_asset_bdt = Decimal("0.00")
    if run_adv > Decimal("0.00") and ded_acc:
        cur.execute("SELECT id FROM accounts WHERE id = %s FOR UPDATE", (ded_acc["id"],))
        cur.execute(
            """
            SELECT COALESCE(SUM(jl.debit_bdt - jl.credit_bdt), 0) AS net_dr
            FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_entry_id
            WHERE jl.account_id = %s AND je.status = 'posted'
            """,
            (ded_acc["id"],),
        )
        capacity = max(Decimal("0.00"), d2(cur.fetchone()["net_dr"]))
        advance_asset_bdt = min(run_adv, capacity)
    if advance_asset_bdt > Decimal("0.00"):
        je_lines.append({"account_id": ded_acc["id"], "debit_bdt": 0, "credit_bdt": advance_asset_bdt, "currency": "BDT", "amount_fx": advance_asset_bdt, "fx_rate": 1, "memo": f"Staff Advance Recovery {run['month_key']}"})
    # Any non-advance deductions (absence, unpaid leave, late penalty, general deductions) offset gross salary expense
    remaining_credit = _q2(run_gross - run_tax - run_net - advance_asset_bdt)
    if remaining_credit > Decimal("0.00"):
        je_lines.append({"account_id": exp_acc["id"], "debit_bdt": 0, "credit_bdt": remaining_credit, "currency": "BDT", "amount_fx": remaining_credit, "fx_rate": 1, "memo": f"Attendance & Deduction Cost Reduction {run['month_key']}"})
    elif remaining_credit < Decimal("0.00"):
        # Positive balance safeguard
        je_lines.append({"account_id": exp_acc["id"], "debit_bdt": abs(remaining_credit), "credit_bdt": 0, "currency": "BDT", "amount_fx": abs(remaining_credit), "fx_rate": 1, "memo": f"Payroll Rounding / Clamp {run['month_key']}"})

    je_id = post_balanced_journal(cur, month_end, "payroll_run", run_id, f"Monthly Payroll Run {run['month_key']}", je_lines, actor_id) if je_lines else None
    hook(6)

    # Step 7: Stamp finalized run
    cur.execute(
        """
        UPDATE payroll_runs
        SET journal_entry_id = %s, approved_by = %s, approved_at = NOW(),
            finalized_at = NOW(), status = 'finalized'
        WHERE id = %s AND status = 'verified'
        RETURNING *
        """,
        (je_id, actor_id, run_id),
    )
    final_run = cur.fetchone()
    hook(7)

    # Step 8: Audit & notifications
    log_audit(
        "payroll_run_finalized",
        "payroll_run",
        run_id,
        new_data={
            "month_key": run["month_key"],
            "total_bdt": str(run_net),
            "held_net_bdt": str(plan["held_net_bdt"]),
            "gross_bdt": str(run_gross),
            "tax_bdt": str(run_tax),
            "held_count": len(held_bundles),
            "approved_by": actor_id,
        },
        actor_id=actor_id,
        cur=cur,
    )
    for b in plan["employees"]:
        u_id = b["employee"].get("user_id")
        if u_id:
            lang = b["employee"].get("preferred_language") or "en"
            cur.execute(
                """
                INSERT INTO notifications (user_id, role_code, title, body, link, severity)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    u_id,
                    None,
                    f"Payslip Ready: {run['month_key']}",
                    t("pay.held_notice", lang) if b["payout_held"] else f"Your {run['month_key']} payslip is ready to download.",
                    "/payroll",
                    "warn" if b["payout_held"] else "info",
                ),
            )
    hook(8)
    return final_run


def disburse_v2_run(cur: Any, run: dict[str, Any], cash_acc: dict[str, Any], ppay_acc: dict[str, Any], actor_id: int) -> tuple[dict[str, Any], int | None]:
    """Disburse non-held payslips of a finalized v2 run; held net remains in Payroll Payable 2100."""
    from app.blueprints.accounting import post_balanced_journal

    run_id = int(run["id"])
    cur.execute(
        """
        SELECT
            COALESCE(SUM(net_bdt) FILTER (WHERE payout_held = FALSE), 0) AS payable_now,
            COALESCE(SUM(net_bdt) FILTER (WHERE payout_held = TRUE), 0) AS held_bdt,
            ARRAY_AGG(employee_id) FILTER (WHERE payout_held = FALSE) AS unheld_eids
        FROM payslips
        WHERE payroll_run_id = %s
        """,
        (run_id,),
    )
    agg = cur.fetchone()
    amt = _q2(agg["payable_now"] or 0)
    unheld_eids = [int(x) for x in (agg["unheld_eids"] or []) if x is not None]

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
            actor_id,
        )

    cur.execute(
        """
        UPDATE payroll_runs
        SET status = 'paid', disbursement_journal_entry_id = %s,
            disbursed_by = %s, disbursed_at = NOW()
        WHERE id = %s
        RETURNING *
        """,
        (je_id, actor_id, run_id),
    )
    updated = cur.fetchone()
    if unheld_eids:
        cur.execute(
            "UPDATE pay_items SET status = 'paid', paid_at = NOW() WHERE payroll_run_id = %s AND employee_id = ANY(%s) AND status = 'accrued'",
            (run_id, unheld_eids),
        )
    log_audit(
        "payroll_run_disbursed",
        "payroll_run",
        run_id,
        new_data={"journal_entry_id": je_id, "disbursed_bdt": str(amt), "held_skipped_bdt": str(_q2(agg["held_bdt"] or 0))},
        actor_id=actor_id,
        cur=cur,
    )
    return updated, je_id


def pay_released_hold(cur: Any, hold_id: int, cash_acc: dict[str, Any], ppay_acc: dict[str, Any], actor_id: int) -> tuple[dict[str, Any], int | None]:
    """Pay out a previously held payslip after its hold reached status='released'."""
    from app.blueprints.accounting import post_balanced_journal

    cur.execute(
        """
        SELECT h.*, pr.month_key, e.user_id AS emp_user_id, e.full_name
        FROM payroll_payout_holds h
        JOIN payroll_runs pr ON pr.id = h.payroll_run_id
        JOIN employees e ON e.id = h.employee_id
        WHERE h.id = %s FOR UPDATE OF h
        """,
        (hold_id,),
    )
    hold = cur.fetchone()
    if not hold:
        raise LookupError("Payout hold not found")
    if hold["status"] != "released":
        raise PayrollDraftConflict(f"Payout hold must be released before disbursement (current status: {hold['status']})")
    if hold.get("emp_user_id") == actor_id:
        from app.approvals import DualControlViolation

        raise DualControlViolation("Dual-control violation: you cannot disburse your own held salary")

    amt = _q2(hold["held_net_bdt"])
    je_id = post_balanced_journal(
        cur,
        today_dhaka(),
        "payroll_hold_disbursement",
        hold_id,
        f"Released Payroll Hold Disbursement {hold['month_key']} ({hold['full_name']})",
        [
            {"account_id": ppay_acc["id"], "debit_bdt": amt, "credit_bdt": 0, "currency": "BDT", "amount_fx": amt, "fx_rate": 1, "memo": f"Release Hold #{hold_id}"},
            {"account_id": cash_acc["id"], "debit_bdt": 0, "credit_bdt": amt, "currency": "BDT", "amount_fx": amt, "fx_rate": 1, "memo": f"Hold Payout #{hold_id}"},
        ],
        actor_id,
    )
    cur.execute(
        "UPDATE payroll_payout_holds SET status = 'paid', disbursement_journal_entry_id = %s WHERE id = %s RETURNING *",
        (je_id, hold_id),
    )
    updated = cur.fetchone()
    cur.execute(
        "UPDATE pay_items SET status = 'paid', paid_at = NOW() WHERE payroll_run_id = %s AND employee_id = %s AND status = 'accrued'",
        (hold["payroll_run_id"], hold["employee_id"]),
    )
    log_audit(
        "payroll_hold_paid",
        "payroll_payout_hold",
        hold_id,
        new_data={"journal_entry_id": je_id, "amount_bdt": str(amt), "employee_id": hold["employee_id"]},
        actor_id=actor_id,
        cur=cur,
    )
    return updated, je_id


def get_run_detail(run_id: int) -> dict[str, Any] | None:
    """Return full v2 payroll run detail with grouped employee lines and diff against previous superseded run."""
    run = query_one("SELECT * FROM payroll_runs WHERE id = %s", (run_id,))
    if not run:
        return None
    lines = query_all(
        """
        SELECT l.*, e.full_name, e.employee_code, e.department
        FROM payroll_run_lines l
        JOIN employees e ON e.id = l.employee_id
        WHERE l.payroll_run_id = %s
        ORDER BY e.full_name, l.employee_id, l.seq
        """,
        (run_id,),
    )
    by_emp: dict[int, dict[str, Any]] = {}
    for ln in lines:
        eid = int(ln["employee_id"])
        bucket = by_emp.setdefault(eid, {
            "employee_id": eid,
            "full_name": ln["full_name"],
            "employee_code": ln["employee_code"],
            "department": ln["department"],
            "gross_bdt": Decimal("0.00"),
            "deductions_bdt": Decimal("0.00"),
            "tax_bdt": Decimal("0.00"),
            "net_bdt": Decimal("0.00"),
            "lines": [],
        })
        amt = _q2(ln["amount_bdt"])
        if ln["kind"] == "earning":
            bucket["gross_bdt"] = _q2(bucket["gross_bdt"] + amt)
        elif ln["kind"] == "deduction":
            bucket["deductions_bdt"] = _q2(bucket["deductions_bdt"] + amt)
        elif ln["kind"] == "tax":
            bucket["tax_bdt"] = _q2(bucket["tax_bdt"] + amt)
        bucket["lines"].append(ln)

    for b in by_emp.values():
        b["net_bdt"] = _q2(b["gross_bdt"] - b["deductions_bdt"] - b["tax_bdt"])

    # Held status lookup
    if run["status"] in ("finalized", "paid"):
        slips = query_all("SELECT employee_id, payout_held FROM payslips WHERE payroll_run_id = %s", (run_id,))
        held_eids = {int(s["employee_id"]) for s in slips if s.get("payout_held")}
    else:
        held_rows = query_all("SELECT employee_id FROM v_employee_salary_block WHERE salary_blocked = TRUE")
        held_eids = {int(h["employee_id"]) for h in held_rows}

    for eid, b in by_emp.items():
        b["payout_held"] = eid in held_eids

    # Diff vs superseded run
    changes: list[dict[str, Any]] = []
    if run.get("supersedes_run_id"):
        prev_lines = query_all("SELECT employee_id, kind, amount_bdt FROM payroll_run_lines WHERE payroll_run_id = %s", (run["supersedes_run_id"],))
        prev_net: dict[int, Decimal] = {}
        for pl in prev_lines:
            peid = int(pl["employee_id"])
            cur_v = prev_net.get(peid, Decimal("0.00"))
            delta = _q2(pl["amount_bdt"]) if pl["kind"] == "earning" else -_q2(pl["amount_bdt"])
            prev_net[peid] = _q2(cur_v + delta)
        for eid, b in by_emp.items():
            old_n = prev_net.get(eid, Decimal("0.00"))
            diff = _q2(b["net_bdt"] - old_n)
            if diff != Decimal("0.00"):
                changes.append({"employee_id": eid, "full_name": b["full_name"], "delta_bdt": str(diff)})

    return {
        "run": run,
        "employees": [
            {**b, "gross_bdt": str(b["gross_bdt"]), "deductions_bdt": str(b["deductions_bdt"]), "tax_bdt": str(b["tax_bdt"]), "net_bdt": str(b["net_bdt"])}
            for b in by_emp.values()
        ],
        "changes_since_previous": changes,
        "lines_sha256": compute_lines_sha256(lines),
    }


def run_payroll_autodraft(target_month: str | None = None) -> dict[str, Any]:
    """Worker job: autodrafts previous closed month on/after autodraft_day & rebuilds active draft/verified runs."""
    if not is_payroll_v2():
        return {"skipped": "legacy_engine"}

    now_local = utc_now().astimezone(DHAKA_TZ)
    today = now_local.date()
    if target_month is None:
        first_this_month = today.replace(day=1)
        prev_month_end = first_this_month - timedelta(days=1)
        target_month = prev_month_end.strftime("%Y-%m")
        auto_day = int(get_setting("payroll", "autodraft_day", 1) or 1)
        auto_time = str(get_setting("payroll", "autodraft_time_local", "06:00") or "06:00")
        hh, mm = map(int, auto_time.split(":"))
        if today.day < auto_day or (today.day == auto_day and (now_local.hour, now_local.minute) < (hh, mm)):
            return {"skipped": "before_schedule", "month_key": target_month}

    try:
        with db_cursor(commit=True) as cur:
            run, rebuilt, plan = create_or_rebuild_draft_run(cur, target_month, origin="autodraft", actor_id=None)
            return {"month_key": target_month, "run_id": run["id"], "status": run["status"], "rebuilt": rebuilt}
    except PayrollDraftConflict as exc:
        return {"month_key": target_month, "skipped": str(exc)}


def run_payout_hold_escalation() -> dict[str, Any]:
    """Worker job: escalate open payout holds on or before the 7th working day statutory deadline."""
    today = today_dhaka()
    cutoff = today + timedelta(days=1)
    escalated = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT h.id, h.employee_id, h.statutory_deadline, h.held_net_bdt,
                   pr.month_key, e.full_name, e.preferred_language
            FROM payroll_payout_holds h
            JOIN payroll_runs pr ON pr.id = h.payroll_run_id
            JOIN employees e ON e.id = h.employee_id
            WHERE h.status = 'held' AND h.statutory_deadline <= %s
              AND NOT EXISTS (
                  SELECT 1 FROM audit_log al
                  WHERE al.action = 'payout_hold_escalated' AND al.entity_id = h.id::TEXT
                    AND (al.created_at AT TIME ZONE 'Asia/Dhaka')::DATE = %s
              )
            ORDER BY h.statutory_deadline, h.id
            """,
            (cutoff, today),
        )
        rows = cur.fetchall()
        for r in rows:
            escalated += 1
            msg = t("pay.hold_escalated", "en", name=r["full_name"], month=r["month_key"], deadline=r["statutory_deadline"].isoformat())
            cur.execute(
                """
                INSERT INTO notifications (user_id, role_code, title, body, link, severity)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    None,
                    "owner",
                    f"URGENT Statutory Salary Deadline: {r['full_name']}",
                    f"{msg} ({r['held_net_bdt']} BDT)",
                    "/payroll",
                    "danger",
                ),
            )
            log_audit(
                "payout_hold_escalated",
                "payroll_payout_hold",
                r["id"],
                new_data={"deadline": r["statutory_deadline"].isoformat(), "employee_id": r["employee_id"], "held_net_bdt": str(r["held_net_bdt"])},
                cur=cur,
            )
    return {"escalated": escalated}


def fetch_payslip_pdf_context(payslip_id: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]] | None:
    """Load payslip, enriched employee (designation + masked payout last4), run, and payroll_run_lines."""
    ps = query_one("SELECT * FROM payslips WHERE id = %s", (payslip_id,))
    if not ps:
        return None
    emp = query_one(
        """
        SELECT e.*, d.name AS designation_title,
               epm.method AS payout_method_type, epm.provider_name AS payout_provider_name,
               epm.account_last4 AS payout_last4
        FROM employees e
        LEFT JOIN users u ON u.id = e.user_id
        LEFT JOIN designations d ON d.id = u.designation_id
        LEFT JOIN employee_payout_methods epm ON epm.employee_id = e.id AND epm.status = 'active'
        WHERE e.id = %s
        ORDER BY epm.is_primary DESC NULLS LAST, epm.id DESC NULLS LAST
        LIMIT 1
        """,
        (ps["employee_id"],),
    ) or {}
    if emp:
        emp = dict(emp)
        emp["account_last4"] = emp.get("payout_last4") or ""
        emp["payout_display"] = emp.get("payout_provider_name") or emp.get("bank_name") or emp.get("wallet_provider") or "On File"
    run = query_one("SELECT * FROM payroll_runs WHERE id = %s", (ps["payroll_run_id"],)) or {}
    run_lines = query_all(
        "SELECT * FROM payroll_run_lines WHERE payroll_run_id = %s AND employee_id = %s ORDER BY seq",
        (ps["payroll_run_id"], ps["employee_id"]),
    )
    return ps, emp, run, run_lines

