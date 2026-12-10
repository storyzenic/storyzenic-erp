"""ERP v3 Phase 4: migration 057_clickup_import.sql on empty & legacy DBs (twice), validated constraints & DML role."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest

import migrate
from tests.conftest import assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]

NEW_CONSTRAINTS = (
    ("external_object_links", "chk_eol_entity_kind"),
    ("clickup_import_runs", "chk_cir_status"),
    ("clickup_import_runs", "chk_cir_phase"),
    ("clickup_import_runs", "chk_cir_cursor_json"),
    ("clickup_import_runs", "chk_cir_counts_json"),
    ("clickup_import_runs", "chk_cir_mapping_json"),
    ("clickup_import_issues", "chk_cii_kind"),
    ("clickup_import_issues", "chk_cii_remote_id_len"),
    ("clickup_import_issues", "chk_cii_message_len"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p4_{suffix}"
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


def _assert_phase4_schema(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = '057_clickup_import.sql'").fetchone() is not None
        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
                (table, conname),
            ).fetchone()
            assert row is not None, f"missing constraint {table}.{conname}"
            assert row[0] is True, f"{table}.{conname} is NOT VALID"

        for table, col in (
            ("clickup_import_runs", "binding_id"),
            ("clickup_import_runs", "status"),
            ("clickup_import_runs", "phase"),
            ("clickup_import_runs", "cursor_json"),
            ("clickup_import_runs", "counts_json"),
            ("clickup_import_runs", "mapping_json"),
            ("clickup_import_runs", "started_at"),
            ("clickup_import_runs", "finished_at"),
            ("clickup_import_runs", "created_by"),
            ("clickup_import_runs", "error"),
            ("clickup_import_issues", "run_id"),
            ("clickup_import_issues", "remote_id"),
            ("clickup_import_issues", "kind"),
            ("clickup_import_issues", "message"),
            ("clickup_import_issues", "resolved_at"),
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
        # Invalid status rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO clickup_import_runs (status, phase) VALUES ('bogus', 'A')")
        # Invalid phase rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO clickup_import_runs (status, phase) VALUES ('pending', 'Z')")
        # Valid run + issues
        run_id = conn.execute(
            "INSERT INTO clickup_import_runs (status, phase) VALUES ('running', 'D') RETURNING id"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO clickup_import_issues (run_id, remote_id, kind, message) VALUES (%s, 'cu-1', 'drift', 'mismatch')",
            (run_id,),
        )
        # Invalid entity_kind rejected, existing & new Phase 4 entity_kinds accepted
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO external_object_links (provider, external_id, entity_kind, entity_id) VALUES ('clickup', 'bad-1', 'bogus_kind', 1)"
            )
        for idx, ekind in enumerate(("deliverable", "meeting", "subtask", "checklist_item", "comment", "time_entry"), start=1):
            prov = "calendly" if ekind == "meeting" else "clickup"
            conn.execute(
                "INSERT INTO external_object_links (provider, external_id, entity_kind, entity_id) VALUES (%s, %s, %s, %s)",
                (prov, f"p4-chk-{ekind}-{idx}", ekind, 5000 + idx),
            )


def test_057_on_empty_database_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "empty")
    try:
        applied = migrate.run_migrations(dsn)
        assert "057_clickup_import.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase4_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


def test_057_on_legacy_v1_fixture_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
        pre_p4_files = [f for f in all_files if 41 <= int(f.name.split("_", 1)[0]) <= 56]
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
        for f in pre_p4_files:
            assert f.name in applied
        assert "057_clickup_import.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase4_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed")
def test_057_dml_runtime_role_tcp_probe(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "dml")
    role = "sz_p4_dml_probe"
    role_pass = "P4-Dml-Role-Pass-012345"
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
            for tbl in ("clickup_import_runs", "clickup_import_issues"):
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, tbl, priv)).fetchone()[0], (tbl, priv)
            run_id = conn.execute(
                "INSERT INTO clickup_import_runs (status, phase) VALUES ('pending', 'A') RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO clickup_import_issues (run_id, remote_id, kind, message) VALUES (%s, 'probe-1', 'warning', 'ok')",
                (run_id,),
            )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE should_fail_p4 (id INT)")
    finally:
        _drop(admin, name)
