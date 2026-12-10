"""ERP v3 Phase 3: migration 056_scheduling.sql on empty & legacy DBs (twice), validated constraints & DML role."""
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
MIGRATION_056 = ROOT / "migrations" / "056_scheduling.sql"

NEW_CONSTRAINTS = (
    ("meetings", "chk_meetings_provider"),
    ("meetings", "chk_meetings_range"),
    ("meetings", "chk_meetings_status"),
    ("meetings", "chk_meetings_join_url"),
    ("meetings", "chk_meetings_cancel_url"),
    ("meetings", "chk_meetings_reschedule_url"),
    ("meetings", "chk_meetings_answers_json"),
    ("meetings", "chk_meetings_utm_json"),
    ("meetings", "chk_meetings_not_rescheduled_self"),
    ("meetings", "chk_meetings_no_show_count"),
    ("webhook_receipts", "chk_wr_provider"),
    ("webhook_receipts", "chk_wr_receipt_key"),
    ("webhook_receipts", "chk_wr_payload_sha256"),
    ("calendar_watch_channels", "chk_cwc_provider"),
    ("calendar_watch_channels", "chk_cwc_token_hash"),
    ("assignment_rules", "chk_assignment_rules_module"),
    ("external_object_links", "chk_eol_provider"),
    ("external_object_links", "chk_eol_entity_kind"),
    ("leads", "chk_leads_no_show_count"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p3_{suffix}"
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


def _assert_phase3_schema(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = '056_scheduling.sql'").fetchone() is not None
        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
                (table, conname),
            ).fetchone()
            assert row is not None, f"missing constraint {table}.{conname}"
            assert row[0] is True, f"{table}.{conname} is NOT VALID"

        # Assignment rules table was widened (not duplicated — ADR-039)
        assert conn.execute("SELECT COUNT(*) FROM assignment_rules").fetchone()[0] == 1

        # Required columns exist
        for table, col in (
            ("meetings", "rescheduled_from_id"),
            ("meetings", "no_show_count"),
            ("webhook_receipts", "receipt_key"),
            ("calendar_watch_channels", "sync_token_encrypted"),
            ("assignment_rules", "event_type_slug"),
            ("leads", "no_show_count"),
            ("internal_tasks", "meeting_id"),
            ("internal_tasks", "reminder_at"),
            ("internal_tasks", "task_kind"),
            ("external_calendar_events", "owner_user_id"),
        ):
            assert (
                conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
                    (table, col),
                ).fetchone()
                is not None
            ), f"missing column {table}.{col}"


def _assert_constraint_behavior(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        # Bad join URL rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO meetings (provider, external_uri, starts_at, ends_at, join_url)
                VALUES ('calendly', 'https://api.calendly.com/scheduled_events/bad-url',
                        NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours', 'http://insecure.example.com')
                """
            )
        # End before start rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO meetings (provider, external_uri, starts_at, ends_at)
                VALUES ('calendly', 'https://api.calendly.com/scheduled_events/bad-range',
                        NOW() + INTERVAL '2 hours', NOW() + INTERVAL '1 hour')
                """
            )
        # Invalid provider rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO meetings (provider, external_uri, starts_at, ends_at)
                VALUES ('zoom_direct', 'https://example.com/bad',
                        NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours')
                """
            )
        # Invalid token_hash in calendar_watch_channels rejected
        desig_id = conn.execute("INSERT INTO designations (code, name) VALUES ('tst', 'Test Role') ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name RETURNING id").fetchone()[0]
        uid = conn.execute(
            "INSERT INTO users (email, password_hash, full_name, designation_id) VALUES ('p3-check@storyzenic.local', 'hash', 'P3 User', %s) RETURNING id",
            (desig_id,),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO calendar_watch_channels (user_id, channel_id, token_hash, expires_at)
                VALUES (%s, 'ch-bad-hash', 'not-sha256', NOW() + INTERVAL '1 day')
                """,
                (uid,),
            )
        # Widened external_object_links supports calendly + meeting
        mid = conn.execute(
            """
            INSERT INTO meetings (provider, external_uri, starts_at, ends_at, host_user_id)
            VALUES ('calendly', 'https://api.calendly.com/scheduled_events/ok-1',
                    NOW() + INTERVAL '1 hour', NOW() + INTERVAL '2 hours', %s)
            RETURNING id
            """,
            (uid,),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO external_object_links (provider, entity_kind, entity_id, external_id)
            VALUES ('calendly', 'meeting', %s, 'https://api.calendly.com/scheduled_events/ok-1')
            """,
            (mid,),
        )


def test_056_on_empty_database_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "empty")
    try:
        applied = migrate.run_migrations(dsn)
        assert "056_scheduling.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase3_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


def test_056_on_legacy_v1_fixture_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
        pre_p3_files = [f for f in all_files if 41 <= int(f.name.split("_", 1)[0]) <= 55]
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
                conn.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s) ON CONFLICT (version) DO NOTHING",
                    (f.name, migrate._sha256_text(sql)),
                )
            conn.commit()
        applied = migrate.run_migrations(dsn)
        for f in pre_p3_files:
            assert f.name in applied
        assert "056_scheduling.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase3_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed")
def test_056_dml_runtime_role_tcp_probe(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "dml")
    role = "sz_p3_dml_probe"
    role_pass = "P3-Dml-Role-Pass-012345"
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": role_pass}
    try:
        migrate.run_migrations(dsn)
        subprocess.run(
            ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        parsed = urlparse(dsn)
        role_dsn = urlunparse(parsed._replace(netloc=f"{quote(role, safe='')}:{quote(role_pass, safe='')}@{parsed.hostname or 'localhost'}:{parsed.port or 5432}"))
        try:
            probe_conn = psycopg.connect(role_dsn, autocommit=True)
            probe_conn.close()
        except psycopg.OperationalError:
            role_dsn = f"postgresql://{quote(role, safe='')}:{quote(role_pass, safe='')}@127.0.0.1:{parsed.port or 5432}/{name}"

        with psycopg.connect(role_dsn, autocommit=True) as conn:
            for tbl in ("meetings", "webhook_receipts", "calendar_watch_channels"):
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, tbl, priv)).fetchone()[0], (tbl, priv)
            # Operational webhook_receipts allows DELETE (for 90-day worker purge)
            conn.execute(
                "INSERT INTO webhook_receipts (provider, receipt_key, payload_sha256) VALUES ('calendly', 'probe:1', %s)",
                ("a" * 64,),
            )
            conn.execute("DELETE FROM webhook_receipts WHERE receipt_key = 'probe:1'")
            # Financial / audit tables must still block DELETE + DDL blocked
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM audit_log")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE sz_p3_ddl_probe (id INT)")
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


def test_phase3_env_flag_registered():
    if _runtime_role_enabled():
        pytest.skip("env flag check runs in all suites")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "CALENDLY_WEBHOOKS=off" in env_example
    assert "CALENDLY_WEBHOOK_SIGNING_KEY=" in env_example
