"""Idempotent showcase demo seeder for StoryZenic Digital ERP v2.0.

Populates rich, realistic StoryZenic agency data across every ERP v1 + v2 screen
(People, Attendance Channels/Exceptions/Red Flags, Payroll v2 Draft & Finalized History,
Work Management 5-View Deliverables/Subtasks/QC/Dependencies/Timers/Wiki, Goals & OKRs,
CRM v2 Organizations/People/Pipeline/Dedupe/Scoring, Outreach/Unibox, AI Command Center,
Automation v2, and Personal Inbox) without mutating baseline test fixture counts in seed.py.

Guardrails:
  - Refuses to run when FLASK_ENV / ENV is prod, production, staging, or stage.
  - Refuses non-local database hosts unless explicitly local dev.
  - Requires SEED_DEMO=1.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import os
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import create_app
from app.ai_center import get_ai_budget_status
from app.approvals import create_approval_request, request_fingerprint
from app.crm_service import create_organization, create_person, score_lead, update_organization
from app.crypto_vault import encrypt_sensitive_field
from app.db import db_cursor, init_pool
from app.goal_metrics import run_goal_rollups
from app.outreach_engine import (
    approve_draft,
    create_draft,
    process_inbound_message,
    upsert_mailbox,
)
from app.payroll_engine import create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run
from app.utils import today_dhaka, utc_now
from app.work_service import ensure_deliverable_checklist_for_round, start_timer
import seed as base_seed

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
UTC_TZ = ZoneInfo("UTC")


def assert_showcase_allowed(dsn: str) -> None:
    """Block showcase seeding in production/staging or against remote databases."""
    env = (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "development").strip().lower()
    if env in ("prod", "production", "staging", "stage"):
        raise RuntimeError(f"Refusing to run showcase demo seed in {env!r} environment")
    host = (urlparse(dsn).hostname or "").lower()
    if host and host not in ("localhost", "127.0.0.1", "::1", "postgres", "db", "storyzenic_db"):
        raise RuntimeError(f"Refusing to run showcase demo seed against non-local database host {host!r}")
    if os.environ.get("SEED_DEMO") != "1":
        raise RuntimeError("Set SEED_DEMO=1 to run the showcase demo seeder")


def _sha256_hex(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _recent_working_days(holidays: set[date], end_inclusive: date, count: int) -> list[date]:
    days: list[date] = []
    cur_d = end_inclusive
    while len(days) < count:
        if cur_d.weekday() != 4 and cur_d not in holidays:
            days.append(cur_d)
        cur_d -= timedelta(days=1)
    days.reverse()
    return days


def _recent_fridays(end_inclusive: date, count: int) -> list[date]:
    days: list[date] = []
    cur_d = end_inclusive
    while len(days) < count:
        if cur_d.weekday() == 4:
            days.append(cur_d)
        cur_d -= timedelta(days=1)
    days.reverse()
    return days


def _load_actors(cur: Any) -> tuple[dict[str, int], dict[str, int]]:
    cur.execute("SELECT id, email FROM users")
    user_ids = {r["email"]: int(r["id"]) for r in cur.fetchall()}
    cur.execute(
        """
        SELECT e.id, u.email
        FROM employees e
        JOIN users u ON u.id = e.user_id
        """
    )
    emp_ids = {r["email"]: int(r["id"]) for r in cur.fetchall()}
    return user_ids, emp_ids


def _ensure_hr_policy_and_settings(cur: Any, user_ids: dict[str, int]) -> int:
    """Ensure active HR policy has concrete Friday lunch amount and showcase feature toggles are on."""
    policy_payload = {
        "schema": 1,
        "office": {"start": "10:00", "end": "19:00", "weekly_holiday": "Friday", "timezone": "Asia/Dhaka"},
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
            "lunch_amount_bdt": 350,
            "lunch_reimbursement_cap_bdt": 500,
            "excess_minutes_to_overtime": True,
            "holiday_treatment": "same_as_friday",
        },
        "salary": {"daily_rate_divisor_mode": "fixed_30", "daily_rate_divisor_custom": None, "basic_percent": 60},
        "reconcile": {
            "mode": "primary_with_door_guard",
            "door_guard_minutes": 20,
            "skew_tolerance_minutes": 10,
            "require_corroboration_on_office_days": False,
        },
    }
    eff = date(2025, 1, 1)
    cur.execute("SELECT id FROM hr_policy_versions WHERE effective_from = %s", (eff,))
    row = cur.fetchone()
    if row:
        policy_id = int(row["id"])
    else:
        cur.execute(
            """
            INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256, created_by, approved_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                eff,
                Jsonb(policy_payload),
                _sha256_hex(policy_payload),
                user_ids["accounts@storyzenic.com"],
                user_ids["owner@storyzenic.com"],
            ),
        )
        policy_id = int(cur.fetchone()["id"])

    cur.execute(
        """
        UPDATE module_settings SET value_json = %s::jsonb WHERE module_key = 'production' AND setting_key = 'wip_limits'
        """,
        (json.dumps({"rough_cut": 4, "internal_qc": 3, "client_review": 4}),),
    )
    return policy_id


def _seed_people_and_profiles(cur: Any, user_ids: dict[str, int], emp_ids: dict[str, int]) -> None:
    """Enrich department reporting lines, skills, payout methods, and salary profiles."""
    cur.execute("SELECT id, name FROM departments")
    dept_map = {r["name"]: int(r["id"]) for r in cur.fetchall()}

    reporting = [
        ("owner@storyzenic.com", None, "Executive", "Dhaka HQ — Banani Studio", "Founder & Creative Director overseeing creator retainers, growth strategy, and final quality standards."),
        ("accounts@storyzenic.com", "owner@storyzenic.com", "Finance", "Dhaka HQ — Banani Studio", "Finance & HR Lead managing monthly payroll verification, VAT/TDS compliance, and multi-currency AR."),
        ("pm@storyzenic.com", "owner@storyzenic.com", "Production", "Dhaka HQ — Banani Studio", "Head of Post-Production coordinating documentary editors, 3-pass QC, and client SLAs."),
        ("editor@storyzenic.com", "pm@storyzenic.com", "Production", "Hybrid — Dhaka HQ", "Senior Documentary Editor specializing in retention hooks, pacing, and motion callouts."),
        ("editor2@storyzenic.com", "pm@storyzenic.com", "Production", "Remote — Chattogram", "Short-form & Thumbnail Specialist producing 9:16 vertical cuts and high-CTR title hooks."),
        ("bd@storyzenic.com", "owner@storyzenic.com", "Growth", "Dhaka HQ — Banani Studio", "Growth & Partnerships Lead running creator outbound, discovery calls, and retainer renewals."),
    ]
    for email, mgr_email, dept_name, loc, bio in reporting:
        eid = emp_ids[email]
        mgr_id = emp_ids[mgr_email] if mgr_email else None
        did = dept_map.get(dept_name)
        cur.execute(
            """
            UPDATE employees
            SET manager_employee_id = COALESCE(manager_employee_id, %s),
                department_id = COALESCE(department_id, %s),
                workstation_label = CASE WHEN workstation_label = '' THEN %s ELSE workstation_label END,
                bio = CASE WHEN bio = '' THEN %s ELSE bio END,
                start_date = LEAST(start_date, DATE '2026-01-01')
            WHERE id = %s
            """,
            (mgr_id, did, loc, bio, eid),
        )

    dept_heads = {
        "Executive": emp_ids["owner@storyzenic.com"],
        "Finance": emp_ids["accounts@storyzenic.com"],
        "Production": emp_ids["pm@storyzenic.com"],
        "Growth": emp_ids["bd@storyzenic.com"],
    }
    for dname, head_eid in dept_heads.items():
        if dname in dept_map:
            cur.execute(
                "UPDATE departments SET head_employee_id = COALESCE(head_employee_id, %s) WHERE id = %s",
                (head_eid, dept_map[dname]),
            )

    cur.execute("SELECT id, name FROM skills")
    skill_map = {r["name"]: int(r["id"]) for r in cur.fetchall()}
    skills_seed = [
        ("editor@storyzenic.com", "DaVinci Resolve", 5),
        ("editor@storyzenic.com", "Retention editing", 5),
        ("editor@storyzenic.com", "Adobe After Effects", 4),
        ("editor@storyzenic.com", "Color grading", 4),
        ("editor2@storyzenic.com", "Adobe Premiere Pro", 5),
        ("editor2@storyzenic.com", "Thumbnail design", 5),
        ("editor2@storyzenic.com", "Motion graphics", 4),
        ("pm@storyzenic.com", "Sound design", 4),
        ("pm@storyzenic.com", "Scriptwriting", 4),
        ("bd@storyzenic.com", "English", 5),
        ("accounts@storyzenic.com", "Bangla", 5),
    ]
    owner_uid = user_ids["owner@storyzenic.com"]
    for email, sname, level in skills_seed:
        sid = skill_map.get(sname)
        if sid:
            cur.execute(
                """
                INSERT INTO employee_skills (employee_id, skill_id, level, endorsed_by)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (employee_id, skill_id) DO NOTHING
                """,
                (emp_ids[email], sid, level, owner_uid),
            )

    payout_seed = [
        ("owner@storyzenic.com", "bank", "Hasan Rizvee", "BRAC Bank PLC", "1501204498001001", "1001", "060261724", True),
        ("accounts@storyzenic.com", "bank", "Nadia Rahman", "City Bank PLC", "2103409182004221", "4221", "225272683", True),
        ("pm@storyzenic.com", "bank", "Tariq Ahmed", "Eastern Bank PLC", "1041070081129", "8129", "095261722", True),
        ("editor@storyzenic.com", "bkash", "Rafiqul Islam", "bKash Personal", "01711004422", "4422", "", True),
        ("editor2@storyzenic.com", "nagad", "Sadia Karim", "Nagad Wallet", "01819005533", "5533", "", True),
        ("bd@storyzenic.com", "bank", "Farhan Chowdhury", "Dutch-Bangla Bank", "1101580093341", "3341", "090273884", True),
    ]
    for email, method, acc_name, provider, raw_num, last4, raw_route, primary in payout_seed:
        eid = emp_ids[email]
        cur.execute(
            "SELECT id FROM employee_payout_methods WHERE employee_id = %s AND status = 'active' LIMIT 1",
            (eid,),
        )
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO employee_payout_methods (
                    employee_id, method, account_name, provider_name,
                    account_number_encrypted, account_last4, routing_number_encrypted,
                    is_primary, status, created_by, approved_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
                """,
                (
                    eid,
                    method,
                    acc_name,
                    provider,
                    encrypt_sensitive_field(raw_num),
                    last4,
                    encrypt_sensitive_field(raw_route) if raw_route else "",
                    primary,
                    user_ids["accounts@storyzenic.com"],
                    user_ids["owner@storyzenic.com"],
                ),
            )

    sadia_eid = emp_ids["editor2@storyzenic.com"]
    cur.execute(
        "SELECT id FROM employee_payout_methods WHERE employee_id = %s AND method = 'bkash' AND status = 'pending'",
        (sadia_eid,),
    )
    if not cur.fetchone():
        cur.execute(
            """
            INSERT INTO employee_payout_methods (
                employee_id, method, account_name, provider_name,
                account_number_encrypted, account_last4, routing_number_encrypted,
                is_primary, status, created_by
            ) VALUES (%s, 'bkash', 'Sadia Karim', 'bKash Personal', %s, '7890', '', FALSE, 'pending', %s)
            RETURNING id
            """,
            (sadia_eid, encrypt_sensitive_field("01799007890"), user_ids["accounts@storyzenic.com"]),
        )
        epm_id = int(cur.fetchone()["id"])
        create_approval_request(
            "employee_payout_method",
            epm_id,
            "payout_method_change",
            {"method": "bkash", "account_last4": "7890", "employee_name": "Sadia Karim"},
            "Add secondary bKash payout wallet for Sadia Karim",
            user_ids["accounts@storyzenic.com"],
            cur=cur,
            fingerprint=request_fingerprint("showcase", "epm", epm_id),
        )

    extra_profiles = [
        ("owner@storyzenic.com", "fixed", Decimal("120000.00"), True),
        ("accounts@storyzenic.com", "fixed", Decimal("52000.00"), True),
        ("bd@storyzenic.com", "fixed", Decimal("45000.00"), True),
    ]
    for email, ptype, base_amt, aff in extra_profiles:
        eid = emp_ids[email]
        cur.execute("SELECT id FROM pay_profiles WHERE employee_id = %s AND status = 'active' LIMIT 1", (eid,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO pay_profiles (
                    employee_id, pay_type, base_amount, currency, attendance_affects_pay,
                    per_project_basis, per_project_rate, earning_trigger, effective_from,
                    status, created_by, approved_by
                ) VALUES (%s, %s, %s, 'BDT', %s, NULL, 0.00, 'final_delivery', '2026-01-01', 'active', %s, %s)
                """,
                (eid, ptype, base_amt, aff, user_ids["accounts@storyzenic.com"], user_ids["owner@storyzenic.com"]),
            )


def _seed_clients_projects_and_deliverables_sql(
    cur: Any,
    user_ids: dict[str, int],
    emp_ids: dict[str, int],
) -> tuple[list[int], list[int]]:
    """Insert core showcase clients, contracts, projects, deliverables & stage history via plain SQL."""
    today = today_dhaka()

    extra_clients = [
        ("Apex SaaS Studios", "active", "Elena Vance", "elena@apexsaas.example", "+1-415-555-0148", "Head of Content", "CTR-AX-2026-02", "Apex SaaS Launch & Shorts Retainer", Decimal("2400.00"), 8, "Launch Film & Shorts — Apex SaaS"),
        ("Veloce Fitness", "active", "Jonas Lind", "jonas@velocefit.example", "+46-70-555-0192", "Founder", "CTR-VF-2026-03", "Veloce YouTube & Reels Retainer", Decimal("1950.00"), 6, "Creator Documentary Sprint — Veloce"),
    ]
    project_ids: list[int] = []
    cur.execute("SELECT id FROM projects ORDER BY id")
    project_ids.extend(int(r["id"]) for r in cur.fetchall())

    for cname, status_txt, c_person, c_email, c_phone, c_role, ccode, ctitle, mfee, mdeliv, ptitle in extra_clients:
        cur.execute("SELECT id FROM clients WHERE company_name = %s LIMIT 1", (cname,))
        crow = cur.fetchone()
        if not crow:
            cur.execute(
                """
                INSERT INTO clients (company_name, primary_contact_name, primary_email, primary_phone, status, billing_currency)
                VALUES (%s, %s, %s, %s, %s, 'USD') RETURNING id
                """,
                (cname, c_person, c_email, c_phone, status_txt),
            )
            cid = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO contacts (client_id, full_name, email, phone, role_title, is_primary) VALUES (%s, %s, %s, %s, %s, TRUE)",
                (cid, c_person, c_email, c_phone, c_role),
            )
        else:
            cid = int(crow["id"])

        cur.execute("SELECT id FROM contracts WHERE contract_code = %s LIMIT 1", (ccode,))
        ctrow = cur.fetchone()
        if not ctrow:
            cur.execute(
                "INSERT INTO contracts (client_id, contract_code, title, current_version, status) VALUES (%s, %s, %s, 1, 'active') RETURNING id",
                (cid, ccode, ctitle),
            )
            ctid = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO contract_versions (
                    contract_id, version_number, billing_type, monthly_fee, currency,
                    monthly_deliverables, included_revisions, extra_revision_fee,
                    sla_turnaround_hours, rollover_rule, retainer_credits_remaining,
                    start_date, terms_notes, created_by
                ) VALUES (%s, 1, 'retainer', %s, 'USD', %s, 2, 125.00, 48, 'cap_2', %s, %s, 'Monthly retainer with 48h SLA & 2 revision rounds', %s)
                """,
                (ctid, mfee, mdeliv, mdeliv, today - timedelta(days=20), user_ids["owner@storyzenic.com"]),
            )
        else:
            ctid = int(ctrow["id"])

        cur.execute("SELECT id FROM projects WHERE title = %s LIMIT 1", (ptitle,))
        prow = cur.fetchone()
        if not prow:
            cur.execute(
                """
                INSERT INTO projects (client_id, contract_id, title, project_type, status, budget_amount, currency, payout_ceiling_percent, pm_id, drive_folder_url)
                VALUES (%s, %s, %s, 'YouTube Long-Form', 'active', %s, 'USD', 35.00, %s, 'https://drive.google.com/drive/folders/storyzenic-showcase')
                RETURNING id
                """,
                (cid, ctid, ptitle, mfee, user_ids["pm@storyzenic.com"]),
            )
            pid = int(cur.fetchone()["id"])
            project_ids.append(pid)
        else:
            pid = int(prow["id"])
            if pid not in project_ids:
                project_ids.append(pid)

    cur.execute("SELECT id FROM checklist_templates WHERE name = 'YouTube long-form 3-pass QC' LIMIT 1")
    ct_row = cur.fetchone()
    qc_tpl_id = int(ct_row["id"]) if ct_row else None

    cur.execute("SELECT client_id, id FROM projects ORDER BY id LIMIT 3")
    proj_rows = cur.fetchall()
    primary_proj_id = int(proj_rows[0]["id"])
    primary_client_id = int(proj_rows[0]["client_id"])
    second_proj_id = int(proj_rows[1]["id"]) if len(proj_rows) > 1 else primary_proj_id
    second_client_id = int(proj_rows[1]["client_id"]) if len(proj_rows) > 1 else primary_client_id
    third_proj_id = int(proj_rows[2]["id"]) if len(proj_rows) > 2 else primary_proj_id
    third_client_id = int(proj_rows[2]["client_id"]) if len(proj_rows) > 2 else primary_client_id

    showcase_deliverables = [
        (third_proj_id, third_client_id, "VF04: How Zone-2 Cardio Rebuilds Mitochondria", "YouTube Video", "footage_received", emp_ids["editor@storyzenic.com"], Decimal("12.0"), Decimal("16.0"), 1, today - timedelta(days=1), today + timedelta(days=4), "on_track", 0),
        (second_proj_id, second_client_id, "AX02: Founder Launch Keynote Breakdown", "YouTube Video", "sound_color", emp_ids["editor@storyzenic.com"], Decimal("14.0"), Decimal("15.0"), 2, today - timedelta(days=2), today + timedelta(days=2), "on_track", 0),
        (second_proj_id, second_client_id, "AX03: 5x Product Hook Shorts Pack", "Short Form Pack", "internal_qc", emp_ids["editor2@storyzenic.com"], Decimal("9.0"), Decimal("4.5"), 2, today - timedelta(days=3), today + timedelta(days=1), "at_risk", 0),
        (primary_proj_id, primary_client_id, "EP13: Inside Sovereign Wealth Funds", "YouTube Video", "revisions", emp_ids["editor@storyzenic.com"], Decimal("16.0"), Decimal("21.0"), 1, today - timedelta(days=5), today + timedelta(days=1), "at_risk", 2),
        (primary_proj_id, primary_client_id, "EP12: Dollar Liquidity Cycles Explained", "YouTube Video", "final_delivery", emp_ids["editor@storyzenic.com"], Decimal("15.0"), Decimal("19.5"), 3, today - timedelta(days=12), today - timedelta(days=6), "delivered", 1),
        (third_proj_id, third_client_id, "VF03: Nordic Marathon Fueling Documentary", "YouTube Video", "final_delivery", emp_ids["editor2@storyzenic.com"], Decimal("11.0"), Decimal("14.0"), 3, today - timedelta(days=18), today - timedelta(days=9), "delivered", 1),
    ]
    deliverable_ids: list[int] = []
    cur.execute("SELECT id FROM deliverables ORDER BY id")
    deliverable_ids.extend(int(r["id"]) for r in cur.fetchall())

    for pid, cid, title, dtype, stage, ed_id, est_h, fin_m, prio, st_d, due_d, sla_st, rev_cnt in showcase_deliverables:
        cur.execute("SELECT id FROM deliverables WHERE title = %s LIMIT 1", (title,))
        drow = cur.fetchone()
        if not drow:
            due_utc = datetime.combine(due_d, time(18, 0), tzinfo=DHAKA_TZ).astimezone(UTC_TZ)
            rec_utc = datetime.combine(st_d, time(10, 0), tzinfo=UTC_TZ)
            delivered_utc = due_utc - timedelta(hours=3) if stage == "final_delivery" else None
            cur.execute(
                """
                INSERT INTO deliverables (
                    project_id, client_id, title, deliverable_type, stage, assigned_editor_id,
                    estimated_hours, finished_minutes, sla_hours, footage_received_at, due_at,
                    delivered_at, client_approved_at, sla_status, revision_count, included_revisions_snapshot,
                    brief_notes, priority, start_on, checklist_template_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 48, %s, %s, %s, %s, %s, %s, 2, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    pid,
                    cid,
                    title,
                    dtype,
                    stage,
                    ed_id,
                    est_h,
                    fin_m,
                    rec_utc,
                    due_utc,
                    delivered_utc,
                    delivered_utc,
                    sla_st,
                    rev_cnt,
                    "StoryZenic Light Cut retention blueprint + brand LUT + licensed SFX.",
                    prio,
                    st_d,
                    qc_tpl_id,
                ),
            )
            did = int(cur.fetchone()["id"])
            deliverable_ids.append(did)
        else:
            did = int(drow["id"])
            cur.execute(
                "UPDATE deliverables SET start_on = COALESCE(start_on, %s), priority = COALESCE(priority, %s), checklist_template_id = COALESCE(checklist_template_id, %s) WHERE id = %s",
                (st_d, prio, qc_tpl_id, did),
            )
            if did not in deliverable_ids:
                deliverable_ids.append(did)

    cur.execute("SELECT COUNT(*) AS c FROM deliverable_stages")
    if cur.fetchone()["c"] < 4:
        for did in deliverable_ids[:6]:
            cur.execute("SELECT stage FROM deliverables WHERE id = %s", (did,))
            st_now = cur.fetchone()["stage"]
            cur.execute(
                """
                INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, changed_by, note, created_at)
                VALUES
                    (%s, NULL, 'footage_received', %s, 'Raw footage ingested from Google Drive', NOW() - INTERVAL '3 days'),
                    (%s, 'footage_received', %s, %s, 'Moved into active edit sprint', NOW() - INTERVAL '1 day')
                """,
                (did, user_ids["pm@storyzenic.com"], did, st_now, user_ids["pm@storyzenic.com"]),
            )

    return project_ids, deliverable_ids


def _seed_work_service_items(user_ids: dict[str, int], emp_ids: dict[str, int], project_ids: list[int], deliverable_ids: list[int]) -> None:
    """Populate milestones, internal tasks, QC checklists, subtasks, dependencies, timers & saved views."""
    today = today_dhaka()
    pm_uid = user_ids["pm@storyzenic.com"]
    primary_proj_id = project_ids[0]
    second_proj_id = project_ids[1] if len(project_ids) > 1 else primary_proj_id

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM deliverables WHERE stage = 'internal_qc' ORDER BY id LIMIT 1")
        qrow = cur.fetchone()
        cur.execute("SELECT id FROM checklist_templates WHERE name = 'YouTube long-form 3-pass QC' LIMIT 1")
        trow = cur.fetchone()
        if qrow and trow:
            qdid = int(qrow["id"])
            items = ensure_deliverable_checklist_for_round(cur, qdid, 0, int(trow["id"]))
            for it in items[:4]:
                if not it.get("checked_at"):
                    cur.execute(
                        "UPDATE deliverable_checklist_items SET checked_by = %s, checked_at = NOW() WHERE id = %s",
                        (pm_uid, it["id"]),
                    )

        cur.execute("SELECT id, title FROM milestones ORDER BY id")
        existing_ms = {r["title"]: int(r["id"]) for r in cur.fetchall()}
        ms_ids = list(existing_ms.values())
        for pid, title, due_on in [
            (primary_proj_id, "Q4 Flagship Batch Sign-off", today + timedelta(days=5)),
            (second_proj_id, "Apex SaaS Launch Premiere", today + timedelta(days=6)),
        ]:
            if title not in existing_ms:
                cur.execute(
                    """
                    INSERT INTO milestones (project_id, title, due_on, status, created_by)
                    VALUES (%s, %s, %s, 'open', %s)
                    RETURNING id
                    """,
                    (pid, title, due_on, pm_uid),
                )
                ms_ids.append(int(cur.fetchone()["id"]))

        cur.execute("SELECT id, title FROM internal_tasks ORDER BY id")
        existing_it = {r["title"]: int(r["id"]) for r in cur.fetchall()}
        it_ids = list(existing_it.values())
        for pid, mid, title, st, prio, aeid, son, don, est_m in [
            (primary_proj_id, ms_ids[0] if ms_ids else None, "Update Frame.io LUT Preset Library", "in_progress", 2, emp_ids["editor@storyzenic.com"], today - timedelta(days=1), today + timedelta(days=2), 90),
            (second_proj_id, ms_ids[-1] if ms_ids else None, "Audit Sound FX Licensing Log", "todo", 3, emp_ids["editor2@storyzenic.com"], today, today + timedelta(days=3), 60),
            (primary_proj_id, ms_ids[0] if ms_ids else None, "QA Client Style Memory Brief", "done", 2, emp_ids["pm@storyzenic.com"], today - timedelta(days=3), today - timedelta(days=1), 45),
        ]:
            if title not in existing_it:
                completed_at = utc_now() - timedelta(days=1) if st == "done" else None
                cur.execute(
                    """
                    INSERT INTO internal_tasks (
                        project_id, milestone_id, title, description_md, status, priority,
                        assignee_employee_id, start_on, due_on, estimate_minutes, created_by, completed_at
                    ) VALUES (%s, %s, %s, 'Standard agency operational workflow item.', %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (pid, mid, title, st, prio, aeid, son, don, est_m, pm_uid, completed_at),
                )
                it_ids.append(int(cur.fetchone()["id"]))

        if deliverable_ids:
            target_did = deliverable_ids[0]
            cur.execute("SELECT COUNT(*) AS c FROM deliverable_subtasks WHERE deliverable_id = %s", (target_did,))
            if int(cur.fetchone()["c"]) == 0:
                cur.execute(
                    """
                    INSERT INTO deliverable_subtasks (deliverable_id, title, status, assignee_employee_id, sort_order, created_by, completed_at)
                    VALUES
                        (%s, 'A-roll narrative assembly & B-roll selects', 'in_progress', %s, 10, %s, NULL),
                        (%s, 'Motion graphics 3D charts & lower thirds', 'done', %s, 20, %s, NOW()),
                        (%s, 'Master loudness (-14 LUFS) & QC export', 'todo', %s, 30, %s, NULL)
                    """,
                    (
                        target_did, emp_ids["editor@storyzenic.com"], pm_uid,
                        target_did, emp_ids["editor@storyzenic.com"], pm_uid,
                        target_did, emp_ids["pm@storyzenic.com"], pm_uid,
                    ),
                )

        if len(deliverable_ids) >= 3:
            cur.execute("SELECT COUNT(*) AS c FROM task_dependencies")
            if int(cur.fetchone()["c"]) == 0:
                cur.execute(
                    """
                    INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days, created_by)
                    VALUES ('deliverable', %s, 'deliverable', %s, 1, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (deliverable_ids[1], deliverable_ids[2], pm_uid),
                )

        cur.execute("SELECT COUNT(*) AS c FROM time_entries")
        if cur.fetchone()["c"] == 0 and deliverable_ids:
            now_u = utc_now()
            for aeid, did, iid, st_at, en_at, note_txt, bill in [
                (emp_ids["editor@storyzenic.com"], deliverable_ids[0], None, now_u - timedelta(days=2, hours=4), now_u - timedelta(days=2, hours=1), "Story cut & retention pacing pass", True),
                (emp_ids["editor2@storyzenic.com"], deliverable_ids[1], None, now_u - timedelta(days=1, hours=3), now_u - timedelta(days=1, hours=1), "Vertical hook variations & dynamic captions", True),
                (emp_ids["pm@storyzenic.com"], None, it_ids[0] if it_ids else None, now_u - timedelta(days=1, hours=5), now_u - timedelta(days=1, hours=4), "Client brief & Frame.io review notes", False),
            ]:
                cur.execute(
                    """
                    INSERT INTO time_entries (employee_id, deliverable_id, internal_task_id, started_at, ended_at, source, is_billable, note, created_by)
                    VALUES (%s, %s, %s, %s, %s, 'timer', %s, %s, %s)
                    """,
                    (aeid, did, iid, st_at, en_at, bill, note_txt, pm_uid),
                )

        cur.execute("SELECT COUNT(*) AS c FROM saved_views")
        if cur.fetchone()["c"] == 0:
            cur.execute(
                """
                INSERT INTO saved_views (module_key, view_type, name, owner_user_id, visibility, config_json, is_default_for_owner)
                VALUES
                    ('production', 'board', 'Executive At-Risk & QC Board', %s, 'everyone', '{"sla": "at_risk", "groupBy": "stage"}'::jsonb, TRUE),
                    ('production', 'list', 'All Retainer Deliverables', %s, 'everyone', '{"sort": "due_at", "dir": "asc"}'::jsonb, TRUE)
                """,
                (user_ids["owner@storyzenic.com"], user_ids["owner@storyzenic.com"]),
            )

    with db_cursor(commit=False) as cur:
        cur.execute(
            "SELECT id FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'",
            (emp_ids["editor@storyzenic.com"],),
        )
        running = cur.fetchone()
    if not running and deliverable_ids:
        start_timer(emp_ids["editor@storyzenic.com"], user_ids["editor@storyzenic.com"], deliverable_id=deliverable_ids[1], note="Color grade & sound mix final pass")


def _seed_goals_okrs(cur: Any, user_ids: dict[str, int]) -> None:
    """Seed active Goal Period, Company Parent Objective, Child Objectives, Key Results & Check-ins."""
    today = today_dhaka()
    q_label = f"Q{((today.month - 1) // 3) + 1} {today.year}"
    q_start = date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
    q_end_month = q_start.month + 2
    q_end = (date(today.year, q_end_month + 1, 1) - timedelta(days=1)) if q_end_month < 12 else date(today.year, 12, 31)

    cur.execute("SELECT id FROM goal_periods WHERE status = 'active' ORDER BY id DESC LIMIT 1")
    gp = cur.fetchone()
    if gp:
        period_id = int(gp["id"])
    else:
        cur.execute(
            "INSERT INTO goal_periods (label, starts_on, ends_on, status) VALUES (%s, %s, %s, 'active') RETURNING id",
            (q_label, q_start, q_end),
        )
        period_id = int(cur.fetchone()["id"])

    cur.execute("SELECT id, title FROM goals ORDER BY id")
    existing_goals = {r["title"]: int(r["id"]) for r in cur.fetchall()}

    parent_title = f"Scale StoryZenic Retainer Engine ({q_label})"
    if parent_title not in existing_goals:
        cur.execute(
            """
            INSERT INTO goals (period_id, parent_goal_id, category, title, owner_user_id, visibility, status, created_by)
            VALUES (%s, NULL, 'operations', %s, %s, 'company', 'active', %s)
            RETURNING id
            """,
            (period_id, parent_title, user_ids["owner@storyzenic.com"], user_ids["owner@storyzenic.com"]),
        )
        parent_id = int(cur.fetchone()["id"])
    else:
        parent_id = existing_goals[parent_title]

    cur.execute("SELECT id, name FROM departments")
    dept_map = {r["name"]: int(r["id"]) for r in cur.fetchall()}

    children = [
        ("sales", "Grow Recurring Creator Retainer MRR & Pipeline", user_ids["bd@storyzenic.com"], dept_map.get("Growth"), [
            ("Active Retainer MRR (USD)", "sales.mrr_usd", "usd", "increase", Decimal("3200"), Decimal("15000"), Decimal("1.5")),
            ("Open Weighted Pipeline (USD)", "sales.pipeline_value_usd", "usd", "increase", Decimal("2000"), Decimal("25000"), Decimal("1.0")),
            ("Outbound Reply Rate (%)", "sales.outreach_reply_rate", "percent", "increase", Decimal("0"), Decimal("25"), Decimal("1.0")),
        ]),
        ("department", "Deliver >= 95% On-Time SLA Across All Channels", user_ids["pm@storyzenic.com"], dept_map.get("Production"), [
            ("Videos Delivered in Period", "ops.videos_delivered", "count", "increase", Decimal("0"), Decimal("16"), Decimal("1.0")),
            ("On-Time SLA Delivery (%)", "ops.sla_on_time_pct", "percent", "increase", Decimal("80"), Decimal("95"), Decimal("1.5")),
            ("Average Revision Rounds <= 1.5", "ops.revision_rounds_avg", "count", "decrease", Decimal("2.5"), Decimal("1.2"), Decimal("1.0")),
        ]),
        ("people", "Zero Unresolved Attendance Escalations & Payroll Holds", user_ids["accounts@storyzenic.com"], dept_map.get("Finance"), [
            ("On-Time Payroll Finalizations (by 7th Working Day)", "manual", "count", "increase", Decimal("0"), Decimal("3"), Decimal("1.0")),
        ]),
    ]

    for cat, gtitle, owner_uid, did, krs in children:
        if gtitle not in existing_goals:
            cur.execute(
                """
                INSERT INTO goals (period_id, parent_goal_id, category, title, owner_user_id, department_id, visibility, status, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, 'company', 'active', %s)
                RETURNING id
                """,
                (period_id, parent_id, cat, gtitle, owner_uid, did, user_ids["owner@storyzenic.com"]),
            )
            gid = int(cur.fetchone()["id"])
            for kr_title, mkey, unit, direction, base_v, target_v, weight in krs:
                cur.execute(
                    """
                    INSERT INTO goal_key_results (goal_id, title, metric_key, metric_params, unit, direction, baseline_value, target_value, weight)
                    VALUES (%s, %s, %s, '{}'::jsonb, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (gid, kr_title, mkey, unit, direction, base_v, target_v, weight),
                )
                kr_id = int(cur.fetchone()["id"])
                if mkey == "manual":
                    cur.execute(
                        """
                        INSERT INTO goal_checkins (key_result_id, value, source, note, confidence, created_by)
                        VALUES (%s, 2.0, 'manual', 'Last 2 cycles closed well before statutory deadline.', 9, %s)
                        """,
                        (kr_id, user_ids["accounts@storyzenic.com"]),
                    )
                    cur.execute(
                        "UPDATE goal_key_results SET current_value = 2.0, current_computed_at = NOW() WHERE id = %s",
                        (kr_id,),
                    )


def _seed_attendance_hr_and_payroll(
    cur: Any,
    user_ids: dict[str, int],
    emp_ids: dict[str, int],
    policy_id: int,
    holidays: set[date],
    deliverable_ids: list[int],
) -> None:
    """Seed multi-channel attendance, late streaks, overtime, Friday awards, red flags, and Payroll v2 draft + finalized history."""
    today = today_dhaka()
    curr_month_start = today.replace(day=1)
    prev_month_end = curr_month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    prev_month_key = prev_month_start.strftime("%Y-%m")
    curr_month_key = curr_month_start.strftime("%Y-%m")

    cur.execute(
        """
        UPDATE attendance_channels
        SET is_enabled = TRUE,
            health_status = 'healthy',
            last_event_at = NOW(),
            last_health_at = NOW(),
            config_json = jsonb_set(config_json, '{team_id}', '"T07STORYZENIC"'::jsonb)
        WHERE channel_key = 'slack'
        """
    )
    cur.execute(
        "UPDATE attendance_channels SET is_enabled = TRUE, health_status = 'healthy', last_health_at = NOW() WHERE channel_key IN ('web', 'zk_k40')"
    )
    cur.execute("SELECT id, channel_key FROM attendance_channels")
    ch_map = {r["channel_key"]: int(r["id"]) for r in cur.fetchall()}

    slack_subjects = {
        "owner@storyzenic.com": "U07SZOWNER",
        "accounts@storyzenic.com": "U07SZACCTS",
        "pm@storyzenic.com": "U07SZPM003",
        "editor@storyzenic.com": "U07SZED004",
        "editor2@storyzenic.com": "U07SZED005",
        "bd@storyzenic.com": "U07SZBD006",
    }
    for email, subj in slack_subjects.items():
        eid = emp_ids[email]
        cur.execute(
            """
            INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, external_tenant, valid_from, verification_method, verified_by, is_active)
            VALUES (%s, %s, %s, 'T07STORYZENIC', '2026-01-01', 'admin_link', %s, TRUE)
            ON CONFLICT DO NOTHING
            """,
            (ch_map["slack"], eid, subj, user_ids["owner@storyzenic.com"]),
        )

    def upsert_att_day(
        eid: int,
        wday: date,
        status: str,
        in_h: int | None,
        in_m: int,
        out_h: int | None,
        out_m: int,
        late_min: int = 0,
        worked_min: int = 540,
        post_shift_min: int = 0,
        off_day_kind: str | None = None,
        channel_key: str = "slack",
        locked: bool = False,
        slack_subj: str | None = None,
    ) -> int:
        first_in = datetime.combine(wday, time(in_h, in_m), tzinfo=DHAKA_TZ).astimezone(UTC_TZ) if in_h is not None else None
        last_out = datetime.combine(wday, time(out_h, out_m), tzinfo=DHAKA_TZ).astimezone(UTC_TZ) if out_h is not None else None

        if slack_subj and first_in is not None:
            ev_id = f"slack-showcase-{eid}-{wday.isoformat()}-in"
            cur.execute(
                """
                INSERT INTO attendance_raw_events (channel_id, external_event_id, external_subject, external_tenant, event_kind, occurred_at_utc, clock_source, raw_text, payload_sha256)
                VALUES (%s, %s, %s, 'T07STORYZENIC', 'check_in', %s, 'provider', 'in - starting sprint', %s)
                ON CONFLICT (channel_id, external_event_id) DO NOTHING
                """,
                (ch_map["slack"], ev_id, slack_subj, first_in, _sha256_hex({"ev": ev_id})),
            )
        if slack_subj and last_out is not None:
            ev_id_out = f"slack-showcase-{eid}-{wday.isoformat()}-out"
            cur.execute(
                """
                INSERT INTO attendance_raw_events (channel_id, external_event_id, external_subject, external_tenant, event_kind, occurred_at_utc, clock_source, raw_text, payload_sha256)
                VALUES (%s, %s, %s, 'T07STORYZENIC', 'check_out', %s, 'provider', 'out - wrapped edits', %s)
                ON CONFLICT (channel_id, external_event_id) DO NOTHING
                """,
                (ch_map["slack"], ev_id_out, slack_subj, last_out, _sha256_hex({"ev": ev_id_out})),
            )

        cur.execute("SELECT id FROM attendance_days WHERE employee_id = %s AND work_date = %s", (eid, wday))
        existing_ad = cur.fetchone()
        if existing_ad:
            return int(existing_ad["id"])
        cur.execute(
            """
            INSERT INTO attendance_days (
                employee_id, work_date, first_in_utc, last_out_utc, worked_minutes, ot_minutes,
                late_minutes, status, source, locked_by_payroll, expected_working_day,
                in_channel_key, out_channel_key, verification_state, conflict_flags,
                post_shift_minutes, off_day_kind, policy_version_id, reconciled_at, inputs_sha256
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, 'verified', '{}'::text[],
                %s, %s, %s, NOW(), %s
            )
            RETURNING id
            """,
            (
                eid,
                wday,
                first_in,
                last_out,
                worked_min,
                post_shift_min,
                late_min,
                status,
                "device" if channel_key == "zk_k40" else "manual",
                locked,
                off_day_kind is None,
                channel_key if first_in else None,
                channel_key if last_out else None,
                post_shift_min,
                off_day_kind,
                policy_id,
                _sha256_hex({"eid": eid, "d": wday.isoformat(), "status": status}),
            ),
        )
        return int(cur.fetchone()["id"])

    prev_wdays = _recent_working_days(holidays, prev_month_end, 10)
    for wday in prev_wdays:
        for email, subj in slack_subjects.items():
            upsert_att_day(emp_ids[email], wday, "present", 9, 55, 19, 5, late_min=0, worked_min=550, slack_subj=subj)

    yesterday = today - timedelta(days=1)
    curr_anchor = yesterday if yesterday >= curr_month_start else curr_month_start
    curr_wdays = [d for d in _recent_working_days(holidays, curr_anchor, 7) if d >= curr_month_start]
    if not curr_wdays:
        curr_wdays = [curr_month_start] if curr_month_start.weekday() != 4 else [curr_month_start + timedelta(days=1)]

    for wday in curr_wdays:
        for email in ("owner@storyzenic.com", "accounts@storyzenic.com", "pm@storyzenic.com"):
            upsert_att_day(emp_ids[email], wday, "present", 9, 52, 19, 8, late_min=0, worked_min=556, slack_subj=slack_subjects[email])

    editor_eid = emp_ids["editor@storyzenic.com"]
    editor_subj = slack_subjects["editor@storyzenic.com"]
    late_ad_ids: list[tuple[date, int]] = []
    ot_ad_ids: list[tuple[date, int]] = []
    for idx, wday in enumerate(curr_wdays):
        if idx < 3:
            ad_id = upsert_att_day(editor_eid, wday, "late", 10, 28 + idx * 4, 19, 10, late_min=28 + idx * 4, worked_min=522, slack_subj=editor_subj)
            late_ad_ids.append((wday, ad_id))
        elif idx == 3:
            ad_id = upsert_att_day(editor_eid, wday, "present", 9, 58, 21, 0, late_min=0, worked_min=662, post_shift_min=120, slack_subj=editor_subj)
            ot_ad_ids.append((wday, ad_id))
        else:
            ad_id = upsert_att_day(editor_eid, wday, "present", 9, 55, 20, 35, late_min=0, worked_min=640, post_shift_min=95, slack_subj=editor_subj)
            ot_ad_ids.append((wday, ad_id))

    if len(late_ad_ids) >= 2:
        w0, ad0 = late_ad_ids[0]
        cur.execute("SELECT id FROM late_explanations WHERE attendance_day_id = %s", (ad0,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO late_explanations (attendance_day_id, employee_id, work_date, reason_code, reason_text, submitted_by, status, reviewed_by, reviewed_at, review_note)
                VALUES (%s, %s, %s, 'client_call', 'Early Frame.io walkthrough call with Financially Powerful host before commuting.', %s, 'excused', %s, NOW(), 'Confirmed on PM calendar')
                """,
                (ad0, editor_eid, w0, user_ids["editor@storyzenic.com"], user_ids["pm@storyzenic.com"]),
            )
        w1, ad1 = late_ad_ids[-1]
        cur.execute("SELECT id FROM late_explanations WHERE attendance_day_id = %s", (ad1,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO late_explanations (attendance_day_id, employee_id, work_date, reason_code, reason_text, submitted_by, status)
                VALUES (%s, %s, %s, 'traffic', 'Severe congestion near Mohakhali flyover delayed morning arrival by 32 mins.', %s, 'pending')
                """,
                (ad1, editor_eid, w1, user_ids["editor@storyzenic.com"]),
            )

    if len(curr_wdays) >= 3:
        streak_dates = curr_wdays[:3]
        trig_date = streak_dates[-1]
        cur.execute("SELECT id FROM late_streak_penalties WHERE employee_id = %s AND trigger_date = %s", (editor_eid, trig_date))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO late_streak_penalties (employee_id, streak_dates, trigger_date, penalty_days, policy_version_id, status)
                VALUES (%s, %s, %s, 1.00, %s, 'accrued')
                """,
                (editor_eid, streak_dates, trig_date, policy_id),
            )

    if ot_ad_ids:
        ot_d0, ot_ad0 = ot_ad_ids[0]
        cur.execute("SELECT id FROM overtime_candidates WHERE attendance_day_id = %s AND kind = 'post_shift'", (ot_ad0,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO overtime_candidates (
                    attendance_day_id, employee_id, work_date, kind, detected_minutes, eligible_minutes,
                    approved_minutes, multiplier, policy_version_id, status, linked_deliverable_id,
                    justification, decided_by, decided_at, decision_note
                ) VALUES (%s, %s, %s, 'post_shift', 120, 120, 120, 2.00, %s, 'approved', %s, 'Urgent EP15 color pass for client premiere deadline', %s, NOW(), 'Approved 2h overtime per 48h SLA rush')
                """,
                (ot_ad0, editor_eid, ot_d0, policy_id, deliverable_ids[0] if deliverable_ids else None, user_ids["pm@storyzenic.com"]),
            )
    if len(ot_ad_ids) >= 2:
        ot_d1, ot_ad1 = ot_ad_ids[1]
        cur.execute("SELECT id FROM overtime_candidates WHERE attendance_day_id = %s AND kind = 'post_shift'", (ot_ad1,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO overtime_candidates (
                    attendance_day_id, employee_id, work_date, kind, detected_minutes, eligible_minutes,
                    policy_version_id, status, linked_deliverable_id, justification
                ) VALUES (%s, %s, %s, 'post_shift', 95, 90, %s, 'pending', %s, 'Rendered revised 4K captions export after client feedback notes')
                """,
                (ot_ad1, editor_eid, ot_d1, policy_id, deliverable_ids[1] if len(deliverable_ids) > 1 else None),
            )

    fridays = [f for f in _recent_fridays(curr_anchor, 3) if f >= curr_month_start]
    if not fridays:
        fridays = _recent_fridays(curr_anchor, 1)
    if fridays:
        f0 = fridays[0]
        ad_f0 = upsert_att_day(emp_ids["pm@storyzenic.com"], f0, "present", 11, 0, 17, 30, worked_min=390, off_day_kind="friday", slack_subj=slack_subjects["pm@storyzenic.com"])
        cur.execute("SELECT id FROM off_day_work_awards WHERE attendance_day_id = %s", (ad_f0,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO off_day_work_awards (
                    attendance_day_id, employee_id, work_date, off_day_kind, worked_minutes,
                    day_fraction, pay_multiplier, pay_mode, lunch_mode, lunch_amount_bdt,
                    verification, verified_by, policy_version_id, status
                ) VALUES (%s, %s, %s, 'friday', 390, 1.00, 2.00, 'additional', 'fixed', 350.00, 'hr_verified', %s, %s, 'accrued')
                """,
                (ad_f0, emp_ids["pm@storyzenic.com"], f0, user_ids["accounts@storyzenic.com"], policy_id),
            )
    if len(fridays) >= 2:
        f1 = fridays[1]
        ad_f1 = upsert_att_day(editor_eid, f1, "present", 14, 0, 18, 15, worked_min=255, off_day_kind="friday", slack_subj=editor_subj)
        cur.execute("SELECT id FROM off_day_work_awards WHERE attendance_day_id = %s", (ad_f1,))
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO off_day_work_awards (
                    attendance_day_id, employee_id, work_date, off_day_kind, worked_minutes,
                    day_fraction, pay_multiplier, pay_mode, lunch_mode, lunch_amount_bdt,
                    verification, policy_version_id, status
                ) VALUES (%s, %s, %s, 'friday', 255, 0.50, 2.00, 'additional', 'fixed', 350.00, 'pending', %s, 'accrued')
                """,
                (ad_f1, editor_eid, f1, policy_id),
            )

    # Finalize prior completed month first (no open blocking red flags yet -> clean payslips + GL journal)
    cur.execute("SELECT id, status FROM payroll_runs WHERE month_key = %s AND status NOT IN ('voided', 'superseded') LIMIT 1", (prev_month_key,))
    if not cur.fetchone():
        run_prev, _, _ = create_or_rebuild_draft_run(cur, prev_month_key, origin="manual", actor_id=user_ids["accounts@storyzenic.com"])
        verify_draft_run(cur, int(run_prev["id"]), user_ids["accounts@storyzenic.com"])
        finalize_verified_run(cur, int(run_prev["id"]), user_ids["owner@storyzenic.com"])

    bd_eid = emp_ids["bd@storyzenic.com"]
    ab_date = curr_wdays[-1]
    upsert_att_day(bd_eid, ab_date, "absent", None, 0, None, 0, worked_min=0)
    cur.execute("SELECT id FROM employee_red_flags WHERE employee_id = %s AND work_date = %s AND flag_type = 'unnotified_absence'", (bd_eid, ab_date))
    if not cur.fetchone():
        cur.execute(
            """
            INSERT INTO employee_red_flags (
                employee_id, flag_type, work_date, blocks_salary, status,
                detection_snapshot, policy_version_id, employee_acknowledged_at, employee_response
            ) VALUES (%s, 'unnotified_absence', %s, TRUE, 'open', %s, %s, NOW() - INTERVAL '1 hour', 'My ISP fiber went down until 1:15 PM; client discovery calls were rescheduled via mobile.')
            """,
            (
                bd_eid,
                ab_date,
                Jsonb({"cutoff_local": "12:00", "reason": "No check-in or leave notice logged before 12:00 Dhaka"}),
                policy_id,
            ),
        )

    ed2_eid = emp_ids["editor2@storyzenic.com"]
    resolved_date = prev_wdays[-1]
    cur.execute("SELECT id FROM employee_red_flags WHERE employee_id = %s AND work_date = %s AND flag_type = 'unnotified_absence'", (ed2_eid, resolved_date))
    if not cur.fetchone():
        cur.execute(
            """
            INSERT INTO employee_red_flags (
                employee_id, flag_type, work_date, blocks_salary, status,
                detection_snapshot, policy_version_id, unblocked_by, unblocked_at,
                unblock_reason, unblock_category, absence_treatment
            ) VALUES (
                %s, 'unnotified_absence', %s, TRUE, 'unblocked', %s, %s, %s, NOW() - INTERVAL '2 days',
                'Employee shared valid doctor prescription and converted the missed day to approved sick leave.',
                'valid_reason_documented', 'converted_to_paid_leave'
            )
            """,
            (
                ed2_eid,
                resolved_date,
                Jsonb({"cutoff_local": "12:00"}),
                policy_id,
                user_ids["owner@storyzenic.com"],
            ),
        )

    cur.execute("SELECT id FROM pay_items WHERE description = 'High-CTR Viral Shorts Sprint Bonus' LIMIT 1")
    if not cur.fetchone():
        cur.execute(
            """
            INSERT INTO pay_items (
                employee_id, source_type, bonus_or_deduction_kind, deliverable_id,
                description, amount, currency, fx_rate_to_bdt, amount_bdt,
                status, creator_id, approver_id, approved_at
            ) VALUES (%s, 'bonus', 'performance_bonus', %s, 'High-CTR Viral Shorts Sprint Bonus', 6500.00, 'BDT', 1.0000, 6500.00, 'approved', %s, %s, NOW())
            """,
            (ed2_eid, deliverable_ids[2] if len(deliverable_ids) > 2 else None, user_ids["accounts@storyzenic.com"], user_ids["owner@storyzenic.com"]),
        )

    cur.execute("SELECT id, status FROM payroll_runs WHERE month_key = %s AND status NOT IN ('voided', 'superseded') LIMIT 1", (curr_month_key,))
    if not cur.fetchone():
        create_or_rebuild_draft_run(cur, curr_month_key, origin="manual", actor_id=user_ids["accounts@storyzenic.com"])


def _seed_crm_outreach_and_ai(user_ids: dict[str, int]) -> None:
    """Seed CRM v2 Organizations, People, Dedupe Banner, Multi-Stage Scored Leads, Chatter, Mailboxes, Unibox & AI Jobs."""
    today = today_dhaka()
    bd_uid = user_ids["bd@storyzenic.com"]
    owner_uid = user_ids["owner@storyzenic.com"]

    with db_cursor(commit=False) as cur:
        cur.execute("SELECT id, youtube_channel_id FROM organizations WHERE primary_domain = 'quantalpha.example' LIMIT 1")
        qrow = cur.fetchone()
    if qrow and not qrow.get("youtube_channel_id"):
        update_organization(
            int(qrow["id"]),
            bd_uid,
            {
                "youtube_channel_id": "UCQuantAlphaShowcase0001",
                "upload_cadence_per_month": "4.5",
                "avg_video_minutes": "18.5",
                "country_code": "US",
                "niche": "Finance Documentary",
                "subscriber_count": 420000,
            },
        )

    org_specs = [
        ("Financially Powerful", "creator", "financiallypowerful.example", "UCFinPowerfulShowcase002", "https://youtube.com/@financiallypowerful", 680000, "Personal Finance & Macro", "4.0", "16.0", "US", "active_client"),
        ("Apex SaaS Studios", "brand", "apexsaas.example", "UCApexSaaSShowcase000003", "https://youtube.com/@apexsaas", 145000, "B2B SaaS Product Media", "6.0", "11.5", "US", "active_client"),
        ("Veloce Fitness", "creator", "velocefit.example", "UCVeloceFitShowcase00004", "https://youtube.com/@velocefitness", 290000, "Endurance & Biohacking", "4.0", "14.0", "SE", "active_client"),
        ("Nebula Tech Reviews", "creator", "nebulatech.example", "UCNebulaTechShowcase0005", "https://youtube.com/@nebulatech", 910000, "Consumer Tech & AI", "8.0", "15.0", "CA", "prospect"),
        ("Nordic Wealth Podcast", "media_company", "nordicwealth.example", "UCNordicWealthShow000006", "https://youtube.com/@nordicwealth", 185000, "European Investing", "4.0", "32.0", "NO", "prospect"),
        ("Harbor Biotech Lab", "brand", "harborbio.example", "UCHarborBioShowcase00007", "https://youtube.com/@harborbio", 52000, "DeepTech & Science", "2.0", "12.0", "GB", "prospect"),
    ]
    with db_cursor(commit=False) as cur:
        cur.execute("SELECT id, name FROM organizations WHERE merged_into_id IS NULL")
        org_ids = {r["name"]: int(r["id"]) for r in cur.fetchall()}

    for name, kind, dom, ytid, ch_url, subs, niche, cad, avgm, cc, life in org_specs:
        if name not in org_ids:
            org = create_organization(
                bd_uid,
                {
                    "name": name,
                    "kind": kind,
                    "primary_domain": dom,
                    "youtube_channel_id": ytid,
                    "channel_url": ch_url,
                    "subscriber_count": subs,
                    "niche": niche,
                    "upload_cadence_per_month": cad,
                    "avg_video_minutes": avgm,
                    "country_code": cc,
                    "owner_user_id": bd_uid,
                    "source": "showcase_seed",
                    "lifecycle": life,
                },
            )
            org_ids[name] = int(org["id"])
        else:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    UPDATE organizations
                    SET youtube_channel_id = COALESCE(youtube_channel_id, %s),
                        subscriber_count = COALESCE(subscriber_count, %s),
                        niche = CASE WHEN niche = '' THEN %s ELSE niche END,
                        upload_cadence_per_month = COALESCE(upload_cadence_per_month, %s),
                        avg_video_minutes = COALESCE(avg_video_minutes, %s),
                        country_code = COALESCE(country_code, %s)
                    WHERE id = %s
                    """,
                    (ytid, subs, niche, Decimal(cad), Decimal(avgm), cc, org_ids[name]),
                )

    with db_cursor(commit=False) as cur:
        cur.execute("SELECT COUNT(*) AS c FROM crm_dedupe_candidates WHERE status = 'open'")
        open_dedupe = int(cur.fetchone()["c"])
    if open_dedupe == 0:
        dup_org = create_organization(
            bd_uid,
            {
                "name": "Nebula Tech Studio (Duplicate)",
                "kind": "creator",
                "primary_domain": "nebulatech.example",
                "channel_url": "https://youtube.com/@nebulatech",
                "subscriber_count": 905000,
                "niche": "Consumer Tech",
                "owner_user_id": bd_uid,
                "source": "import_csv",
                "lifecycle": "prospect",
            },
            force=True,
            reason="Imported from creator conference list before dedupe merge",
        )
        org_ids[dup_org["name"]] = int(dup_org["id"])

    people_specs = [
        ("Marcus Chen", "marcus@quantalpha.example", "+1-212-555-0181", "Host & Founder", "Quant Alpha Media", "owner", True),
        ("Elena Vance", "elena@apexsaas.example", "+1-415-555-0148", "Head of Content", "Apex SaaS Studios", "manager", True),
        ("Jonas Lind", "jonas@velocefit.example", "+46-70-555-0192", "Founder", "Veloce Fitness", "owner", True),
        ("Devon Brooks", "devon@nebulatech.example", "+1-416-555-0133", "Executive Producer", "Nebula Tech Reviews", "producer", True),
        ("Astrid Solberg", "astrid@nordicwealth.example", "+47-900-55-120", "Podcast Host", "Nordic Wealth Podcast", "owner", True),
        ("Dr. Liam Patel", "liam@harborbio.example", "+44-20-7946-0412", "VP Scientific Comms", "Harbor Biotech Lab", "manager", True),
    ]
    with db_cursor(commit=False) as cur:
        cur.execute("SELECT id, email_lower FROM crm_people WHERE merged_into_id IS NULL AND email_lower IS NOT NULL")
        person_ids = {r["email_lower"]: int(r["id"]) for r in cur.fetchall()}

    for fname, email, phone, role_t, org_name, rel, is_prim in people_specs:
        elower = email.lower()
        if elower not in person_ids:
            p = create_person(
                bd_uid,
                {
                    "full_name": fname,
                    "email": email,
                    "phone": phone,
                    "role_title": role_t,
                    "timezone": "America/New_York",
                    "consent_basis": "legitimate_interest",
                    "email_unverified": False,
                    "organization_id": org_ids.get(org_name),
                    "relationship": rel,
                    "is_primary": is_prim,
                },
            )
            person_ids[elower] = int(p["id"])
        else:
            pid = person_ids[elower]
            oid = org_ids.get(org_name)
            if oid:
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        """
                        INSERT INTO organization_people (organization_id, person_id, relationship, is_primary)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (organization_id, person_id) DO NOTHING
                        """,
                        (oid, pid, rel, is_prim),
                    )

    lead_specs = [
        ("Dr. Liam Patel", "Harbor Biotech Lab", "liam@harborbio.example", "https://youtube.com/@harborbio", "Outbound Sequence", "Monthly Science Explainer Retainer", Decimal("2800.00"), "new", "Send bespoke channel teardown video", today + timedelta(days=2), "Strong deep-tech budget; needs crisp 3D motion diagrams."),
        ("Devon Brooks", "Nebula Tech Reviews", "devon@nebulatech.example", "https://youtube.com/@nebulatech", "YouTube Research", "8x Monthly Flagship Tech Reviews", Decimal("5200.00"), "negotiation", "Finalize 48h turnaround SLA redlines", today + timedelta(days=1), "High volume creator looking to offload 2 full-time editors."),
        ("Astrid Solberg", "Nordic Wealth Podcast", "astrid@nordicwealth.example", "https://youtube.com/@nordicwealth", "Inbound Referral", "Podcast + 12 Vertical Clips", Decimal("3100.00"), "deposit_paid", "Schedule kickoff call & ingest Drive brand kit", today + timedelta(days=1), "50% deposit cleared via Wise USD."),
        ("Jonas Lind", "Veloce Fitness", "jonas@velocefit.example", "https://youtube.com/@velocefitness", "Partner Intro", "Quarterly Documentary Sprint", Decimal("4200.00"), "won", "Hand off to PM Tariq for Sprint 1", None, "Converted to active Q4 retainer."),
    ]
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, contact_email FROM leads")
        lead_ids = {r["contact_email"].lower(): int(r["id"]) for r in cur.fetchall()}

        for lname, bname, email, ch_url, src, svc, budget, target_stage, nxt, nxt_due, notes in lead_specs:
            elower = email.lower()
            if elower not in lead_ids:
                oid = org_ids.get(bname)
                pid = person_ids.get(elower)
                cur.execute(
                    """
                    INSERT INTO leads (
                        lead_name, brand_name, contact_email, creator_channel_url, source,
                        service_interest, estimated_budget, currency, stage, owner_id,
                        next_action, next_action_due, notes, email_unverified,
                        organization_id, primary_person_id, won_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'USD', %s, %s, %s, %s, %s, FALSE, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        lname,
                        bname,
                        email,
                        ch_url,
                        src,
                        svc,
                        budget,
                        target_stage,
                        bd_uid,
                        nxt,
                        nxt_due,
                        notes,
                        oid,
                        pid,
                        utc_now() if target_stage == "won" else None,
                    ),
                )
                lid = int(cur.fetchone()["id"])
                lead_ids[elower] = lid
                cur.execute(
                    "INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action, next_action_due) VALUES (%s, 'new', %s, %s, %s, %s)",
                    (lid, target_stage, bd_uid, nxt, nxt_due),
                )

        for elower, lid in lead_ids.items():
            pid = person_ids.get(elower)
            if pid:
                cur.execute("UPDATE leads SET primary_person_id = COALESCE(primary_person_id, %s) WHERE id = %s", (pid, lid))

        cur.execute("SELECT COUNT(*) AS c FROM chatter_messages")
        if cur.fetchone()["c"] == 0 and org_ids.get("Nebula Tech Reviews"):
            cur.execute(
                """
                INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body, mentioned_user_ids)
                VALUES
                    ('organization', %s, %s, 'mention', '@Hasan reviewed Nebula Tech channel pacing: strong hook retention, weakest drop-off around mid-roll sponsor transitions.', %s),
                    ('organization', %s, %s, 'note', 'Devon confirmed Q1 launch calendar needs 2 flagship cuts per week with motion charts.', '{}'::integer[])
                """,
                (org_ids["Nebula Tech Reviews"], bd_uid, [owner_uid], org_ids["Nebula Tech Reviews"], owner_uid),
            )

    for lid in lead_ids.values():
        score_lead(lid)

    def _ok_dns(_dom: str) -> tuple[list[str], list[str], list[str]]:
        return ["v=spf1 include:_spf.storyzenic.example ~all"], ["v=DMARC1; p=quarantine; rua=mailto:dmarc@storyzenic.example"], ["10 mx.storyzenic.example"]

    with db_cursor(commit=False) as cur:
        cur.execute("SELECT id, email_address FROM outreach_mailboxes")
        mb_ids = {r["email_address"]: int(r["id"]) for r in cur.fetchall()}

    for maddr, dname, prov, dom, dcap, rcap in [
        ("bd@storyzenic.example", "Farhan — StoryZenic Growth", "resend", "storyzenic.example", 25, 60),
        ("partners@storyzenic.example", "Hasan — Creator Partnerships", "resend", "partners.storyzenic.example", 15, 40),
    ]:
        if maddr not in mb_ids:
            mb = upsert_mailbox(
                owner_uid,
                {
                    "email_address": maddr,
                    "display_name": dname,
                    "provider": prov,
                    "sending_domain": dom,
                    "daily_cap": dcap,
                    "ramp_target_cap": rcap,
                    "ramp_step_per_day": 5,
                    "send_window_start": "09:00",
                    "send_window_end": "18:00",
                    "send_window_tz": "America/New_York",
                    "is_enabled": True,
                },
                _dns_resolver=_ok_dns,
            )
            mb_ids[maddr] = int(mb["id"])

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM email_sequences WHERE name = 'Creator Documentary Outbound — 3 Step' LIMIT 1")
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO email_sequences (name, description, trigger_type, email_provider, is_active, created_by, stop_on_reply, stop_on_bounce, mailbox_pool, require_draft_approval)
                VALUES ('Creator Documentary Outbound — 3 Step', 'Warm teardown sequence for 100k+ educational YouTube channels.', 'manual', 'resend', TRUE, %s, TRUE, TRUE, %s, TRUE)
                RETURNING id
                """,
                (bd_uid, list(mb_ids.values())),
            )
            seq_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text)
                VALUES
                    (%s, 1, 0, 'Quick retention note on {{brand_name}}', 'Hi {{lead_name}},\n\nWatched your latest upload on {{brand_name}}. Noted 2 easy pacing wins in the first 45s that usually lift AVD 8-12%%.\n\nOpen to a 90-second Loom breakdown?\n\nBest,\nFarhan'),
                    (%s, 2, 4, 'Re: {{brand_name}} editing bandwidth', 'Hi {{lead_name}},\n\nBumping this up in case your post-production queue is stacked ahead of next month''s uploads.\n\nHappy to share sample documentary timelines.\n\nBest,\nFarhan')
                """,
                (seq_id, seq_id),
            )

    primary_mb = mb_ids["bd@storyzenic.example"]
    harbor_lid = lead_ids.get("liam@harborbio.example")
    nebula_lid = lead_ids.get("devon@nebulatech.example")
    with db_cursor(commit=False) as cur:
        cur.execute("SELECT COUNT(*) AS c FROM outreach_drafts")
        draft_cnt = int(cur.fetchone()["c"])
    if draft_cnt == 0 and harbor_lid and nebula_lid:
        create_draft(
            bd_uid,
            subject="3D science diagrams + 48h cut flow for Harbor Biotech Lab",
            body_text="Hi Dr. Patel,\n\nWe broke down Harbor Biotech's last three deep-tech explainers and built a sample 3D animated hook showing how complex lab concepts hold viewer retention past minute 4.\n\nWould Tuesday work for a quick 12-minute walkthrough?\n\nBest,\nFarhan Chowdhury\nStoryZenic Digital",
            origin="ai",
            lead_id=harbor_lid,
            person_id=person_ids.get("liam@harborbio.example"),
            mailbox_id=primary_mb,
        )
        d_queued = create_draft(
            bd_uid,
            subject="SLA redline summary & sample timeline for Nebula Tech",
            body_text="Hi Devon,\n\nAttached is our updated 48-hour edit SLA schedule with dedicated DaVinci color + sound engineer coverage for 8 flagship cuts/month.\n\nLet me know if Hasan and I should lock Monday's kickoff.\n\nBest,\nFarhan",
            origin="human",
            lead_id=nebula_lid,
            person_id=person_ids.get("devon@nebulatech.example"),
            mailbox_id=primary_mb,
        )
        approve_draft(int(d_queued["id"]), owner_uid)

    with db_cursor(commit=False) as cur:
        cur.execute("SELECT COUNT(*) AS c FROM email_threads")
        thr_cnt = int(cur.fetchone()["c"])
    if thr_cnt == 0:
        process_inbound_message(
            primary_mb,
            provider_thread_id="thr-nebula-interested-001",
            rfc_message_id="<msg-nebula-001@nebulatech.example>",
            subject="Re: 8x Monthly Flagship Tech Reviews",
            from_email="devon@nebulatech.example",
            to_emails=["bd@storyzenic.example"],
            body_text="Hey Farhan, looks great! Can you send over the NDA and kickoff calendar link for Thursday afternoon EST?",
            sent_at=utc_now() - timedelta(hours=3),
        )
        process_inbound_message(
            primary_mb,
            provider_thread_id="thr-nordic-objection-002",
            rfc_message_id="<msg-nordic-002@nordicwealth.example>",
            subject="Re: Podcast + 12 Vertical Clips",
            from_email="astrid@nordicwealth.example",
            to_emails=["bd@storyzenic.example"],
            body_text="Thanks Farhan — our Norwegian sponsor intros need very specific compliance subtitles. How does StoryZenic handle non-English review checks?",
            sent_at=utc_now() - timedelta(hours=7),
        )
        process_inbound_message(
            primary_mb,
            provider_thread_id="thr-quant-ooo-003",
            rfc_message_id="<msg-quant-ooo-003@quantalpha.example>",
            subject="Automatic reply: Q4 Documentary Editing Sprint",
            from_email="marcus@quantalpha.example",
            to_emails=["bd@storyzenic.example"],
            body_text="Out of office in Zurich until Monday morning. Will review proposals right when I return.",
            sent_at=utc_now() - timedelta(days=1),
            headers={"Auto-Submitted": "auto-replied"},
        )
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE email_threads SET category = 'interested', category_source = 'human', needs_reply = TRUE WHERE provider_thread_id = 'thr-nebula-interested-001'")
            cur.execute("UPDATE email_threads SET category = 'objection', category_source = 'human', needs_reply = TRUE WHERE provider_thread_id = 'thr-nordic-objection-002'")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT COUNT(*) AS c FROM ai_jobs")
        if cur.fetchone()["c"] == 0:
            nebula_oid = org_ids.get("Nebula Tech Reviews", 1)
            harbor_oid = org_ids.get("Harbor Biotech Lab", 1)
            ai_rows = [
                (
                    "channel_audit",
                    "organization",
                    nebula_oid,
                    "awaiting_review",
                    "claude",
                    "claude-sonnet-4-20250514",
                    "channel_audit_v1",
                    {
                        "fit_score": 92,
                        "strengths": [
                            "8.0 uploads/month consistency with 910k subscribers creates recurring post-production demand",
                            "15-minute benchmark format matches StoryZenic documentary pacing & 3D graph package",
                        ],
                        "gaps": [
                            "Mid-roll chapter transitions show retention dip vs opening 60s hook",
                            "Short-form vertical cutdowns from flagship camera teardowns are missing",
                        ],
                        "pitch_angle": "Bundle 8x long-form cuts with 16 vertical Shorts and dedicated 48h Frame.io turnarounds.",
                    },
                    ["https://youtube.com/@nebulatech"],
                    92,
                    1420,
                    380,
                    9960,
                    bd_uid,
                    None,
                    None,
                ),
                (
                    "lead_enrichment",
                    "organization",
                    harbor_oid,
                    "fallback_done",
                    "template_fallback",
                    "deterministic-rules-v1",
                    "lead_enrichment_v1",
                    {
                        "niche": "DeepTech & Science",
                        "fit_score": 68,
                        "summary": "Stored profile fallback for Harbor Biotech Lab (micro, 2.0 uploads/mo). Good fit for technical 3D motion graphics add-on.",
                        "recommended_tier": "micro",
                    },
                    ["https://youtube.com/@harborbio"],
                    68,
                    0,
                    0,
                    0,
                    bd_uid,
                    None,
                    None,
                ),
                (
                    "outreach_draft",
                    "lead",
                    harbor_lid or 1,
                    "approved",
                    "claude",
                    "claude-sonnet-4-20250514",
                    "outreach_draft_v1",
                    {
                        "subject": "3D science diagrams + 48h cut flow for Harbor Biotech Lab",
                        "body_text": "Hi Dr. Patel, we reviewed Harbor Biotech's recent explainers and mocked up a sample 3D cutaway hook.",
                        "cta": "12-min Tuesday teardown call",
                    },
                    ["https://youtube.com/@harborbio"],
                    None,
                    980,
                    210,
                    6100,
                    bd_uid,
                    owner_uid,
                    utc_now() - timedelta(hours=2),
                ),
            ]
            for jtype, ekind, eid, st, prov, mdl, pkey, outj, evurls, fit, itok, otok, cmic, rby, revby, revat in ai_rows:
                cur.execute(
                    """
                    INSERT INTO ai_jobs (
                        job_type, entity_kind, entity_id, status, provider, model,
                        prompt_template_key, prompt_template_version, input_sha256, output_json,
                        evidence_urls, fit_score, input_tokens, output_tokens, cost_usd_micros,
                        attempts, requested_by, reviewed_by, reviewed_at, finished_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, NOW())
                    """,
                    (
                        jtype,
                        ekind,
                        eid,
                        st,
                        prov,
                        mdl,
                        pkey,
                        _sha256_hex({"showcase": pkey, "eid": eid, "jtype": jtype}),
                        Jsonb(outj),
                        evurls,
                        fit,
                        itok,
                        otok,
                        cmic,
                        rby,
                        revby,
                        revat,
                    ),
                )
    get_ai_budget_status()


def _seed_automation_wiki_and_inbox(cur: Any, user_ids: dict[str, int]) -> None:
    """Seed v2 chained automation rules, nested wiki pages, and personal inbox triage notifications."""
    owner_uid = user_ids["owner@storyzenic.com"]
    pm_uid = user_ids["pm@storyzenic.com"]

    cur.execute("SELECT COUNT(*) AS c FROM automation_rules WHERE engine_version = 2")
    if cur.fetchone()["c"] == 0:
        rules_v2 = [
            (
                "SLA At-Risk Escalation + QC Chatter",
                "deliverable.sla_at_risk",
                "Notify assigned PM in-app and post an automated reminder note in deliverable chatter when SLA turns at risk.",
                {"conditions": {"op": "and", "rules": [{"field": "sla_status", "operator": "eq", "value": "at_risk"}]}},
                [
                    {"action_type": "notify_user", "params": {"user_id": pm_uid, "title": "SLA At-Risk Alert", "severity": "warn"}},
                    {"action_type": "post_chatter_note", "params": {"body": "Automated SLA check: deliverable is within 8h of deadline. Prioritize QC handoff."}},
                ],
            ),
            (
                "Won Deal Onboarding Task Kickoff",
                "lead.stage_changed",
                "Create a client kickoff checklist internal task and alert Finance when a deal moves to won.",
                {"conditions": {"op": "and", "rules": [{"field": "to_stage", "operator": "eq", "value": "won"}]}},
                [
                    {"action_type": "create_internal_task", "params": {"title": "Prepare Brand Kit Drive & Kickoff Call", "priority": 1}},
                    {"action_type": "notify_user", "params": {"user_id": owner_uid, "title": "New Won Deal Ready for Onboarding", "severity": "success"}},
                ],
            ),
        ]
        for rname, trig, desc, tcfg, acts in rules_v2:
            cur.execute(
                """
                INSERT INTO automation_rules (
                    name, trigger_event, condition_json, action_type, action_config_json, is_enabled,
                    created_by, engine_version, description, trigger_config_json, actions_json, max_runs_per_hour
                ) VALUES (%s, %s, '{}'::jsonb, NULL, '{}'::jsonb, TRUE, %s, 2, %s, %s, %s, 60)
                RETURNING id
                """,
                (rname, trig, owner_uid, desc, Jsonb(tcfg), Jsonb(acts)),
            )
            rid = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO automation_runs (rule_id, trigger_event, idempotency_key, payload_json, status, retry_count, current_step, chain_depth, executed_at)
                VALUES (%s, %s, %s, '{"deliverable_id": 1}'::jsonb, 'succeeded', 0, 2, 0, NOW() - INTERVAL '2 hours')
                RETURNING id
                """,
                (rid, trig, f"showcase-run-{rid}"),
            )
            run_id = int(cur.fetchone()["id"])
            for sidx, act in enumerate(acts, start=1):
                cur.execute(
                    """
                    INSERT INTO automation_run_steps (run_id, step_no, action_type, status, attempt, idempotency_key, output_json, started_at, finished_at)
                    VALUES (%s, %s, %s, 'succeeded', 1, %s, '{"ok": true}'::jsonb, NOW() - INTERVAL '2 hours', NOW() - INTERVAL '2 hours')
                    """,
                    (run_id, sidx, act["action_type"], f"showcase-{run_id}-{sidx}"),
                )

    cur.execute("SELECT id FROM wiki_pages WHERE slug = 'production-export-standards-v2' LIMIT 1")
    if not cur.fetchone():
        cur.execute("SELECT id FROM wiki_pages ORDER BY id LIMIT 1")
        root = cur.fetchone()
        root_id = int(root["id"]) if root else None
        cur.execute(
            """
            INSERT INTO wiki_pages (slug, title, category, lang, content_md, version, updated_by, parent_id, sort_order)
            VALUES (
                'production-export-standards-v2',
                '4K Documentary Export & 3-Pass QC Standards',
                'SOP',
                'en',
                '# 4K Documentary Export & 3-Pass QC\n\n- **Video:** H.264 / ProRes 422 LT, 3840x2160, constant frame rate\n- **Audio:** -14 LUFS integrated loudness, -1.0 dBTP true peak ceiling\n- **Pass 1:** Technical playback & loudness check\n- **Pass 2:** Retention hook & pacing vs brief\n- **Pass 3:** Client style memory & Frame.io expiry',
                1,
                %s,
                %s,
                15
            )
            RETURNING id
            """,
            (pm_uid, root_id),
        )
        child_id = int(cur.fetchone()["id"])
        cur.execute(
            """
            INSERT INTO wiki_pages (slug, title, category, lang, content_md, version, updated_by, parent_id, sort_order)
            VALUES (
                'friday-overtime-payroll-guide-v2',
                'Friday Off-Day Work & Overtime Policy Guide',
                'HR Policy',
                'en',
                '# Off-Day & Overtime Policy\n\n- **Weekly Holiday:** Friday (full day >= 360 min = 1.0x day; half day >= 180 min = 0.5x day)\n- **Friday Multiplier:** 2.00x additional + BDT 350 lunch allowance\n- **Post-Shift Overtime:** Starts after 19:00 Asia/Dhaka, min 30 min, rounded to 15 min, PM/HR approval required.',
                1,
                %s,
                %s,
                25
            )
            ON CONFLICT (slug) DO NOTHING
            """,
            (owner_uid, child_id),
        )

    cur.execute("SELECT COUNT(*) AS c FROM notifications WHERE user_id = %s AND NOT is_read", (owner_uid,))
    if cur.fetchone()["c"] < 3:
        for title, body, link, sev in [
            ("Payroll Draft Ready for Review", "Current month draft run includes Friday off-day allowance, overtime, late streak adjustment & 1 payout hold.", "/payroll", "warn"),
            ("1 Salary-Blocking Red Flag Open", "Farhan Chowdhury acknowledged unnotified absence red flag; review & unblock or convert to leave.", "/people/red-flags", "danger"),
            ("AI Channel Audit & Outreach Draft Awaiting Approval", "Nebula Tech Reviews audit (fit 92/100) and Harbor Biotech outreach draft await human sign-off.", "/ai", "info"),
        ]:
            cur.execute(
                """
                INSERT INTO notifications (user_id, title, body, link, severity)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (owner_uid, title, body, link, sev),
            )


def run_showcase_seed(dsn: str | None = None) -> None:
    """Execute full idempotent StoryZenic showcase seeding on a local dev DB."""
    db_url = dsn or os.environ.get("DATABASE_URL") or "postgresql://storyzenic:ci_test_password@localhost:5432/storyzenic_erp"
    assert_showcase_allowed(db_url)

    with psycopg.connect(db_url, row_factory=dict_row) as check_conn:
        with check_conn.cursor() as c:
            c.execute("SELECT COUNT(*) AS c FROM users")
            user_count = int(c.fetchone()["c"])
    if user_count == 0:
        base_seed.run_seed(db_url, allow_demo=True)

    init_pool(db_url)
    app = create_app({"DATABASE_URL": db_url, "TESTING": False})

    with app.app_context():
        with db_cursor(commit=True) as cur:
            user_ids, emp_ids = _load_actors(cur)
            cur.execute("SELECT holiday_date FROM holidays")
            holidays = {r["holiday_date"] for r in cur.fetchall()}
            policy_id = _ensure_hr_policy_and_settings(cur, user_ids)
            _seed_people_and_profiles(cur, user_ids, emp_ids)
            project_ids, deliverable_ids = _seed_clients_projects_and_deliverables_sql(cur, user_ids, emp_ids)

        _seed_work_service_items(user_ids, emp_ids, project_ids, deliverable_ids)

        with db_cursor(commit=True) as cur:
            _seed_attendance_hr_and_payroll(cur, user_ids, emp_ids, policy_id, holidays, deliverable_ids)
            _seed_goals_okrs(cur, user_ids)

        run_goal_rollups()
        _seed_crm_outreach_and_ai(user_ids)

        with db_cursor(commit=True) as cur:
            _seed_automation_wiki_and_inbox(cur, user_ids)

    print("Showcase demo data seeded successfully across all ERP v2.0 modules.")


if __name__ == "__main__":
    run_showcase_seed()
