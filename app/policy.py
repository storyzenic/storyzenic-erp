"""Effective-dated HR policy versions, canonical hashing, validation, and rollback simulation."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from psycopg.types.json import Jsonb

from app.approvals import create_approval_request
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.utils import d2, today_dhaka, utc_now

DEFAULT_POLICY_JSON: dict[str, Any] = {
    "schema": 1,
    "office": {
        "start": "10:00",
        "end": "19:00",
        "weekly_holiday": "Friday",
        "timezone": "Asia/Dhaka",
    },
    "late": {
        "grace_minutes": 15,
        "streak_length": 3,
        "penalty_days": "1.00",
        "penalty_mode": "deduct",
        "leave_breaks_streak": False,
        "absence_breaks_streak": True,
    },
    "absence": {
        "unnotified_cutoff_local": "12:00",
        "pending_leave_counts_as_notice": True,
        "mass_absence_hold_percent": 40,
        "auto_resolve_on_late_checkin": False,
    },
    "overtime": {
        "start_after_local": "19:00",
        "min_minutes": 30,
        "rounding_minutes": 15,
        "multiplier": "2.00",
        "hourly_basis_hours": "8.00",
        "wage_base": "gross_monthly",
        "requires_approval": True,
        "max_minutes_per_day": 240,
    },
    "off_day": {
        "pay_multiplier": "2.00",
        "pay_mode": "additional",
        "full_day_min_minutes": 360,
        "half_day_min_minutes": 180,
        "lunch_mode": "fixed",
        "lunch_amount_bdt": None,
        "lunch_reimbursement_cap_bdt": None,
        "excess_minutes_to_overtime": True,
        "holiday_treatment": "same_as_friday",
    },
    "salary": {
        "daily_rate_divisor_mode": "fixed_30",
        "daily_rate_divisor_custom": None,
        "basic_percent": None,
    },
    "reconcile": {
        "mode": "primary_with_door_guard",
        "door_guard_minutes": 20,
        "skew_tolerance_minutes": 10,
        "require_corroboration_on_office_days": False,
    },
}

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTH_KEY_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def canonical_policy_sha256(policy: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest over sorted policy JSON without whitespace."""
    raw = json.dumps(policy, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _dec_str(val: Any, label: str, lo: Decimal, hi: Decimal, allow_none: bool = False) -> str | None:
    if val is None or val == "":
        if allow_none:
            return None
        raise ValueError(f"{label} is required")
    if isinstance(val, bool):
        raise ValueError(f"{label} must be numeric")
    try:
        dec = Decimal(str(val).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc
    if not dec.is_finite() or dec < lo or dec > hi:
        raise ValueError(f"{label} must be between {lo} and {hi}")
    return f"{dec:.2f}"


def _int_val(val: Any, label: str, lo: int, hi: int, allow_none: bool = False) -> int | None:
    if val is None or val == "":
        if allow_none:
            return None
        raise ValueError(f"{label} is required")
    if isinstance(val, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if dec != dec.to_integral_value() or dec < lo or dec > hi:
        raise ValueError(f"{label} must be an integer between {lo} and {hi}")
    return int(dec)


def validate_policy_json(raw_policy: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an HR policy schema=1 object; raise ValueError on violations."""
    if not isinstance(raw_policy, dict):
        raise ValueError("policy_json must be a JSON object")
    out = copy.deepcopy(DEFAULT_POLICY_JSON)
    for sec in ("office", "late", "absence", "overtime", "off_day", "salary", "reconcile"):
        sec_val = raw_policy.get(sec)
        if sec_val is not None:
            if not isinstance(sec_val, dict):
                raise ValueError(f"{sec} must be an object")
            out[sec].update(sec_val)

    # office
    off = out["office"]
    for k in ("start", "end"):
        if not isinstance(off.get(k), str) or not _HHMM_RE.fullmatch(off[k].strip()):
            raise ValueError(f"office.{k} must be HH:MM")
        off[k] = off[k].strip()
    if off.get("weekly_holiday") not in _WEEKDAYS:
        raise ValueError("office.weekly_holiday must be a valid weekday name")
    if str(off.get("timezone") or "Asia/Dhaka").strip() != "Asia/Dhaka":
        raise ValueError("office.timezone must be Asia/Dhaka in v2.0")
    off["timezone"] = "Asia/Dhaka"

    # late
    late = out["late"]
    late["grace_minutes"] = _int_val(late.get("grace_minutes"), "late.grace_minutes", 0, 240)
    late["streak_length"] = _int_val(late.get("streak_length"), "late.streak_length", 2, 30)
    late["penalty_days"] = _dec_str(late.get("penalty_days"), "late.penalty_days", Decimal("0.25"), Decimal("5.00"))
    if late.get("penalty_mode") not in ("deduct", "warning_only"):
        raise ValueError("late.penalty_mode must be 'deduct' or 'warning_only'")
    late["leave_breaks_streak"] = bool(late.get("leave_breaks_streak", False))
    late["absence_breaks_streak"] = bool(late.get("absence_breaks_streak", True))

    # absence
    ab = out["absence"]
    if not isinstance(ab.get("unnotified_cutoff_local"), str) or not _HHMM_RE.fullmatch(ab["unnotified_cutoff_local"].strip()):
        raise ValueError("absence.unnotified_cutoff_local must be HH:MM")
    ab["unnotified_cutoff_local"] = ab["unnotified_cutoff_local"].strip()
    ab["pending_leave_counts_as_notice"] = bool(ab.get("pending_leave_counts_as_notice", True))
    ab["mass_absence_hold_percent"] = _int_val(ab.get("mass_absence_hold_percent"), "absence.mass_absence_hold_percent", 5, 100)
    ab["auto_resolve_on_late_checkin"] = bool(ab.get("auto_resolve_on_late_checkin", False))

    # overtime
    ot = out["overtime"]
    if not isinstance(ot.get("start_after_local"), str) or not _HHMM_RE.fullmatch(ot["start_after_local"].strip()):
        raise ValueError("overtime.start_after_local must be HH:MM")
    ot["start_after_local"] = ot["start_after_local"].strip()
    ot["min_minutes"] = _int_val(ot.get("min_minutes"), "overtime.min_minutes", 0, 480)
    ot["rounding_minutes"] = _int_val(ot.get("rounding_minutes"), "overtime.rounding_minutes", 1, 60)
    ot["multiplier"] = _dec_str(ot.get("multiplier"), "overtime.multiplier", Decimal("1.00"), Decimal("5.00"))
    ot["hourly_basis_hours"] = _dec_str(ot.get("hourly_basis_hours"), "overtime.hourly_basis_hours", Decimal("1.00"), Decimal("24.00"))
    if ot.get("wage_base") not in ("gross_monthly", "basic"):
        raise ValueError("overtime.wage_base must be 'gross_monthly' or 'basic'")
    if ot.get("requires_approval") is not True:
        raise ValueError("overtime.requires_approval must remain true in v2.0")
    ot["max_minutes_per_day"] = _int_val(ot.get("max_minutes_per_day"), "overtime.max_minutes_per_day", 15, 720)

    # off_day
    od = out["off_day"]
    od["pay_multiplier"] = _dec_str(od.get("pay_multiplier"), "off_day.pay_multiplier", Decimal("1.00"), Decimal("5.00"))
    if od.get("pay_mode") not in ("additional", "total"):
        raise ValueError("off_day.pay_mode must be 'additional' or 'total'")
    od["full_day_min_minutes"] = _int_val(od.get("full_day_min_minutes"), "off_day.full_day_min_minutes", 60, 720)
    od["half_day_min_minutes"] = _int_val(od.get("half_day_min_minutes"), "off_day.half_day_min_minutes", 30, 720)
    if od["half_day_min_minutes"] > od["full_day_min_minutes"]:
        raise ValueError("off_day.half_day_min_minutes cannot exceed off_day.full_day_min_minutes")
    if od.get("lunch_mode") not in ("fixed", "reimbursement", "none"):
        raise ValueError("off_day.lunch_mode must be fixed, reimbursement, or none")
    od["lunch_amount_bdt"] = _dec_str(od.get("lunch_amount_bdt"), "off_day.lunch_amount_bdt", Decimal("0.00"), Decimal("10000.00"), allow_none=True)
    od["lunch_reimbursement_cap_bdt"] = _dec_str(od.get("lunch_reimbursement_cap_bdt"), "off_day.lunch_reimbursement_cap_bdt", Decimal("0.00"), Decimal("10000.00"), allow_none=True)
    od["excess_minutes_to_overtime"] = bool(od.get("excess_minutes_to_overtime", True))
    if od.get("holiday_treatment") != "same_as_friday":
        raise ValueError("off_day.holiday_treatment must be 'same_as_friday' in v2.0")

    # salary
    sal = out["salary"]
    if sal.get("daily_rate_divisor_mode") not in ("fixed_30", "calendar_days", "working_days", "custom"):
        raise ValueError("salary.daily_rate_divisor_mode invalid")
    sal["daily_rate_divisor_custom"] = _int_val(sal.get("daily_rate_divisor_custom"), "salary.daily_rate_divisor_custom", 15, 31, allow_none=True)
    if sal["daily_rate_divisor_mode"] == "custom" and not sal["daily_rate_divisor_custom"]:
        raise ValueError("salary.daily_rate_divisor_custom is required when mode is 'custom'")
    sal["basic_percent"] = _dec_str(sal.get("basic_percent"), "salary.basic_percent", Decimal("10.00"), Decimal("100.00"), allow_none=True)
    if ot["wage_base"] == "basic" and not sal["basic_percent"]:
        raise ValueError("salary.basic_percent is required when overtime.wage_base is 'basic'")

    # reconcile
    rec = out["reconcile"]
    if rec.get("mode") != "primary_with_door_guard":
        raise ValueError("reconcile.mode must be 'primary_with_door_guard' in v2.0")
    rec["door_guard_minutes"] = _int_val(rec.get("door_guard_minutes"), "reconcile.door_guard_minutes", 1, 240)
    rec["skew_tolerance_minutes"] = _int_val(rec.get("skew_tolerance_minutes"), "reconcile.skew_tolerance_minutes", 0, 120)
    rec["require_corroboration_on_office_days"] = bool(rec.get("require_corroboration_on_office_days", False))

    return out


def policy_to_hr_settings(policy: dict[str, Any]) -> dict[str, Any]:
    """Flatten schema=1 policy_json into dotted `hr.*` module settings."""
    flat: dict[str, Any] = {}
    for sec in ("office", "late", "absence", "overtime", "off_day", "salary", "reconcile"):
        sec_obj = policy.get(sec) or {}
        for k, v in sec_obj.items():
            flat[f"{sec}.{k}"] = v
    return flat


def hr_settings_to_policy(updates: dict[str, Any], base_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge flat dotted `hr.*` updates into a validated policy_json."""
    merged = copy.deepcopy(base_policy or DEFAULT_POLICY_JSON)
    for k, v in updates.items():
        clean_k = str(k).removeprefix("hr.")
        if "." not in clean_k:
            raise ValueError(f"Unknown HR policy key '{k}'")
        sec, field = clean_k.split(".", 1)
        if sec not in ("office", "late", "absence", "overtime", "off_day", "salary", "reconcile") or field not in DEFAULT_POLICY_JSON[sec]:
            raise ValueError(f"Unknown HR policy key '{k}'")
        merged[sec][field] = v
    return validate_policy_json(merged)


def get_policy(cur: Any, work_date: date, cache: dict[date, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Fetch effective HR policy version on `work_date` (cached per transaction)."""
    if cache is not None and work_date in cache:
        return cache[work_date]
    cur.execute(
        """
        SELECT id, effective_from, policy_json, policy_sha256
        FROM hr_policy_versions
        WHERE effective_from <= %s
        ORDER BY effective_from DESC
        LIMIT 1
        """,
        (work_date,),
    )
    row = cur.fetchone()
    if row:
        pol = copy.deepcopy(row["policy_json"]) if isinstance(row["policy_json"], dict) else copy.deepcopy(DEFAULT_POLICY_JSON)
        res = {
            "id": row["id"],
            "effective_from": row["effective_from"],
            "policy": pol,
            "policy_sha256": row["policy_sha256"],
        }
    else:
        res = {
            "id": None,
            "effective_from": date(2000, 1, 1),
            "policy": copy.deepcopy(DEFAULT_POLICY_JSON),
            "policy_sha256": canonical_policy_sha256(DEFAULT_POLICY_JSON),
        }
    if cache is not None:
        cache[work_date] = res
    return res


def get_current_policy(as_of: date | None = None) -> dict[str, Any]:
    """Read-only lookup of the policy version effective on `as_of` (defaults to business today)."""
    target = as_of or today_dhaka()
    row = query_one(
        """
        SELECT id, effective_from, policy_json, policy_sha256, created_at
        FROM hr_policy_versions
        WHERE effective_from <= %s
        ORDER BY effective_from DESC
        LIMIT 1
        """,
        (target,),
    )
    if not row:
        return {
            "id": None,
            "effective_from": date(2000, 1, 1),
            "policy": copy.deepcopy(DEFAULT_POLICY_JSON),
            "policy_sha256": canonical_policy_sha256(DEFAULT_POLICY_JSON),
        }
    return {
        "id": row["id"],
        "effective_from": row["effective_from"],
        "policy": copy.deepcopy(row["policy_json"]),
        "policy_sha256": row["policy_sha256"],
    }


def list_policy_versions() -> list[dict[str, Any]]:
    """Return all past, current, and upcoming HR policy versions."""
    return query_all(
        """
        SELECT hv.id, hv.effective_from, hv.policy_json, hv.policy_sha256, hv.approval_id,
               hv.created_by, hv.approved_by, hv.created_at,
               u1.full_name AS created_by_name, u2.full_name AS approved_by_name
        FROM hr_policy_versions hv
        LEFT JOIN users u1 ON u1.id = hv.created_by
        LEFT JOIN users u2 ON u2.id = hv.approved_by
        ORDER BY hv.effective_from DESC
        """
    )


def compute_policy_diff(old_policy: dict[str, Any], new_policy: dict[str, Any]) -> list[dict[str, Any]]:
    """Compute field-level diffs between two schema=1 HR policy versions."""
    old_flat = policy_to_hr_settings(old_policy)
    new_flat = policy_to_hr_settings(new_policy)
    diffs = []
    for k in sorted(set(old_flat) | set(new_flat)):
        if old_flat.get(k) != new_flat.get(k):
            diffs.append({"key": f"hr.{k}", "old": old_flat.get(k), "new": new_flat.get(k)})
    return diffs


def policy_change_requires_owner(old_policy: dict[str, Any], new_policy: dict[str, Any]) -> bool:
    """True when `overtime.multiplier < 2.00` or `late.penalty_mode` is changed (Section 4.2.12)."""
    ot_mult = Decimal(str(new_policy["overtime"]["multiplier"]))
    if ot_mult < Decimal("2.00"):
        return True
    if new_policy["late"]["penalty_mode"] != old_policy["late"]["penalty_mode"]:
        return True
    return False


def _daily_divisor_for_policy(cur: Any, month_start: date, next_month_start: date, policy: dict[str, Any]) -> int:
    mode = policy["salary"]["daily_rate_divisor_mode"]
    if mode == "fixed_30":
        return 30
    if mode == "calendar_days":
        return (next_month_start - month_start).days
    if mode == "custom":
        return int(policy["salary"].get("daily_rate_divisor_custom") or 30)
    # working_days: count days in month excluding weekly_holiday & holidays
    weekly_hol = (policy["office"].get("weekly_holiday") or "Friday").lower()
    cur.execute("SELECT holiday_date FROM holidays WHERE holiday_date >= %s AND holiday_date < %s", (month_start, next_month_start))
    hols = {r["holiday_date"] for r in cur.fetchall()}
    count = 0
    d = month_start
    while d < next_month_start:
        if d.strftime("%A").lower() != weekly_hol and d not in hols:
            count += 1
        d += timedelta(days=1)
    return max(1, count)


def _simulate_employee_month_net(
    cur: Any,
    emp: dict[str, Any],
    month_start: date,
    next_month_start: date,
    policy: dict[str, Any],
    days: list[dict[str, Any]],
    ot_rows: list[dict[str, Any]],
    od_rows: list[dict[str, Any]],
    divisor: int,
) -> Decimal:
    base_bdt = d2(emp.get("base_bdt") or 0)
    if base_bdt <= 0:
        return Decimal("0.00")
    daily = base_bdt / Decimal(divisor)
    ot_base = base_bdt if policy["overtime"]["wage_base"] == "gross_monthly" else (base_bdt * d2(policy["salary"].get("basic_percent") or 100) / Decimal("100"))
    hourly = ot_base / Decimal(divisor) / d2(policy["overtime"]["hourly_basis_hours"])

    # Expected absent days deduction
    absent_days = sum(1 for d in days if d.get("status") == "absent" and d.get("expected_working_day", True))
    abs_ded = (daily * Decimal(absent_days)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Late streak count under policy.late
    late_pen_ded = Decimal("0.00")
    if policy["late"]["penalty_mode"] == "deduct":
        streak_len = int(policy["late"]["streak_length"])
        pen_days = d2(policy["late"]["penalty_days"])
        counter = 0
        pen_count = 0
        for d in days:
            st = d.get("status")
            if st in ("on_leave", "holiday", "weekend") or not d.get("expected_working_day", True):
                continue
            if int(d.get("late_minutes") or 0) > 0 and not d.get("excused_late"):
                counter += 1
                if counter >= streak_len:
                    pen_count += 1
                    counter = 0
            elif st == "absent" and not policy["late"]["absence_breaks_streak"]:
                continue
            else:
                counter = 0
        late_pen_ded = (daily * pen_days * Decimal(pen_count)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Overtime under proposed multiplier
    mult = d2(policy["overtime"]["multiplier"])
    ot_earn = Decimal("0.00")
    for o in ot_rows:
        mins = int(o.get("approved_minutes") or 0)
        if mins > 0:
            ot_earn += (hourly * (Decimal(mins) / Decimal("60")) * mult).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Off-day awards
    od_mult = d2(policy["off_day"]["pay_multiplier"])
    k = od_mult if policy["off_day"]["pay_mode"] == "additional" else max(Decimal("0.00"), od_mult - Decimal("1.00"))
    lunch = d2(policy["off_day"].get("lunch_amount_bdt") or 0) if policy["off_day"]["lunch_mode"] == "fixed" else Decimal("0.00")
    od_earn = Decimal("0.00")
    for a in od_rows:
        frac = d2(a.get("day_fraction") or 0)
        od_earn += (daily * frac * k).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) + lunch

    return (base_bdt + ot_earn + od_earn - abs_ded - late_pen_ded).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def simulate_policy_change(month_key: str, proposed_policy: dict[str, Any], effective_from: date | None = None) -> dict[str, Any]:
    """Run rolled-back comparison simulation over a chosen past/current month; writes nothing."""
    if not _MONTH_KEY_RE.fullmatch((month_key or "").strip()):
        raise ValueError("month_key must be YYYY-MM")
    validated = validate_policy_json(proposed_policy)
    yr, mo = map(int, month_key.split("-"))
    month_start = date(yr, mo, 1)
    next_month_start = date(yr + 1, 1, 1) if mo == 12 else date(yr, mo + 1, 1)

    rows_out: list[dict[str, Any]] = []
    total_delta = Decimal("0.00")
    with db_cursor(commit=False) as cur:
        cur.execute("SAVEPOINT sp_hr_policy_sim")
        baseline = get_policy(cur, effective_from or month_start)["policy"]
        div_base = _daily_divisor_for_policy(cur, month_start, next_month_start, baseline)
        div_new = _daily_divisor_for_policy(cur, month_start, next_month_start, validated)

        from app.blueprints.accounting import MissingFXRateError
        from app.blueprints.payroll import _employee_base_bdt

        month_end = next_month_start - timedelta(days=1)
        cur.execute("SELECT id, full_name FROM employees WHERE status = 'active' ORDER BY id")
        emps = cur.fetchall()
        for emp in emps:
            eid = emp["id"]
            try:
                base_bdt = _employee_base_bdt(cur, {"id": eid}, month_start, month_end, as_of=month_end)[0]
            except MissingFXRateError:
                base_bdt = Decimal("0.00")
            emp_row = {"employee_id": eid, "full_name": emp["full_name"], "base_bdt": base_bdt}
            cur.execute(
                """
                SELECT ad.*, EXISTS (
                    SELECT 1 FROM late_explanations le
                    WHERE le.attendance_day_id = ad.id AND le.status = 'excused'
                ) AS excused_late
                FROM attendance_days ad
                WHERE ad.employee_id = %s AND ad.work_date >= %s AND ad.work_date < %s
                ORDER BY ad.work_date
                """,
                (eid, month_start, next_month_start),
            )
            days = cur.fetchall()
            cur.execute(
                """
                SELECT approved_minutes FROM overtime_candidates
                WHERE employee_id = %s AND work_date >= %s AND work_date < %s AND status IN ('approved', 'locked')
                """,
                (eid, month_start, next_month_start),
            )
            ot_rows = cur.fetchall()
            cur.execute(
                """
                SELECT day_fraction FROM off_day_work_awards
                WHERE employee_id = %s AND work_date >= %s AND work_date < %s AND verification IN ('auto_verified', 'hr_verified') AND status <> 'voided'
                """,
                (eid, month_start, next_month_start),
            )
            od_rows = cur.fetchall()
            net_base = _simulate_employee_month_net(cur, emp_row, month_start, next_month_start, baseline, days, ot_rows, od_rows, div_base)
            net_prop = _simulate_employee_month_net(cur, emp_row, month_start, next_month_start, validated, days, ot_rows, od_rows, div_new)
            delta = (net_prop - net_base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            total_delta += delta
            rows_out.append({
                "employee_id": eid,
                "full_name": emp["full_name"],
                "baseline_net_bdt": f"{net_base:.2f}",
                "proposed_net_bdt": f"{net_prop:.2f}",
                "delta_bdt": f"{delta:.2f}",
            })
        cur.execute("ROLLBACK TO SAVEPOINT sp_hr_policy_sim")

    return {
        "month_key": month_key,
        "total_delta_bdt": f"{total_delta:.2f}",
        "diff": compute_policy_diff(baseline, validated),
        "employees": rows_out,
    }


def create_hr_policy_approval(
    proposed_policy: dict[str, Any],
    effective_from: date,
    reason: str,
    creator_id: int,
    simulation_month: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate, simulate, and queue a dual-control HR policy version approval request."""
    validated = validate_policy_json(proposed_policy)
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 5:
        raise ValueError("reason must be at least 5 characters")

    locked_conflict = query_one(
        """
        SELECT month_key FROM payroll_runs
        WHERE month_key >= %s AND status IN ('finalized', 'paid')
        ORDER BY month_key DESC LIMIT 1
        """,
        (effective_from.strftime("%Y-%m"),),
    )
    if locked_conflict:
        raise ValueError(f"effective_from falls in or before locked payroll month {locked_conflict['month_key']}")

    baseline = get_current_policy(effective_from)["policy"]
    diffs = compute_policy_diff(baseline, validated)
    if not diffs:
        raise ValueError("No changes detected against the effective HR policy")

    if not simulation_month:
        first_of_this_month = today_dhaka().replace(day=1)
        prev_month_end = first_of_this_month - timedelta(days=1)
        simulation_month = prev_month_end.strftime("%Y-%m")
    sim = simulate_policy_change(simulation_month, validated, effective_from)
    owner_only = policy_change_requires_owner(baseline, validated)

    payload = {
        "effective_from": effective_from.isoformat(),
        "policy_json": validated,
        "policy_sha256": canonical_policy_sha256(validated),
        "diff": diffs,
        "simulation": sim,
        "requires_owner_approval": owner_only,
    }
    approval_id = create_approval_request(
        entity_type="hr_policy_version",
        entity_id=None,
        action_type="create_policy_version",
        payload=payload,
        reason=clean_reason,
        creator_id=creator_id,
        fingerprint=effective_from.isoformat(),
    )
    return approval_id, payload


def apply_approved_hr_policy_version(
    cur: Any,
    payload: dict[str, Any],
    creator_id: int,
    approver_id: int,
    approval_id: int,
) -> dict[str, Any]:
    """Insert an approved immutable HR policy version and mirror into module_settings."""
    eff = date.fromisoformat(str(payload["effective_from"]))
    validated = validate_policy_json(payload["policy_json"])
    sha = canonical_policy_sha256(validated)
    cur.execute(
        """
        INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256, approval_id, created_by, approved_by)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (eff, Jsonb(validated), sha, approval_id, creator_id, approver_id),
    )
    row = cur.fetchone()
    # Mirror active policy values into module_settings if effective_from <= today
    if eff <= today_dhaka():
        now = utc_now()
        for skey, sval in policy_to_hr_settings(validated).items():
            cur.execute(
                """
                INSERT INTO module_settings (module_key, setting_key, value_json, updated_by, updated_at)
                VALUES ('hr', %s, %s, %s, %s)
                ON CONFLICT (module_key, setting_key) DO UPDATE SET
                    value_json = EXCLUDED.value_json, updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at
                """,
                (skey, Jsonb({"value": sval}), approver_id, now),
            )
    log_audit(
        "hr_policy_version_created",
        "hr_policy_version",
        row["id"],
        new_data={"effective_from": eff.isoformat(), "policy_sha256": sha, "approval_id": approval_id},
        actor_id=approver_id,
        cur=cur,
    )
    return row
