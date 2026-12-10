"""ERP v3 Phase 6: migration 058_ux_api.sql on empty & legacy DBs (twice), validated constraints & DML role."""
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
    ("user_preferences", "chk_user_preferences_theme"),
    ("user_preferences", "chk_user_preferences_density"),
    ("user_preferences", "chk_user_preferences_pinned_json"),
    ("user_preferences", "chk_user_preferences_views_json"),
    ("internal_tasks", "chk_internal_tasks_archived_by"),
    ("organizations", "chk_organizations_archived_by"),
    ("crm_people", "chk_crm_people_archived_by"),
    ("leads", "chk_leads_archived_by"),
    ("api_devices", "uq_api_devices_user_device"),
    ("api_devices", "chk_api_devices_device_id_len"),
    ("api_devices", "chk_api_devices_platform"),
    ("api_devices", "chk_api_devices_name_len"),
    ("api_refresh_tokens", "chk_api_refresh_tokens_hash_len"),
    ("api_refresh_tokens", "chk_api_refresh_tokens_device_len"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p6_{suffix}"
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


def _assert_phase6_schema(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = '058_ux_api.sql'").fetchone() is not None
        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
                (table, conname),
            ).fetchone()
            assert row is not None, f"missing constraint {table}.{conname}"
            assert row[0] is True, f"{table}.{conname} is NOT VALID"

        for table, col in (
            ("user_preferences", "user_id"),
            ("user_preferences", "theme"),
            ("user_preferences", "density"),
            ("user_preferences", "pinned_items"),
            ("user_preferences", "default_views"),
            ("user_preferences", "updated_at"),
            ("internal_tasks", "archived_at"),
            ("internal_tasks", "archived_by"),
            ("organizations", "archived_at"),
            ("organizations", "archived_by"),
            ("crm_people", "archived_at"),
            ("crm_people", "archived_by"),
            ("leads", "archived_at"),
            ("leads", "archived_by"),
            ("api_devices", "device_id"),
            ("api_devices", "platform"),
            ("api_devices", "push_token_encrypted"),
            ("api_devices", "last_seen_at"),
            ("api_devices", "revoked_at"),
            ("api_refresh_tokens", "token_hash"),
            ("api_refresh_tokens", "expires_at"),
            ("api_refresh_tokens", "revoked_at"),
            ("api_idempotency_keys", "user_id"),
            ("api_idempotency_keys", "scope"),
            ("api_idempotency_keys", "idempotency_key"),
            ("api_idempotency_keys", "request_hash"),
            ("api_idempotency_keys", "status_code"),
            ("api_idempotency_keys", "response_json"),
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
        desig_id = conn.execute("INSERT INTO designations (code, name) VALUES ('p6m_d', 'P6M') ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name RETURNING id").fetchone()[0]
        uid = conn.execute(
            """
            INSERT INTO users (email, password_hash, full_name, designation_id, status)
            VALUES ('p6m_probe@storyzenic.com', 'hash', 'P6M Probe', %s, 'active')
            ON CONFLICT (email) DO UPDATE SET full_name = EXCLUDED.full_name
            RETURNING id
            """,
            (desig_id,),
        ).fetchone()[0]

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO user_preferences (user_id, theme) VALUES (%s, 'neon')", (uid,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO user_preferences (user_id, density) VALUES (%s, 'tiny')", (uid,))
        conn.execute("INSERT INTO user_preferences (user_id, theme, density) VALUES (%s, 'light', 'compact')", (uid,))

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO api_devices (user_id, device_id, platform) VALUES (%s, 'd1', 'symbian')", (uid,))
        conn.execute("INSERT INTO api_devices (user_id, device_id, platform) VALUES (%s, 'd1', 'android')", (uid,))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO api_devices (user_id, device_id, platform) VALUES (%s, 'd1', 'ios')", (uid,))

        conn.execute(
            """
            INSERT INTO api_idempotency_keys (user_id, scope, idempotency_key, request_hash, status_code, response_json)
            VALUES (%s, 'v1:u1:POST:/api/v1/time/entries', 'k1', repeat('a', 64), 201, '{"ok": true}'::jsonb)
            """,
            (uid,),
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                """
                INSERT INTO api_idempotency_keys (user_id, scope, idempotency_key, request_hash, status_code, response_json)
                VALUES (%s, 'v1:u1:POST:/api/v1/time/entries', 'k1', repeat('b', 64), 201, '{"ok": true}'::jsonb)
                """,
                (uid,),
            )

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO organizations (name, archived_by) VALUES ('Org P6', %s)", (uid,))


def test_058_on_empty_database_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "empty")
    try:
        applied = migrate.run_migrations(dsn)
        assert "058_ux_api.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase6_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


def test_058_on_legacy_v1_fixture_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
        pre_p6_files = [f for f in all_files if 41 <= int(f.name.split("_", 1)[0]) <= 57]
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
        for f in pre_p6_files:
            assert f.name in applied
        assert "058_ux_api.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase6_schema(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


def _run_setup_dml_role_psql(dsn: str, role: str, role_pass: str) -> None:
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": role_pass}
    script_path = ROOT / "scripts" / "setup_dml_role.sql"
    psql = shutil.which("psql")
    if psql is not None:
        subprocess.run(
            [psql, "-v", "ON_ERROR_STOP=1", "-q", "-f", str(script_path), dsn],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return
    wsl = shutil.which("wsl")
    if wsl is not None:
        win_script = str(script_path).replace("\\", "/")
        wsl_path = subprocess.run([wsl, "-d", "Ubuntu", "-e", "wslpath", "-a", win_script], capture_output=True, text=True, check=True).stdout.strip()
        env_wsl = {**env, "WSLENV": "APP_DB_USER/u:APP_DB_PASSWORD/u"}
        subprocess.run(
            [wsl, "-d", "Ubuntu", "-e", "psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", wsl_path, dsn],
            env=env_wsl,
            check=True,
            capture_output=True,
            text=True,
        )
        return
    pytest.skip("psql client not installed")


def test_058_dml_runtime_role_tcp_probe(test_db_url):
    if shutil.which("psql") is None and shutil.which("wsl") is None and not os.environ.get("CI"):
        pytest.skip("psql client not installed")
    name, dsn, admin = _recreate(test_db_url, "dml")
    role = "sz_p6_dml_probe"
    role_pass = "P6-Dml-Role-Pass-012345"
    try:
        migrate.run_migrations(dsn)
        _run_setup_dml_role_psql(dsn, role, role_pass)

        parsed = urlparse(dsn)
        role_dsn = urlunparse(parsed._replace(netloc=f"{quote(role, safe='')}:{quote(role_pass, safe='')}@{parsed.hostname or 'localhost'}:{parsed.port or 5432}"))
        try:
            probe_conn = psycopg.connect(role_dsn, autocommit=True)
            probe_conn.close()
        except psycopg.OperationalError:
            role_dsn = f"postgresql://{quote(role, safe='')}:{quote(role_pass, safe='')}@127.0.0.1:{parsed.port or 5432}/{name}"

        with psycopg.connect(dsn, autocommit=True) as owner_conn:
            desig_id = owner_conn.execute("INSERT INTO designations (code, name) VALUES ('p6_dml', 'P6 DML') RETURNING id").fetchone()[0]
            uid = owner_conn.execute(
                "INSERT INTO users (email, password_hash, full_name, designation_id, status) VALUES ('p6_dml@storyzenic.com', 'h', 'P6 DML', %s, 'active') RETURNING id",
                (desig_id,),
            ).fetchone()[0]

        with psycopg.connect(role_dsn, autocommit=True) as conn:
            for tbl in ("user_preferences", "api_devices", "api_refresh_tokens", "api_idempotency_keys"):
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, tbl, priv)).fetchone()[0], (tbl, priv)
            conn.execute("INSERT INTO user_preferences (user_id, theme) VALUES (%s, 'light')", (uid,))
            conn.execute("INSERT INTO api_devices (user_id, device_id, platform) VALUES (%s, 'dev-1', 'ios')", (uid,))
            conn.execute(
                "INSERT INTO api_refresh_tokens (user_id, device_id, token_hash, expires_at) VALUES (%s, 'dev-1', repeat('f', 64), NOW() + interval '7 days')",
                (uid,),
            )
            conn.execute(
                "INSERT INTO api_idempotency_keys (user_id, scope, idempotency_key, request_hash, status_code, response_json) VALUES (%s, 'v1:test', 'ik-1', repeat('c', 64), 201, '{}'::jsonb)",
                (uid,),
            )
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE should_fail_p6 (id INT)")
    finally:
        _drop(admin, name)
