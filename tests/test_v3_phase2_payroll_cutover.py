"""ERP v3 Phase 2 tests: Incentive tiers (default & Sakib), Rakib March example, Payroll v2 integration, Settings & Attendance Shadow Diff."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import psycopg

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def test_tier_threshold_boundaries_default_and_sakib(app):
    with app.app_context():
        from app.db import db_cursor
        from app.gamification import compute_tier_for_points, resolve_employee_scheme

        with db_cursor(commit=True) as cur:
            # Default scheme thresholds: 39, 40, 50, 60, 79, 80, 100
            cur.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'")
            ed1_id = int(cur.fetchone()["id"])
            _, def_tiers = resolve_employee_scheme(cur, ed1_id, date(2034, 3, 31))
            for pts, exp_bdt in [
                (39, 0),
                (40, 2000),
                (42, 2000),
                (50, 4000),
                (60, 7000),
                (79, 7000),
                (80, 10000),
                (100, 13000),
            ]:
                reached, _, _ = compute_tier_for_points(def_tiers, Decimal(str(pts)))
                actual = int(reached["amount_bdt"]) if reached else 0
                assert actual == exp_bdt, f"Default tier mismatch at {pts} pts"

            # Sakib custom scheme: create Sakib employee + seed custom scheme 200->5000, 250->10000
            cur.execute(
                """
                INSERT INTO employees (employee_code, full_name, work_email, status)
                VALUES ('SZ-901', 'Sakib Al Hasan', 'sakib.test@storyzenic.com', 'active')
                RETURNING id
                """
            )
            sakib_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO incentive_schemes (name, employee_id, effective_from, is_active)
                VALUES ('Sakib Custom Tiers', %s, '2026-01-01', TRUE)
                RETURNING id
                """,
                (sakib_id,),
            )
            s_id = int(cur.fetchone()["id"])
            cur.executemany(
                "INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt) VALUES (%s, %s, %s, %s, %s)",
                [
                    (s_id, 3, "Tier 3 (200+ pts)", Decimal("200"), Decimal("5000")),
                    (s_id, 4, "Tier 4 (250+ pts)", Decimal("250"), Decimal("10000")),
                ],
            )
            _, sakib_tiers = resolve_employee_scheme(cur, sakib_id, date(2034, 3, 31))
            for pts, exp_bdt in [(100, 0), (199, 0), (200, 5000), (205, 5000), (250, 10000)]:
                reached, _, _ = compute_tier_for_points(sakib_tiers, Decimal(str(pts)))
                actual = int(reached["amount_bdt"]) if reached else 0
                assert actual == exp_bdt, f"Sakib tier mismatch at {pts} pts"


def test_rakib_march_worked_example_payroll_on_vs_shadow_pdf_and_void(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    month_key = "2034-03"
    next_month = "2034-04"

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        ed1_id = conn.execute(
            """
            INSERT INTO employees (employee_code, full_name, work_email, department, employment_type, status)
            VALUES ('SZ-RAKIB', 'Rakib Editor', 'rakib.march@storyzenic.com', 'Production', 'in_house', 'active')
            RETURNING id
            """
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO pay_profiles
                (employee_id, pay_type, base_amount, currency, attendance_affects_pay, per_project_basis, per_project_rate, earning_trigger, effective_from, status, created_by, approved_by)
            VALUES (%s, 'fixed', 25000.00, 'BDT', TRUE, NULL, 0.00, 'final_delivery', '2026-01-01', 'active', %s, %s)
            """,
            (ed1_id, acc_id, owner_id),
        )
        # Clean stray pending deductions on inactive profiles just like v2 payroll tests
        conn.execute("UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')")

    # Points payroll finalizes a month only after it has ended.
    monkeypatch.setattr("app.payroll_engine.today_dhaka", lambda: date(2034, 5, 3))

    # Seed Rakib example: 42 confirmed pts in March 2034 + 6 provisional pts delivered Mar 31 (confirmed Apr 2)
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.payroll_engine import compute_month_plan, create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run
        from app.pdf_engine import build_payslip_pdf

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO point_awards (employee_id, source_kind, source_id, work_type_key, points, state, delivered_at, confirmed_at,
                                          created_engine_mode, confirmed_engine_mode)
                VALUES
                    (%s, 'adjustment', 910001, 'adjustment', 42.00, 'confirmed', '2034-03-15T10:00:00Z', '2034-03-20T10:00:00Z', 'on', 'on'),
                    (%s, 'adjustment', 910002, 'adjustment', 6.00,  'confirmed', '2034-03-31T10:00:00Z', '2034-04-02T10:00:00Z', 'on', 'on')
                """,
                (ed1_id, ed1_id),
            )

        # In SHADOW mode, NO incentive line is written into payroll plan or draft run
        monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")
        with db_cursor(commit=False) as cur:
            plan_shadow = compute_month_plan(cur, month_key)
        ed1_shadow = next(e for e in plan_shadow["employees"] if e["employee"]["id"] == ed1_id)
        assert not any("Performance incentive" in ln.get("description_en", "") for ln in ed1_shadow["lines"])

        # Switch to ON mode: 42 pts -> Tier 1 -> 2,000 BDT in March; April 2 award excluded from March
        monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
        with db_cursor(commit=False) as cur:
            plan_on = compute_month_plan(cur, month_key)
        ed1_on = next(e for e in plan_on["employees"] if e["employee"]["id"] == ed1_id)
        inc_lines = [ln for ln in ed1_on["lines"] if "Performance incentive" in ln.get("description_en", "")]
        assert len(inc_lines) == 1
        assert float(inc_lines[0]["amount_bdt"]) == 2000.0
        assert inc_lines[0]["description_en"] == "Performance incentive (42 pts)"
        assert plan_on["inputs_sha256"] != plan_shadow["inputs_sha256"]

        # Draft -> Verify -> Finalize March payroll run
        with db_cursor(commit=True) as cur:
            run, _, _ = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            run_v = verify_draft_run(cur, run["id"], acc_id)
            run_fin = finalize_verified_run(cur, run_v["id"], owner_id)
            run_id = run_fin["id"]

        # Verify pay_item created & stamped, point_award counted, balanced journal, and PDF payslip label
        pi = query_one(
            """
            SELECT * FROM pay_items
            WHERE payroll_run_id = %s AND employee_id = %s AND bonus_or_deduction_kind = 'points_incentive'
            """,
            (run_id, ed1_id),
        )
        assert pi is not None
        assert pi["source_type"] == "bonus"
        assert float(pi["amount_bdt"]) == 2000.0
        assert pi["status"] == "accrued"

        aw_mar = query_one("SELECT state, counted_in_run_id FROM point_awards WHERE source_id = 910001")
        aw_apr = query_one("SELECT state, counted_in_run_id FROM point_awards WHERE source_id = 910002")
        assert aw_mar["counted_in_run_id"] == run_id
        assert aw_apr["counted_in_run_id"] is None

        j_chk = query_one(
            "SELECT SUM(debit_bdt) AS d, SUM(credit_bdt) AS c FROM journal_lines WHERE journal_entry_id = %s",
            (run_fin["journal_entry_id"],),
        )
        assert j_chk["d"] == j_chk["c"]

        ps_full = query_one("SELECT * FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run_id, ed1_id))
        emp_row = query_one("SELECT * FROM employees WHERE id = %s", (ed1_id,))
        from app.db import query_all
        rl_rows = query_all("SELECT * FROM payroll_run_lines WHERE payroll_run_id = %s AND employee_id = %s ORDER BY seq", (run_id, ed1_id))
        pdf_bytes = build_payslip_pdf(ps_full, emp_row, run_fin, run_lines=rl_rows)
        assert pdf_bytes.startswith(b"%PDF")
        labels = [ln.get("description_en") for ln in rl_rows]
        assert "Performance incentive (42 pts)" in labels

    # Void March payroll run via dual-control void-request + approval -> releases March award & voids points_incentive pay_item
    csrf_acc = login_as(client, *ACCOUNTS)
    r_void_req = client.post(
        f"/payroll/api/runs/{run_id}/void-request",
        headers=_h(csrf_acc),
        json={"reason": "Testing Phase 2 void release of point awards"},
    )
    assert r_void_req.status_code == 201
    void_app_id = r_void_req.get_json()["approval_id"]

    with app.app_context():
        from app.approvals import decide_approval

        decide_approval(void_app_id, owner_id, "approved", "Approved void for Phase 2 release check")

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.payroll_engine import compute_month_plan

        assert query_one("SELECT counted_in_run_id FROM point_awards WHERE source_id = 910001")["counted_in_run_id"] is None
        assert query_one("SELECT status FROM pay_items WHERE id = %s", (pi["id"],))["status"] == "voided"
        assert query_one("SELECT event_type FROM point_award_events WHERE point_award_id = (SELECT id FROM point_awards WHERE source_id = 910001) ORDER BY id DESC LIMIT 1")["event_type"] == "payroll_released"

        # Rebuild March plan -> still exactly 2000 BDT (NOT 4000 BDT double-count)
        with db_cursor(commit=False) as cur:
            plan_after_void = compute_month_plan(cur, month_key)
        ed1_after = next(e for e in plan_after_void["employees"] if e["employee"]["id"] == ed1_id)
        inc_after = [ln for ln in ed1_after["lines"] if "Performance incentive" in ln.get("description_en", "")]
        assert len(inc_after) == 1
        assert float(inc_after[0]["amount_bdt"]) == 2000.0

        # Red-flag salary block holds entire net salary (including incentive) when blocks_salary=TRUE, then re-finalize replacement March run
        from app.red_flags import create_manual_red_flag

        create_manual_red_flag(ed1_id, "manual_hr", "Test salary hold", owner_id, work_date=date(2034, 3, 10), blocks_salary=True)
        with db_cursor(commit=True) as cur:
            run2, _, plan_held = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            run2_v = verify_draft_run(cur, run2["id"], acc_id)
            finalize_verified_run(cur, run2_v["id"], owner_id)
        ed1_held = next(e for e in plan_held["employees"] if e["employee"]["id"] == ed1_id)
        assert ed1_held["payout_held"] is True

        # April plan sees only the 6 pts confirmed on Apr 2 (now that March's 42 pts are counted) -> below tier 40 -> 0 BDT
        with db_cursor(commit=False) as cur:
            plan_apr = compute_month_plan(cur, next_month)
        ed1_apr = next(e for e in plan_apr["employees"] if e["employee"]["id"] == ed1_id)
        assert not any("Performance incentive" in ln.get("description_en", "") for ln in ed1_apr["lines"])


def test_incentive_scheme_change_owner_dual_control_and_gamification_settings(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")

    # Settings API exposes gamification.auto_confirm_days and queues approval on change
    csrf_own = login_as(client, *OWNER)
    r_get = client.get("/settings/api/gamification")
    assert r_get.status_code == 200
    assert r_get.get_json()["settings"]["auto_confirm_days"] == 7

    r_patch = client.post(
        "/settings/api/gamification",
        headers=_h(csrf_own),
        json={"settings": {"auto_confirm_days": 5}, "reason": "Shorten auto-confirm window to 5 days"},
    )
    assert r_patch.status_code == 202

    # POST /settings/api/incentive-schemes by Accounts -> queued 202 -> Owner must approve (non-owner blocked)
    csrf_acc = login_as(client, *ACCOUNTS)
    # Give accounts people.approve temporarily or let PM request & check Owner-in-pair rule
    csrf_pm = login_as(client, *PM)
    r_pm_req = client.post(
        "/settings/api/incentive-schemes",
        headers=_h(csrf_pm),
        json={
            "name": "Q4 Boost Tiers",
            "effective_from": "2034-06-01",
            "tiers": [
                {"tier_number": 1, "label": "Tier 1 (30+ pts)", "min_points": 30, "amount_bdt": 1500},
                {"tier_number": 2, "label": "Tier 2 (60+ pts)", "min_points": 60, "amount_bdt": 5500},
            ],
            "reason": "Seasonal Q4 tier change",
        },
    )
    # PM does not have people.approve -> 403; Owner creates -> 202
    assert r_pm_req.status_code == 403

    csrf_own = login_as(client, *OWNER)
    r_own_req = client.post(
        "/settings/api/incentive-schemes",
        headers=_h(csrf_own),
        json={
            "name": "Q4 Boost Tiers",
            "effective_from": "2034-06-01",
            "tiers": [
                {"tier_number": 1, "label": "Tier 1 (30+ pts)", "min_points": 30, "amount_bdt": 1500},
                {"tier_number": 2, "label": "Tier 2 (60+ pts)", "min_points": 60, "amount_bdt": 5500},
            ],
            "reason": "Seasonal Q4 tier change",
        },
    )
    assert r_own_req.status_code == 202
    app_id = r_own_req.get_json()["pending_approval_id"]

    # Accounts (superadmin? no, has admin.approve; Owner is creator so Owner is in pair) approves
    csrf_acc = login_as(client, *ACCOUNTS)
    r_app = client.post(f"/admin/api/approvals/{app_id}/decide", headers=_h(csrf_acc), json={"decision": "approved"})
    assert r_app.status_code == 200

    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=False) as cur:
            from app.gamification import resolve_employee_scheme

            scheme, tiers = resolve_employee_scheme(cur, 1, date(2034, 6, 15))
            assert scheme["name"] == "Q4 Boost Tiers"
            assert [float(t["min_points"]) for t in tiers] == [30.0, 60.0]


def test_attendance_shadow_diff_endpoint(app, client, test_db_url):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        ed1_id = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]
        conn.execute(
            """
            INSERT INTO attendance_days (employee_id, work_date, status, worked_minutes, late_minutes)
            VALUES (%s, '2034-03-04', 'present', 480, 0)
            ON CONFLICT (employee_id, work_date) DO NOTHING
            """,
            (ed1_id,),
        )

    # Editor lacks attendance.approve -> 403
    login_as(client, *EDITOR)
    r_ed = client.get("/attendance/api/v2/shadow-diff?month=2034-03")
    assert r_ed.status_code == 403

    # Owner gets structured shadow diff comparing legacy vs v2
    login_as(client, *OWNER)
    r_ok = client.get("/attendance/api/v2/shadow-diff?month=2034-03")
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body["ok"] is True
    assert body["total_days_checked"] >= 1
    assert isinstance(body["diff_count"], int)
    assert isinstance(body["diffs"], list)
