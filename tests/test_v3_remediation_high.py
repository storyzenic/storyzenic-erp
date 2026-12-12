"""ERP v3 audit remediation (ADR-051), High findings H1 to H4.

H1: payroll incentive is bounded to one payroll month, sub-tier points are stamped and never roll over, and points
    created or confirmed in GAMIFICATION_ENGINE=shadow never pay out after switching to 'on'.
H2: /api/v1 refresh tokens die with the session version (password change, MFA reset) and a replayed rotated token
    revokes its whole family.
H3: a refreshed access token keeps the original login time, so step-up on approvals needs a fresh login.
H4: the weekly CEO report finance block is stripped server-side without accounting.view.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
NATIVE = {"X-SZ-Client": "native"}


def _mk_paid_employee(test_db_url: str, code: str, email: str) -> int:
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = %s", (ACCOUNTS[0],)).fetchone()[0]
        owner_id = conn.execute("SELECT id FROM users WHERE email = %s", (OWNER[0],)).fetchone()[0]
        emp_id = conn.execute(
            """
            INSERT INTO employees (employee_code, full_name, work_email, department, employment_type, status)
            VALUES (%s, %s, %s, 'Production', 'in_house', 'active')
            RETURNING id
            """,
            (code, f"Remediation {code}", email),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO pay_profiles
                (employee_id, pay_type, base_amount, currency, attendance_affects_pay, per_project_basis, per_project_rate,
                 earning_trigger, effective_from, status, created_by, approved_by)
            VALUES (%s, 'fixed', 20000.00, 'BDT', TRUE, NULL, 0.00, 'final_delivery', '2026-01-01', 'active', %s, %s)
            """,
            (emp_id, acc_id, owner_id),
        )
        # A per-employee scheme keeps these tests independent of the global default other suites may replace.
        scheme_id = conn.execute(
            "INSERT INTO incentive_schemes (name, employee_id, effective_from, is_active) VALUES (%s, %s, '2026-01-01', TRUE) RETURNING id",
            (f"Remediation {code}", emp_id),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt) VALUES "
            "(%s, 1, 'Tier 1 (40+ pts)', 40, 2000), (%s, 2, 'Tier 2 (50+ pts)', 50, 4000)",
            (scheme_id, scheme_id),
        )
        conn.execute(
            "UPDATE pay_items SET status = 'voided' WHERE status = 'approved' AND payroll_run_id IS NULL AND source_type = 'deduction' "
            "AND employee_id NOT IN (SELECT employee_id FROM pay_profiles WHERE status = 'active')"
        )
    return int(emp_id)


def _seed_award(test_db_url: str, emp_id: int, source_id: int, points: str, confirmed_at: str, created_mode: str | None, confirmed_mode: str | None) -> None:
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO point_awards (employee_id, source_kind, source_id, work_type_key, points, state, delivered_at, confirmed_at,
                                      created_engine_mode, confirmed_engine_mode)
            VALUES (%s, 'adjustment', %s, 'adjustment', %s, 'confirmed', %s, %s, %s, %s)
            """,
            (emp_id, source_id, Decimal(points), confirmed_at, confirmed_at, created_mode, confirmed_mode),
        )


def _incentive_lines(plan: dict, emp_id: int) -> list[dict]:
    emp = next((e for e in plan["employees"] if e["employee"]["id"] == emp_id), None)
    if emp is None:
        return []
    return [ln for ln in emp["lines"] if "Performance incentive" in ln.get("description_en", "")]


# ---------------------------------------------------------------------------------------------------------------- H1
def test_h1_sub_tier_points_are_stamped_and_never_roll_into_next_month(app, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    monkeypatch.setattr("app.payroll_engine.today_dhaka", lambda: date(2035, 7, 3))  # June 2035 has ended
    emp_id = _mk_paid_employee(test_db_url, "SZ-H1-ROLL", "h1.roll@storyzenic.com")
    # 30 pts in June 2035 and 30 pts in July 2035: each month is below Tier 1 (40). Rolling over would pay 7,000 BDT.
    _seed_award(test_db_url, emp_id, 930001, "30.00", "2035-06-10T10:00:00Z", "on", "on")
    _seed_award(test_db_url, emp_id, 930002, "30.00", "2035-07-10T10:00:00Z", "on", "on")

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = %s", (ACCOUNTS[0],)).fetchone()[0]
        owner_id = conn.execute("SELECT id FROM users WHERE email = %s", (OWNER[0],)).fetchone()[0]

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.gamification import get_employee_month_points_for_payroll
        from app.payroll_engine import compute_month_plan, create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run

        # Month bound alone: even before June is finalized, July only sees July's 30 points.
        with db_cursor(commit=False) as cur:
            july_probe = get_employee_month_points_for_payroll(cur, emp_id, "2035-07")
            june_probe = get_employee_month_points_for_payroll(cur, emp_id, "2035-06")
        assert july_probe["total_points"] == Decimal("30.00") and july_probe["incentive"] is None
        assert june_probe["award_ids"] and june_probe["incentive"] is None

        with db_cursor(commit=True) as cur:
            run, _, plan = create_or_rebuild_draft_run(cur, "2035-06", origin="autodraft", actor_id=None)
            assert _incentive_lines(plan, emp_id) == []
            run_v = verify_draft_run(cur, run["id"], acc_id)
            run_fin = finalize_verified_run(cur, run_v["id"], owner_id)

        # The sub-tier June award is stamped as counted in the June run, with a payroll_counted event.
        june_aw = query_one("SELECT id, counted_in_run_id FROM point_awards WHERE source_id = 930001")
        assert june_aw["counted_in_run_id"] == run_fin["id"]
        assert query_one(
            "SELECT 1 AS ok FROM point_award_events WHERE point_award_id = %s AND event_type = 'payroll_counted'", (june_aw["id"],)
        )
        assert query_one(
            "SELECT 1 AS ok FROM pay_items WHERE employee_id = %s AND bonus_or_deduction_kind = 'points_incentive' AND status <> 'voided'",
            (emp_id,),
        ) is None

        with db_cursor(commit=False) as cur:
            plan_jul = compute_month_plan(cur, "2035-07")
        assert _incentive_lines(plan_jul, emp_id) == []


def test_h1_shadow_points_never_pay_after_switching_on(app, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    emp_id = _mk_paid_employee(test_db_url, "SZ-H1-SHADOW", "h1.shadow@storyzenic.com")
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE email = %s", (OWNER[0],)).fetchone()[0]

    with app.app_context():
        from app.db import db_cursor, query_one
        from app.gamification import apply_approved_points_adjustment, get_employee_month_points_for_payroll, get_leaderboard
        from app.payroll_engine import compute_month_plan

        # Real code path in shadow mode: an approved +90 adjustment is tagged shadow/shadow (dry run).
        monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")
        with db_cursor(commit=True) as cur:
            aw_id = apply_approved_points_adjustment(
                cur,
                {"id": 930101, "payload_json": {"employee_id": emp_id, "points": "90", "confirmed_at": "2035-08-05T10:00:00+00:00"}, "reason": "shadow run"},
                owner_id,
            )
        row = query_one("SELECT created_engine_mode, confirmed_engine_mode FROM point_awards WHERE id = %s", (aw_id,))
        assert (row["created_engine_mode"], row["confirmed_engine_mode"]) == ("shadow", "shadow")
        # Created in 'on' but confirmed in shadow is dry-run too; legacy rows without a tag never pay either.
        _seed_award(test_db_url, emp_id, 930102, "20.00", "2035-08-06T10:00:00Z", "on", "shadow")
        _seed_award(test_db_url, emp_id, 930103, "20.00", "2035-08-07T10:00:00Z", None, None)

        monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
        with db_cursor(commit=False) as cur:
            assert get_employee_month_points_for_payroll(cur, emp_id, "2035-08") is None
            plan = compute_month_plan(cur, "2035-08")
        assert _incentive_lines(plan, emp_id) == []

        # Leaderboard in 'on' shows the same payable total payroll uses (0), not the 130 dry-run points.
        board = get_leaderboard("2035-08", None)
        me = next(r for r in board["rows"] if r["employee_id"] == emp_id)
        assert me["confirmed_points"] == 0.0

        # One payable 'on' award confirmed in August pays its own tier only.
        _seed_award(test_db_url, emp_id, 930104, "45.00", "2035-08-20T10:00:00Z", "on", "on")
        with db_cursor(commit=False) as cur:
            res = get_employee_month_points_for_payroll(cur, emp_id, "2035-08")
        assert res["total_points"] == Decimal("45.00")
        assert res["incentive"]["amount_bdt"] == Decimal("2000.00")

    # The DB guard refuses relabelling a shadow confirmation as payable, and the creation tag is immutable.
    with psycopg.connect(test_db_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="confirmed_engine_mode"):
            conn.execute("UPDATE point_awards SET confirmed_engine_mode = 'on' WHERE source_id = 930102")
        conn.rollback()
        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            conn.execute("UPDATE point_awards SET created_engine_mode = 'on' WHERE source_id = 930103")
        conn.rollback()


# ----------------------------------------------------------------------------------------------------------- H2 / H3
def _mk_api_user(test_db_url: str, email: str, password: str) -> int:
    from app.auth import hash_password

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        uid = conn.execute(
            """
            INSERT INTO users (email, full_name, password_hash, designation_id, role_id, status)
            SELECT %s, 'API Remediation User', %s, designation_id, role_id, 'active'
            FROM users WHERE email = 'editor@storyzenic.com'
            RETURNING id
            """,
            (email, hash_password(password)),
        ).fetchone()[0]
    return int(uid)


def _token(native, email: str, password: str, device_id: str) -> dict:
    resp = native.post(
        "/api/v1/auth/token",
        headers=NATIVE,
        json={"email": email, "password": password, "device_id": device_id, "platform": "android"},
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _refresh(native, refresh_token: str):
    return native.post("/api/v1/auth/refresh", headers=NATIVE, json={"refresh_token": refresh_token})


def test_h2_refresh_tokens_die_on_password_change_and_session_bump(app, test_db_url):
    email, pw = "h2.api@storyzenic.com", "H2-Remediation!2035"
    uid = _mk_api_user(test_db_url, email, pw)
    native = app.test_client()

    # Every revoke_user_sessions call (password change, MFA reset, role change, admin reset) ends refresh tokens.
    first = _token(native, email, pw, "h2-dev-a")
    with app.app_context():
        from app.auth import revoke_user_sessions
        from app.db import db_cursor

        with app.test_request_context("/"), db_cursor(commit=True) as cur:
            cur.execute("UPDATE users SET session_version = session_version + 1 WHERE id = %s", (uid,))
            revoke_user_sessions(cur, uid, keep_current=True)
    dead = _refresh(native, first["refresh_token"])
    assert dead.status_code == 401 and dead.get_json()["error"]["code"] == "invalid_refresh_token"

    # Belt and braces: a session bump that skipped the revoke still stops the refresh (session_version is bound).
    second = _token(native, email, pw, "h2-dev-b")
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("UPDATE users SET session_version = session_version + 1 WHERE id = %s", (uid,))
    stale = _refresh(native, second["refresh_token"])
    assert stale.status_code == 401 and stale.get_json()["error"]["code"] == "session_revoked"


def test_h2_replayed_rotated_refresh_token_revokes_family(app, test_db_url):
    email, pw = "h2.family@storyzenic.com", "H2-Family!2035"
    _mk_api_user(test_db_url, email, pw)
    native = app.test_client()
    first = _token(native, email, pw, "h2-fam")
    rotated = _refresh(native, first["refresh_token"])
    assert rotated.status_code == 200
    second = rotated.get_json()

    replay = _refresh(native, first["refresh_token"])
    assert replay.status_code == 401
    # The legitimate successor is now revoked too, and the reuse is audited.
    after = _refresh(native, second["refresh_token"])
    assert after.status_code == 401
    with psycopg.connect(test_db_url) as conn:
        hit = conn.execute(
            "SELECT 1 FROM audit_log WHERE action = 'api_v1_refresh_reuse_detected' AND actor_email = %s", (email,)
        ).fetchone()
    assert hit is not None


def test_h3_refreshed_token_cannot_satisfy_step_up_but_fresh_login_can(app, test_db_url):
    native = app.test_client()
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        acc_id = conn.execute("SELECT id FROM users WHERE email = %s", (ACCOUNTS[0],)).fetchone()[0]
        appr_id = conn.execute(
            """
            INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id)
            VALUES ('system_setting', NULL, 'h3_probe', '{}'::jsonb, %s) RETURNING id
            """,
            (acc_id,),
        ).fetchone()[0]

    first = _token(native, OWNER[0], OWNER[1], "h3-owner")
    # Pretend the password login happened 30 minutes ago, then refresh: iat is new, the login time is not.
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("UPDATE api_refresh_tokens SET auth_at = %s WHERE device_id = 'h3-owner' AND revoked_at IS NULL", (old,))
    refreshed = _refresh(native, first["refresh_token"])
    assert refreshed.status_code == 200
    hdr = {"Authorization": f"Bearer {refreshed.get_json()['access_token']}"}
    blocked = native.post(f"/api/v1/approvals/{appr_id}/decide", headers=hdr, json={"decision": "maybe"})
    assert blocked.status_code == 403 and blocked.get_json()["error"]["code"] == "step_up_required"

    # A fresh password login passes step-up (the invalid decision then fails validation, with no side effects).
    time.sleep(0.01)
    fresh = _token(native, OWNER[0], OWNER[1], "h3-owner-2")
    ok = native.post(
        f"/api/v1/approvals/{appr_id}/decide",
        headers={"Authorization": f"Bearer {fresh['access_token']}"},
        json={"decision": "maybe"},
    )
    assert ok.status_code == 400 and ok.get_json()["error"]["code"] == "validation_error"


# ---------------------------------------------------------------------------------------------------------------- H4
def test_h4_ceo_report_finance_block_needs_accounting_view(app, client):
    with app.app_context():
        from app.playbooks_v3 import generate_weekly_ceo_report

        generate_weekly_ceo_report()

    login_as(client, *PM)  # project_manager has bi.view but not accounting.view
    summary = client.get("/overview/api/v3/summary").get_json()
    assert summary["weekly_ceo_report"] is not None
    assert "finance" not in summary["weekly_ceo_report"]
    rep = client.get("/overview/api/v3/ceo-report").get_json()["report"]
    assert "finance" not in rep

    login_as(client, *ACCOUNTS)  # cfo_acc_hr holds accounting.view
    rep_acc = client.get("/overview/api/v3/ceo-report").get_json()["report"]
    assert "cash_7d_bdt" in rep_acc["finance"]
