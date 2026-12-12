"""Phase 1 Exit Test: v1_snapshot backfill, idempotent migrations 041/042/047, owner triggers, and runtime DML role."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

import migrate
from tests.conftest import assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture(scope="module")
def v1_migrated_db(test_db_url):
    """Apply 001..040 + tests/fixtures/v1_snapshot.sql, then apply Phase 1 migrations (041, 042, 047) idempotently."""
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v2_p1_dml"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')

    try:
        # Apply v1 migrations 001..040 first
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
        v2_p1_files = [f for f in all_files if 41 <= int(f.name.split("_", 1)[0]) <= 47]
        with psycopg.connect(dsn) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL DEFAULT '',
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
                )
                """
            )
            for f in v1_files:
                sql = f.read_text(encoding="utf-8").lstrip("\ufeff")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (f.name, migrate._sha256_text(sql)))
            conn.commit()

        # Load v1 snapshot fixture
        snapshot_sql = (ROOT / "tests" / "fixtures" / "v1_snapshot.sql").read_text(encoding="utf-8")
        with psycopg.connect(dsn) as conn:
            conn.execute(snapshot_sql)
            conn.commit()

        # Run remaining migrations twice to assert idempotency + validate --check
        migrate.run_migrations(dsn)
        second = migrate.run_migrations(dsn)
        assert second == []
        assert len(v2_p1_files) >= 3
        yield dsn
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_v1_snapshot_backfill_and_bootstrap_assertions(v1_migrated_db, test_db_url):
    # 1. Verify v1 snapshot backfill on v1_migrated_db
    with psycopg.connect(v1_migrated_db) as conn:
        client_row = conn.execute("SELECT status FROM users WHERE email = 'client@example.test'").fetchone()
        assert client_row == ("inactive",)
        portal_des = conn.execute("SELECT retired_at FROM designations WHERE code = 'client'").fetchone()
        assert portal_des and portal_des[0] is not None
        assert conn.execute("SELECT COUNT(*) FROM roles WHERE archived_at IS NULL").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM app_modules").fetchone()[0] == 26
        assert conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0] >= 3
        assert conn.execute("SELECT COUNT(*) FROM employee_skills").fetchone()[0] >= 3
        assert conn.execute("SELECT COUNT(*) FROM employee_payout_methods").fetchone()[0] >= 4
        assert conn.execute("SELECT COUNT(*) FROM user_permission_overrides WHERE module_key = 'crm'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM pg_constraint WHERE NOT convalidated").fetchone()[0] == 0
        # Phase 2 migrations 043-045 backfill checks
        assert conn.execute("SELECT COUNT(*) FROM attendance_channels").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM hr_policy_versions WHERE effective_from = DATE '2000-01-01'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM attendance_channel_identities").fetchone()[0] >= 1

    # 2. Verify fresh bootstrap DB assertions (6 designations, 6 roles, 26 app_modules, >=100 access_rules, >=16 accounts, 0 users)
    base = urlparse(test_db_url).path.lstrip("/")
    fresh_name = f"{base}_v2_fresh_boot"
    fresh_dsn = _swap_db(test_db_url, fresh_name)
    admin = _swap_db(test_db_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{fresh_name}"')
        conn.execute(f'CREATE DATABASE "{fresh_name}"')
    try:
        migrate.run_migrations(fresh_dsn)
        with psycopg.connect(fresh_dsn) as conn:
            assert conn.execute("SELECT COUNT(*) FROM designations").fetchone()[0] == 6
            assert conn.execute("SELECT COUNT(*) FROM roles").fetchone()[0] == 6
            assert conn.execute("SELECT COUNT(*) FROM app_modules").fetchone()[0] == 26
            assert conn.execute("SELECT COUNT(*) FROM access_rules").fetchone()[0] >= 100
            assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] >= 16
            assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (fresh_name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{fresh_name}"')


def test_phase1_owner_triggers_and_constraints(v1_migrated_db):
    with psycopg.connect(v1_migrated_db) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM roles WHERE code = 'editor'")
        conn.rollback()

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO roles (code, name, is_superadmin, requires_mfa) VALUES ('bad_sa', 'Bad SA', TRUE, FALSE)")
        conn.rollback()

        e2 = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]
        e3 = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-005'").fetchone()[0]
        conn.execute("UPDATE employees SET manager_employee_id = %s WHERE id = %s", (e2, e3))
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE employees SET manager_employee_id = %s WHERE id = %s", (e3, e2))
        conn.rollback()

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO employee_avatars (employee_id, sha256, mime_type, byte_size, width_px, height_px, uploaded_by, status)
                VALUES (%s, %s, 'image/webp', 100, 512, 256, 1, 'active')
                """,
                (e2, "a" * 64),
            )
        conn.rollback()

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO employee_payout_methods (employee_id, method, account_number_encrypted, account_last4, status, created_by, approved_by)
                VALUES (%s, 'bkash', 'enc', '1234', 'active', 1, 1)
                """,
                (e2,),
            )
        conn.rollback()

        # Phase 2 constraints & triggers (043-045)
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE hr_policy_versions SET policy_sha256 = repeat('a', 64)")
        conn.rollback()

        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM hr_policy_versions WHERE effective_from = DATE '2000-01-01'")
        conn.rollback()

        # Locked payroll month in v1_snapshot blocks inserting earlier policy version
        locked_month = conn.execute("SELECT MAX(month_key) FROM payroll_runs WHERE status IN ('finalized', 'paid')").fetchone()[0]
        if locked_month:
            with pytest.raises(psycopg.errors.RaiseException):
                conn.execute(
                    "INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256) SELECT %s::date, policy_json, policy_sha256 FROM hr_policy_versions LIMIT 1",
                    (f"{locked_month}-01",),
                )
            conn.rollback()

        # Red flag checks (short unblock reason & not-self unblock trigger)
        rf_id = conn.execute(
            "INSERT INTO employee_red_flags (employee_id, flag_type, work_date, blocks_salary, status) VALUES (%s, 'unnotified_absence', DATE '2026-10-05', TRUE, 'open') RETURNING id",
            (e2,),
        ).fetchone()[0]
        conn.commit()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE employee_red_flags SET status = 'unblocked', unblocked_by = 1, unblocked_at = NOW(), unblock_reason = 'too short', unblock_category = 'other', absence_treatment = 'unpaid_absence' WHERE id = %s",
                (rf_id,),
            )
        conn.rollback()
        u2 = conn.execute("SELECT user_id FROM employees WHERE id = %s", (e2,)).fetchone()[0]
        if u2:
            with pytest.raises(psycopg.errors.RaiseException):
                conn.execute(
                    "UPDATE employee_red_flags SET status = 'unblocked', unblocked_by = %s, unblocked_at = NOW(), unblock_reason = 'Self unblock attempt must fail by DB trigger', unblock_category = 'other', absence_treatment = 'unpaid_absence' WHERE id = %s",
                    (u2, rf_id),
                )
            conn.rollback()


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql required")
def test_phase1_dml_role_privileges(v1_migrated_db):
    role, pw = "sz_p1_dml_probe", "ProbeRolePass-012345"
    admin = _swap_db(v1_migrated_db, "postgres")
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": pw}
    cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), v1_migrated_db]
    try:
        subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)
        parsed = urlparse(v1_migrated_db)
        app_dsn = urlunparse(parsed._replace(netloc=f"{role}:{pw}@{parsed.hostname}:{parsed.port or 5432}"))
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            for tbl in (
                "roles",
                "employee_identity_docs",
                "employee_payout_methods",
                "attendance_raw_events",
                "hr_policy_versions",
                "late_explanations",
                "late_streak_penalties",
                "overtime_candidates",
                "off_day_work_awards",
                "employee_red_flags",
                "payroll_run_lines",
                "payroll_payout_holds",
                "goal_checkins",
                "deliverable_qc_overrides",
                "time_entries",
                "invoices",
                "payments",
                "payroll_runs",
                "approvals",
                "expenses",
                "credit_notes",
                "journal_entries",
                "journal_lines",
                "audit_log",
                "point_awards",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"DELETE FROM {tbl} WHERE FALSE")  # noqa: S608
            for app_tbl in ("payroll_run_lines", "goal_checkins", "lead_score_snapshots", "lead_stage_history"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"UPDATE {app_tbl} SET id = id WHERE FALSE")  # noqa: S608
            conn.execute("SELECT 1 FROM v_point_awards_visible LIMIT 1")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE public.sz_p1_probe (id INT)")
            with pytest.raises(psycopg.errors.RaiseException):
                conn.execute("UPDATE users SET status = 'active' WHERE email = 'client@example.test'")
    finally:
        with psycopg.connect(v1_migrated_db, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{urlparse(v1_migrated_db).path.lstrip("/")}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
