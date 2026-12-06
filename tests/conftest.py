"""Pytest fixtures for StoryZenic Digital ERP (isolated test database)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest

from app import create_app
from app.db import init_pool
from migrate import run_migrations
from seed import run_seed


LOCAL_TEST_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres", "db"})
PROTECTED_ENV_MODES = frozenset({"prod", "production", "staging", "stage"})


def assert_safe_test_database(dsn: str) -> str:
    """Refuse to DROP/CREATE anything that does not look like a disposable local test database."""
    parsed = urlparse(dsn)
    name = parsed.path.lstrip("/")
    if "test" not in name.lower():
        raise RuntimeError(f"Refusing to drop database '{name}': the name must contain 'test'.")
    for var in ("FLASK_ENV", "ENV"):
        if (os.environ.get(var) or "").strip().lower() in PROTECTED_ENV_MODES:
            raise RuntimeError(f"Refusing to run the destructive test fixture while {var} is a protected environment.")
    extra = {h.strip().lower() for h in os.environ.get("TEST_DB_ALLOWED_HOSTS", "").split(",") if h.strip()}
    host = (parsed.hostname or "").lower()
    if host not in LOCAL_TEST_DB_HOSTS | extra:
        raise RuntimeError(f"Refusing to run against non-local database host '{host}' (set TEST_DB_ALLOWED_HOSTS to allow).")
    return name


def _get_test_db_url() -> str:
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    base = os.environ.get(
        "DATABASE_URL",
        "postgresql://storyzenic:storyzenic_dev_pass@localhost:5432/storyzenic_erp",
    )
    parsed = urlparse(base)
    return urlunparse(parsed._replace(path="/storyzenic_test"))


@pytest.fixture(scope="session")
def test_db_url() -> str:
    dsn = _get_test_db_url()
    parsed = urlparse(dsn)
    admin_dsn = urlunparse(parsed._replace(path="/postgres"))
    target_db = assert_safe_test_database(dsn)

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_db,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{target_db}"')
            cur.execute(f'CREATE DATABASE "{target_db}"')

    run_migrations(dsn)
    run_seed(dsn, allow_demo=True)
    return dsn


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROLE_FLAG = "TEST_RUNTIME_DB_ROLE"


def _runtime_role_enabled() -> bool:
    return os.environ.get(RUNTIME_ROLE_FLAG, "0").strip().lower() in ("1", "true", "yes")


OWNER_ONLY_TESTS = frozenset({
    "tests/test_audit_fixes_batch6.py::test_m2_db_triggers_enforce_journal_balance_and_header_immutability",
    "tests/test_grok_audit_remediation.py::test_sz007_audit_log_truncate_is_blocked",
    "tests/test_hardening_p0_p1_p2.py::test_journal_lines_and_payslips_immutable_triggers",
})


def pytest_collection_modifyitems(config, items):
    """TEST_SHUFFLE_SEED=<n> runs the suite in a seeded random order (surfaces order coupling). In the opt-in
    runtime-role run, probes of the trigger layer (they issue forbidden DELETE/TRUNCATE through the app pool) are
    skipped: the role is refused by privileges first, which tests/test_remediation_e.py covers."""
    seed = os.environ.get("TEST_SHUFFLE_SEED", "").strip()
    if seed:
        import random

        random.Random(seed).shuffle(items)
    if not _runtime_role_enabled():
        return
    marker = pytest.mark.skip(reason=f"trigger-layer probe needs the schema owner ({RUNTIME_ROLE_FLAG}=1 runs the app as the DML role)")
    for item in items:
        if item.nodeid in OWNER_ONLY_TESTS:
            item.add_marker(marker)


@pytest.fixture(scope="session")
def runtime_db_url(test_db_url: str) -> str:
    """DSN the Flask app/worker use in tests.

    By default the schema owner (fast, simple). With TEST_RUNTIME_DB_ROLE=1 (CI job "dml-role-suite") the production
    least-privilege role is created with scripts/setup_dml_role.sql and the application runs as that role, so a runtime
    statement the role is not allowed to execute fails the suite instead of failing in production.
    """
    if not _runtime_role_enabled():
        return test_db_url
    psql = shutil.which("psql")
    if psql is None:
        raise RuntimeError("TEST_RUNTIME_DB_ROLE=1 needs the psql client on PATH")
    role = os.environ.get("TEST_RUNTIME_DB_USER", "sz_runtime_test")
    password = os.environ.get("TEST_RUNTIME_DB_PASSWORD", "Runtime-Test-Pass-0123456789")
    result = subprocess.run(
        [psql, "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), test_db_url],
        env={**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": password},
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"setup_dml_role.sql failed: {result.stderr}")
    parsed = urlparse(test_db_url)
    netloc = f"{quote(role, safe='')}:{quote(password, safe='')}@{parsed.hostname}:{parsed.port or 5432}"
    return urlunparse(parsed._replace(netloc=netloc))


_RESTORED_USER_COLUMNS = (
    "password_hash", "force_pw_change", "status", "failed_login_attempts", "locked_until",
    "totp_enabled", "totp_secret_encrypted", "totp_pending_secret_encrypted", "totp_last_used_step",
    "mfa_enrol_code_hash", "mfa_enrol_code_expires_at",
)


def _snapshot_users(dsn: str) -> dict[int, tuple]:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id, {', '.join(_RESTORED_USER_COLUMNS)} FROM users")  # noqa: S608 - constant column list
        return {row[0]: row[1:] for row in cur.fetchall()}


@pytest.fixture(scope="session")
def _seeded_user_snapshot(test_db_url: str) -> dict[int, tuple]:
    return _snapshot_users(test_db_url)


def restore_seeded_users(dsn: str, snapshot: dict[int, tuple]) -> None:
    current = _snapshot_users(dsn)
    assignments = ", ".join(f"{col} = %s" for col in _RESTORED_USER_COLUMNS)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        for uid, original in snapshot.items():
            if uid in current and current[uid] != original:
                cur.execute(f"UPDATE users SET {assignments} WHERE id = %s", (*original, uid))  # noqa: S608 - constant column list


@pytest.fixture(autouse=True)
def _restore_seeded_users(test_db_url: str, _seeded_user_snapshot: dict[int, tuple]):
    """A failing test must not leave demo users with changed credentials/MFA/lockout state for later tests."""
    yield
    restore_seeded_users(test_db_url, _seeded_user_snapshot)


@pytest.fixture(autouse=True)
def _reopen_periods_left_closed_for_later_payroll(app):
    """Accrual journals are dated the payroll month. A FY closed inside one test must not block a later test's month."""
    yield
    from app.db import db_cursor

    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE accounting_periods SET status = 'open'
            WHERE period_key IN ('FY2023-24', 'FY2024-25') AND status = 'closed'
            """
        )


@pytest.fixture(scope="session")
def app(test_db_url: str, runtime_db_url: str):
    flask_app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": runtime_db_url,
            "SESSION_COOKIE_SECURE": False,
            "DISABLE_IP_RATE_LIMIT": True,
        }
    )
    init_pool(runtime_db_url)
    return flask_app


@pytest.fixture(autouse=True)
def _deterministic_link_dns():
    """External-link checks resolve names. Tests supply a global answer so the suite does not call DNS.

    This does not use the monkeypatch fixture: tests that replace socket.getaddrinfo tear that patch down
    before user-row restoration, and sharing monkeypatch reordered that teardown.
    """
    import app.utils as utils

    original = utils.resolve_host_addresses

    def _public(_host: str):
        return ["8.8.8.8"]

    utils.resolve_host_addresses = _public
    try:
        yield
    finally:
        utils.resolve_host_addresses = original


@pytest.fixture()
def client(app):
    return app.test_client()


def get_csrf_from_html(html: str) -> str:
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if m:
        return m.group(1)
    raise AssertionError("CSRF token not found in HTML")


def login_as(client, email: str, password: str) -> str:
    client.get("/logout")
    page = client.get("/login")
    csrf = get_csrf_from_html(page.get_data(as_text=True))
    resp = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": csrf},
        follow_redirects=True,
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code}"
    return get_csrf_from_html(resp.get_data(as_text=True))
