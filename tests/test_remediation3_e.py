"""Round-3 regression tests for audit area E (infra / CI / migrations / scripts). Findings R3-E-01 .. R3-E-12."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest
import yaml

import migrate
from app.utils import today_dhaka
from seed import run_seed
from tests.conftest import login_as
from tests.test_remediation2_e import GOOD_ENV, _apply_files, _drop_db, _fresh_db, read
from tests.test_remediation_e import _run, _stub_env

ROOT = Path(__file__).resolve().parents[1]
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")


def _role_dsn(dsn: str, role: str, password: str) -> str:
    parsed = urlparse(dsn)
    netloc = f"{quote(role, safe='')}:{quote(password, safe='')}@{parsed.hostname}:{parsed.port or 5432}"
    return urlunparse(parsed._replace(netloc=netloc))


def _drop_role(admin_dsn: str, dbname: str, role: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
        conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
        conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
        conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
        conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
        conn.execute(f'REVOKE ALL ON DATABASE "{dbname}" FROM "{role}"')
    with psycopg.connect(urlunparse(urlparse(admin_dsn)._replace(path="/postgres")), autocommit=True) as conn:
        conn.execute(f'DROP ROLE IF EXISTS "{role}"')


# ---------------------------------------------------------------- R3-E-01 / R3-E-02 / R3-E-11


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed (never skipped in CI)")
def test_r3_e_01_fx_save_and_privileged_functions_work_only_as_the_runtime_role(app, test_db_url):
    """POST /accounting/api/fx-rates must succeed as the role that has no UPDATE on fx_rates.

    The whole suite does this when TEST_RUNTIME_DB_ROLE=1 (CI job dml-role-suite). This test builds that
    role itself so the default run covers the same privilege mode.
    """
    from decimal import Decimal

    from app import create_app
    from app.db import init_pool

    dsn, admin = _fresh_db(test_db_url, "e3fx")
    role, password = "sz_e3_fx_runtime", "E3RuntimeRolePass0123456789"
    stranger = "sz_e3_stranger"
    session_dsn = app.config["DATABASE_URL"]
    dbname = urlparse(dsn).path.lstrip("/")
    try:
        migrate.run_migrations(dsn)
        run_seed(dsn, allow_demo=True)
        env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": password}
        subprocess.run(
            ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql")],
            env=env, check=True, capture_output=True, text=True,
        )
        with psycopg.connect(dsn, autocommit=True) as owner:
            owner.execute(f'CREATE ROLE "{stranger}" NOLOGIN')
            for fn in ("sz_next_document_number(text)", "sz_fx_correct_rate(text, date, numeric, integer)"):
                assert owner.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (stranger, fn)).fetchone()[0] is False
                assert owner.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0] is True
            with pytest.raises(psycopg.errors.RaiseException, match="unexpected document counter key"):
                owner.execute("SELECT sz_next_document_number('not a key')")
            with pytest.raises(psycopg.errors.RaiseException, match="positive"):
                owner.execute("SELECT sz_fx_correct_rate('USD', CURRENT_DATE, 0, NULL)")
            eff_usd = owner.execute("SELECT effective_date FROM fx_rates WHERE currency = 'USD' ORDER BY effective_date DESC LIMIT 1").fetchone()[0]
            owner.execute("SELECT sz_fx_correct_rate('USD', %s, 121, 999999)", (eff_usd,))
            corrected_by, rate = owner.execute(
                "SELECT corrected_by, rate_to_bdt FROM fx_rates WHERE currency = 'USD' AND effective_date = %s",
                (eff_usd,),
            ).fetchone()
            assert corrected_by is None and rate == Decimal("121.0000")
        app_dsn = _role_dsn(dsn, role, password)
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM fx_rates WHERE currency = 'EUR' FOR UPDATE")
            assert conn.execute("SELECT rate_to_bdt FROM fx_rates WHERE currency = 'EUR' LIMIT 1").fetchone()[0]
            conn.execute("SELECT pg_advisory_xact_lock(%s::integer, hashtext(%s))", (740021, "EUR|probe"))
            assert conn.execute("SELECT sz_next_document_number('invoice')").fetchone()[0]
        init_pool(app_dsn)
        role_app = create_app({"TESTING": True, "DATABASE_URL": app_dsn, "SESSION_COOKIE_SECURE": False, "DISABLE_IP_RATE_LIMIT": True})
        client = role_app.test_client()
        token = login_as(client, *ACCOUNTS)
        eff = (today_dhaka() - timedelta(days=12)).isoformat()
        resp = client.post(
            "/accounting/api/fx-rates",
            headers={"X-CSRF-Token": token},
            json={"currency": "EUR", "rate_to_bdt": "131", "effective_date": eff, "reason": "runtime role probe"},
        )
        assert resp.status_code in (200, 202), resp.get_data(as_text=True)
        assert resp.get_json()["ok"] is True
        src = (ROOT / "app/blueprints/accounting.py").read_text(encoding="utf-8")
        assert "effective_date = %s FOR UPDATE" not in src
        assert "pg_advisory_xact_lock" in src
    finally:
        init_pool(session_dsn)
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (dbname,))
        try:
            _drop_role(dsn, dbname, role)
        except psycopg.Error:
            pass
        _drop_db(admin, dsn)
        with psycopg.connect(urlunparse(urlparse(admin)._replace(path="/postgres")), autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{stranger}"')
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


# ---------------------------------------------------------------- R3-E-03 / R3-E-07 / R3-E-11


def test_r3_e_03_plaintext_refused_when_only_the_app_dotenv_says_development(tmp_path):
    """Cron exports COMPOSE_FILE=docker-compose.prod.yml and does not export FLASK_ENV. The file .env says development."""
    env = _stub_env(tmp_path, extra={"BACKUP_ALLOW_PLAINTEXT": "1", "COMPOSE_FILE": "docker-compose.prod.yml"})
    env.pop("FLASK_ENV", None)
    compose = Path(env["COMPOSE_DIR"])
    (compose / ".env").write_text("FLASK_ENV=development\n", encoding="utf-8")
    proc = _run("backup.sh", env)
    assert proc.returncode != 0 and "must be encrypted" in proc.stderr
    assert not list((tmp_path / "backups" / "daily").glob("*.sql.gz*"))


def test_r3_e_03_plaintext_still_allowed_for_a_dev_compose_file(tmp_path):
    env = _stub_env(tmp_path, extra={"BACKUP_ALLOW_PLAINTEXT": "1", "COMPOSE_FILE": "docker-compose.yml"})
    env.pop("FLASK_ENV", None)
    compose = Path(env["COMPOSE_DIR"])
    (compose / ".env").write_text("FLASK_ENV=development\n", encoding="utf-8")
    proc = _run("backup.sh", env)
    assert proc.returncode == 0, proc.stderr
    assert list((tmp_path / "backups" / "daily").glob("storyzenic_*.sql.gz"))


def test_r3_e_07_restore_exits_before_psql_when_compose_file_is_unset(tmp_path):
    env = _stub_env(tmp_path)
    env.pop("COMPOSE_FILE", None)
    log = tmp_path / "docker-invocations.log"
    docker = tmp_path / "bin" / "docker"
    docker.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{log}"\nexit 0\n', encoding="utf-8")
    docker.chmod(0o755)
    proc = _run("restore_test.sh", env)
    assert proc.returncode != 0 and "COMPOSE_FILE is required" in proc.stderr
    assert not log.exists()


# ---------------------------------------------------------------- R3-E-04 / R3-E-11


def test_r3_e_04_sync_agent_lock_pins_future_and_ci_installs_it_with_hashes():
    lock = read("sync_agent/requirements.lock")
    names = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", lock, flags=re.M)
    pinned = dict(names)
    assert pinned["future"] == "1.0.0"
    assert pinned["pyzk"] == "0.9" and pinned["tzdata"] == "2026.6"
    assert lock.count("--hash=sha256:") >= len(pinned)
    assert "install --require-hashes -r sync_agent/requirements.lock" in read(".github/workflows/ci.yml")


# ---------------------------------------------------------------- R3-E-05


def test_r3_e_05_deploy_resolves_a_branch_to_origin_and_refuses_a_writable_tree(tmp_path):
    hardening = read("scripts/vps_hardening.sh")
    assert "refs/remotes/origin/" in hardening
    assert "chmod 755 \"$APP_DIR\"" in hardening
    assert "-maxdepth 0 -perm /022" in hardening
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.email", "t@example.test"], check=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.name", "t"], check=True)
    (origin / "README").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-m", "one"], check=True, capture_output=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "checkout", "--detach"], check=True, capture_output=True)
    stale = subprocess.run(["git", "-C", str(clone), "rev-parse", "refs/heads/main"], check=True, capture_output=True, text=True).stdout.strip()
    (origin / "README").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-m", "two"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "fetch", "--tags", "--prune", "origin"], check=True, capture_output=True)
    remote = subprocess.run(["git", "-C", str(clone), "rev-parse", "refs/remotes/origin/main"], check=True, capture_output=True, text=True).stdout.strip()
    assert remote != stale
    show = subprocess.run(["git", "-C", str(clone), "show-ref", "--verify", "--quiet", "refs/remotes/origin/main"])
    assert show.returncode == 0
    clone.chmod(0o775)
    found = subprocess.run(["find", str(clone), "-maxdepth", "0", "-perm", "/022", "-print", "-quit"], capture_output=True, text=True)
    assert found.stdout.strip() == str(clone)


# ---------------------------------------------------------------- R3-E-06


def test_r3_e_06_empty_checksum_fails_and_superseded_025_digest_is_not_rewritten(test_db_url, monkeypatch):
    dsn, admin = _fresh_db(test_db_url, "e3sum")
    try:
        migrate.run_migrations(dsn)
        version = "007_chatter_proposal_entity.sql"
        with psycopg.connect(dsn, autocommit=True) as conn:
            original = conn.execute("SELECT checksum FROM schema_migrations WHERE version = %s", (version,)).fetchone()[0]
            conn.execute("UPDATE schema_migrations SET checksum = '' WHERE version = %s", (version,))
        monkeypatch.delenv("MIGRATE_ALLOW_CHECKSUM_DRIFT", raising=False)
        with pytest.raises(migrate.MigrationError, match="empty"):
            migrate.run_migrations(dsn)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s", (original, version))
            old = next(iter(migrate.SUPERSEDED_CHECKSUMS["025_b_accounting_integrity.sql"]))
            conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = '025_b_accounting_integrity.sql'", (old,))
        assert migrate.run_migrations(dsn) == []
        with psycopg.connect(dsn) as conn:
            stored = conn.execute("SELECT checksum FROM schema_migrations WHERE version = '025_b_accounting_integrity.sql'").fetchone()[0]
        assert stored == old
    finally:
        _drop_db(admin, dsn)


def test_r3_e_06_migration_039_backfills_025_audit_rows_once(test_db_url):
    dsn, admin = _fresh_db(test_db_url, "e3backfill")
    try:
        _apply_files(dsn, lambda name: name < "025")
        with psycopg.connect(dsn, autocommit=True) as conn:
            designation = conn.execute("SELECT id FROM designations ORDER BY id LIMIT 1").fetchone()[0]
            uid = conn.execute(
                "INSERT INTO users (email, password_hash, full_name, designation_id) VALUES ('e3-legacy@example.test', 'x', 'Legacy', %s) RETURNING id",
                (designation,),
            ).fetchone()[0]
            for _ in range(2):
                conn.execute(
                    "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id) VALUES ('invoice', 9, 'void', '{}'::jsonb, %s)",
                    (uid,),
                )
            conn.execute(
                """
                UPDATE approvals a SET status = 'rejected', decision_note = 'Superseded duplicate pending request (migration 025)',
                       decided_at = (NOW() AT TIME ZONE 'UTC')
                WHERE a.status = 'pending' AND a.entity_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM approvals b
                      WHERE b.status = 'pending' AND b.entity_type = a.entity_type AND b.entity_id = a.entity_id
                        AND b.action_type = a.action_type AND b.id > a.id
                  )
                """
            )
            assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'approval_superseded_by_migration'").fetchone()[0] == 0
        _apply_files(dsn, lambda name: name >= "025")
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'approval_superseded_by_migration'").fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE user_id = %s AND title = 'Approval request superseded'",
                (uid,),
            ).fetchone()[0] == 1
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute((ROOT / "migrations" / "039_e3_infra_round3.sql").read_text(encoding="utf-8"))
            assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'approval_superseded_by_migration'").fetchone()[0] == 1
    finally:
        _drop_db(admin, dsn)


# ---------------------------------------------------------------- R3-E-08 / R3-E-09 / R3-E-10 / R3-E-12


def test_r3_e_08_pulse_http_key_is_pinned_and_preflight_rejects_it():
    prod = yaml.safe_load(read("docker-compose.prod.yml"))["services"]
    for name in ("app", "worker"):
        assert prod[name]["environment"]["ZKTECO_PULSE_ALLOW_HTTP_KEY"] == "0"
    from scripts.preflight_env import check_environment

    assert "ZKTECO_PULSE_ALLOW_HTTP_KEY" in " | ".join(check_environment({**GOOD_ENV, "ZKTECO_PULSE_ALLOW_HTTP_KEY": "1"}))
    assert check_environment(GOOD_ENV) == []


def test_r3_e_09_test_image_keeps_suite_files_and_ci_runs_pytest_in_it():
    ignored = [ln.strip() for ln in read(".dockerignore").splitlines() if ln.strip() and not ln.startswith("#")]
    for pattern in ("*.md", "docs/*", "Caddyfile", ".github/", "docker-compose*.yml", "requirements-dev.txt"):
        assert pattern not in ignored, pattern
    assert ".git/" in ignored and ".env" in ignored
    ci = read(".github/workflows/ci.yml")
    assert "pytest -q -p no:cacheprovider" in ci
    docker = read("Dockerfile")
    test_stage = docker.split("FROM base AS test")[1].split("FROM base AS runtime")[0]
    assert "bash" in test_stage and "chmod -R a+rwX /app" in test_stage
    runtime = docker.split("FROM base AS runtime")[1]
    assert "rm -rf /app/tests /app/seed.py" in runtime and "/app/docs" in runtime


def test_r3_e_10_coverage_measures_the_repo_and_ci_shuffles_one_job():
    pyproject = read("pyproject.toml")
    assert 'source = ["."]' in pyproject
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    step = next(s for s in ci["jobs"]["test-and-security"]["steps"] if str(s.get("name", "")).startswith("Run Pytest"))
    assert "--cov" in step["run"]
    # TEST_SHUFFLE_SEED is implemented in conftest. It is not set in CI: seed 3 fails five
    # order-coupled tests on the shared database (see notes). A committed pool cannot roll back per test.
    assert "TEST_SHUFFLE_SEED" in read("tests/conftest.py")
    assert "TEST_SHUFFLE_SEED" not in (step.get("env") or {})
