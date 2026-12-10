"""ERP v2.0 Unnotified Absence Red Flag Scanner, Salary Hold Block & Dual-Control Unblock Engine."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor
from app.i18n import t
from app.policy import get_policy
from app.utils import DHAKA_TZ, UTC_TZ, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.red_flags")

RED_FLAG_CATEGORIES = (
    "valid_reason_documented",
    "system_or_channel_error",
    "emergency_closure",
    "disciplinary_completed",
    "other",
)
ABSENCE_TREATMENTS = ("unpaid_absence", "converted_to_paid_leave", "not_absent")
MANUAL_FLAG_TYPES = ("manual_hr", "policy_breach")


def _push_notif(cur: Any, user_id: int, title: str, body: str, link: str = "", severity: str = "warn") -> None:
    cur.execute(
        "INSERT INTO notifications (user_id, role_code, title, body, link, severity) VALUES (%s, NULL, %s, %s, %s, %s)",
        (user_id, title, body, link, severity),
    )


def _notify_hr_approvers(cur: Any, title: str, message: str, link: str = "/people/red-flags") -> None:
    cur.execute(
        """
        SELECT DISTINCT u.id
        FROM users u
        JOIN roles r ON r.id = u.role_id
        LEFT JOIN role_permissions rp ON rp.role_id = r.id AND rp.module_key = 'people' AND rp.action = 'approve'
        WHERE u.status = 'active'
          AND r.archived_at IS NULL
          AND (r.is_superadmin = TRUE OR rp.role_id IS NOT NULL)
        """
    )
    for row in cur.fetchall():
        _push_notif(cur, row["id"], title, message, link=link)


def _release_payout_holds_if_unblocked(cur: Any, employee_id: int, actor_id: int, red_flag_id: int) -> int:
    cur.execute("SELECT to_regclass('public.payroll_payout_holds') AS tbl")
    tbl = cur.fetchone()
    if not tbl or not tbl.get("tbl"):
        return 0
    cur.execute("SELECT salary_blocked FROM v_employee_salary_block WHERE employee_id = %s", (employee_id,))
    blk = cur.fetchone()
    if blk and blk["salary_blocked"]:
        return 0
    cur.execute(
        """
        UPDATE payroll_payout_holds
        SET status = 'released', released_by = %s, released_at = NOW(), release_note = %s
        WHERE employee_id = %s AND status = 'held'
        """,
        (actor_id, f"Unblocked red flag #{red_flag_id}", employee_id),
    )
    return cur.rowcount or 0


def run_unnotified_absence_scan(target_date: date | None = None, *, force: bool = False) -> dict[str, Any]:
    """Daily scan after absence.unnotified_cutoff_local; idempotent via uq_erf_absence_day (Section 3.5.1)."""
    work_date = target_date or today_dhaka()
    now_utc = utc_now()
    created_open = 0
    created_held = 0
    skipped_reason = ""

    with db_cursor(commit=True) as cur:
        pol_wrap = get_policy(cur, work_date)
        P = pol_wrap["policy"]
        ab_cfg = P["absence"]
        cutoff_s = str(ab_cfg.get("unnotified_cutoff_local") or "12:00")
        hr_i, min_i = map(int, cutoff_s.split(":", 1))
        cutoff_dt_utc = datetime.combine(work_date, time(hr_i, min_i), tzinfo=DHAKA_TZ).astimezone(UTC_TZ)

        if not force and now_utc < cutoff_dt_utc:
            return {"work_date": work_date.isoformat(), "created_open": 0, "created_held": 0, "skipped": "before_cutoff"}

        # Check holiday (including after-the-fact emergency closure): void any open/held absence flags on holiday
        cur.execute("SELECT id, name, declared_after_fact FROM holidays WHERE holiday_date = %s", (work_date,))
        holiday = cur.fetchone()
        if holiday:
            cur.execute(
                """
                UPDATE employee_red_flags
                SET status = 'voided', voided_by = COALESCE(created_by, (SELECT id FROM users WHERE status = 'active' ORDER BY id LIMIT 1)),
                    voided_reason = %s
                WHERE flag_type = 'unnotified_absence' AND work_date = %s AND status IN ('open', 'held_outage')
                """,
                (f"Voided: holiday declared ({holiday['name']})", work_date),
            )
            return {"work_date": work_date.isoformat(), "created_open": 0, "created_held": 0, "skipped": "holiday"}

        default_hol = str(P["office"].get("weekly_holiday") or "Friday").lower()
        start_s = str(P["office"].get("start") or "10:00")
        sh, sm = map(int, start_s.split(":", 1))
        shift_start_utc = datetime.combine(work_date, time(sh, sm), tzinfo=DHAKA_TZ).astimezone(UTC_TZ)

        cur.execute(
            """
            SELECT e.id, e.user_id, e.full_name, e.preferred_language, e.start_date, e.device_user_id,
                   COALESCE(s.weekly_holiday, %s) AS weekly_holiday
            FROM employees e
            LEFT JOIN LATERAL (
                SELECT sh.weekly_holiday
                FROM shift_assignments sa JOIN shifts sh ON sh.id = sa.shift_id
                WHERE sa.employee_id = e.id AND sa.effective_from <= %s AND (sa.effective_to IS NULL OR sa.effective_to >= %s)
                ORDER BY sa.effective_from DESC LIMIT 1
            ) s ON TRUE
            WHERE e.status = 'active' AND (e.start_date IS NULL OR e.start_date <= %s)
            ORDER BY e.id
            """,
            (default_hol, work_date, work_date, work_date),
        )
        emps = cur.fetchall()
        day_name = work_date.strftime("%A").lower()
        expected_emps = [e for e in emps if (e.get("weekly_holiday") or default_hol).lower() != day_name]
        if not expected_emps:
            return {"work_date": work_date.isoformat(), "created_open": 0, "created_held": 0, "skipped": "weekly_holiday"}

        pending_counts = bool(ab_cfg.get("pending_leave_counts_as_notice", True))
        allowed_leave_statuses = ("approved", "pending") if pending_counts else ("approved",)

        candidates: list[dict[str, Any]] = []
        for e in expected_emps:
            eid = e["id"]
            cur.execute(
                """
                SELECT 1 FROM leave_requests
                WHERE employee_id = %s AND leave_date = %s
                  AND status = ANY(%s)
                  AND notified_at <= %s
                LIMIT 1
                """,
                (eid, work_date, list(allowed_leave_statuses), cutoff_dt_utc),
            )
            if cur.fetchone():
                continue

            # Any presence/check-in before cutoff on any enabled channel
            cur.execute(
                """
                SELECT 1 FROM attendance_raw_events ev
                JOIN attendance_channels c ON c.id = ev.channel_id
                JOIN attendance_channel_identities i
                  ON i.channel_id = ev.channel_id
                 AND (i.external_tenant = ev.external_tenant OR i.external_tenant = '')
                 AND i.external_subject = ev.external_subject
                 AND i.employee_id = %s
                 AND i.valid_from <= %s AND (i.valid_to IS NULL OR %s <= i.valid_to)
                WHERE c.is_enabled = TRUE AND c.role <> 'disabled' AND c.counts_as_presence = TRUE
                  AND ev.event_kind IN ('check_in', 'presence')
                  AND ev.occurred_at_utc >= %s AND ev.occurred_at_utc <= %s
                  AND NOT EXISTS (SELECT 1 FROM attendance_raw_events r WHERE r.retracts_event_id = ev.id)
                LIMIT 1
                """,
                (eid, work_date, work_date, shift_start_utc - timedelta(hours=4), cutoff_dt_utc),
            )
            if cur.fetchone():
                continue

            # Or any K40 door punch before cutoff
            duid = e.get("device_user_id") or ""
            cur.execute(
                """
                SELECT 1 FROM raw_punches rp
                WHERE COALESCE(rp.corrected_time_utc, rp.punch_time_utc) >= %s
                  AND COALESCE(rp.corrected_time_utc, rp.punch_time_utc) <= %s
                  AND (
                    (rp.device_user_id = %s
                     AND EXISTS (SELECT 1 FROM devices dv WHERE dv.id = rp.device_id AND dv.legacy_badge_fallback)
                     AND NOT EXISTS (SELECT 1 FROM device_user_map m2 WHERE m2.device_id = rp.device_id AND m2.device_user_id = rp.device_user_id AND m2.employee_id <> %s))
                    OR EXISTS (SELECT 1 FROM device_user_map m WHERE m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id AND m.employee_id = %s)
                  )
                LIMIT 1
                """,
                (shift_start_utc - timedelta(hours=4), cutoff_dt_utc, duid, eid, eid),
            )
            if cur.fetchone():
                continue

            candidates.append(e)

        if not candidates:
            return {"work_date": work_date.isoformat(), "created_open": 0, "created_held": 0, "skipped": "no_candidates"}

        # Check outage or mass-absence guard
        cur.execute("SELECT id, health_status FROM attendance_channels WHERE role = 'primary' AND is_enabled = TRUE LIMIT 1")
        prim = cur.fetchone()
        outage_active = False
        if prim:
            if prim["health_status"] == "down":
                outage_active = True
            else:
                cur.execute(
                    """
                    SELECT 1 FROM attendance_channel_outages
                    WHERE channel_id = %s AND started_at <= %s AND (ended_at IS NULL OR ended_at >= %s)
                    LIMIT 1
                    """,
                    (prim["id"], cutoff_dt_utc, shift_start_utc - timedelta(minutes=30)),
                )
                outage_active = bool(cur.fetchone())

        mass_pct = (len(candidates) * 100.0) / max(1, len(expected_emps))
        mass_hold = mass_pct >= float(ab_cfg.get("mass_absence_hold_percent", 40))
        hold_flag = outage_active or mass_hold
        target_status = "held_outage" if hold_flag else "open"

        snapshot = {
            "work_date": work_date.isoformat(),
            "cutoff_local": cutoff_s,
            "expected_staff": len(expected_emps),
            "candidate_count": len(candidates),
            "outage_active": outage_active,
            "mass_absence_triggered": mass_hold,
        }

        for emp in candidates:
            cur.execute(
                """
                INSERT INTO employee_red_flags (
                    employee_id, flag_type, work_date, blocks_salary, status,
                    detection_snapshot, policy_version_id
                )
                VALUES (%s, 'unnotified_absence', %s, TRUE, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (emp["id"], work_date, target_status, Jsonb(snapshot), pol_wrap["id"]),
            )
            inserted = cur.fetchone()
            if not inserted:
                continue
            if hold_flag:
                created_held += 1
            else:
                created_open += 1
                lang = emp.get("preferred_language") or "en"
                if emp.get("user_id"):
                    _push_notif(
                        cur,
                        emp["user_id"],
                        t("rf.flagged_title", lang, date=work_date.isoformat()),
                        t("rf.flagged_body", lang, date=work_date.isoformat(), cutoff=cutoff_s),
                        link=f"/people/{emp['id']}?tab=attendance",
                    )
                _notify_hr_approvers(
                    cur,
                    f"Red Flag Opened: {emp['full_name']} ({work_date.isoformat()})",
                    f"Unnotified absence flagged for {emp['full_name']} on {work_date.isoformat()}; salary blocked pending review.",
                )

        if created_held:
            _notify_hr_approvers(
                cur,
                f"Attendance Scan Held ({work_date.isoformat()})",
                t("rf.held_outage_hr_body", "en", date=work_date.isoformat(), count=created_held),
            )

    return {
        "work_date": work_date.isoformat(),
        "created_open": created_open,
        "created_held": created_held,
        "skipped": skipped_reason,
    }


def create_manual_red_flag(employee_id: int, flag_type: str, reason_note: str, actor_id: int, work_date: date | None = None, blocks_salary: bool = True) -> dict[str, Any]:
    """Create a manual HR or policy-breach red flag."""
    if flag_type not in MANUAL_FLAG_TYPES:
        raise ValueError(f"flag_type must be one of {', '.join(MANUAL_FLAG_TYPES)}")
    clean_note = (reason_note or "").strip()
    if len(clean_note) < 5:
        raise ValueError("reason must be at least 5 characters")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, user_id, full_name, preferred_language FROM employees WHERE id = %s AND status = 'active'", (employee_id,))
        emp = cur.fetchone()
        if not emp:
            raise LookupError("Employee not found or inactive")
        cur.execute(
            """
            INSERT INTO employee_red_flags (
                employee_id, flag_type, work_date, blocks_salary, status,
                detection_snapshot, created_by
            )
            VALUES (%s, %s, %s, %s, 'open', %s, %s)
            RETURNING *
            """,
            (employee_id, flag_type, work_date or today_dhaka(), bool(blocks_salary), Jsonb({"manual_note": clean_note}), actor_id),
        )
        rf = cur.fetchone()
        if emp.get("user_id") and blocks_salary:
            _push_notif(
                cur,
                emp["user_id"],
                t("rf.flagged_title", emp.get("preferred_language") or "en", date=(work_date or today_dhaka()).isoformat()),
                clean_note,
                link=f"/people/{employee_id}",
            )
        log_audit("red_flag_created", "employee_red_flag", rf["id"], new_data={"flag_type": flag_type, "employee_id": employee_id}, actor_id=actor_id, cur=cur)
        return rf


def confirm_red_flag(flag_id: int, actor_id: int) -> dict[str, Any]:
    """Transition a held_outage red flag to open."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM employee_red_flags WHERE id = %s FOR UPDATE", (flag_id,))
        rf = cur.fetchone()
        if not rf:
            raise LookupError("Red flag not found")
        if rf["status"] != "held_outage":
            raise ValueError(f"Red flag status is '{rf['status']}', expected 'held_outage'")
        cur.execute("UPDATE employee_red_flags SET status = 'open' WHERE id = %s RETURNING *", (flag_id,))
        updated = cur.fetchone()
        cur.execute("SELECT user_id, full_name, preferred_language FROM employees WHERE id = %s", (rf["employee_id"],))
        emp = cur.fetchone()
        if emp and emp.get("user_id"):
            wd = (rf["work_date"] or today_dhaka()).isoformat()
            _push_notif(
                cur,
                emp["user_id"],
                t("rf.flagged_title", emp.get("preferred_language") or "en", date=wd),
                t("rf.flagged_body", emp.get("preferred_language") or "en", date=wd, cutoff="cutoff"),
                link=f"/people/{rf['employee_id']}?tab=attendance",
            )
        log_audit("red_flag_confirmed", "employee_red_flag", flag_id, old_data={"status": "held_outage"}, new_data={"status": "open"}, actor_id=actor_id, cur=cur)
        return updated


def void_red_flag(flag_id: int, actor_id: int, reason: str) -> dict[str, Any]:
    """Void an open or held_outage red flag (requires reason >= 10 chars)."""
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 10:
        raise ValueError("void_reason must be at least 10 characters")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM employee_red_flags WHERE id = %s FOR UPDATE", (flag_id,))
        rf = cur.fetchone()
        if not rf:
            raise LookupError("Red flag not found")
        if rf["status"] not in ("held_outage", "open"):
            raise ValueError(f"Cannot void red flag in status '{rf['status']}'")
        cur.execute(
            "UPDATE employee_red_flags SET status = 'voided', voided_by = %s, voided_reason = %s WHERE id = %s RETURNING *",
            (actor_id, clean_reason, flag_id),
        )
        updated = cur.fetchone()
        released = _release_payout_holds_if_unblocked(cur, rf["employee_id"], actor_id, flag_id)
        log_audit(
            "red_flag_voided",
            "employee_red_flag",
            flag_id,
            old_data={"status": rf["status"]},
            new_data={"status": "voided", "voided_reason": clean_reason, "holds_released": released},
            actor_id=actor_id,
            cur=cur,
        )
        return updated


def respond_red_flag(flag_id: int, actor_user_id: int, response_text: str) -> dict[str, Any]:
    """Allow employee self-acknowledgement and free-text response."""
    clean_resp = (response_text or "").strip()
    if not clean_resp or len(clean_resp) > 2000:
        raise ValueError("response must be between 1 and 2000 characters")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT rf.*, e.user_id, e.full_name
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            WHERE rf.id = %s FOR UPDATE OF rf
            """,
            (flag_id,),
        )
        rf = cur.fetchone()
        if not rf:
            raise LookupError("Red flag not found")
        if rf["user_id"] != actor_user_id:
            raise PermissionError("Only the flagged employee can submit an acknowledgement")
        if rf["status"] not in ("open", "held_outage"):
            raise ValueError("Red flag is already closed")
        cur.execute(
            """
            UPDATE employee_red_flags
            SET employee_acknowledged_at = COALESCE(employee_acknowledged_at, NOW()),
                employee_response = %s
            WHERE id = %s
            RETURNING *
            """,
            (clean_resp, flag_id),
        )
        updated = cur.fetchone()
        _notify_hr_approvers(
            cur,
            f"Red Flag Response: {rf['full_name']}",
            f"{rf['full_name']} responded on red flag #{flag_id}: {clean_resp[:160]}",
        )
        log_audit("red_flag_responded", "employee_red_flag", flag_id, new_data={"acknowledged": True}, actor_id=actor_user_id, cur=cur)
        return updated


def unblock_red_flag(
    flag_id: int,
    actor_id: int,
    category: str,
    absence_treatment: str,
    reason: str,
    punch_correction_id: int | None = None,
) -> dict[str, Any]:
    """Unblock an open red flag (non-self, reason >= 20 chars, absence treatment effects, hold release)."""
    if category not in RED_FLAG_CATEGORIES:
        raise ValueError(f"unblock_category must be one of {', '.join(RED_FLAG_CATEGORIES)}")
    if absence_treatment not in ABSENCE_TREATMENTS:
        raise ValueError(f"absence_treatment must be one of {', '.join(ABSENCE_TREATMENTS)}")
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 20:
        raise ValueError("unblock_reason must be at least 20 characters")

    from app.blueprints.attendance import recompute_attendance_day

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT rf.*, e.user_id AS emp_user_id, e.full_name, e.preferred_language
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            WHERE rf.id = %s FOR UPDATE OF rf
            """,
            (flag_id,),
        )
        rf = cur.fetchone()
        if not rf:
            raise LookupError("Red flag not found")
        if rf["status"] != "open":
            raise ValueError(f"Cannot unblock red flag in status '{rf['status']}'")
        if rf["emp_user_id"] == actor_id:
            raise PermissionError("Cannot unblock your own red flag")

        emp_id = rf["employee_id"]
        work_date = rf.get("work_date")

        if absence_treatment == "not_absent" and work_date is not None:
            if not punch_correction_id:
                raise ValueError("punch_correction_id is required when absence_treatment is 'not_absent'")
            cur.execute(
                """
                SELECT * FROM punch_corrections
                WHERE id = %s AND employee_id = %s AND work_date = %s AND status = 'approved'
                """,
                (punch_correction_id, emp_id, work_date),
            )
            if not cur.fetchone():
                raise ValueError("Linked approved punch_correction not found for this employee and date")

        cur.execute(
            """
            UPDATE employee_red_flags
            SET status = 'unblocked', unblocked_by = %s, unblocked_at = NOW(),
                unblock_reason = %s, unblock_category = %s, absence_treatment = %s
            WHERE id = %s
            RETURNING *
            """,
            (actor_id, clean_reason, category, absence_treatment, flag_id),
        )
        updated = cur.fetchone()

        post_lock_pay_item_id = None
        if work_date is not None and absence_treatment in ("converted_to_paid_leave", "not_absent"):
            cur.execute(
                "SELECT id, locked_by_payroll, locked_payroll_run_id FROM attendance_days WHERE employee_id = %s AND work_date = %s FOR UPDATE",
                (emp_id, work_date),
            )
            day = cur.fetchone()
            is_locked = bool(day and day.get("locked_by_payroll"))

            if absence_treatment == "converted_to_paid_leave":
                cur.execute(
                    """
                    SELECT id FROM leave_requests
                    WHERE employee_id = %s AND leave_date = %s AND status = 'approved' LIMIT 1
                    """,
                    (emp_id, work_date),
                )
                if not cur.fetchone():
                    cur.execute(
                        """
                        INSERT INTO leave_requests (
                            employee_id, leave_date, leave_type, reason, status,
                            approved_by, decided_at, notified_at, notified_via, entered_by, backdate_reason
                        )
                        VALUES (%s, %s, 'casual', %s, 'approved', %s, NOW(), NOW(), 'hr_manual', %s, %s)
                        """,
                        (emp_id, work_date, clean_reason[:500], actor_id, actor_id, clean_reason),
                    )
            if not is_locked:
                recompute_attendance_day(cur, emp_id, work_date)
            else:
                # Section 3.3.6: locked day produces a dual-controlled pay_items addition for the next run
                from app.approvals import create_approval_request
                from app.blueprints.payroll import _employee_base_bdt, _month_bounds

                ms, me = _month_bounds(work_date.strftime("%Y-%m"))
                base = _employee_base_bdt(cur, {"id": emp_id}, ms, me, as_of=me)[0]
                daily_amt = (base / Decimal("30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if daily_amt > Decimal("0.00"):
                    cur.execute(
                        """
                        INSERT INTO pay_items (
                            employee_id, source_type, bonus_or_deduction_kind, description,
                            amount, currency, fx_rate_to_bdt, amount_bdt, status, creator_id
                        )
                        VALUES (%s, 'salary', 'red_flag_adjustment', %s, %s, 'BDT', 1.0000, %s, 'pending', %s)
                        RETURNING id
                        """,
                        (emp_id, f"Red flag #{flag_id} post-lock adjustment ({work_date.isoformat()})", daily_amt, daily_amt, actor_id),
                    )
                    post_lock_pay_item_id = cur.fetchone()["id"]
                    create_approval_request(
                        entity_type="pay_item",
                        entity_id=post_lock_pay_item_id,
                        action_type="red_flag_post_lock_adjustment",
                        payload={"employee_id": emp_id, "red_flag_id": flag_id, "work_date": work_date.isoformat(), "amount_bdt": f"{daily_amt:.2f}"},
                        reason=clean_reason,
                        creator_id=actor_id,
                        cur=cur,
                    )

        released = _release_payout_holds_if_unblocked(cur, emp_id, actor_id, flag_id)
        if rf.get("emp_user_id"):
            lang = rf.get("preferred_language") or "en"
            wd_str = work_date.isoformat() if work_date else today_dhaka().isoformat()
            _push_notif(
                cur,
                rf["emp_user_id"],
                f"Red Flag Unblocked ({wd_str})",
                t("rf.unblocked_body", lang, date=wd_str, treatment=absence_treatment),
                link=f"/people/{emp_id}",
                severity="info",
            )
        log_audit(
            "red_flag_unblocked",
            "employee_red_flag",
            flag_id,
            old_data={"status": "open"},
            new_data={
                "status": "unblocked",
                "unblock_category": category,
                "absence_treatment": absence_treatment,
                "holds_released": released,
                "post_lock_pay_item_id": post_lock_pay_item_id,
            },
            actor_id=actor_id,
            cur=cur,
        )
        return {"flag": updated, "holds_released": released, "post_lock_pay_item_id": post_lock_pay_item_id}


def resolve_red_flag_on_activity(cur: Any, employee_id: int, work_date: date, has_presence: bool) -> None:
    """Record late_checkin_detected_at if employee checks in after an open flag was already opened."""
    if not has_presence:
        return
    cur.execute(
        """
        UPDATE employee_red_flags
        SET late_checkin_detected_at = COALESCE(late_checkin_detected_at, NOW())
        WHERE employee_id = %s AND work_date = %s AND flag_type = 'unnotified_absence'
          AND status = 'open' AND late_checkin_detected_at IS NULL
        RETURNING id
        """,
        (employee_id, work_date),
    )
    updated = cur.fetchone()
    if updated:
        cur.execute("SELECT full_name FROM employees WHERE id = %s", (employee_id,))
        emp = cur.fetchone()
        name = emp["full_name"] if emp else f"Employee #{employee_id}"
        _notify_hr_approvers(
            cur,
            f"Late Check-In on Open Flag: {name}",
            t("rf.late_checkin_hr_body", "en", name=name, date=work_date.isoformat()),
        )


def run_red_flag_reminders() -> dict[str, int]:
    """Send daily reminder at or after 10:30 Asia/Dhaka for open blocking red flags (idempotent once/day)."""
    today = today_dhaka()
    now_local = utc_now().astimezone(DHAKA_TZ)
    if now_local.hour < 10 or (now_local.hour == 10 and now_local.minute < 30):
        return {"reminded": 0}

    reminded = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT rf.id, rf.employee_id, rf.work_date, e.user_id, e.full_name, e.preferred_language
            FROM employee_red_flags rf
            JOIN employees e ON e.id = rf.employee_id
            WHERE rf.status = 'open' AND rf.blocks_salary = TRUE
              AND (rf.work_date IS NULL OR rf.work_date < %s)
              AND NOT EXISTS (
                  SELECT 1 FROM audit_log al
                  WHERE al.action = 'red_flag_reminder' AND al.entity_id = rf.id::TEXT
                    AND (al.created_at AT TIME ZONE 'Asia/Dhaka')::DATE = %s
              )
            """,
            (today, today),
        )
        rows = cur.fetchall()
        for r in rows:
            reminded += 1
            wd_s = r["work_date"].isoformat() if r.get("work_date") else today.isoformat()
            lang = r.get("preferred_language") or "en"
            if r.get("user_id"):
                _push_notif(
                    cur,
                    r["user_id"],
                    t("rf.reminder_title", lang, date=wd_s),
                    t("rf.reminder_body", lang, date=wd_s),
                    link=f"/people/{r['employee_id']}",
                )
            _notify_hr_approvers(
                cur,
                f"Open Red Flag Reminder: {r['full_name']}",
                f"Red flag #{r['id']} from {wd_s} remains open and blocks salary disbursement.",
            )
            log_audit("red_flag_reminder", "employee_red_flag", r["id"], new_data={"date": today.isoformat()}, cur=cur)
    return {"reminded": reminded}
