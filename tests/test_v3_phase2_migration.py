"""ERP v3 Phase 2: migration 055 on empty DB and legacy fixture (twice), trigger probes & DML role checks."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest

import migrate
from tests.conftest import _runtime_role_enabled, assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_055 = ROOT / "migrations" / "055_points_ledger.sql"

NEW_CONSTRAINTS = (
    ("revisions", "chk_revisions_cause"),
    ("revisions", "fk_revisions_cause_set_by"),
    ("point_awards", "chk_point_awards_points"),
    ("point_disputes", "chk_point_disputes_dual"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p2_{suffix}"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return name, dsn, admin


def _drop(admin: str, name: str) -> None:
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _assert_phase2_schema_and_default_seed(dsn: str, *, expect_sakib: bool) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = '055_points_ledger.sql'"
        ).fetchone() is not None

        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
                (table, conname),
            ).fetchone()
            assert row is not None, f"missing constraint {table}.{conname}"
            assert row[0] is True, f"{table}.{conname} is NOT VALID"

        def_tiers = conn.execute(
            """
            SELECT it.tier_number, it.min_points, it.amount_bdt
            FROM incentive_tiers it
            JOIN incentive_schemes s ON s.id = it.scheme_id
            WHERE s.employee_id IS NULL
            ORDER BY it.min_points ASC
            """
        ).fetchall()
        assert [(int(r[0]), float(r[1]), float(r[2])) for r in def_tiers] == [
            (1, 40.0, 2000.0),
            (2, 50.0, 4000.0),
            (4, 60.0, 7000.0),
            (5, 80.0, 10000.0),
            (6, 100.0, 13000.0),
        ]

        sakib_tiers = conn.execute(
            """
            SELECT it.tier_number, it.min_points, it.amount_bdt
            FROM incentive_tiers it
            JOIN incentive_schemes s ON s.id = it.scheme_id
            WHERE s.employee_id IS NOT NULL
            ORDER BY it.min_points ASC
            """
        ).fetchall()
        if expect_sakib:
            assert [(int(r[0]), float(r[1]), float(r[2])) for r in sakib_tiers] == [
                (3, 200.0, 5000.0),
                (4, 250.0, 10000.0),
            ]
        else:
            assert sakib_tiers == []

        # Re-executing 055 raw SQL directly must be a safe, non-duplicating no-op.
        before = (
            conn.execute("SELECT COUNT(*) FROM incentive_schemes").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM incentive_tiers").fetchone()[0],
        )
        conn.execute(MIGRATION_055.read_text(encoding="utf-8"))
        after = (
            conn.execute("SELECT COUNT(*) FROM incentive_schemes").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM incentive_tiers").fetchone()[0],
        )
        assert after == before


def test_migration_055_empty_and_legacy_twice_with_sakib(test_db_url):
    # 1. Empty database: all migrations through 055, Sakib absent -> skipped safely
    name_e, dsn_e, admin = _recreate(test_db_url, "empty")
    try:
        migrate.run_migrations(dsn_e)
        migrate.run_migrations(dsn_e)
        _assert_phase2_schema_and_default_seed(dsn_e, expect_sakib=False)
    finally:
        _drop(admin, name_e)

    # 2. Legacy fixture up to 054 with Sakib employee + existing revision -> apply 055 twice
    name_l, dsn_l, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        pre_055 = [f for f in all_files if f.name < "055_"]
        with psycopg.connect(dsn_l, autocommit=False) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL DEFAULT '',
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
                )
                """
            )
            conn.commit()
            for f in pre_055:
                sql = f.read_text(encoding="utf-8").lstrip("\ufeff")
                conn.execute(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                    (f.name, migrate._sha256_text(sql)),
                )
                conn.commit()

        with psycopg.connect(dsn_l, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO employees (employee_code, full_name, work_email, department, status) VALUES ('SZ-SAKIB', 'Sakib Editor', 'sakib.legacy@storyzenic.com', 'Editing', 'active')"
            )
            conn.execute(
                "INSERT INTO clients (company_name, primary_email) VALUES ('Legacy Co', 'leg@example.com')"
            )
            cid = conn.execute("SELECT id FROM clients WHERE primary_email = 'leg@example.com'").fetchone()[0]
            conn.execute("INSERT INTO projects (client_id, title) VALUES (%s, 'Legacy Proj')", (cid,))
            pid = conn.execute("SELECT id FROM projects WHERE title = 'Legacy Proj'").fetchone()[0]
            conn.execute(
                "INSERT INTO deliverables (project_id, client_id, title, stage, due_at) VALUES (%s, %s, 'Legacy Deliv', 'client_review', NOW() + INTERVAL '2 days')",
                (pid, cid),
            )
            did = conn.execute("SELECT id FROM deliverables WHERE title = 'Legacy Deliv'").fetchone()[0]
            conn.execute(
                "INSERT INTO revisions (deliverable_id, round_number, notes) VALUES (%s, 1, 'Legacy round')",
                (did,),
            )

        migrate.run_migrations(dsn_l)
        migrate.run_migrations(dsn_l)
        _assert_phase2_schema_and_default_seed(dsn_l, expect_sakib=True)
    finally:
        _drop(admin, name_l)


@pytest.mark.skipif(_runtime_role_enabled(), reason="owner-role trigger probes require the schema owner")
def test_point_ledger_immutability_and_state_triggers_owner_probes(test_db_url):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        emp_id = conn.execute("SELECT id FROM employees ORDER BY id LIMIT 1").fetchone()[0]
        conn.execute("INSERT INTO clients (company_name, primary_email) VALUES ('Trig Co', 'trig@example.com') ON CONFLICT DO NOTHING")
        cid = conn.execute("SELECT id FROM clients WHERE primary_email = 'trig@example.com'").fetchone()[0]
        conn.execute("INSERT INTO projects (client_id, title) VALUES (%s, 'Trig Proj')", (cid,))
        pid = conn.execute("SELECT id FROM projects WHERE title = 'Trig Proj'").fetchone()[0]
        did = conn.execute(
            "INSERT INTO deliverables (project_id, client_id, title, stage, status, due_at) VALUES (%s, %s, 'Trig Deliv', 'client_review', 'delivered', NOW() + INTERVAL '2 days') RETURNING id",
            (pid, cid),
        ).fetchone()[0]

        # Invalid revision cause rejected by CHECK
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO revisions (deliverable_id, round_number, cause) VALUES (%s, 1, 'bogus_cause')",
                (did,),
            )

        # Duplicate deliverable award for same employee blocked by uq_point_awards_source_emp
        aw_id = conn.execute(
            """
            INSERT INTO point_awards (employee_id, source_kind, source_id, deliverable_id, work_type_key, points, state)
            VALUES (%s, 'deliverable', %s, %s, 'long_form', 4.00, 'provisional')
            RETURNING id
            """,
            (emp_id, did, did),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                """
                INSERT INTO point_awards (employee_id, source_kind, source_id, deliverable_id, work_type_key, points, state)
                VALUES (%s, 'deliverable', %s, %s, 'long_form', 4.00, 'provisional')
                """,
                (emp_id, did, did),
            )

        # Multiple adjustment awards allowed (plus and minus)
        adj_pos = conn.execute(
            "INSERT INTO point_awards (employee_id, source_kind, source_id, points, state) VALUES (%s, 'adjustment', 9001, 5.00, 'confirmed') RETURNING id",
            (emp_id,),
        ).fetchone()[0]
        adj_neg = conn.execute(
            "INSERT INTO point_awards (employee_id, source_kind, source_id, points, state) VALUES (%s, 'adjustment', 9002, -2.00, 'confirmed') RETURNING id",
            (emp_id,),
        ).fetchone()[0]
        assert adj_pos and adj_neg

        ev_id = conn.execute(
            """
            INSERT INTO point_award_events (point_award_id, event_type, from_state, to_state, reason)
            VALUES (%s, 'awarded_provisional', NULL, 'provisional', 'probe')
            RETURNING id
            """,
            (aw_id,),
        ).fetchone()[0]

        # DELETE refused on both tables even as owner
        with pytest.raises(psycopg.Error, match="does not allow DELETE"):
            conn.execute("DELETE FROM point_awards WHERE id = %s", (aw_id,))
        with pytest.raises(psycopg.Error, match="does not allow DELETE"):
            conn.execute("DELETE FROM point_award_events WHERE id = %s", (ev_id,))

        # UPDATE refused on append-only point_award_events
        with pytest.raises(psycopg.Error, match="append-only"):
            conn.execute("UPDATE point_award_events SET reason = 'tampered' WHERE id = %s", (ev_id,))

        # UPDATE of immutable columns on point_awards refused
        for col, val in (("points", "99.00"), ("source_kind", "'adjustment'"), ("source_id", "8888")):
            with pytest.raises(psycopg.Error, match="immutable"):
                conn.execute(f"UPDATE point_awards SET {col} = {val} WHERE id = %s", (aw_id,))  # noqa: S608

        # Illegal state transitions refused
        conn.execute("UPDATE point_awards SET state = 'forfeited' WHERE id = %s", (aw_id,))
        with pytest.raises(psycopg.Error, match="dispute reinstatement"):
            conn.execute("UPDATE point_awards SET state = 'confirmed' WHERE id = %s", (aw_id,))
        with pytest.raises(psycopg.Error, match="dispute reinstatement"):
            conn.execute("UPDATE point_awards SET state = 'provisional' WHERE id = %s", (aw_id,))

        # Confirm adj_pos cannot go reversed without payroll void, nor backward to provisional/forfeited
        with pytest.raises(psycopg.Error, match="Illegal"):
            conn.execute("UPDATE point_awards SET state = 'provisional' WHERE id = %s", (adj_pos,))
        with pytest.raises(psycopg.Error, match="Illegal"):
            conn.execute("UPDATE point_awards SET state = 'forfeited' WHERE id = %s", (adj_pos,))
        with pytest.raises(psycopg.Error, match="payroll void"):
            conn.execute("UPDATE point_awards SET state = 'reversed' WHERE id = %s", (adj_pos,))


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client required")
def test_runtime_dml_role_has_no_delete_on_point_tables_and_no_update_on_events(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "dml")
    role, pw = "sz_p2_dml_probe", "P2-Dml-Probe-Pass-0123456"
    try:
        migrate.run_migrations(dsn)
        subprocess.run(
            ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn],
            env={**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": pw},
            check=True,
            capture_output=True,
            text=True,
        )
        parsed = urlparse(dsn)
        app_dsn = urlunparse(
            parsed._replace(
                netloc=f"{quote(role, safe='')}:{quote(pw, safe='')}@127.0.0.1:{parsed.port or 5432}",
                query="",
            )
        )
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            for sql in (
                "DELETE FROM point_awards",
                "DELETE FROM point_award_events",
                "DELETE FROM point_disputes",
                "TRUNCATE point_awards",
                "UPDATE point_award_events SET reason = 'tamper'",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{name}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
        _drop(admin, name)
