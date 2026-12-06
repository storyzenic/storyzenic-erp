"""Round-2 regression tests for audit area E (infra / CI / migrations / scripts / docs): findings R-E-01 .. R-E-20."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest
import yaml

import migrate
from tests.conftest import assert_safe_test_database
from tests.test_remediation_e import STUB_AGE_OK, _run, _stub_env

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def compose(rel: str) -> dict:
    return yaml.safe_load(read(rel))


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _fresh_db(test_db_url: str, suffix: str) -> tuple[str, str]:
    name = f"{urlparse(test_db_url).path.lstrip('/')}_{suffix}"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return dsn, admin


def _drop_db(admin: str, dsn: str) -> None:
    name = urlparse(dsn).path.lstrip("/")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _apply_files(dsn: str, predicate) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for path in MIGRATIONS:
            if predicate(path.name):
                conn.execute(path.read_text(encoding="utf-8").lstrip("\ufeff"))


@pytest.fixture()
def fresh_db(test_db_url):
    dsn, admin = _fresh_db(test_db_url, "e2_fresh")
    yield dsn
    _drop_db(admin, dsn)


@pytest.fixture()
def migrated_db(test_db_url):
    dsn, admin = _fresh_db(test_db_url, "e2_migrated")
    migrate.run_migrations(dsn)
    yield dsn
    _drop_db(admin, dsn)


# ---------------------------------------------------------------- R-E-01


def test_r_e_01_runtime_containers_do_not_hold_the_owner_credentials():
    prod = compose("docker-compose.prod.yml")["services"]
    for name in ("app", "worker"):
        env = prod[name]["environment"]
        assert env["POSTGRES_PASSWORD"] == "" and env["POSTGRES_USER"] == "", name
        assert "POSTGRES_PASSWORD" not in env["DATABASE_URL"]
        assert "APP_DB_PASSWORD" in env["DATABASE_URL"]
        assert env["MIGRATE_DATABASE_URL"] == ""
    for name in ("migrate", "db-roles"):
        blob = json.dumps(prod[name])
        assert "POSTGRES_PASSWORD" in blob, name
    assert "env_file" not in prod["db-roles"] and "env_file" not in prod["postgres"]


# ---------------------------------------------------------------- R-E-02


def test_r_e_02_bandit_ci_command_exits_zero_with_the_committed_baseline():
    bandit = shutil.which("bandit")
    if bandit is None:
        pytest.skip("bandit not installed in this environment")
    proc = subprocess.run(
        [bandit, "-q", "-r", "app", "worker.py", "sync_agent", "scripts", "migrate.py", "seed.py", "wsgi.py", "gunicorn.conf.py", "-ll",
         "--baseline", ".bandit-baseline.json"],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-3000:]


def test_r_e_02_every_flagged_sql_site_is_annotated_so_the_baseline_is_not_needed():
    bandit = shutil.which("bandit")
    if bandit is None:
        pytest.skip("bandit not installed in this environment")
    proc = subprocess.run(
        [bandit, "-q", "-r", "app", "worker.py", "sync_agent", "scripts", "migrate.py", "seed.py", "wsgi.py", "gunicorn.conf.py", "-ll"],
        cwd=ROOT, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout[-3000:]


def test_r_e_02_nosec_comments_are_well_formed():
    bad = []
    for base in ("app", "scripts", "sync_agent"):
        for path in (ROOT / base).rglob("*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                match = re.search(r"#\s*nosec\b(.*)$", line)
                if not match:
                    continue
                tail = match.group(1)
                ids_part = tail.split("#", 1)[0]
                if not re.fullmatch(r"\s+B\d{3}(?:,\s*B\d{3})*\s*", ids_part):
                    bad.append(f"{path.relative_to(ROOT)}:{number}")
    for rel in ("worker.py", "gunicorn.conf.py", "migrate.py"):
        for number, line in enumerate(read(rel).splitlines(), 1):
            match = re.search(r"#\s*nosec\b(.*)$", line)
            if match and not re.fullmatch(r"\s+B\d{3}(?:,\s*B\d{3})*\s*", match.group(1).split("#", 1)[0]):
                bad.append(f"{rel}:{number}")
    assert not bad, bad


def test_r_e_02_ci_runs_every_check_even_when_an_earlier_one_fails_and_has_a_role_job():
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    steps = ci["jobs"]["test-and-security"]["steps"]
    by_name = {s.get("name", ""): s for s in steps}
    for needle in ("Dependency vulnerability scan", "Verify fresh production bootstrap", "Run Pytest suite"):
        step = next(s for n, s in by_name.items() if n.startswith(needle))
        assert "cancelled" in step["if"], needle
    assert "ruff check" in by_name["Lint (ruff) and static security analysis (bandit, new findings fail)"]["run"]


# ---------------------------------------------------------------- R-E-03


def test_r_e_03_backup_refuses_plaintext_by_default_even_with_flask_env_development(tmp_path):
    env = _stub_env(tmp_path, extra={"BACKUP_ALLOW_PLAINTEXT": "", "FLASK_ENV": "development"})
    proc = _run("backup.sh", env)
    assert proc.returncode != 0 and "must be encrypted" in proc.stderr
    assert not list((tmp_path / "backups" / "daily").glob("*.sql.gz*"))


def test_r_e_03_plaintext_flag_is_ignored_in_production(tmp_path):
    # FLASK_ENV is not the production signal (the application .env ships as development).
    env = _stub_env(tmp_path, extra={"BACKUP_ALLOW_PLAINTEXT": "1", "FLASK_ENV": "development", "BACKUP_ENV": "production", "COMPOSE_FILE": "docker-compose.yml"})
    proc = _run("backup.sh", env)
    assert proc.returncode != 0 and "must be encrypted" in proc.stderr


def test_r_e_03_plaintext_dump_is_never_uploaded_offsite(tmp_path):
    env = _stub_env(tmp_path, extra={"RCLONE_REMOTE": "stub:bucket"})
    rclone_log = tmp_path / "rclone.log"
    rclone = tmp_path / "bin" / "rclone"
    rclone.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{rclone_log}"\n')
    rclone.chmod(0o755)
    proc = _run("backup.sh", env)
    assert proc.returncode == 0, proc.stderr
    assert "offsite upload skipped" in proc.stdout
    assert not rclone_log.exists()


def test_r_e_03_encrypted_dump_is_uploaded_and_compose_file_is_required(tmp_path):
    env = _stub_env(tmp_path, age=STUB_AGE_OK, extra={"BACKUP_AGE_RECIPIENT": "age1stub", "RCLONE_REMOTE": "stub:bucket", "BACKUP_ALLOW_PLAINTEXT": ""})
    rclone_log = tmp_path / "rclone.log"
    rclone = tmp_path / "bin" / "rclone"
    rclone.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{rclone_log}"\n')
    rclone.chmod(0o755)
    proc = _run("backup.sh", env)
    assert proc.returncode == 0, proc.stderr
    assert ".sql.gz.age" in rclone_log.read_text() and ".sql.gz " not in rclone_log.read_text().replace(".sql.gz.age", "")
    no_compose = {k: v for k, v in env.items() if k != "COMPOSE_FILE"}
    proc = _run("backup.sh", no_compose)
    assert proc.returncode != 0 and "COMPOSE_FILE is required" in proc.stderr


# ---------------------------------------------------------------- R-E-04


def test_r_e_04_ci_runs_the_application_suite_as_the_dml_role():
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    job = ci["jobs"]["dml-role-suite"]
    step = next(s for s in job["steps"] if "DML role" in s.get("name", ""))
    assert step["env"]["TEST_RUNTIME_DB_ROLE"] == "1"
    assert "pytest" in step["run"]
    conftest = read("tests/conftest.py")
    assert "setup_dml_role.sql" in conftest and "runtime_db_url" in conftest


def test_r_e_04_role_probe_test_cannot_skip_silently_in_ci():
    text = read("tests/test_remediation_e.py")
    assert 'shutil.which("psql") is None and not os.environ.get("CI")' in text
    assert "postgresql-client" in read("Dockerfile").split("FROM base AS test")[1].split("FROM base AS runtime")[0]


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed (never skipped in CI)")
def test_r_e_04_application_statements_work_as_the_dml_role(migrated_db, test_db_url):
    dsn = migrated_db
    role, password = "sz_e2_runtime_role", "E2-Runtime-Role-Pass-0123"
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": password}
    subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn], env=env, check=True, capture_output=True, text=True)
    parsed = urlparse(dsn)
    app_dsn = urlunparse(parsed._replace(netloc=f"{role}:{quote(password)}@{parsed.hostname}:{parsed.port or 5432}"))
    try:
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            number = conn.execute("SELECT sz_next_document_number('invoice')").fetchone()[0]
            assert number
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE document_counters SET last_value = 0")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE fx_rates SET rate_to_bdt = 1")
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{urlparse(dsn).path.lstrip("/")}" FROM "{role}"')
            conn.execute(f'REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(_swap_db(test_db_url, "postgres"), autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


# ---------------------------------------------------------------- R-E-05 / R-E-19


def test_r_e_05_migration_025_survives_legacy_period_and_approval_data(test_db_url):
    dsn, admin = _fresh_db(test_db_url, "e2_legacy025")
    try:
        _apply_files(dsn, lambda n: n < "025")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("ALTER TABLE accounting_periods DROP CONSTRAINT IF EXISTS chk_accounting_periods_date_order")
            conn.execute("INSERT INTO accounting_periods (period_key, start_date, end_date) VALUES ('legacy-bad', '2026-02-10', '2026-01-01')")
            conn.execute("ALTER TABLE accounting_periods ADD CONSTRAINT chk_accounting_periods_date_order CHECK (start_date <= end_date) NOT VALID")
            designation = conn.execute("SELECT id FROM designations ORDER BY id LIMIT 1").fetchone()[0]
            uid = conn.execute(
                "INSERT INTO users (email, password_hash, full_name, designation_id) VALUES ('legacy@example.test', 'x', 'Legacy', %s) RETURNING id",
                (designation,),
            ).fetchone()[0]
            for _ in range(2):
                conn.execute(
                    "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id) VALUES ('invoice', 7, 'void', '{}'::jsonb, %s)", (uid,)
                )
        _apply_files(dsn, lambda n: n >= "025")
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT COUNT(*) FROM pg_constraint WHERE conname = 'excl_accounting_periods_no_overlap'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'approval_superseded_by_migration'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = %s AND title = 'Approval request superseded'", (uid,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM approvals WHERE status = 'rejected' AND entity_id = 7").fetchone()[0] == 1
            assert conn.execute("SELECT to_regprocedure('public.sz_add_check(text,text,text)')").fetchone()[0] is None
    finally:
        _drop_db(admin, dsn)


def test_r_e_05_clean_data_still_gets_the_overlap_constraint(migrated_db):
    with psycopg.connect(migrated_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pg_constraint WHERE conname = 'excl_accounting_periods_no_overlap'").fetchone()[0] == 1


def test_r_e_19_legacy_public_helper_is_dropped_by_034_and_025_uses_pg_temp(test_db_url):
    assert "pg_temp.sz_add_check" in read("migrations/025_b_accounting_integrity.sql")
    assert "SELECT sz_add_check(" not in read("migrations/025_b_accounting_integrity.sql")
    dsn, admin = _fresh_db(test_db_url, "e2_helper")
    try:
        _apply_files(dsn, lambda n: n < "034")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE FUNCTION public.sz_add_check(a text, b text, c text) RETURNS void AS 'SELECT 1' LANGUAGE sql")
            conn.execute(read("migrations/034_e2_infra_cleanup.sql"))
            conn.execute(read("migrations/034_e2_infra_cleanup.sql"))
            assert conn.execute("SELECT to_regprocedure('public.sz_add_check(text,text,text)')").fetchone()[0] is None
    finally:
        _drop_db(admin, dsn)


def test_r_e_05_databases_that_applied_the_earlier_025_keep_passing_checksum_verification(migrated_db):
    old = next(iter(migrate.SUPERSEDED_CHECKSUMS["025_b_accounting_integrity.sql"]))
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = '025_b_accounting_integrity.sql'", (old,))
    assert migrate.run_migrations(migrated_db, check_only=True) == []
    assert migrate.run_migrations(migrated_db) == []
    with psycopg.connect(migrated_db) as conn:
        stored = conn.execute("SELECT checksum FROM schema_migrations WHERE version = '025_b_accounting_integrity.sql'").fetchone()[0]
    # The successor digest is not recorded: 025's extra DML did not run on this database (039 backfills it).
    assert stored == old
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("UPDATE schema_migrations SET checksum = 'deadbeef' WHERE version = '025_b_accounting_integrity.sql'")
    with pytest.raises(migrate.MigrationError, match="checksum mismatch"):
        migrate.run_migrations(migrated_db, check_only=True)


# ---------------------------------------------------------------- R-E-06


def test_r_e_06_caddy_no_longer_writes_cache_control_and_flask_only_trusts_the_current_hash(client):
    caddy = read("Caddyfile")
    directives = "\n".join(line for line in caddy.splitlines() if not line.strip().startswith("#"))
    assert "Cache-Control" not in directives and "static_cache" not in directives
    from app.blueprints.website import ASSET_VERSION

    good = client.get(f"/static/css/brand.css?v={ASSET_VERSION}")
    assert good.status_code == 200 and "immutable" in good.headers["Cache-Control"]
    stale = client.get("/static/css/brand.css?v=0123456789")
    assert stale.status_code == 200 and "immutable" not in stale.headers["Cache-Control"]
    missing = client.get(f"/static/css/does-not-exist.css?v={ASSET_VERSION}")
    assert missing.status_code == 404 and "immutable" not in missing.headers.get("Cache-Control", "")


# ---------------------------------------------------------------- R-E-07


def test_r_e_07_every_token_route_is_scrubbed_from_the_access_log(app):
    spec = importlib.util.spec_from_file_location("sz_gunicorn_conf", ROOT / "gunicorn.conf.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    checked = 0
    for rule in app.url_map.iter_rules():
        if not re.search(r"<(?:[^>:]+:)?[a-z_]*token[a-z_]*>", rule.rule):
            continue
        sample = re.sub(r"<(?:[^>:]+:)?([a-z_]*token[a-z_]*)>", "SECRETTOKENVALUE", rule.rule)
        sample = re.sub(r"<[^>]+>", "x1", sample)
        if "/mcp-tokens" in sample or sample.startswith("/integrations/"):
            continue
        scrubbed = module.scrub_path(f"GET {sample} HTTP/1.1")
        assert "SECRETTOKENVALUE" not in scrubbed, rule.rule
        checked += 1
    assert checked >= 4
    assert "SECRETTOKENVALUE" not in module.scrub_path("POST /api/v1/webhooks/email/unsubscribe/SECRETTOKENVALUE")


# ---------------------------------------------------------------- R-E-08


def _generate_deploy_wrapper(tmp_path: Path, app_dir: str = "/opt/storyzenic-erp") -> Path:
    fragment = subprocess.run(
        ["sed", "-n", "/^cat > \\/usr\\/local\\/sbin\\/sz-deploy <<WRAP/,/^WRAP/p", str(ROOT / "scripts" / "vps_hardening.sh")],
        capture_output=True, text=True, check=True,
    ).stdout
    out = tmp_path / "sz-deploy"
    gen = tmp_path / "gen.sh"
    gen.write_text(fragment.replace("/usr/local/sbin/sz-deploy", str(out)))
    subprocess.run(["bash", str(gen)], env={**os.environ, "APP_DIR": app_dir}, check=True)
    return out


def test_r_e_08_deploy_wrapper_sets_release_checks_ownership_and_validates_the_ref(tmp_path):
    wrapper = _generate_deploy_wrapper(tmp_path)
    text = wrapper.read_text()
    assert subprocess.run(["bash", "-n", str(wrapper)]).returncode == 0
    assert 'APP_DIR="/opt/storyzenic-erp"' in text
    assert 'RELEASE="$(/usr/bin/git rev-parse --short HEAD)"' in text and "export RELEASE" in text
    assert "git fetch" in text and "checkout --detach" in text
    assert "must be owned by root" in text
    proc = subprocess.run(["bash", str(wrapper), "--upload-pack=evil"], capture_output=True, text=True)
    assert proc.returncode != 0
    hardening = read("scripts/vps_hardening.sh")
    assert "root-owned checkout" in hardening


# ---------------------------------------------------------------- R-E-09


GOOD_ENV = {
    "POSTGRES_USER": "storyzenic", "POSTGRES_DB": "storyzenic_erp", "POSTGRES_PASSWORD": "Owner-Pass_0123456789", "APP_DB_PASSWORD": "App-Pass_0123456789x",
    "SECRET_KEY": "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A", "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt", "DEVICE_PUSH_SHARED_SALT": "d" * 20,
    "APP_DOMAIN": "app.example.test", "APP_BASE_URL": "https://app.example.test", "PUBLIC_SITE_URL": "https://www.example.test",
    "ALLOWED_APP_HOSTS": "app.example.test", "ALLOWED_ORIGINS": "https://www.example.test",
}


def test_r_e_09_preflight_checks_hosts_urls_origins_identifiers_and_dev_flags():
    from scripts.preflight_env import check_environment

    assert check_environment(GOOD_ENV) == []

    def problems(**overrides):
        return " | ".join(check_environment({**GOOD_ENV, **overrides}))

    assert "ALLOWED_APP_HOSTS must contain APP_DOMAIN" in problems(ALLOWED_APP_HOSTS="app.storyzenic.com")
    assert "APP_BASE_URL" in problems(APP_BASE_URL="http://app.example.test")
    assert "must equal APP_DOMAIN" in problems(APP_BASE_URL="https://other.example.test", ALLOWED_APP_HOSTS="other.example.test,app.example.test")
    assert "PUBLIC_SITE_URL" in problems(PUBLIC_SITE_URL="https://localhost")
    assert "ALLOWED_ORIGINS" in problems(ALLOWED_ORIGINS="https://www.example.test,http://localhost:3000")
    assert "POSTGRES_USER" in problems(POSTGRES_USER="owner@evil/db")
    assert "APP_DB_USER" in problems(APP_DB_USER="app user")
    for flag in ("ALLOW_MOCK_ATTENDANCE", "ALLOW_INSECURE_DEV", "ALLOW_SEED_HOST", "ZK_ALLOW_LOOPBACK", "ALLOW_MOCK_OAUTH"):
        assert flag in problems(**{flag: "1"}), flag
    assert "DEVICE_PUSH_ALLOW_HTTP" in problems(DEVICE_PUSH_ALLOW_HTTP="1")
    assert "APP_BASE_URL must be set" in problems(APP_BASE_URL="")


def test_r_e_09_runbook_verifies_with_a_real_erp_route_not_healthz():
    deploy = read("DEPLOY_VPS.md")
    assert "curl -sI https://<APP_DOMAIN>/login" in deploy


# ---------------------------------------------------------------- R-E-10


def test_r_e_10_prod_compose_pins_dev_only_flags_and_code_ignores_them_in_production(monkeypatch):
    prod = compose("docker-compose.prod.yml")["services"]
    for name in ("app", "worker"):
        env = prod[name]["environment"]
        for flag in ("ALLOW_MOCK_ATTENDANCE", "ALLOW_INSECURE_DEV", "ALLOW_SEED_HOST", "ZK_ALLOW_LOOPBACK"):
            assert env[flag] == "0", (name, flag)
    from app.blueprints import attendance

    monkeypatch.setenv("ALLOW_MOCK_ATTENDANCE", "1")
    monkeypatch.setenv("ALLOW_INSECURE_DEV", "1")
    monkeypatch.setenv("FLASK_ENV", "production")
    assert attendance.mock_attendance_allowed() is False
    assert attendance._insecure_dev_allowed() is False
    monkeypatch.setenv("FLASK_ENV", "development")
    assert attendance.mock_attendance_allowed() is True
    assert attendance._insecure_dev_allowed() is True


# ---------------------------------------------------------------- R-E-11


def test_r_e_11_dr_runbook_loads_the_env_file_before_using_its_variables():
    deploy = read("DEPLOY_VPS.md")
    section = deploy[deploy.index("DROP DATABASE IF EXISTS $POSTGRES_DB"):]
    before = deploy[: deploy.index("DROP DATABASE IF EXISTS $POSTGRES_DB")]
    assert "set -a; . ./.env; set +a" in before[-1500:]
    assert section


# ---------------------------------------------------------------- R-E-12


def test_r_e_12_ratelimit_zone_matches_real_routes_and_caddy_build_is_pinned(app):
    example = read("caddy/conf.d/ratelimit.caddy.example")
    path_line = next(line for line in example.splitlines() if line.strip().startswith("path /login"))
    paths = path_line.split()[1:]
    rules = [r.rule for r in app.url_map.iter_rules()]
    for path in paths:
        prefix = path.rstrip("*")
        assert any(rule == path or rule.startswith(prefix) for rule in rules), path
    assert "/api/v1/auth" not in example
    docker = read("Dockerfile.caddy")
    assert docker.count("@sha256:") == 2
    assert re.search(r"--with github\.com/mholt/caddy-ratelimit@v\d+\.\d+\.\d+", docker)
    override = compose("docker-compose.ratelimit.yml")["services"]["caddy"]
    assert override["build"]["dockerfile"] == "Dockerfile.caddy"
    assert "caddy/conf.d/*.caddy" in read(".gitignore")


# ---------------------------------------------------------------- R-E-13


def test_r_e_13_restore_drill_accepts_a_backup_that_predates_the_latest_release(tmp_path):
    n = len(MIGRATIONS)
    env = _stub_env(tmp_path, extra={"STUB_MIGRATION_COUNT": str(n - 1), "STUB_RESTORE_RESULT": f"3|2|5|10|{n - 1}|0|0.00|0"})
    assert _run("backup.sh", env).returncode == 0
    proc = _run("restore_test.sh", env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "predates the latest release" in proc.stderr


def test_r_e_13_docs_match_the_scripts():
    deploy = read("DEPLOY_VPS.md")
    assert "30 days" in deploy and "--min-age 30d" in read("scripts/backup.sh")
    sop = read("docs/sop/en/04-portal-bi-backup-vps.md")
    assert "COMPOSE_FILE=docker-compose.prod.yml" in sop and "Section 5" not in sop
    assert "historical" in read("PROGRESS.md").lower() and "historical" in read("QA_QC_REPORT.md").lower()


# ---------------------------------------------------------------- R-E-14


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed (never skipped in CI)")
def test_r_e_14_revoke_list_follows_the_delete_guard_triggers(migrated_db, test_db_url):
    dsn = migrated_db
    role, password = "sz_e2_revoke_role", "E2-Revoke-Role-Pass-0123"
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": password}
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE sz_future_ledger (id SERIAL PRIMARY KEY, amount NUMERIC)")
        conn.execute("CREATE TABLE sz_plain_table (id SERIAL PRIMARY KEY, note TEXT)")
        conn.execute("CREATE TRIGGER trg_sz_future_ledger_no_delete BEFORE DELETE ON sz_future_ledger FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete()")
    try:
        subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn], env=env, check=True, capture_output=True, text=True)
        with psycopg.connect(dsn) as conn:
            guarded = [r[0] for r in conn.execute(
                "SELECT c.relname FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid WHERE NOT g.tgisinternal AND g.tgname LIKE 'trg\\_%\\_no\\_delete'"
            ).fetchall()]
            assert "sz_future_ledger" in guarded and len(guarded) >= 13
            for table in guarded + ["document_counters", "fx_rates", "proposal_conversions"]:
                assert conn.execute("SELECT has_table_privilege(%s, %s, 'DELETE')", (role, f"public.{table}")).fetchone()[0] is False, table
            assert conn.execute("SELECT has_table_privilege(%s, 'public.sz_plain_table', 'DELETE')", (role,)).fetchone()[0] is True
            assert conn.execute("SELECT has_table_privilege(%s, 'public.document_counters', 'UPDATE')", (role,)).fetchone()[0] is False
            assert conn.execute("SELECT has_table_privilege(%s, 'public.document_counters', 'SELECT')", (role,)).fetchone()[0] is True
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{urlparse(dsn).path.lstrip("/")}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(_swap_db(test_db_url, "postgres"), autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


# ---------------------------------------------------------------- R-E-15


def test_r_e_15_tests_do_not_depend_on_the_calendar_date_for_payroll_and_have_shuffle_support():
    assert '"month_key": "2026-12"' not in read("tests/test_stage3_accounting_payroll_k40.py")
    conftest = read("tests/conftest.py")
    assert "TEST_SHUFFLE_SEED" in conftest and "def restore_seeded_users" in conftest
    assert "part1" not in read("tests/test_remediation_e.py")


# ---------------------------------------------------------------- R-E-16


def test_r_e_16_test_image_is_self_contained_and_runtime_image_excludes_tests():
    ignored = [ln.strip() for ln in read(".dockerignore").splitlines()]
    assert "tests/" not in ignored and "seed.py" not in ignored
    docker = read("Dockerfile")
    runtime = docker.split("FROM base AS runtime")[1]
    assert "rm -rf /app/tests /app/seed.py" in runtime
    assert "docker build --target test" in read(".github/workflows/ci.yml")


# ---------------------------------------------------------------- R-E-17


def test_r_e_17_reseeding_does_not_print_a_k40_token_that_was_never_stored(test_db_url, monkeypatch, capsys):
    import seed
    from app.db import init_pool

    dsn, admin = _fresh_db(test_db_url, "e2_seed")
    try:
        migrate.run_migrations(dsn)
        monkeypatch.setenv("FLASK_ENV", "development")
        monkeypatch.setenv("SEED_DEMO", "1")
        monkeypatch.delenv("SEED_FIXED_PASSWORDS", raising=False)
        try:
            seed.run_seed(dsn)
            first = capsys.readouterr().out
            seed.run_seed(dsn)
            second = capsys.readouterr().out
        finally:
            init_pool(test_db_url)
        assert "K40 device token" in first
        assert "K40 device token" not in second
    finally:
        _drop_db(admin, dsn)


# ---------------------------------------------------------------- R-E-18


def test_r_e_18_supply_chain_locks_images_and_dependabot_scope():
    for txt, lock in (("requirements.txt", "requirements.lock"), ("requirements-dev.txt", "requirements-dev.lock"), ("sync_agent/requirements.txt", "sync_agent/requirements.lock")):
        pinned = dict(re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s\\;]+)", read(lock), flags=re.M))
        lowered = {k.lower().replace("_", "-"): v for k, v in pinned.items()}
        for line in read(txt).splitlines():
            line = line.split("#")[0].strip()
            if not line or line.startswith("-"):
                continue
            name, _, version = line.partition("==")
            assert lowered[re.sub(r"\[.*\]", "", name).lower().replace("_", "-")] == version, (txt, line)
        assert read(lock).count("--hash=sha256:") >= len(pinned)
    dependabot = yaml.safe_load(read(".github/dependabot.yml"))["updates"]
    assert {(u["package-ecosystem"], u["directory"]) for u in dependabot} >= {("pip", "/sync_agent"), ("docker", "/ci/tools"), ("pip", "/"), ("docker", "/")}
    ci_text = read(".github/workflows/ci.yml")
    for digest in re.findall(r"@sha256:[0-9a-f]{64}", read("ci/tools/Dockerfile")):
        assert digest in ci_text, digest
    assert "sync_agent/requirements.lock" in ci_text
    assert "${{ env.CI_DB_PASSWORD }}" in ci_text


# ---------------------------------------------------------------- R-E-20


def test_r_e_20_operational_nits():
    assert "eol=lf" in read(".gitattributes") and "*.sh text eol=lf" in read(".gitattributes")
    assert "email {$ACME_EMAIL}" in read("Caddyfile")
    prod = compose("docker-compose.prod.yml")
    assert "ACME_EMAIL" in prod["services"]["caddy"]["environment"]
    grace = int(prod["x-hardening"]["stop_grace_period"].rstrip("s"))
    spec = importlib.util.spec_from_file_location("sz_gunicorn_conf2", ROOT / "gunicorn.conf.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert grace >= module.graceful_timeout + 10
    sql_header = "\n".join(read("scripts/setup_dml_role.sql").splitlines()[:12])
    assert '-v app_pw="$APP_DB_PASSWORD"' not in sql_header
    restore = read("scripts/restore_test.sh")
    assert "shred" in restore
    assert "off the VPS" in read("DEPLOY_VPS.md") or "same host" in read("DEPLOY_VPS.md")


# ---------------------------------------------------------------- docs pass (round 2)


def test_r_e_sql_review_table_matches_ruff_s608():
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff not installed in this environment")
    proc = subprocess.run([ruff, "check", "--isolated", "--select", "S608", "app", "--output-format", "concise"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    flagged = set(re.findall(r"^(app/[\w/]+\.py):(\d+):", proc.stdout, flags=re.M))
    flagged = {f"{path}:{line}" for path, line in flagged}
    section_a = read("docs/security/SQL_REVIEW.md").split("## A.")[1].split("## B.")[0]
    documented = set(re.findall(r"`(app/[\w/]+\.py:\d+)`", section_a))
    assert flagged == documented, (sorted(flagged - documented), sorted(documented - flagged))
    assert f"## A. Sites flagged by ruff `S608` ({len(flagged)})" in read("docs/security/SQL_REVIEW.md")
    assert f"# {len(flagged)} sites" in read("docs/security/SQL_REVIEW.md")


def test_every_env_var_read_by_the_code_is_in_env_example():
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", read(".env.example"), flags=re.M))
    patterns = [
        re.compile(r"""(?:environ(?:\.get)?|getenv)\s*[\(\[]\s*["']([A-Z][A-Z0-9_]+)["']"""),
        re.compile(r"""\b(?:_?env_int|_env_bool|_env_flag|env_bool|env_int|env\.get|_getenv)\s*\(\s*["']([A-Z][A-Z0-9_]{3,})["']"""),
    ]
    constant = re.compile(r"""^ENV_[A-Z0-9_]+\s*=\s*["']([A-Z][A-Z0-9_]+)["']""", re.M)
    used: set[str] = set()
    for rel in ("app", "worker.py", "sync_agent", "scripts", "migrate.py", "seed.py", "gunicorn.conf.py", "wsgi.py"):
        path = ROOT / rel
        for file in [path] if path.is_file() else path.rglob("*.py"):
            text = file.read_text(encoding="utf-8")
            for pattern in patterns:
                used.update(pattern.findall(text))
            used.update(constant.findall(text))
    assert not (used - documented), sorted(used - documented)
    for name in ("STEP_UP_MAX_AGE_MINUTES", "MFA_RECOVERY_PEPPER", "INTEGRATION_ENCRYPTION_SALT", "INTEGRATION_ENCRYPTION_DROP_LEGACY", "ZK_ALLOWED_PORTS", "ACME_EMAIL",
                 "WORKER_STEP_HARD_TIMEOUT_SECONDS", "ATTENDANCE_MAX_PUNCH_AGE_DAYS", "ZKTECO_PULSE_ALLOW_HTTP_KEY", "TEST_RUNTIME_DB_ROLE"):
        assert name in documented, name


def test_every_approval_entity_type_created_in_code_is_mapped_to_a_module():
    from app.approvals import APPROVAL_ENTITY_MODULE

    created: set[str] = set()
    for file in (ROOT / "app").rglob("*.py"):
        text = file.read_text(encoding="utf-8")
        created.update(re.findall(r'create_approval_request\(\s*(?:\n\s*)?entity_type\s*=\s*"([a-z_]+)"', text))
        created.update(re.findall(r'create_approval_request\(\s*"([a-z_]+)"', text))
    assert created
    assert not (created - set(APPROVAL_ENTITY_MODULE)), sorted(created - set(APPROVAL_ENTITY_MODULE))
    assert APPROVAL_ENTITY_MODULE["device_user_map"] == "attendance"


def test_migration_guide_and_readme_cover_every_migration_and_stale_claims_are_gone():
    guide = read("docs/MIGRATION_GUIDE.md")
    for path in MIGRATIONS:
        number = path.name[:3]
        if int(number) >= 24:
            assert f"| {number} | `{path.name}`" in guide, path.name
    assert "024` to `039`" in guide and "migrations 024-039" in read("README.md")
    stale = {
        "docs/CHANGELOG.md": ["the shorter window wins (area"],
        "docs/MIGRATION_GUIDE.md": ["the shorter window wins", "is not derived from `APP_DOMAIN`", "Default is only `app.storyzenic.com`"],
        "README.md": ["is not derived from `APP_DOMAIN`", "do not set it empty)"],
        ".env.example": ["NOT derived from APP_DOMAIN", "SHORTER window wins"],
        "DEPLOY_VPS.md": ["not derived from `APP_DOMAIN`"],
        "docs/security/SECURITY_MODEL.md": ["`script-src-attr 'unsafe-inline'` (about 193"],
    }
    for rel, needles in stale.items():
        text = read(rel)
        for needle in needles:
            assert needle not in text, (rel, needle)
    security = read("docs/security/SECURITY_MODEL.md")
    assert "script-src-attr 'none'" in security and "Owner cannot change financial settings directly" in security.replace("the Owner cannot", "Owner cannot")
    assert "disables the requirement" in read("README.md") or "DISABLES the requirement" in read(".env.example")
    for adr in range(21, 32):
        assert f"## ADR-0{adr}:" in read("DECISIONS.md"), adr
