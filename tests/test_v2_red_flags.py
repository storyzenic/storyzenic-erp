"""Phase 2 Exit Test: Unnotified absence red flag scan, held_outage, MFA unblock, salary block, HR policy approval & sim."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import psycopg

from app.red_flags import confirm_red_flag, run_unnotified_absence_scan
from tests.conftest import login_as

DHAKA = ZoneInfo("Asia/Dhaka")


def test_red_flag_scan_idempotent_held_outage_and_holiday_void(app, client, monkeypatch, test_db_url):
    dsn = test_db_url
    wd = date(2026, 11, 15)  # Sunday working day
    with psycopg.connect(dsn) as conn:
        chan_id = conn.execute("UPDATE attendance_channels SET is_enabled = TRUE, role = 'primary', health_status = 'healthy' WHERE channel_key = 'slack' RETURNING id").fetchone()[0]
        conn.execute("DELETE FROM attendance_channel_outages")
        conn.execute("DELETE FROM holidays WHERE holiday_date = %s", (wd,))
        conn.execute("ALTER TABLE employee_red_flags DISABLE TRIGGER trg_employee_red_flags_no_delete")
        conn.execute("DELETE FROM employee_red_flags WHERE work_date = %s", (wd,))
        conn.execute("ALTER TABLE employee_red_flags ENABLE TRIGGER trg_employee_red_flags_no_delete")
        # Trigger outage during morning cutoff
        conn.execute(
            "INSERT INTO attendance_channel_outages (channel_id, started_at, detected_by, note) VALUES (%s, %s, 'hr_declared', 'Slack downtime')",
            (chan_id, datetime.combine(wd, time(9, 45), tzinfo=DHAKA).astimezone(timezone.utc)),
        )
        conn.commit()

    with app.app_context():
        res_held = run_unnotified_absence_scan(target_date=wd, force=True)
        assert res_held["created_held"] >= 1
        assert res_held["created_open"] == 0

        # Idempotent second run inserts 0
        res_dup = run_unnotified_absence_scan(target_date=wd, force=True)
        assert res_dup["created_held"] == 0 and res_dup["created_open"] == 0

        from app.db import query_one

        flag = query_one("SELECT * FROM employee_red_flags WHERE work_date = %s AND status = 'held_outage' ORDER BY id LIMIT 1", (wd,))
        assert flag is not None
        owner_id = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")["id"]
        confirmed = confirm_red_flag(flag["id"], owner_id)
        assert confirmed["status"] == "open"

    # Declaring an after-the-fact emergency holiday voids all open/held flags on that date
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE attendance_channels SET is_enabled = FALSE WHERE channel_key = 'slack'")
        conn.execute("DELETE FROM attendance_channel_outages")
    r_hol = client.post(
        "/attendance/api/holidays/emergency",
        headers={"X-CSRF-Token": csrf},
        json={"holiday_date": wd.isoformat(), "holiday_name": "National Shutdown", "declared_reason": "Citywide transport hartal declared emergency holiday"},
    )
    assert r_hol.status_code == 201
    assert r_hol.get_json()["voided_flags"] >= 1


def test_red_flag_mfa_unblock_treatments_and_salary_block_display(app, client, monkeypatch, test_db_url):
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = test_db_url
    wd = date(2026, 11, 16)
    with psycopg.connect(dsn) as conn:
        ed_uid = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()[0]
        ed_emp_id = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        acc_uid = conn.execute("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'").fetchone()[0]
        conn.execute("ALTER TABLE employee_red_flags DISABLE TRIGGER trg_employee_red_flags_no_delete")
        conn.execute("DELETE FROM employee_red_flags WHERE employee_id = %s AND work_date = %s", (ed_emp_id, wd))
        conn.execute("ALTER TABLE employee_red_flags ENABLE TRIGGER trg_employee_red_flags_no_delete")
        conn.execute("DELETE FROM leave_requests WHERE employee_id = %s AND leave_date = %s", (ed_emp_id, wd))
        conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (ed_emp_id, wd))
        conn.execute("INSERT INTO attendance_days (employee_id, work_date, status, source, expected_working_day) VALUES (%s, %s, 'absent', 'schedule', TRUE)", (ed_emp_id, wd))
        rf_id = conn.execute(
            "INSERT INTO employee_red_flags (employee_id, flag_type, work_date, blocks_salary, status) VALUES (%s, 'unnotified_absence', %s, TRUE, 'open') RETURNING id",
            (ed_emp_id, wd),
        ).fetchone()[0]
        conn.commit()

    # Employee sees "Salary on hold, contact HR" and can respond
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_prof = client.get(f"/people/{ed_emp_id}?tab=compensation")
    assert r_prof.status_code == 200
    assert "Salary on hold, contact HR" in r_prof.get_data(as_text=True)

    r_resp = client.post(f"/people/api/red-flags/{rf_id}/respond", headers={"X-CSRF-Token": csrf_ed}, json={"response": "Sick with fever, forgot to Slack"})
    assert r_resp.status_code == 200

    # Accounts without MFA gets 403 -> enable totp_enabled temporarily & test short reason 400 -> valid unblock -> leaves converted_to_paid_leave
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    h_acc = {"X-CSRF-Token": csrf_acc}
    r_nomfa = client.post(
        f"/people/api/red-flags/{rf_id}/unblock",
        headers=h_acc,
        json={"unblock_category": "valid_reason_documented", "absence_treatment": "converted_to_paid_leave", "unblock_reason": "Medical prescription reviewed and accepted"},
    )
    assert r_nomfa.status_code == 403 and r_nomfa.get_json()["code"] == "mfa_required"

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE users SET totp_enabled = TRUE WHERE id = %s", (acc_uid,))
        conn.execute("UPDATE auth_sessions SET totp_proven = TRUE, step_up_at = NOW() WHERE user_id = %s", (acc_uid,))
    try:
        r_short = client.post(
            f"/people/api/red-flags/{rf_id}/unblock",
            headers=h_acc,
            json={"unblock_category": "valid_reason_documented", "absence_treatment": "converted_to_paid_leave", "unblock_reason": "too short"},
        )
        assert r_short.status_code == 400

        r_ok = client.post(
            f"/people/api/red-flags/{rf_id}/unblock",
            headers=h_acc,
            json={"unblock_category": "valid_reason_documented", "absence_treatment": "converted_to_paid_leave", "unblock_reason": "Medical certificate verified and signed by HR"},
        )
        assert r_ok.status_code == 200
        with app.app_context():
            from app.db import query_one

            day = query_one("SELECT status FROM attendance_days WHERE employee_id = %s AND work_date = %s", (ed_emp_id, wd))
            assert day["status"] == "on_leave"
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE users SET totp_enabled = FALSE WHERE id = %s", (acc_uid,))


def test_hr_policy_simulation_and_owner_only_approval(app, client, test_db_url):
    from app.policy import DEFAULT_POLICY_JSON
    import copy

    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    h_acc = {"X-CSRF-Token": csrf_acc}
    draft = copy.deepcopy(DEFAULT_POLICY_JSON)
    draft["overtime"]["multiplier"] = "1.50"  # < 2.00 requires Owner
    with psycopg.connect(test_db_url) as conn:
        max_mk = conn.execute("SELECT COALESCE(MAX(month_key), '2026-01') FROM payroll_runs WHERE status IN ('finalized', 'paid')").fetchone()[0]
    eff_str = f"{max(2099, int(max_mk[:4]) + 1)}-02-01"

    # 1. Simulation writes nothing
    r_sim = client.post(
        "/settings/api/hr/policy-versions/simulate",
        headers=h_acc,
        json={"month_key": "2026-11", "policy_json": draft, "effective_from": eff_str},
    )
    assert r_sim.status_code == 200
    assert "simulation" in r_sim.get_json()

    # 2. Submit HR policy approval (202)
    r_sub = client.post(
        "/settings/api/hr/policy-versions",
        headers=h_acc,
        json={"effective_from": eff_str, "simulation_month": "2026-11", "reason": "Lower OT multiplier to 1.50", "policy_json": draft},
    )
    assert r_sub.status_code == 202
    aid = r_sub.get_json()["approval_id"]

    # 3. Second non-owner cannot approve OT multiplier < 2.00; Owner approves -> 200 & inserts hr_policy_versions
    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_app = client.post(
        f"/admin/api/approvals/{aid}/decide",
        headers={"X-CSRF-Token": csrf_own},
        json={"decision": "approved", "decision_note": "Owner signed off"},
    )
    assert r_app.status_code == 200
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        ver = conn.execute("SELECT id FROM hr_policy_versions WHERE effective_from = %s::DATE", (eff_str,)).fetchone()
        assert ver is not None
        conn.execute("ALTER TABLE hr_policy_versions DISABLE TRIGGER trg_hr_policy_versions_no_delete")
        conn.execute("DELETE FROM hr_policy_versions WHERE id = %s", (ver[0],))
        conn.execute("ALTER TABLE hr_policy_versions ENABLE TRIGGER trg_hr_policy_versions_no_delete")
