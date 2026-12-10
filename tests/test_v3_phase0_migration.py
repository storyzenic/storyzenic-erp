"""ERP v3 Phase 0: migration 051 applies on an empty DB and on the v1 legacy fixture, twice, with validated constraints."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

import migrate
from tests.conftest import _runtime_role_enabled, assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "051_v3_quick_wins.sql"
NEW_CONSTRAINTS = (
    ("assignment_rules", "chk_assignment_rules_module"),
    ("assignment_rules", "chk_assignment_rules_name"),
    ("assignment_rules", "chk_assignment_rules_strategy"),
    ("assignment_rules", "chk_assignment_rules_pool"),
    ("assignment_rules", "chk_assignment_rules_condition"),
    ("goals", "chk_goals_description_len"),
    ("goals", "chk_goals_archived_by"),
    ("goal_key_results", "chk_gkr_archived_by"),
    ("website_submissions", "website_submissions_status_check"),
    ("website_submissions", "chk_website_submissions_intake_status"),
    ("website_submissions", "chk_website_submissions_company_len"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p0_{suffix}"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return name, dsn, admin


def _drop(admin: str, name: str) -> None:
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _assert_051_state(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        applied = conn.execute("SELECT 1 FROM schema_migrations WHERE version = '051_v3_quick_wins.sql'").fetchone()
        assert applied is not None
        rules = conn.execute("SELECT module, name, strategy, user_pool, condition_json, is_active FROM assignment_rules").fetchall()
        assert rules == [("crm", "Website leads", "load_balance", "business_development", {"source": "website"}, True)]
        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s", (table, conname)
            ).fetchone()
            assert row is not None, conname
            assert row[0] is True, f"{conname} is NOT VALID"
        cols = {
            (r[0], r[1])
            for r in conn.execute(
                """
                SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name IN ('goals', 'goal_key_results', 'internal_tasks', 'website_submissions')
                """
            ).fetchall()
        }
        for needed in (
            ("goals", "archived_at"), ("goals", "archived_by"), ("goals", "description"),
            ("goal_key_results", "archived_at"), ("goal_key_results", "archived_by"), ("goal_key_results", "owner_user_id"),
            ("goal_key_results", "updated_at"), ("internal_tasks", "lead_id"), ("internal_tasks", "due_at"),
            ("website_submissions", "company"), ("website_submissions", "intake_status"),
        ):
            assert needed in cols, needed
        assert "CREATE TABLE" not in MIGRATION.read_text(encoding="utf-8").split("user_preferences")[0] or "CREATE TABLE IF NOT EXISTS user_preferences" not in MIGRATION.read_text(encoding="utf-8")
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version = '058_ux_api.sql'").fetchone() is None:
            assert conn.execute("SELECT to_regclass('public.user_preferences')").fetchone()[0] is None
        else:
            assert conn.execute("SELECT to_regclass('public.user_preferences')").fetchone()[0] == "user_preferences"
        # Re-running the file itself is a no-op (guards are idempotent), and the seed is not duplicated.
        conn.execute(MIGRATION.read_text(encoding="utf-8"))
        assert conn.execute("SELECT COUNT(*) FROM assignment_rules").fetchone()[0] == 1
        # Constraint behaviour.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO assignment_rules (module, name, strategy, user_pool) VALUES ('crm', 'Bad', 'random', '[1]')")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO assignment_rules (module, name, strategy, user_pool) VALUES ('crm', 'Empty pool', 'round_robin', '[]')")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO assignment_rules (module, name, strategy, user_pool) VALUES ('crm', 'WEBSITE LEADS', 'round_robin', '[1]')")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO website_submissions (name, email, brief, intake_status) VALUES ('x', 'x@y.example', 'brief text', 'bogus')")


def test_051_on_empty_database_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "empty")
    try:
        first = migrate.run_migrations(dsn)
        assert "051_v3_quick_wins.sql" in first
        assert migrate.run_migrations(dsn) == []
        _assert_051_state(dsn)
    finally:
        _drop(admin, name)


def test_051_on_legacy_v1_fixture_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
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
                sql = f.read_text(encoding="utf-8").lstrip("﻿")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (f.name, migrate._sha256_text(sql)))
            conn.commit()
        with psycopg.connect(dsn) as conn:
            conn.execute((ROOT / "tests" / "fixtures" / "v1_snapshot.sql").read_text(encoding="utf-8"))
            conn.commit()
        with psycopg.connect(dsn, autocommit=True) as conn:
            legacy_subs = conn.execute("SELECT id, status FROM website_submissions ORDER BY id").fetchall()
        migrate.run_migrations(dsn)
        assert migrate.run_migrations(dsn) == []
        _assert_051_state(dsn)
        with psycopg.connect(dsn, autocommit=True) as conn:
            # Legacy rows keep their status and are never picked up by the automatic intake (intake_status stays NULL).
            after = conn.execute("SELECT id, status, intake_status FROM website_submissions ORDER BY id").fetchall()
            assert [(r[0], r[1]) for r in after] == legacy_subs
            assert all(r[2] is None for r in after)
            assert conn.execute("SELECT COUNT(*) FROM goals WHERE archived_at IS NOT NULL OR description <> ''").fetchone()[0] == 0
    finally:
        _drop(admin, name)


def test_runtime_role_can_use_new_tables_but_not_ddl(test_db_url):
    """With TEST_RUNTIME_DB_ROLE=1 the app runs as the least-privilege role; check its grants on the 051 objects."""
    if not _runtime_role_enabled():
        pytest.skip("runs in the TEST_RUNTIME_DB_ROLE=1 suite")
    import os

    role = os.environ.get("TEST_RUNTIME_DB_USER", "sz_runtime_test")
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        def priv(table: str, what: str) -> bool:
            return conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, what)).fetchone()[0]

        for what in ("SELECT", "INSERT", "UPDATE"):
            assert priv("assignment_rules", what), what
        assert conn.execute("SELECT has_sequence_privilege(%s, 'assignment_rules_id_seq', 'USAGE')", (role,)).fetchone()[0]
        for table in ("goals", "goal_key_results", "internal_tasks", "website_submissions"):
            assert priv(table, "UPDATE"), table
        assert not priv("schema_migrations", "INSERT")
        assert not conn.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role,)).fetchone()[0]
