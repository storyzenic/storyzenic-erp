"""Idempotent seed script for StoryZenic Digital ERP."""
from __future__ import annotations

import logging
import os
import secrets
from urllib.parse import urlparse
from datetime import date, timedelta

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from werkzeug.security import generate_password_hash

from migrate import get_database_url

load_dotenv()

logger = logging.getLogger("storyzenic.seed")

PROTECTED_ENV_MODES = frozenset({"prod", "production", "staging", "stage"})
LOCAL_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres", "db"})
_TRUTHY = ("1", "true", "yes")

MODULES = [
    # (key, title, group, route, icon, sort_order)
    ("calendar", "Master Calendar", "Core", "/calendar", "calendar", 5),
    ("crm", "CRM & Pipeline", "Growth", "/crm", "briefcase", 10),
    ("clients", "Clients & Contracts", "Growth", "/clients", "users", 20),
    ("production", "Production Board", "Production", "/production", "film", 30),
    ("capacity", "Team & Capacity", "Production", "/capacity", "chart", 40),
    ("accounting", "Billing & Accounting", "Finance", "/accounting", "book", 50),
    ("subscriptions", "Subscriptions", "Finance", "/accounting/subscriptions", "card", 60),
    ("payroll", "Pay Profiles & Payroll", "People", "/payroll", "card", 70),
    ("attendance", "Attendance & K40", "People", "/attendance", "clock", 80),
    ("assets", "Hardware & Licenses", "Operations", "/assets", "monitor", 90),
    ("bi", "Executive BI", "Analytics", "/bi", "chart", 100),
    ("wiki", "Internal Wiki & SOPs", "Operations", "/wiki", "book", 105),
    ("helpdesk", "Client Helpdesk", "Operations", "/helpdesk", "bell", 108),
    ("vendors", "Vendors & POs", "Finance", "/vendors", "briefcase", 65),
    ("website", "Website Studio", "Growth", "/website", "monitor", 112),
    ("integrations", "Integrations & MCP", "System", "/integrations", "grid", 114),
    ("admin", "Admin & Approvals", "System", "/admin", "shield", 115),
    ("audit", "Audit Log", "System", "/audit", "file", 120),
]

# Matrix: role -> {module_key: (view, create, edit, approve)}
ROLE_MATRIX = {
    "owner": {m[0]: (True, True, True, True) for m in MODULES},
    "accounts": {
        "calendar": (True, True, True, True),
        "accounting": (True, True, True, True),
        "subscriptions": (True, True, True, True),
        "vendors": (True, True, True, True),
        "payroll": (True, True, True, True),
        "clients": (True, False, False, False),
        "attendance": (True, False, False, False),
        "assets": (True, True, True, False),
        "bi": (True, False, False, False),
        "wiki": (True, False, False, False),
        "admin": (True, True, True, True),
    },
    "pm": {
        "calendar": (True, True, True, True),
        "crm": (True, False, False, False),
        "clients": (True, True, True, True),
        "production": (True, True, True, True),
        "capacity": (True, True, True, True),
        "helpdesk": (True, True, True, True),
        "vendors": (True, True, True, False),
        "attendance": (True, True, True, True),
        "assets": (True, True, False, False),
        "bi": (True, False, False, False),
        "wiki": (True, True, True, False),
        "admin": (True, True, False, False),
    },
    "editor": {
        "calendar": (True, True, True, False),
        "production": (True, False, True, False),
        "attendance": (True, True, False, False),
        "payroll": (True, False, False, False),
        "wiki": (True, False, False, False),
    },
    "bd": {
        "calendar": (True, True, True, False),
        "crm": (True, True, True, False),
        "clients": (True, True, False, False),
        "website": (True, True, True, False),
        "wiki": (True, False, False, False),
    },
}


def assert_seed_target_allowed(dsn: str | None = None) -> None:
    """Demo data (public accounts) must never reach a protected environment or a remote database host."""
    for var in ("FLASK_ENV", "ENV"):
        mode = (os.environ.get(var) or "").strip().lower()
        if mode in PROTECTED_ENV_MODES:
            raise RuntimeError(
                f"Refusing to run demo seed.py in a protected environment ({var}={mode}). "
                "Use `python migrate.py` + `python scripts/create_admin.py` instead."
            )
    host = (urlparse(dsn or get_database_url()).hostname or "").lower()
    if host and host not in LOCAL_DB_HOSTS and os.environ.get("ALLOW_SEED_HOST", "0").strip().lower() not in _TRUTHY:
        raise RuntimeError(
            f"Refusing to seed demo data into non-local database host '{host}'. Set ALLOW_SEED_HOST=1 to override."
        )


def run_seed(database_url: str | None = None, allow_demo: bool = False, fixed_passwords: bool | None = None) -> None:
    import time as _time
    assert_seed_target_allowed(database_url)
    if fixed_passwords is None:
        fixed_passwords = allow_demo or os.environ.get("SEED_FIXED_PASSWORDS", "0").strip().lower() in _TRUTHY
    issued_credentials: list[tuple[str, str]] = []
    if not allow_demo and os.environ.get("SEED_DEMO", "0").strip().lower() not in ("1", "true", "yes"):
        raise RuntimeError(
            "seed.py creates demo accounts and sample data. Pass SEED_DEMO=1 for local dev/demo environments, "
            "or use `python migrate.py` + `python scripts/create_admin.py` for production."
        )
    dsn = database_url or get_database_url()
    for attempt in range(10):
        try:
            conn_ctx = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)
            break
        except psycopg.OperationalError:
            if attempt == 9:
                raise
            _time.sleep(1.5)
    with conn_ctx as conn:
        with conn.cursor() as cur:
            # 1. Designations
            desig_defs = [
                ("owner", "Owner / Admin", "Full agency access, approvals, and company P&L"),
                ("accounts", "Accounts", "Billing, double-entry journal, payroll, FX, subscriptions"),
                ("pm", "Project Manager", "Clients, briefs, production QC, capacity, attendance"),
                ("editor", "Editor", "Assigned deliverables, links, own attendance & payslips"),
                ("bd", "Business Development", "Leads, proposals, pipeline, own commission view"),
            ]
            desig_ids = {}
            for code, name, desc in desig_defs:
                cur.execute(
                    """
                    INSERT INTO designations (code, name, description)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name, description = EXCLUDED.description
                    RETURNING id
                    """,
                    (code, name, desc),
                )
                desig_ids[code] = cur.fetchone()["id"]

            # 2. Access Rules
            for m_key, m_title, m_group, m_route, m_icon, m_sort in MODULES:
                for role_code, perms_map in ROLE_MATRIX.items():
                    v, c, e, a = perms_map.get(m_key, (False, False, False, False))
                    cur.execute(
                        """
                        INSERT INTO access_rules
                            (module_key, module_title, module_group, route_path, icon_key, sort_order, designation_id, can_view, can_create, can_edit, can_approve)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (module_key, designation_id) WHERE designation_id IS NOT NULL
                        DO UPDATE SET
                            module_title = EXCLUDED.module_title,
                            module_group = EXCLUDED.module_group,
                            route_path = EXCLUDED.route_path,
                            icon_key = EXCLUDED.icon_key,
                            sort_order = EXCLUDED.sort_order
                        """,
                        (m_key, m_title, m_group, m_route, m_icon, m_sort, desig_ids[role_code], v, c, e, a),
                    )

            # Sync v2 role_permissions on fresh seeded databases (041 ran when access_rules was empty)
            cur.execute("SELECT to_regclass('public.role_permissions') AS t")
            if bool((cur.fetchone() or {}).get("t")):
                cur.execute(
                    """
                    INSERT INTO role_permissions (role_id, module_key, action, data_scope)
                    SELECT r.id, ar.module_key, a.action,
                           CASE WHEN r.code = 'editor' AND ar.module_key IN ('production', 'attendance', 'payroll', 'calendar')
                                THEN 'own'
                                WHEN r.code = 'business_development' AND ar.module_key = 'crm'
                                THEN 'own'
                                ELSE 'all' END
                    FROM access_rules ar
                    JOIN roles r ON r.legacy_designation_id = ar.designation_id
                    CROSS JOIN LATERAL (VALUES
                        ('view', ar.can_view), ('create', ar.can_create), ('edit', ar.can_edit), ('approve', ar.can_approve)
                    ) AS a(action, granted)
                    WHERE ar.designation_id IS NOT NULL
                      AND a.granted
                      AND ar.module_key <> 'portal'
                      AND EXISTS (SELECT 1 FROM app_modules m WHERE m.module_key = ar.module_key)
                    ON CONFLICT DO NOTHING
                    """
                )
                cur.execute(
                    """
                    INSERT INTO role_permissions (role_id, module_key, action, data_scope)
                    SELECT id, 'calendar', 'manage_settings', 'all' FROM roles WHERE code = 'project_manager'
                    ON CONFLICT DO NOTHING
                    """
                )

            # 3. System Settings (configurable, never hardcoded)
            settings_seed = [
                ("office_schedule", {"timezone": "Asia/Dhaka", "shift_start": "10:00", "shift_end": "19:00", "weekly_holiday": "Friday", "grace_minutes": 15, "break_minutes": 60}, "Default StoryZenic office schedule"),
                ("payout_budget_ceiling_percent", {"percent": 35.0}, "Red flag threshold for total editor pay vs project revenue"),
                ("duplicate_punch_merge_minutes", {"minutes": 2}, "Merge consecutive K40 punches within N minutes"),
                ("tax_withholding_percent", {"percent": 0.0, "note": "Confirm with company accountant"}, "Configurable BD/Payroll tax withholding %"),
            ]
            for k, val, desc in settings_seed:
                cur.execute(
                    """
                    INSERT INTO system_settings (key, value_json, description)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (key) DO NOTHING
                    """,
                    (k, Jsonb(val), desc),
                )

            # 4. Clients (created before client user)
            cur.execute("SELECT id FROM clients WHERE company_name = 'Financially Powerful Media'")
            c1 = cur.fetchone()
            if not c1:
                cur.execute(
                    """
                    INSERT INTO clients (company_name, primary_contact_name, primary_email, primary_phone, billing_currency, payment_terms_days, hide_editor_names)
                    VALUES ('Financially Powerful Media', 'Alex Mercer', 'client@creatorhub.example', '+1-555-0192', 'USD', 7, TRUE)
                    RETURNING id
                    """
                )
                c1_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO contacts (client_id, full_name, role_title, email, is_primary) VALUES (%s, 'Alex Mercer', 'Executive Producer', 'client@creatorhub.example', TRUE)",
                    (c1_id,),
                )
                cur.execute(
                    "INSERT INTO channels (client_id, channel_name, platform, channel_url, subscriber_count) VALUES (%s, 'Financially Powerful', 'YouTube', 'https://youtube.com/@financiallypowerful', 840000)",
                    (c1_id,),
                )
            else:
                c1_id = c1["id"]

            cur.execute("SELECT id FROM clients WHERE company_name = 'Steak & Butter Wellness'")
            c2 = cur.fetchone()
            if not c2:
                cur.execute(
                    """
                    INSERT INTO clients (company_name, primary_contact_name, primary_email, billing_currency, payment_terms_days, hide_editor_names)
                    VALUES ('Steak & Butter Wellness', 'Bella Vance', 'bella@wellnesscreator.example', 'USD', 14, TRUE)
                    RETURNING id
                    """
                )
                c2_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO channels (client_id, channel_name, platform, channel_url, subscriber_count) VALUES (%s, 'Steak and Butter Gal', 'YouTube', 'https://youtube.com/@steakandbuttergal', 620000)",
                    (c2_id,),
                )
            else:
                c2_id = c2["id"]

            # 5. Users (staff roles; Client Portal retired in v2.0)
            cur.execute("SELECT to_regclass('public.roles') AS t")
            has_roles_tbl = bool((cur.fetchone() or {}).get("t"))
            role_by_desig: dict[int, int] = {}
            if has_roles_tbl:
                cur.execute("SELECT id, legacy_designation_id FROM roles WHERE legacy_designation_id IS NOT NULL")
                for rr in cur.fetchall():
                    role_by_desig[rr["legacy_designation_id"]] = rr["id"]
            users_seed = [
                ("owner@storyzenic.com", "StoryZenic!2026", "Hasan Rizvee", "owner", None),
                ("accounts@storyzenic.com", "Accounts!2026", "Nadia Rahman", "accounts", None),
                ("pm@storyzenic.com", "PM!2026", "Tariq Ahmed", "pm", None),
                ("editor@storyzenic.com", "Editor!2026", "Rafiqul Islam", "editor", None),
                ("editor2@storyzenic.com", "Editor!2026", "Sadia Karim", "editor", None),
                ("bd@storyzenic.com", "BD!2026", "Farhan Chowdhury", "bd", None),
            ]
            user_ids = {}
            for email, raw_pw, fname, role_code, cid in users_seed:
                cur.execute("SELECT id, role_id FROM users WHERE email = %s", (email,))
                existing = cur.fetchone()
                rid = role_by_desig.get(desig_ids[role_code])
                if existing:
                    user_ids[email] = existing["id"]
                    if rid and not existing.get("role_id"):
                        cur.execute("UPDATE users SET role_id = %s WHERE id = %s", (rid, existing["id"]))
                else:
                    if not fixed_passwords:
                        raw_pw = secrets.token_urlsafe(12)
                        issued_credentials.append((email, raw_pw))
                    cur.execute(
                        """
                        INSERT INTO users (email, password_hash, full_name, designation_id, role_id, client_id)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (email, generate_password_hash(raw_pw, method="scrypt"), fname, desig_ids[role_code], rid, cid),
                    )
                    user_ids[email] = cur.fetchone()["id"]

            # 6. Shifts
            cur.execute(
                """
                INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_hours, ot_threshold_hours, ot_multiplier, crosses_midnight, weekly_holiday, is_default)
                VALUES ('Dhaka Standard (10:00-19:00)', '10:00:00', '19:00:00', 15, 4.50, 9.00, 1.25, FALSE, 'Friday', TRUE)
                ON CONFLICT (name) DO NOTHING
                """
            )
            cur.execute(
                """
                INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_hours, ot_threshold_hours, ot_multiplier, crosses_midnight, weekly_holiday, is_default)
                VALUES ('US Overlap Night (22:00-06:00)', '22:00:00', '06:00:00', 15, 4.00, 8.00, 1.25, TRUE, 'Friday', FALSE)
                ON CONFLICT (name) DO NOTHING
                """
            )
            cur.execute("SELECT id FROM shifts WHERE is_default = TRUE LIMIT 1")
            default_shift_id = cur.fetchone()["id"]

            # 7. Employees
            emp_seed = [
                ("owner@storyzenic.com", "SZ-001", "Hasan Rizvee", "Executive", "in_house", "remote", None, 20.0, ["strategy"]),
                ("accounts@storyzenic.com", "SZ-002", "Nadia Rahman", "Finance", "in_house", "device", "100", 40.0, ["accounting", "payroll"]),
                ("pm@storyzenic.com", "SZ-003", "Tariq Ahmed", "Production", "in_house", "device", "103", 40.0, ["qc", "production"]),
                ("editor@storyzenic.com", "SZ-004", "Rafiqul Islam", "Production", "hybrid", "device", "101", 40.0, ["long_form", "motion_graphics"]),
                ("editor2@storyzenic.com", "SZ-005", "Sadia Karim", "Production", "freelance", "remote", "102", 35.0, ["shorts", "color_grading"]),
                ("bd@storyzenic.com", "SZ-006", "Farhan Chowdhury", "Growth", "in_house", "device", "104", 40.0, ["sales", "youtube_audit"]),
            ]
            emp_ids = {}
            for email, code, fname, dept, etype, amode, dev_uid, cap, tags in emp_seed:
                cur.execute("SELECT id FROM employees WHERE employee_code = %s", (code,))
                row = cur.fetchone()
                if row:
                    emp_ids[email] = row["id"]
                else:
                    cur.execute(
                        """
                        INSERT INTO employees (user_id, employee_code, full_name, work_email, department, employment_type, attendance_mode, device_user_id, weekly_capacity_hours, skill_tags)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (user_ids[email], code, fname, email, dept, etype, amode, dev_uid, cap, tags),
                    )
                    eid = cur.fetchone()["id"]
                    emp_ids[email] = eid
                    cur.execute(
                        "INSERT INTO shift_assignments (employee_id, shift_id, effective_from) VALUES (%s, %s, '2026-01-01')",
                        (eid, default_shift_id),
                    )

            # Seed initial active Pay Profiles for editors
            cur.execute("SELECT COUNT(*) AS c FROM pay_profiles")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO pay_profiles (employee_id, pay_type, base_amount, currency, attendance_affects_pay, per_project_basis, per_project_rate, earning_trigger, effective_from, status, created_by, approved_by)
                    VALUES
                        (%s, 'hybrid', 35000.00, 'BDT', TRUE, 'deliverable', 8000.00, 'final_delivery', '2026-01-01', 'active', %s, %s),
                        (%s, 'per_project', 0.00, 'BDT', FALSE, 'deliverable', 5000.00, 'client_approval', '2026-01-01', 'active', %s, %s),
                        (%s, 'fixed', 55000.00, 'BDT', TRUE, NULL, 0.00, 'final_delivery', '2026-01-01', 'active', %s, %s)
                    """,
                    (
                        emp_ids["editor@storyzenic.com"], user_ids["accounts@storyzenic.com"], user_ids["owner@storyzenic.com"],
                        emp_ids["editor2@storyzenic.com"], user_ids["accounts@storyzenic.com"], user_ids["owner@storyzenic.com"],
                        emp_ids["pm@storyzenic.com"], user_ids["accounts@storyzenic.com"], user_ids["owner@storyzenic.com"],
                    ),
                )

            # 8. Simulated ZKTeco K40 Device
            from app.blueprints.attendance import hash_device_token

            if fixed_passwords:
                seed_device_token = "dev-k40-token-2026"  # noqa: S105 - published demo credential
            else:
                seed_device_token = os.environ.get("SEED_DEVICE_TOKEN") or ("szk40_" + secrets.token_urlsafe(32))
            dev_token_hash = hash_device_token(seed_device_token)
            cur.execute(
                """
                INSERT INTO devices (name, ip_address, port, comm_key, timezone, transport, api_token_hash, last_record_count, status)
                VALUES ('K40 Office Main (Simulated)', '192.168.1.201', 4370, 0, 'Asia/Dhaka', 'tcp', %s, 0, 'online')
                ON CONFLICT (name) DO NOTHING
                RETURNING id
                """,
                (dev_token_hash,),
            )
            if cur.fetchone() is not None and not fixed_passwords:
                issued_credentials.append(("K40 device token", seed_device_token))

            # 9. Packages & Contracts & Production Deliverables
            packages_seed = [
                ("YT-LONG-15", "YouTube Long-Form (12-18 min)", "YouTube Video", 14.0, 650.00, "USD", "Narrative pacing, motion graphics, sound design, 2 revision rounds"),
                ("SHORTS-PACK-10", "10x Vertical Shorts / Reels", "Short Form Pack", 10.0, 800.00, "USD", "Captions, hook cuts, sound FX"),
                ("PODCAST-FULL", "Podcast Full Episode + 3 Clips", "Podcast Edit", 8.0, 450.00, "USD", "Multi-cam switch, noise cleanup, 3 vertical clips"),
            ]
            for code, name, dtype, hrs, price, curr, desc in packages_seed:
                cur.execute(
                    """
                    INSERT INTO packages (code, name, deliverable_type, estimated_hours, default_price, currency, description)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (code) DO NOTHING
                    """,
                    (code, name, dtype, hrs, price, curr, desc),
                )

            cur.execute("SELECT id FROM contracts WHERE contract_code = 'CTR-FP-2026-01'")
            ctr = cur.fetchone()
            if not ctr:
                cur.execute(
                    "INSERT INTO contracts (client_id, contract_code, title, current_version, status) VALUES (%s, 'CTR-FP-2026-01', 'Financially Powerful Monthly YouTube Retainer', 1, 'active') RETURNING id",
                    (c1_id,),
                )
                ctr_id = cur.fetchone()["id"]
                cur.execute(
                    """
                    INSERT INTO contract_versions (contract_id, version_number, billing_type, monthly_fee, currency, monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours, rollover_rule, retainer_credits_remaining, start_date, terms_notes, created_by)
                    VALUES (%s, 1, 'retainer', 3200.00, 'USD', 4, 2, 150.00, 48, 'cap_2', 4, CURRENT_DATE, '4 flagship YouTube documentaries/mo, 2 revisions included, $150/extra round', %s)
                    """,
                    (ctr_id, user_ids["owner@storyzenic.com"]),
                )
            else:
                ctr_id = ctr["id"]

            cur.execute("SELECT COUNT(*) AS c FROM projects")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO projects (client_id, contract_id, title, project_type, status, budget_amount, currency, payout_ceiling_percent, pm_id, drive_folder_url)
                    VALUES (%s, %s, 'Q4 Documentary Series — Financially Powerful', 'YouTube Long-Form', 'active', 3200.00, 'USD', 35.00, %s, 'https://drive.google.com/drive/folders/storyzenic-fp-q4')
                    RETURNING id
                    """,
                    (c1_id, ctr_id, user_ids["pm@storyzenic.com"]),
                )
                proj_id = cur.fetchone()["id"]
                cur.execute(
                    """
                    INSERT INTO deliverables (project_id, client_id, title, deliverable_type, stage, assigned_editor_id, estimated_hours, finished_minutes, sla_hours, footage_received_at, due_at, sla_status, revision_count, included_revisions_snapshot, brief_notes)
                    VALUES
                        (%s, %s, 'EP14: Why Central Banks Buy Gold', 'YouTube Video', 'client_review', %s, 14.0, 18.0, 48, (NOW() AT TIME ZONE 'UTC') - INTERVAL '20 hours', (NOW() AT TIME ZONE 'UTC') + INTERVAL '28 hours', 'on_track', 1, 2, 'Documentary pacing, custom 3D chart callouts'),
                        (%s, %s, 'EP15: The Hidden Debt Cycle', 'YouTube Video', 'rough_cut', %s, 12.0, 14.0, 48, (NOW() AT TIME ZONE 'UTC') - INTERVAL '40 hours', (NOW() AT TIME ZONE 'UTC') + INTERVAL '8 hours', 'at_risk', 0, 2, 'Focus on retention hooks in first 45s')
                    RETURNING id
                    """,
                    (
                        proj_id, c1_id, emp_ids["editor@storyzenic.com"],
                        proj_id, c1_id, emp_ids["editor@storyzenic.com"],
                    ),
                )
                d_ids = [r["id"] for r in cur.fetchall()]
                cur.execute(
                    """
                    INSERT INTO asset_links (deliverable_id, link_kind, version_label, url, access_note, added_by)
                    VALUES
                        (%s, 'raw_footage', 'raw', 'https://drive.google.com/drive/folders/ep14-raw', '4K A-roll + B-roll folder', %s),
                        (%s, 'review_v', 'v1', 'https://frame.io/presentations/sz-ep14-v1', 'Frame.io review link', %s)
                    """,
                    (d_ids[0], user_ids["pm@storyzenic.com"], d_ids[0], user_ids["editor@storyzenic.com"]),
                )
                cur.execute(
                    """
                    INSERT INTO assignments (deliverable_id, employee_id, week_start, allocated_hours, assigned_by)
                    VALUES (%s, %s, date_trunc('week', CURRENT_DATE)::date, 14.0, %s)
                    """,
                    (d_ids[0], emp_ids["editor@storyzenic.com"], user_ids["pm@storyzenic.com"]),
                )

            # Seed sample CRM Lead & Commission Rule
            cur.execute("SELECT COUNT(*) AS c FROM leads")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, estimated_budget, currency, stage, owner_id, next_action, next_action_due, notes, email_unverified)
                    VALUES
                        ('Marcus Chen', 'Quant Alpha Media', 'marcus@quantalpha.example', 'https://youtube.com/@quantalpha', 'Framer Website Form', '4x Monthly Documentary Edits', 3600.00, 'USD', 'proposal', %s, 'Follow up on proposal', CURRENT_DATE + 2, 'Wants fast 48h turnaround', TRUE),
                        ('Elena Vance', 'Apex SaaS Studios', 'elena@apexsaas.example', 'https://youtube.com/@apexsaas', 'Referral', 'Launch Video + Shorts', 2400.00, 'USD', 'discovery', %s, 'Discovery call', CURRENT_DATE + 1, 'Referred by Financially Powerful', FALSE)
                    """,
                    (user_ids["bd@storyzenic.com"], user_ids["bd@storyzenic.com"]),
                )
                cur.execute(
                    "INSERT INTO commission_rules (bd_user_id, rate_percent, trigger_on) VALUES (%s, 10.00, 'deposit_paid')",
                    (user_ids["bd@storyzenic.com"],),
                )

            # 10. Chart of Accounts & FX Rates & Subscriptions
            coa = [
                ("1010", "Cash & Bank BDT", "ASSET", "BDT", "Main operating BDT bank and cash accounts"),
                ("1020", "Wise USD Settlement", "ASSET", "BDT", "Wise USD balance tracked in BDT functional currency"),
                ("1030", "Payoneer USD Settlement", "ASSET", "BDT", "Payoneer USD clearing balance"),
                ("1100", "Accounts Receivable", "ASSET", "BDT", "Open client invoices valued at invoice-date BDT"),
                ("1500", "Hardware & Equipment", "ASSET", "BDT", "Workstations, GPUs, NAS storage"),
                ("2010", "Accounts Payable", "LIABILITY", "BDT", "Vendor bills and accrued expenses"),
                ("2100", "Payroll Payable", "LIABILITY", "BDT", "Approved editor & staff pay items awaiting disbursement"),
                ("3000", "Owner Equity", "EQUITY", "BDT", "Retained earnings and capital"),
                ("4000", "Production Retainer Revenue", "INCOME", "BDT", "Recurring monthly retainers"),
                ("4010", "Project & Package Revenue", "INCOME", "BDT", "One-off packages and extra revision fees"),
                ("4200", "FX Gain", "INCOME", "BDT", "Realized foreign exchange gain on invoice settlement"),
                ("5000", "Editor & Creative Payouts", "EXPENSE", "BDT", "Direct production salaries and per-project payouts"),
                ("5100", "Software Subscriptions", "EXPENSE", "BDT", "Adobe, Frame.io, AI tools, cloud storage"),
                ("5200", "Payment Gateway & Bank Fees", "EXPENSE", "BDT", "Wise/Payoneer/Stripe settlement fees"),
                ("5300", "FX Loss", "EXPENSE", "BDT", "Realized foreign exchange loss on invoice settlement"),
                ("5400", "General & Hardware Expense", "EXPENSE", "BDT", "Office overhead and maintenance"),
            ]
            acc_ids = {}
            for code, name, atype, curr, desc in coa:
                cur.execute(
                    """
                    INSERT INTO accounts (code, name, account_type, currency, description)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
                    RETURNING id
                    """,
                    (code, name, atype, curr, desc),
                )
                acc_ids[code] = cur.fetchone()["id"]

            for curr, rate in [("BDT", 1.0000), ("USD", 120.0000), ("EUR", 130.0000), ("GBP", 152.0000)]:
                cur.execute(
                    """
                    INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source)
                    VALUES (%s, %s, CURRENT_DATE, 'seed')
                    ON CONFLICT (currency, effective_date) DO NOTHING
                    """,
                    (curr, rate),
                )

            cur.execute("SELECT COUNT(*) AS c FROM subscriptions")
            if cur.fetchone()["c"] == 0:
                soon = date.today() + timedelta(days=5)
                later = date.today() + timedelta(days=22)
                subs = [
                    ("Adobe Creative Cloud", "adobe.com", "Editing", 239.96, "USD", "monthly", soon, 4, emp_ids["pm@storyzenic.com"], acc_ids["1020"]),
                    ("Frame.io Pro Team", "frame.io", "Review", 75.00, "USD", "monthly", soon, 5, emp_ids["pm@storyzenic.com"], acc_ids["1020"]),
                    ("CapCut Pro Teams", "capcut.com", "Editing", 39.98, "USD", "monthly", later, 4, emp_ids["editor2@storyzenic.com"], acc_ids["1020"]),
                    ("Claude Team", "claude.ai", "AI Tools", 100.00, "USD", "monthly", soon, 4, emp_ids["owner@storyzenic.com"], acc_ids["1020"]),
                    ("ChatGPT Team", "openai.com", "AI Tools", 60.00, "USD", "monthly", later, 2, emp_ids["bd@storyzenic.com"], acc_ids["1020"]),
                    ("Dropbox Business", "dropbox.com", "Storage", 96.00, "USD", "monthly", later, 5, emp_ids["pm@storyzenic.com"], acc_ids["1030"]),
                    ("Google Workspace", "drive.google.com", "Storage", 72.00, "USD", "monthly", later, 6, emp_ids["owner@storyzenic.com"], acc_ids["1020"]),
                    ("Hetzner Backup Box", "hetzner.com", "Infra", 12.90, "EUR", "monthly", later, 1, emp_ids["owner@storyzenic.com"], acc_ids["1020"]),
                    ("WebWork Time Tracker", "webwork-tracker.com", "Operations", 34.95, "USD", "monthly", later, 7, emp_ids["accounts@storyzenic.com"], acc_ids["1030"]),
                ]
                for vname, dom, cat, cost, curr, cyc, rdate, seats, owner_eid, p_acc in subs:
                    cur.execute(
                        """
                        INSERT INTO subscriptions (vendor_name, domain, category, cost, currency, billing_cycle, renewal_date, seats_total, owner_employee_id, payment_account_id)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (vname, dom, cat, cost, curr, cyc, rdate, seats, owner_eid, p_acc),
                    )

            # 11. Hardware Assets seed
            cur.execute("SELECT COUNT(*) AS c FROM hardware_assets")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO hardware_assets (asset_tag, category, brand_model, serial_number, purchase_date, purchase_cost_bdt, status, current_holder_id, specs_note)
                    VALUES
                        ('SZ-WS-01', 'Workstation', 'Custom Ryzen 9 7950X + RTX 4080', 'SN-WS-7950X-01', '2026-02-15', 345000.00, 'assigned', %s, '64GB DDR5, 4TB NVMe'),
                        ('SZ-NAS-01', 'Storage NAS', 'Synology DS1621+ 48TB', 'SN-SYN-48TB-01', '2026-03-01', 210000.00, 'assigned', %s, '10GbE local edit cache')
                    """,
                    (emp_ids["editor@storyzenic.com"], emp_ids["pm@storyzenic.com"]),
                )

            # 12. Enterprise Modules, Integrations & Website Studio CMS Seed (story-zenic-website-v2-main)
            from app.adapters import PROVIDER_CATALOG
            for p in PROVIDER_CATALOG:
                cur.execute(
                    """
                    INSERT INTO integration_connections (provider, display_name, category, is_enabled, sandbox_mode, config_json)
                    VALUES (%s, %s, %s, FALSE, TRUE, '{}'::jsonb)
                    ON CONFLICT (provider) DO NOTHING
                    """,
                    (p["provider"], p["display_name"], p["category"]),
                )

            cur.execute("SELECT COUNT(*) AS c FROM vendors")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO vendors (vendor_code, name, vendor_type, contact_name, email, payment_method, currency, notes)
                    VALUES
                        ('VND-001', 'Tanvir Motion Studio', 'freelancer', 'Tanvir Hasan', 'tanvir@motion.example', 'bKash / Bank', 'BDT', 'After Effects 3D motion partner'),
                        ('VND-002', 'Startech Dhaka Gear', 'hardware', 'Sales Desk', 'sales@startech.example', 'Bank EFT', 'BDT', 'NVMe & GPU workstation supplier')
                    """
                )

            cur.execute("SELECT COUNT(*) AS c FROM website_settings")
            if cur.fetchone()["c"] == 0:
                studio_metrics = [
                    {"value": 3.2, "suffix": "M+", "label": "Creator reach", "detail": "Across 9 public channels"},
                    {"value": 420, "suffix": "+", "label": "Video projects", "detail": "Long-form & short-form masters"},
                    {"value": 120, "suffix": "M+", "label": "Total views", "detail": "Across YouTube, Reels & Shorts"},
                    {"value": 48, "suffix": "h", "label": "First-cut turnaround", "detail": "Standard short-form sprint"},
                    {"value": 92, "suffix": "%", "label": "On-time delivery", "detail": "Scheduled weekly cut cadence"},
                    {"value": 4.9, "suffix": "★", "label": "Client rating", "detail": "Consistent retention results"},
                ]
                cur.execute(
                    """
                    INSERT INTO website_settings
                        (id, hero_eyebrow, hero_headline, hero_subheadline, primary_cta_label, primary_cta_url,
                         announcement_banner, default_theme, contact_email, social_links_json, seo_title, seo_description, studio_metrics_json)
                    VALUES
                        (1, 'GLOBAL POST-PRODUCTION STUDIO', 'Stories Cut to Hold Attention.',
                         'Dedicated post-production studio for YouTubers, agencies, and SaaS brands.',
                         'Book a Discovery Call', '/contact',
                         'Q4 Retainer Slots Open — 48h Short-Form & Long-Form Sprints',
                         'dark', 'hello@storyzenic.com',
                         %s, 'StoryZenic Digital — Creator & Brand Video Editing Studio',
                         'High-retention long-form YouTube editing, viral Shorts, and After Effects motion systems.',
                         %s)
                    """,
                    (
                        Jsonb({"youtube": "https://www.youtube.com/@storyzenic", "facebook": "https://www.facebook.com/storyzenic"}),
                        Jsonb(studio_metrics),
                    ),
                )

            cur.execute("SELECT COUNT(*) AS c FROM website_projects")
            if cur.fetchone()["c"] == 0:
                wb_projects = [
                    ("yt-bp-doc", "600mg Every Morning is The Cheapest Anti-Aging Trick", "long-form", "Health & Retention", "Dr. Mitch Rice", "@TheBloodPressureDoc", "https://www.youtube.com/@TheBloodPressureDoc", "503K", "3.7M views", "youtube", "ElHl0zf6aqY", "https://www.youtube.com/watch?v=ElHl0zf6aqY", "https://i.ytimg.com/vi/ElHl0zf6aqY/hqdefault.jpg", "Clear medical visual explainers, retention-first hook pacing, and crisp typography engineered to drive 3.7M+ organic views.", True, 10),
                    ("yt-sanji-viral", "The $30K/Month AI Faceless Shorts Method Nobody's Talking About", "short-form", "Viral Shorts Workflow", "Sanji Nai-Chien", "@Sanji_Chien", "https://www.youtube.com/@Sanji_Chien", "110K", "2.0M views", "youtube", "iJiBJAJRRkk", "https://www.youtube.com/watch?v=iJiBJAJRRkk", "https://i.ytimg.com/vi/iJiBJAJRRkk/hqdefault.jpg", "High-tempo short-form pacing, frame-one visual hooks, and clean motion callouts scaling past 2.0M views.", True, 20),
                    ("yt-mike-obrien", "My 25 Favorite Desk Accessories (Desk Setup Upgrades)", "long-form", "Tech & Product Review", "Mike O'Brien", "@MikeOBrienMedia", "https://www.youtube.com/@MikeOBrienMedia", "671K", "1.8M views", "youtube", "I-xkp0wP7w4", "https://www.youtube.com/watch?v=I-xkp0wP7w4", "https://i.ytimg.com/vi/I-xkp0wP7w4/hqdefault.jpg", "Crisp B-roll rhythm, sleek product callouts, and tight chapter transitions sustaining 1.8M+ view retention.", True, 30),
                    ("yt-joseph-claude", "How to Edit VIRAL Talking Head Videos Using ONLY Claude!", "ai-motion", "AI + Motion Editing", "Joseph | Video Editing", "@josephvideoediting", "https://www.youtube.com/@josephvideoediting", "211K", "332K views", "youtube", "g9xoKm5DEeU", "https://www.youtube.com/watch?v=g9xoKm5DEeU", "https://i.ytimg.com/vi/g9xoKm5DEeU/hqdefault.jpg", "Minimalist high-retention talking-head pacing paired with custom motion graphics and AI-assisted editorial structure.", True, 40),
                    ("yt-steak-butter", "1 Cup Every Morning Naturally Reverses Aging (Chinese Method)", "long-form", "Long-form YouTube", "Steak and Butter Gal", "@steakandbuttergal", "https://www.youtube.com/@steakandbuttergal", "798K", "877K views", "youtube", "SuWo7vVUZsA", "https://www.youtube.com/watch?v=SuWo7vVUZsA", "https://i.ytimg.com/vi/SuWo7vVUZsA/hqdefault.jpg", "33-minute flagship documentary-style cut with steady narrative flow, clean visual callouts, and 877K+ views.", False, 50),
                ]
                for row_p in wb_projects:
                    cur.execute(
                        """
                        INSERT INTO website_projects
                            (slug, title, category, editorial_label, channel_name, channel_handle, channel_url,
                             subscribers, views_label, video_provider, video_id, video_url, thumbnail_url, summary, is_featured, sort_order, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'published')
                        """,
                        row_p,
                    )

            cur.execute("SELECT COUNT(*) AS c FROM website_creators")
            if cur.fetchone()["c"] == 0:
                wb_creators = [
                    ("Steak and Butter Gal", "@steakandbuttergal", "https://www.youtube.com/@steakandbuttergal", "798K", "Subscribers", "YouTube Long-form", "877K-view flagship retention pacing and story flow.", False, 10),
                    ("Mike O'Brien", "@MikeOBrienMedia", "https://www.youtube.com/@MikeOBrienMedia", "671K", "Subscribers", "Tech & Product Review", "1.8M-view tech B-roll rhythm and tight chapter flow.", False, 20),
                    ("Dr. Mitch Rice", "@TheBloodPressureDoc", "https://www.youtube.com/@TheBloodPressureDoc", "503K", "Subscribers", "Health & Medical", "3.7M-view medical explainers built around hook-first structure.", False, 30),
                    ("Kimberly Mitchell", "@FinanciallyPowerful", "https://www.youtube.com/@FinanciallyPowerful", "204K", "Subscribers", "Finance & AI Creator", "591K-view business tutorials with branded motion callouts.", False, 40),
                    ("Anonymous (NDA)", "stealth-partner", "", "4M+", "Subscribers", "White-label Channel", "Dedicated post-production capacity under strict studio NDA.", True, 50),
                ]
                for cr in wb_creators:
                    cur.execute(
                        """
                        INSERT INTO website_creators (name, handle, channel_url, metric, metric_label, niche, summary, is_anonymous, sort_order)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        cr,
                    )

            cur.execute("SELECT COUNT(*) AS c FROM website_services")
            if cur.fetchone()["c"] == 0:
                wb_services = [
                    ("agencies", "Agencies & Studios", "Multi-client editing capacity under your brand.", "Custom Retainer", "48h Turnaround", ["White-label partners", "Dedicated editor pod", "Frame.io QC workflow"], "White-label editing", "/contact", True, 10),
                    ("creators", "Creators & YouTubers", "Long-form retention edits and reframed Shorts/Reels.", "From $2,500/mo", "48h First Cut", ["Long-form retention pacing", "Weekly upload cadence", "Shorts & Reels cutdowns"], "Creator editing", "/contact", False, 20),
                    ("businesses", "Brands & SaaS", "SaaS promo films, VSLs, and founder content.", "From $3,200/mo", "72h Turnaround", ["After Effects UI motion", "SaaS VSLs & launches", "Sound design & color grade"], "Brand editing", "/contact", False, 30),
                ]
                for slug, title, tag, price, tat, feats, cta, href, feat, sort in wb_services:
                    cur.execute(
                        """
                        INSERT INTO website_services (slug, title, tagline, price_label, turnaround_label, features_json, cta_label, cta_href, is_featured, sort_order)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (slug, title, tag, price, tat, Jsonb(feats), cta, href, feat, sort),
                    )

            cur.execute("SELECT COUNT(*) AS c FROM website_testimonials")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO website_testimonials (author_name, author_role, company_or_channel, quote, metric_badge, sort_order)
                    VALUES
                        ('Alex Mercer', 'Executive Producer', 'Financially Powerful Media', 'StoryZenic hits our weekly YouTube retention targets without missing a single upload deadline.', '591K+ Views', 10),
                        ('Bella Vance', 'Creator', 'Steak and Butter Gal', 'Consistent 33-minute documentary pacing and zero friction across revision rounds.', '798K Subs', 20)
                    """
                )

            # Seed Phase 2-4 industry workflow baseline data (idempotent)
            cur.execute(
                "UPDATE deliverables SET sla_paused_at = COALESCE(sla_paused_at, (NOW() AT TIME ZONE 'UTC') - INTERVAL '3 hours') WHERE stage = 'client_review'"
            )
            cur.execute("SELECT COUNT(*) AS c FROM client_style_memory")
            if cur.fetchone()["c"] == 0 and c1_id:
                cur.execute(
                    """
                    INSERT INTO client_style_memory (client_id, category, rule_title, content, source, created_by)
                    VALUES
                        (%s, 'hook', '3-Second Cold Open Hook', 'Start every documentary cut with a kinetic chart zoom and rhetorical tension line in the first 3 seconds.', 'seed', %s),
                        (%s, 'fonts', 'Approved Kinetic Typography', 'Use Space Grotesk Bold for key financial callout numbers in #FFF33E over dark matte card backing.', 'seed', %s)
                    """,
                    (c1_id, user_ids["pm@storyzenic.com"], c1_id, user_ids["pm@storyzenic.com"]),
                )

            cur.execute("SELECT COUNT(*) AS c FROM review_comments")
            if cur.fetchone()["c"] == 0:
                cur.execute("SELECT id FROM deliverables ORDER BY id LIMIT 1")
                d_row = cur.fetchone()
                if d_row:
                    cur.execute(
                        """
                        INSERT INTO review_comments (deliverable_id, timecode_sec, timecode_label, author_type, author_id, author_name, body, category)
                        VALUES
                            (%s, 14.0, '00:14', 'client', NULL, 'Financially Powerful', %s, 'vfx'),
                            (%s, 82.0, '01:22', 'internal', %s, 'Studio PM', 'Lower SFX riser by -3dB under voiceover entrance.', 'sound')
                        """,
                        (d_row["id"], "Punch in 15% closer on the Federal Reserve gold bar chart.", d_row["id"], user_ids["pm@storyzenic.com"]),
                    )

            cur.execute("SELECT COUNT(*) AS c FROM asset_bookings")
            if cur.fetchone()["c"] == 0:
                cur.execute("SELECT id FROM hardware_assets ORDER BY id LIMIT 1")
                hw_row = cur.fetchone()
                if hw_row and "editor@storyzenic.com" in emp_ids:
                    cur.execute(
                        """
                        INSERT INTO asset_bookings (asset_id, employee_id, project_title, start_at, end_at, status, notes, booked_by)
                        VALUES (%s, %s, 'EP14 4K Color Pass & Render', (NOW() AT TIME ZONE 'UTC') + INTERVAL '2 hours', (NOW() AT TIME ZONE 'UTC') + INTERVAL '6 hours', 'confirmed', 'DaVinci Resolve RTX 4090 session', %s)
                        """,
                        (hw_row["id"], emp_ids["editor@storyzenic.com"], user_ids["pm@storyzenic.com"]),
                    )

            cur.execute("SELECT COUNT(*) AS c FROM calendar_events")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO calendar_events (title, category, start_at, end_at, location_or_link, notes, created_by)
                    VALUES
                        ('Weekly Production Standup', 'team_standup', (NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day', (NOW() AT TIME ZONE 'UTC') + INTERVAL '1 day 1 hour', 'Google Meet', 'Review active YouTube cuts & bottlenecks', %s),
                        ('Quant Alpha Discovery Call', 'discovery_call', (NOW() AT TIME ZONE 'UTC') + INTERVAL '2 days', (NOW() AT TIME ZONE 'UTC') + INTERVAL '2 days 1 hour', 'https://meet.google.com/sz-disc', 'Long-form documentary package walkthrough', %s),
                        ('Q4 Flagship Color Grading Review', 'internal_review', (NOW() AT TIME ZONE 'UTC') + INTERVAL '3 days', (NOW() AT TIME ZONE 'UTC') + INTERVAL '3 days 2 hours', 'Edit Bay 1', 'Check final LUT consistency', %s)
                    """,
                    (user_ids["pm@storyzenic.com"], user_ids["bd@storyzenic.com"], user_ids["pm@storyzenic.com"]),
                )

            cur.execute("SELECT COUNT(*) AS c FROM custom_field_definitions")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO custom_field_definitions (entity_type, field_key, label, field_type, options_json, is_required, is_active)
                    VALUES ('deliverable', 'target_aspect_ratio', 'Target Aspect Ratio', 'select', '["16:9 YouTube","9:16 Shorts","1:1 Square"]'::jsonb, FALSE, TRUE)
                    ON CONFLICT (entity_type, field_key) DO NOTHING
                    """
                )

            cur.execute("SELECT COUNT(*) AS c FROM email_campaigns")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO email_campaigns (name, subject, preview_text, body_text, target_segment, email_provider, status, created_by)
                    VALUES
                        ('Q4 YouTube Retention Audit', 'Quick retention cut idea for {{brand_name}}', '48h creator edit sprint slots open', 'Hi {{lead_name}},\n\nLoved your recent uploads on {{brand_name}}. We put together a custom retention edit framework tailored to {{service_interest}}.\n\nBest,\n{{owner_name}}', 'all_leads', 'resend', 'draft', %s)
                    """,
                    (user_ids["bd@storyzenic.com"],),
                )

            cur.execute("SELECT COUNT(*) AS c FROM email_sequences")
            if cur.fetchone()["c"] == 0:
                cur.execute(
                    """
                    INSERT INTO email_sequences (name, description, trigger_type, email_provider, is_active, created_by)
                    VALUES ('Creator Outbound 3-Step', 'Day 0 intro + Day 3 sample cut + Day 7 case study', 'lead_created', 'resend', TRUE, %s)
                    RETURNING id
                    """,
                    (user_ids["bd@storyzenic.com"],),
                )
                sq_id = cur.fetchone()["id"]
                for step_ord, ddays, subj, btxt in [
                    (1, 0, "Retention editing idea for {{brand_name}}", "Hi {{lead_name}}, noticed great momentum on {{brand_name}}."),
                    (2, 3, "Free 60s sample cut for {{brand_name}}", "Quick follow-up — happy to edit a 60s cold open sample for {{brand_name}}."),
                    (3, 7, "How creators scale 48h YouTube delivery", "Sharing a quick breakdown of our 48h post-production turnaround."),
                ]:
                    cur.execute(
                        "INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text) VALUES (%s, %s, %s, %s, %s)",
                        (sq_id, step_ord, ddays, subj, btxt),
                    )

            cur.execute("SELECT COUNT(*) AS c FROM client_onboarding_checklists")
            if cur.fetchone()["c"] == 0 and c1_id:
                for sk, stitle, sorder, isd in [
                    ("drive_folder", "Google Drive Raw Footage & Export Folders Provisioned", 10, True),
                    ("brand_style_memory", "Brand Guidelines, LUTs & Editing Style Memory Captured", 20, True),
                    ("review_channel", "Client Review Channel & Drive Access Shared", 30, False),
                    ("kickoff_call", "Creative Kickoff Call Scheduled on Master Calendar", 40, False),
                    ("deposit_settled", "Deposit Invoice Settled & Producer Assigned", 50, True),
                ]:
                    cur.execute(
                        """
                        INSERT INTO client_onboarding_checklists (client_id, step_key, title, sort_order, is_done)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (client_id, step_key) DO NOTHING
                        """,
                        (c1_id, sk, stitle, sorder, isd),
                    )

            cur.execute("SELECT to_regclass('public.goal_periods') AS gp, to_regclass('public.work_templates') AS wt")
            tcheck = cur.fetchone() or {}
            if tcheck.get("gp"):
                cur.execute("SELECT COUNT(*) AS c FROM goal_periods")
                if cur.fetchone()["c"] == 0:
                    cur.execute(
                        """
                        INSERT INTO goal_periods (label, starts_on, ends_on, status)
                        VALUES ('Q4 2026', '2026-10-01', '2026-12-31', 'active')
                        """
                    )
            if tcheck.get("wt"):
                cur.execute("SELECT COUNT(*) AS c FROM work_templates")
                if cur.fetchone()["c"] == 0:
                    cur.execute(
                        """
                        INSERT INTO work_templates (name, project_type, description, is_active, created_by)
                        VALUES ('YouTube Long-Form Standard', 'retainer_monthly', 'Standard edit + milestone flow', TRUE, %s)
                        RETURNING id
                        """,
                        (user_ids["pm@storyzenic.com"],),
                    )
                    wt_id = cur.fetchone()["id"]
                    cur.execute(
                        """
                        INSERT INTO work_template_items (template_id, item_key, item_kind, title, offset_working_days, duration_working_days, depends_on_item_keys, sort_order)
                        VALUES
                            (%s, 'cut1', 'deliverable', 'Main Edit Cut', 0, 2, '{}', 10),
                            (%s, 'final', 'milestone', 'Final Delivery Milestone', 2, 1, '{cut1}', 20)
                        """,
                        (wt_id, wt_id),
                    )

            cur.execute("SELECT to_regclass('public.lead_scoring_rules') AS lsr, to_regclass('public.organizations') AS org")
            p5check = cur.fetchone() or {}
            if p5check.get("lsr"):
                cur.execute("SELECT COUNT(*) AS c FROM lead_scoring_rules")
                if cur.fetchone()["c"] == 0:
                    cur.execute(
                        """
                        INSERT INTO lead_scoring_rules (name, attribute, operator, value_json, points, is_active, sort_order, created_by)
                        VALUES
                            ('Mid/Macro/Mega Subscriber Tier', 'organization.subscriber_tier', 'in', '["mid", "macro", "mega"]'::jsonb, 25, TRUE, 10, %s),
                            ('Budget >= $2,000', 'lead.estimated_budget_usd', 'gte', '2000'::jsonb, 30, TRUE, 20, %s),
                            ('Verified Contact Email', 'person.email_unverified', 'eq', 'false'::jsonb, 15, TRUE, 30, %s)
                        """,
                        (user_ids["owner@storyzenic.com"], user_ids["owner@storyzenic.com"], user_ids["owner@storyzenic.com"]),
                    )
            if p5check.get("org"):
                cur.execute(
                    """
                    INSERT INTO organizations (name, kind, primary_domain, channel_url, subscriber_count, niche, owner_user_id, source, lifecycle)
                    VALUES ('Quant Alpha Media', 'creator', 'quantalpha.example', 'https://youtube.com/@quantalpha', 320000, 'Finance Documentary', %s, 'seed', 'prospect')
                    ON CONFLICT (primary_domain) WHERE primary_domain IS NOT NULL AND merged_into_id IS NULL DO NOTHING
                    """,
                    (user_ids["bd@storyzenic.com"],),
                )
                cur.execute("SELECT id FROM organizations WHERE primary_domain = 'quantalpha.example' LIMIT 1")
                qorg = cur.fetchone()
                if qorg:
                    cur.execute("UPDATE leads SET organization_id = %s WHERE brand_name = 'Quant Alpha Media' AND organization_id IS NULL", (qorg["id"],))

            conn.commit()
    from app import create_app

    seed_app = create_app({"DATABASE_URL": dsn, "TESTING": True})
    with seed_app.app_context():
        try:
            from app.blueprints.enterprise import sync_sops_to_wiki
            sync_sops_to_wiki()
        except Exception:
            logger.warning("SOP wiki sync failed during seed", exc_info=True)
        try:
            from app.settings_engine import seed_default_module_settings
            seed_default_module_settings()
        except Exception:
            logger.warning("Default module settings seed failed", exc_info=True)
    if issued_credentials:
        print("Demo credentials generated for this run (shown once, store them now):")
        for label, secret in issued_credentials:
            print(f"  {label}: {secret}")
    print("Seed completed successfully.")


if __name__ == "__main__":
    run_seed()
