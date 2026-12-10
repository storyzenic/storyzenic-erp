"""Regression tests for audit area E (infra / DevSecOps / quality): findings E-01 .. E-56."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
import yaml

import migrate
from tests.conftest import assert_safe_test_database, get_csrf_from_html, login_as

ROOT = Path(__file__).resolve().parents[1]
ADMIN_DSN_DB = "postgres"


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def compose(rel: str) -> dict:
    return yaml.safe_load(read(rel))


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


@pytest.fixture(scope="module")
def scratch_db(test_db_url):
    """A separate, freshly migrated database (no seed) for migration-runner and role tests."""
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_e_scratch"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, ADMIN_DSN_DB)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    applied = migrate.run_migrations(dsn)
    yield dsn, applied
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _first_row(dsn: str, sql: str, params: tuple = ()):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, params).fetchone()


# ----------------------------------------------------------------------------------------------------------------
# E-01 least-privilege runtime role
# ----------------------------------------------------------------------------------------------------------------
def test_e01_prod_compose_runtime_uses_dml_role_and_one_shot_migrate():
    prod = compose("docker-compose.prod.yml")["services"]
    for name in ("app", "worker"):
        url = prod[name]["environment"]["DATABASE_URL"]
        assert "APP_DB_USER" in url and "APP_DB_PASSWORD" in url
        assert "POSTGRES_USER" not in url
    assert "migrate.py" not in json.dumps(prod["app"]["command"])
    assert prod["migrate"]["restart"] == "no"
    assert "migrate.py" in json.dumps(prod["migrate"]["command"])
    assert prod["app"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert prod["app"]["depends_on"]["db-roles"]["condition"] == "service_completed_successfully"
    assert prod["worker"]["depends_on"]["db-roles"]["condition"] == "service_completed_successfully"
    assert "setup_dml_role.sql" in json.dumps(prod["db-roles"])


def test_e01_migration_runner_prefers_owner_dsn(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@h/db")
    monkeypatch.setenv("MIGRATE_DATABASE_URL", "postgresql://owner@h/db")
    assert migrate.get_migration_database_url() == "postgresql://owner@h/db"
    monkeypatch.delenv("MIGRATE_DATABASE_URL")
    assert migrate.get_migration_database_url() == "postgresql://app@h/db"


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed (never skipped in CI)")
def test_e01_e06_dml_role_script_grants_dml_but_not_ddl_or_history_deletes(scratch_db):
    dsn, _ = scratch_db
    role, password = "sz_app_e_test_role", "TestRolePassw0rd-ok"
    admin = _swap_db(dsn, ADMIN_DSN_DB)
    env = {**os.environ, "APP_DB_PASSWORD": password, "APP_DB_USER": role}
    cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn]
    try:
        for _ in range(2):  # idempotent
            subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)

        parsed = urlparse(dsn)
        app_dsn = urlunparse(parsed._replace(netloc=f"{role}:{password}@{parsed.hostname}:{parsed.port or 5432}"))
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM designations").fetchone()[0] >= 6
            conn.execute("INSERT INTO login_attempts (ip) VALUES ('203.0.113.9')")
            conn.execute("DELETE FROM login_attempts WHERE ip = '203.0.113.9'")
            for sql in (
                "DELETE FROM audit_log",
                "DELETE FROM journal_lines",
                "DELETE FROM invoices",
                "UPDATE schema_migrations SET checksum = ''",
                "ALTER TABLE users ADD COLUMN sz_probe INT",
                "ALTER TABLE journal_lines DISABLE TRIGGER ALL",
                "COPY (SELECT 1) TO PROGRAM 'id'",
                "CREATE TABLE sz_probe (id INT)",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)
            assert conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0] is False

        unsafe = subprocess.run(cmd, env={**env, "APP_DB_USER": urlparse(dsn).username}, capture_output=True, text=True)
        assert unsafe.returncode != 0 and "must not be" in (unsafe.stdout + unsafe.stderr)
        no_pw = subprocess.run(cmd, env={k: v for k, v in env.items() if k != "APP_DB_PASSWORD"}, capture_output=True, text=True)
        assert no_pw.returncode != 0
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{urlparse(dsn).path.lstrip("/")}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


# ----------------------------------------------------------------------------------------------------------------
# E-02 placeholders / preflight
# ----------------------------------------------------------------------------------------------------------------
def test_e02_placeholder_detection_covers_env_example_values():
    from app.secret_placeholders import is_placeholder

    for value in ("", "change-me-to-a-separate-encryption-key", "change-me-device-salt", "storyzenic_dev_pass", "Change-Me-Anything", "dev-salt"):
        assert is_placeholder(value), value
    assert not is_placeholder("x" * 12 + "kT9q" * 8)


def test_e02_production_boot_rejects_published_encryption_key(monkeypatch):
    from app import create_app

    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "change-me-to-a-separate-encryption-key")
    monkeypatch.setenv("DEVICE_PUSH_SHARED_SALT", "a-real-device-salt-0123456789")
    with pytest.raises(RuntimeError, match="INTEGRATION_ENCRYPTION_KEY"):
        create_app({"SECRET_KEY": "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A", "DATABASE_URL": os.environ["TEST_DATABASE_URL"]})


def test_e02_crypto_vault_rejects_placeholder_key_in_production(monkeypatch):
    from app import crypto_vault

    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", "change-me-to-a-separate-encryption-key")
    with pytest.raises(RuntimeError):
        crypto_vault.encrypt_credentials({"k": "v"})


def test_e02_preflight_rejects_placeholders_and_unsafe_db_passwords():
    from scripts.preflight_env import check_environment

    good = {
        "POSTGRES_USER": "storyzenic", "POSTGRES_PASSWORD": "Owner-Pass_0123456789", "APP_DB_PASSWORD": "App-Pass_0123456789x",
        "SECRET_KEY": "Zq7LmW2xRt9VbN4dKc6HyPa1JuGe0sFoTi5A", "INTEGRATION_ENCRYPTION_KEY": "Vb3NdKc8HyPq1JuGe5sFoTi2AzXw7LmW9xRt", "DEVICE_PUSH_SHARED_SALT": "d" * 20,
        "APP_BASE_URL": "https://app.example.test", "PUBLIC_SITE_URL": "https://www.example.test",
    }
    assert check_environment(good) == []
    bad = {**good, "POSTGRES_PASSWORD": "storyzenic_dev_pass", "APP_DB_PASSWORD": "p@ss/word:with#chars!!", "SECRET_KEY": "change-me-to-a-long-random-hex-string"}
    problems = " ".join(check_environment(bad))
    assert "POSTGRES_PASSWORD" in problems and "URL-safe" in problems and "SECRET_KEY" in problems
    assert any("differ" in p for p in check_environment({**good, "APP_DB_PASSWORD": good["POSTGRES_PASSWORD"]}))
    assert any("APP_DB_USER" in p for p in check_environment({**good, "APP_DB_USER": "storyzenic"}))


def test_e02_env_example_ships_no_plausible_secret_placeholders():
    values = {}
    for line in read(".env.example").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, rest = line.partition("=")
            values[key.strip()] = rest.split(" #")[0].strip()
    for key in ("SECRET_KEY", "INTEGRATION_ENCRYPTION_KEY", "DEVICE_PUSH_SHARED_SALT", "POSTGRES_PASSWORD", "APP_DB_PASSWORD", "FRAMER_WEBHOOK_SECRET"):
        assert values[key] == "", key
    assert "DATABASE_URL" not in values


# ----------------------------------------------------------------------------------------------------------------
# E-03 / E-04 / E-55 dev compose
# ----------------------------------------------------------------------------------------------------------------
def test_e03_e04_e55_dev_compose_is_unambiguously_local_and_worker_boots():
    dev = compose("docker-compose.yml")["services"]
    assert "caddy" not in dev
    for name in ("app", "worker"):
        env = dev[name]["environment"]
        assert env["FLASK_ENV"] == "development"
        assert env["ALLOW_INSECURE_DEV"] == "1"
    assert "seed.py" not in json.dumps(dev["app"]["command"])
    assert dev["worker"]["depends_on"]["app"]["condition"] == "service_healthy"
    assert "@sha256:" in dev["postgres"]["image"]
    assert "logging" in dev["app"]


def test_e04_worker_can_create_app_with_dev_compose_environment(monkeypatch):
    from app import create_app

    env = compose("docker-compose.yml")["services"]["worker"]["environment"]
    for key in ("FLASK_ENV", "ALLOW_INSECURE_DEV", "SECRET_KEY", "INTEGRATION_ENCRYPTION_KEY", "DEVICE_PUSH_SHARED_SALT"):
        value = env[key]
        default = re.search(r":-([^}]+)\}", value)
        monkeypatch.setenv(key, default.group(1) if default else value)
    app = create_app({"DATABASE_URL": os.environ["TEST_DATABASE_URL"]})
    assert app is not None


# ----------------------------------------------------------------------------------------------------------------
# E-05 / E-34 / E-35 / E-36 migrations on a fresh database
# ----------------------------------------------------------------------------------------------------------------
def test_e05_no_invented_fx_rates_after_migrations(scratch_db):
    dsn, _ = scratch_db
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT currency, source FROM fx_rates ORDER BY currency").fetchall()
    assert rows == [("BDT", "bootstrap")]


def test_e05_cleanup_keeps_operator_entered_rates(scratch_db):
    dsn, _ = scratch_db
    sql = read("migrations/029_indexes_and_bootstrap_cleanup.sql").split("-- 2.")[0]
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source) VALUES ('USD', 119.5, '2020-01-01', 'bootstrap'), ('USD', 121, '2020-01-02', 'manual')")
        conn.execute(sql)
        left = conn.execute("SELECT source FROM fx_rates WHERE currency = 'USD' ORDER BY effective_date").fetchall()
        conn.execute("ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable")
        conn.execute("DELETE FROM fx_rates WHERE currency = 'USD'")
        conn.execute("ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable")
        conn.commit()
    assert left == [("bootstrap",), ("manual",)]


def test_e34_e35_indexes(scratch_db):
    dsn, _ = scratch_db
    unindexed_expected = [
        ("accounting_periods", "closed_by"), ("credit_notes", "client_id"), ("credit_notes", "journal_entry_id"), ("credit_notes", "created_by"),
        ("payments", "reconciled_by"), ("notification_reads", "user_id"), ("calendar_external_feeds", "created_by"),
        ("external_calendar_events", "feed_id"), ("email_campaigns", "created_by"), ("email_sequences", "created_by"),
        ("email_sequence_enrollments", "lead_id"), ("email_deliveries", "campaign_id"), ("email_deliveries", "sequence_id"),
        ("email_deliveries", "client_id"), ("lead_touchpoints", "actor_id"), ("client_onboarding_checklists", "contract_id"),
        ("client_onboarding_checklists", "completed_by"),
    ]
    with psycopg.connect(dsn) as conn:
        for table, column in unindexed_expected:
            found = conn.execute(
                """
                SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = (i.indkey::smallint[])[0]
                WHERE i.indrelid = %s::regclass AND a.attname = %s AND i.indpred IS NULL
                """,
                (table, column),
            ).fetchone()
            assert found, f"{table}.{column} has no supporting index"
        names = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'").fetchall()}
    assert "idx_pay_items_emp_status_run" in names
    assert {"idx_api_idempotency_keys_created", "idx_webhook_idempotency_events_created", "idx_oauth_states_expires",
            "idx_integration_events_status_created", "idx_automation_runs_status_created"} <= names
    assert "idx_journal_lines_account_entry" not in names and "idx_deliverables_stage_sla" not in names


def test_e36_types_and_validated_constraints(scratch_db):
    dsn, _ = scratch_db
    with psycopg.connect(dsn) as conn:
        dtype = conn.execute("SELECT data_type FROM information_schema.columns WHERE table_name = 'notification_reads' AND column_name = 'notification_id'").fetchone()[0]
        validated = conn.execute("SELECT convalidated FROM pg_constraint WHERE conname = 'chk_accounting_periods_date_order'").fetchone()[0]
    assert dtype == "bigint" and validated is True


# ----------------------------------------------------------------------------------------------------------------
# E-06 / E-07 / E-08 / E-37 DB integrity (seeded test database, every probe rolled back)
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture()
def db(test_db_url):
    conn = psycopg.connect(test_db_url)
    yield conn
    conn.rollback()
    conn.close()


def _expect(db, exc, sql, params=(), match=None):
    with pytest.raises(exc, match=match):
        db.execute(sql, params)
    db.rollback()


def _issued_invoice(db) -> int:
    client_id = db.execute("SELECT id FROM clients ORDER BY id LIMIT 1").fetchone()[0]
    return db.execute(
        "INSERT INTO invoices (invoice_number, client_id, currency, subtotal, total_amount, fx_rate_to_bdt, status) "
        "VALUES (%s, %s, 'USD', 10, 10, 120, 'sent') RETURNING id",
        (f"E06-{os.urandom(4).hex()}", client_id),
    ).fetchone()[0]


def test_e06_delete_and_truncate_are_blocked_on_financial_history(db):
    inv = _issued_invoice(db)
    line = db.execute("INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, 'x', 1, 10, 10) RETURNING id", (inv,)).fetchone()[0]
    pay = db.execute("INSERT INTO payments (invoice_id, currency_received, amount_received_fx, actual_bdt_received) VALUES (%s, 'USD', 10, 1200) RETURNING id", (inv,)).fetchone()[0]
    for table, row_id in (("payments", pay), ("invoice_lines", line), ("invoices", inv)):
        _expect_in_txn(db, psycopg.errors.RaiseException, f"DELETE FROM {table} WHERE id = %s", (row_id,), match="does not allow DELETE")  # noqa: S608
    triggers = {r[0] for r in db.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal").fetchall()}
    for table in ("invoices", "invoice_lines", "payments", "credit_notes", "pay_items", "payroll_runs", "expenses", "purchase_orders", "approvals", "pay_profiles", "contract_versions", "commissions"):
        assert f"trg_{table}_no_delete" in triggers, table
    db.rollback()
    for table in ("journal_entries", "journal_lines", "payslips", "invoices", "payments", "schema_migrations"):
        assert f"trg_{table}_no_truncate" in triggers, table
        _expect(db, psycopg.errors.RaiseException, f"TRUNCATE {table} CASCADE", match="cannot be truncated")  # noqa: S608


def _expect_in_txn(db, exc, sql, params=(), match=None):
    """Assert a statement fails without aborting the surrounding transaction (savepoint)."""
    db.execute("SAVEPOINT probe")
    with pytest.raises(exc, match=match):
        db.execute(sql, params)
    db.execute("ROLLBACK TO SAVEPOINT probe")


def test_e06_issued_invoice_money_fields_are_frozen(db):
    inv = _issued_invoice(db)
    _expect_in_txn(db, psycopg.errors.RaiseException, "UPDATE invoices SET total_amount = total_amount + 1 WHERE id = %s", (inv,), match="immutable")
    _expect_in_txn(db, psycopg.errors.RaiseException, "UPDATE invoices SET currency = 'EUR' WHERE id = %s", (inv,), match="immutable")
    db.execute("UPDATE invoices SET status = 'partial', void_reason = 'ok' WHERE id = %s", (inv,))
    draft = db.execute(
        "INSERT INTO invoices (invoice_number, client_id, currency, total_amount, fx_rate_to_bdt, status) VALUES (%s, (SELECT id FROM clients LIMIT 1), 'USD', 5, 1, 'draft') RETURNING id",
        (f"E06D-{os.urandom(4).hex()}",),
    ).fetchone()[0]
    db.execute("UPDATE invoices SET total_amount = 6 WHERE id = %s", (draft,))


def test_e06_posted_payment_amounts_are_frozen(db):
    inv = _issued_invoice(db)
    pay = db.execute("INSERT INTO payments (invoice_id, currency_received, amount_received_fx, actual_bdt_received) VALUES (%s, 'USD', 10, 1200) RETURNING id", (inv,)).fetchone()[0]
    _expect_in_txn(db, psycopg.errors.RaiseException, "UPDATE payments SET actual_bdt_received = actual_bdt_received + 1 WHERE id = %s", (pay,), match="immutable")
    db.execute("UPDATE payments SET status = 'voided', statement_ref = 'r' WHERE id = %s", (pay,))


def test_e06_history_foreign_keys_restrict_instead_of_cascade(db):
    rows = db.execute(
        """
        SELECT conrelid::regclass::text FROM pg_constraint
        WHERE contype = 'f' AND pg_get_constraintdef(oid) LIKE '%%ON DELETE CASCADE%%'
          AND conrelid::regclass::text IN ('pay_profiles', 'commission_rules', 'contract_versions')
        """
    ).fetchall()
    assert rows == []


def test_e07_dual_control_cannot_be_bypassed_with_null_creator(db):
    emp = db.execute("SELECT id FROM employees ORDER BY id LIMIT 1").fetchone()[0]
    owner = db.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
    _expect(
        db, psycopg.errors.CheckViolation,
        "INSERT INTO pay_profiles (employee_id, pay_type, effective_from, status, created_by, approved_by) VALUES (%s, 'fixed', CURRENT_DATE, 'pending', NULL, %s)",
        (emp, owner), match="chk_pay_profile_dual_v2",
    )
    _expect(
        db, psycopg.errors.CheckViolation,
        "INSERT INTO pay_profiles (employee_id, pay_type, effective_from, status, created_by, approved_by) VALUES (%s, 'fixed', CURRENT_DATE, 'pending', %s, %s)",
        (emp, owner, owner), match="chk_pay_profile_dual_v2",
    )
    _expect(
        db, psycopg.errors.CheckViolation,
        "INSERT INTO expenses (category, description, amount, amount_bdt, creator_id, approver_id) VALUES ('x', 'y', 1, 1, %s, %s)",
        (owner, owner), match="chk_expenses_dual_control",
    )
    _expect(
        db, psycopg.errors.CheckViolation,
        "INSERT INTO expenses (category, description, amount, amount_bdt, creator_id, approver_id) VALUES ('x', 'y', 1, 1, NULL, %s)",
        (owner,), match="chk_expenses_dual_control",
    )


def test_e08_money_fx_and_currency_checks(db):
    client_id = db.execute("SELECT id FROM clients ORDER BY id LIMIT 1").fetchone()[0]
    base = "INSERT INTO invoices (invoice_number, client_id, currency, subtotal, total_amount, fx_rate_to_bdt, issue_date, due_date) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
    _expect(db, psycopg.errors.CheckViolation, base, ("E08-NEG", client_id, "USD", 0, -5, 1, "2026-01-02", "2026-01-03"), match="chk_invoices_amounts_nonneg")
    _expect(db, psycopg.errors.CheckViolation, base, ("E08-FX", client_id, "USD", 0, 5, 0, "2026-01-02", "2026-01-03"), match="chk_invoices_fx_positive")
    _expect(db, psycopg.errors.CheckViolation, base, ("E08-DUE", client_id, "USD", 0, 5, 1, "2026-01-05", "2026-01-03"), match="chk_invoices_due_after_issue")
    _expect(db, psycopg.errors.CheckViolation, base, ("E08-CUR", client_id, "XYZ", 0, 5, 1, "2026-01-02", "2026-01-03"))
    _expect(db, psycopg.errors.CheckViolation, "INSERT INTO fx_rates (currency, rate_to_bdt, effective_date) VALUES ('USD', 0, '2001-01-01')")
    inv = _issued_invoice(db)
    _expect_in_txn(
        db, psycopg.errors.CheckViolation,
        "INSERT INTO payments (invoice_id, currency_received, amount_received_fx) VALUES (%s, 'USD', -1)", (inv,),
        match="chk_payments_amounts",
    )


def test_e08_e07_new_constraints_are_validated_on_clean_data(db):
    rows = db.execute("SELECT conname FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND NOT convalidated AND conname LIKE 'chk_%%'").fetchall()
    assert rows == []


def test_e37_journal_lines_cannot_be_added_to_closed_period_entries(db):
    je = db.execute(
        "INSERT INTO journal_entries (entry_number, entry_date, reference_type, description) VALUES (%s, '2031-03-04', 'manual', 'E-37') RETURNING id, entry_date",
        (f"JE-E37-{os.urandom(3).hex()}",),
    ).fetchone()
    acct = db.execute("SELECT id FROM accounts ORDER BY id LIMIT 1").fetchone()[0]
    db.execute(
        "INSERT INTO accounting_periods (period_key, fiscal_year, start_date, end_date, status) VALUES ('E37-TEST', 'FYE37', %s, %s, 'closed')",
        (je[1], je[1]),
    )
    _expect_in_txn(
        db, psycopg.errors.RaiseException,
        "INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt, credit_bdt) VALUES (%s, %s, 1, 0)",
        (je[0], acct), match="is closed",
    )


# ----------------------------------------------------------------------------------------------------------------
# E-09 / E-10 / E-26 / E-39 migration runner
# ----------------------------------------------------------------------------------------------------------------
def test_e09_second_run_applies_nothing_and_check_passes(scratch_db):
    dsn, applied = scratch_db
    assert len(applied) >= 25 and "028_db_integrity_hardening.sql" in applied and "029_indexes_and_bootstrap_cleanup.sql" in applied
    assert migrate.run_migrations(dsn) == []
    assert migrate.run_migrations(dsn, check_only=True) == []


def test_e09_tampered_applied_migration_fails_by_default_and_warns_when_opted_out(scratch_db, monkeypatch, caplog):
    dsn, _ = scratch_db
    version = "010_provider_categories.sql"
    with psycopg.connect(dsn, autocommit=True) as conn:
        original = conn.execute("SELECT checksum FROM schema_migrations WHERE version = %s", (version,)).fetchone()[0]
        conn.execute("UPDATE schema_migrations SET checksum = 'deadbeef' WHERE version = %s", (version,))
    try:
        monkeypatch.delenv("MIGRATE_ALLOW_CHECKSUM_DRIFT", raising=False)
        with pytest.raises(migrate.MigrationError, match="checksum mismatch"):
            migrate.run_migrations(dsn)
        with pytest.raises(migrate.MigrationError):
            migrate.run_migrations(dsn, check_only=True)
        monkeypatch.setenv("MIGRATE_ALLOW_CHECKSUM_DRIFT", "1")
        with caplog.at_level("WARNING", logger="storyzenic.migrate"):
            assert migrate.run_migrations(dsn) == []
        assert "ignored" in caplog.text
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s", (original, version))


def test_e09_legacy_empty_checksum_is_a_mismatch_unless_drift_is_allowed(scratch_db, monkeypatch, caplog):
    """An empty stored checksum must not accept a rewritten migration file (R3-E-06)."""
    dsn, _ = scratch_db
    version = "007_chatter_proposal_entity.sql"
    with psycopg.connect(dsn, autocommit=True) as conn:
        original = conn.execute("SELECT checksum FROM schema_migrations WHERE version = %s", (version,)).fetchone()[0]
        conn.execute("UPDATE schema_migrations SET checksum = '' WHERE version = %s", (version,))
    try:
        monkeypatch.delenv("MIGRATE_ALLOW_CHECKSUM_DRIFT", raising=False)
        with pytest.raises(migrate.MigrationError, match="empty"):
            migrate.run_migrations(dsn)
        with pytest.raises(migrate.MigrationError, match="empty"):
            migrate.run_migrations(dsn, check_only=True)
        monkeypatch.setenv("MIGRATE_ALLOW_CHECKSUM_DRIFT", "1")
        with caplog.at_level("WARNING", logger="storyzenic.migrate"):
            assert migrate.run_migrations(dsn) == []
        assert "back-filling" in caplog.text
        assert _first_row(dsn, "SELECT checksum FROM schema_migrations WHERE version = %s", (version,))[0] != ""
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s", (original, version))


def test_e09_check_mode_reports_pending_migration(scratch_db):
    dsn, _ = scratch_db
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = '010_provider_categories.sql'")
    try:
        with pytest.raises(migrate.MigrationError, match="Pending migration"):
            migrate.run_migrations(dsn, check_only=True)
    finally:
        migrate.run_migrations(dsn)


def test_e10_migration_session_has_timeouts_and_utc(scratch_db, monkeypatch):
    dsn, _ = scratch_db
    monkeypatch.setenv("MIGRATE_DDL_LOCK_TIMEOUT", "7s")
    monkeypatch.setenv("MIGRATE_STATEMENT_TIMEOUT", "3min")
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        migrate._session_settings(cur)
        assert cur.execute("SHOW lock_timeout").fetchone()[0] == "7s"
        assert cur.execute("SHOW statement_timeout").fetchone()[0] == "3min"
        assert cur.execute("SHOW timezone").fetchone()[0] == "UTC"


def test_e10_prod_app_healthcheck_has_start_period():
    health = compose("docker-compose.prod.yml")["services"]["app"]["healthcheck"]
    assert health["start_period"] in ("60s", "120s")


def test_e39_advisory_lock_times_out_with_clear_error(scratch_db, monkeypatch):
    dsn, _ = scratch_db
    monkeypatch.setenv("MIGRATE_LOCK_TIMEOUT_SECONDS", "0.5")
    with psycopg.connect(dsn, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (migrate.MIGRATION_LOCK_KEY,))
        try:
            with pytest.raises(migrate.MigrationError, match="advisory lock"):
                migrate.run_migrations(dsn)
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (migrate.MIGRATION_LOCK_KEY,))
    assert migrate.run_migrations(dsn) == []


def test_e39_production_requires_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    with pytest.raises(migrate.MigrationError, match="DATABASE_URL"):
        migrate.get_database_url()


def test_e39_cli_exits_non_zero_on_failure(scratch_db):
    dsn, _ = scratch_db
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE schema_migrations SET checksum = 'bad' WHERE version = '010_provider_categories.sql'")
    try:
        env = {**os.environ, "MIGRATE_DATABASE_URL": dsn, "FLASK_ENV": "development"}
        env.pop("MIGRATE_ALLOW_CHECKSUM_DRIFT", None)
        proc = subprocess.run([sys.executable, str(ROOT / "migrate.py")], env=env, capture_output=True, text=True, cwd=ROOT)
        assert proc.returncode == 1 and "checksum mismatch" in proc.stderr
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE schema_migrations SET checksum = %s WHERE version = '010_provider_categories.sql'",
                         (migrate._sha256_text((ROOT / "migrations" / "010_provider_categories.sql").read_text(encoding="utf-8").lstrip("\ufeff")),))


# ----------------------------------------------------------------------------------------------------------------
# E-11 / E-40 / E-41 / E-42 / E-26 backup & restore scripts (docker, age stubbed)
# ----------------------------------------------------------------------------------------------------------------
STUB_DOCKER = """#!/usr/bin/env bash
args="$*"
case "$args" in
  *pg_dump*) printf -- '-- stub dump\\nSELECT 1;\\n'; exit 0 ;;
  *"DROP DATABASE"*|*"CREATE DATABASE"*) exit 0 ;;
  *COUNT*) if [[ "$args" == *"audit_log"* && "$args" == *"raw_punches"* ]]; then printf '%s\\n' "${STUB_RESTORE_RESULT:-3|2|5|10|99|0|0.00|0}"; else printf '3|2|5|10|%s\\n' "${STUB_MIGRATION_COUNT:-25}"; fi; exit 0 ;;
  *psql*) cat >/dev/null 2>&1 || true; exit 0 ;;
esac
cat >/dev/null 2>&1 || true
exit 0
"""
STUB_AGE_OK = "#!/usr/bin/env bash\nwhile [ $# -gt 0 ]; do case \"$1\" in -o) out=\"$2\"; shift 2;; -r|-i) shift 2;; *) in=\"$1\"; shift;; esac; done\ncp \"$in\" \"$out\"\n"
STUB_AGE_FAIL = "#!/usr/bin/env bash\nexit 1\n"


def _stub_env(tmp_path, age: str | None = None, extra: dict | None = None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(STUB_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    if age is not None:
        (bin_dir / "age").write_text(age)
        (bin_dir / "age").chmod(0o755)
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir(exist_ok=True)
    if not (compose_dir / "migrations").exists():
        (compose_dir / "migrations").symlink_to(ROOT / "migrations")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "COMPOSE_DIR": str(compose_dir),
        "BACKUP_ROOT": str(tmp_path / "backups"),
        "BACKUP_ENV_FILE": str(tmp_path / "missing-backup.env"),
        "COMPOSE_FILE": "docker-compose.yml",
        "FLASK_ENV": "development",
        "BACKUP_ALLOW_PLAINTEXT": "1",
        "STUB_MIGRATION_COUNT": str(len(list((ROOT / "migrations").glob("*.sql")))),
    }
    env.update(extra or {})
    return env


def _run(script: str, env: dict, *args: str):
    return subprocess.run(["bash", str(ROOT / "scripts" / script), *args], env=env, capture_output=True, text=True, timeout=60)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_e40_backup_dev_mode_has_private_permissions_and_manifest(tmp_path):
    env = _stub_env(tmp_path)
    proc = _run("backup.sh", env)
    assert proc.returncode == 0, proc.stderr
    root = tmp_path / "backups"
    dumps = list((root / "daily").glob("storyzenic_*.sql.gz"))
    assert len(dumps) == 1 and _mode(dumps[0]) == 0o600
    assert _mode(root) == 0o700 and _mode(root / "daily") == 0o700
    assert list((root / "daily").glob("storyzenic_*.manifest"))


def test_e40_backup_encrypts_and_removes_plaintext(tmp_path):
    env = _stub_env(tmp_path, age=STUB_AGE_OK, extra={"BACKUP_AGE_RECIPIENT": "age1stub"})
    proc = _run("backup.sh", env)
    assert proc.returncode == 0, proc.stderr
    daily = tmp_path / "backups" / "daily"
    assert list(daily.glob("*.sql.gz.age")) and not list(daily.glob("*.sql.gz"))


def test_e40_backup_failure_leaves_no_plaintext_dump(tmp_path):
    env = _stub_env(tmp_path, age=STUB_AGE_FAIL, extra={"BACKUP_AGE_RECIPIENT": "age1stub"})
    proc = _run("backup.sh", env)
    assert proc.returncode != 0
    daily = tmp_path / "backups" / "daily"
    assert [p.name for p in daily.iterdir() if p.name.startswith(("storyzenic_", ".storyzenic_")) and "manifest" not in p.name] == []


def test_e40_backup_production_without_encryption_fails_and_cleans_up(tmp_path):
    env = _stub_env(tmp_path, extra={"FLASK_ENV": "development", "BACKUP_ENV": "production"})
    proc = _run("backup.sh", env)
    assert proc.returncode != 0 and "must be encrypted" in proc.stderr
    assert not list((tmp_path / "backups" / "daily").glob("*.sql.gz"))


def test_e40_backup_age_recipient_without_binary_is_a_clear_error(tmp_path):
    env = _stub_env(tmp_path, extra={"BACKUP_AGE_RECIPIENT": "age1stub", "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"})
    (tmp_path / "bin").mkdir(exist_ok=True)
    proc = _run("backup.sh", env)
    assert proc.returncode != 0 and "'age' binary is not installed" in proc.stderr


def test_e40_backup_overlapping_runs_are_skipped(tmp_path):
    env = _stub_env(tmp_path)
    (tmp_path / "backups").mkdir()
    holder = subprocess.Popen(["flock", str(tmp_path / "backups" / ".backup.lock"), "sleep", "5"])
    try:
        for _ in range(50):
            if (tmp_path / "backups" / ".backup.lock").exists():
                break
        proc = _run("backup.sh", env)
        assert proc.returncode == 0 and "already running" in proc.stderr
        assert not list((tmp_path / "backups" / "daily").glob("*.sql.gz"))
    finally:
        holder.kill()
        holder.wait()


def test_e41_env_loader_handles_quotes_comments_export_and_caller_precedence(tmp_path):
    env_file = tmp_path / "x.env"
    env_file.write_text(
        "# comment\n\nPLAIN=value # trailing comment\nQUOTED=\"a b # not a comment\"\nSINGLE='s q'\nexport EXPORTED=yes\nKEEP=from-file\nbad line\n1BAD=x\nEMPTY=\n"
    )
    script = f'. "{ROOT}/scripts/lib_env.sh"; load_env_file "{env_file}"; printf "%s|%s|%s|%s|%s|[%s]" "$PLAIN" "$QUOTED" "$SINGLE" "$EXPORTED" "$KEEP" "$EMPTY"'
    proc = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], "KEEP": "from-caller"}, capture_output=True, text=True)
    assert proc.stdout == "value|a b # not a comment|s q|yes|from-caller|[]"


def test_e41_backup_prunes_weekly_offsite_copies():
    text = read("scripts/backup.sh")
    assert 'rclone delete --min-age 56d "${RCLONE_REMOTE}/weekly/"' in text
    assert '"${COMPOSE_CMD[@]}"' in text and 'COMPOSE_CMD="docker compose' not in text


def test_e42_restore_drill_passes_and_cleans_up(tmp_path):
    env = _stub_env(tmp_path, extra={"STUB_RESTORE_RESULT": f"3|2|5|10|{len(list((ROOT / 'migrations').glob('*.sql')))}|0|0.00|0"})
    assert _run("backup.sh", env).returncode == 0
    proc = _run("restore_test.sh", env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "Manifest comparison passed" in proc.stdout and "PASS" in proc.stdout
    assert not list(Path("/tmp").glob("sz_restore_*"))


def test_e42_restore_drill_fails_when_schema_or_ledger_or_counts_are_wrong(tmp_path):
    n = len(list((ROOT / "migrations").glob("*.sql")))
    env = _stub_env(tmp_path)
    assert _run("backup.sh", env).returncode == 0
    for bad, message in (
        (f"3|2|5|10|{n - 1}|0|0.00|0", "schema_migrations"),
        (f"3|2|5|10|{n}|0|0.00|2", "unbalanced"),
        (f"3|2|5|10|{n}|0|5.00|0", "Trial Balance"),
        (f"0|2|5|10|{n}|0|0.00|0", "users count is 0"),
        (f"1|2|5|10|{n}|0|0.00|0", "manifest"),
    ):
        proc = _run("restore_test.sh", {**env, "STUB_RESTORE_RESULT": bad})
        assert proc.returncode != 0 and message in proc.stderr, (bad, proc.stderr)


def test_e42_restore_requires_a_backup_file(tmp_path):
    proc = _run("restore_test.sh", _stub_env(tmp_path))
    assert proc.returncode != 0 and "Backup file not found" in proc.stderr


def test_e11_runbook_paths_and_commands_are_consistent():
    deploy = read("DEPLOY_VPS.md")
    assert "/opt/storyzenic-backups" not in deploy
    assert "backups/daily" in deploy
    cron_lines = [ln for ln in deploy.splitlines() if ln.strip().startswith(("15 ", "30 ")) and "scripts/" in ln]
    assert len(cron_lines) == 2 and all("COMPOSE_FILE=docker-compose.prod.yml" in ln for ln in cron_lines)
    assert ".sql.gz.age" in deploy and "age -d -i" in deploy
    assert "Release, Upgrade & Rollback" in deploy and "Rollback" in deploy
    for sop in ("docs/sop/en/04-portal-bi-backup-vps.md", "docs/sop/bn/04-portal-bi-backup-vps.md"):
        assert "/opt/storyzenic-backups" not in read(sop)
    assert "BACKUP_ROOT" in read("backup.env.example")


# ----------------------------------------------------------------------------------------------------------------
# E-12 / E-13 / E-14 / E-56 CI
# ----------------------------------------------------------------------------------------------------------------
def test_e12_ci_least_privilege_pinned_actions_timeouts_and_concurrency():
    text = read(".github/workflows/ci.yml")
    ci = yaml.safe_load(text)
    assert ci["permissions"] == {"contents": "read"}
    assert "group" in ci["concurrency"] and ci["concurrency"]["cancel-in-progress"] is True
    for name, job in ci["jobs"].items():
        assert "timeout-minutes" in job, name
    uses = re.findall(r"uses:\s*(\S+)", text)
    assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), uses
    triggers = ci.get("on", ci.get(True))
    assert "schedule" in triggers and "pull_request" in triggers


def test_e13_e14_ci_gates_cover_lint_security_coverage_containers_and_shell():
    text = read(".github/workflows/ci.yml")
    for needle in (
        "ruff check app worker.py sync_agent scripts tests migrate.py seed.py wsgi.py", "bandit", "--baseline", "pip-audit", "--require-hashes",
        "migrate.py --check", "--cov", "hadolint", "docker compose -f docker-compose.prod.yml config -q", "caddy validate", "trivy", "shellcheck",
    ):
        assert needle in text, needle
    deps = yaml.safe_load(read(".github/dependabot.yml"))
    assert {u["package-ecosystem"] for u in deps["updates"]} >= {"pip", "docker", "github-actions"}
    assert "pytest-cov" in read("requirements-dev.txt")


def test_e13_ruff_config_exists_and_codebase_passes_it():
    config = read("pyproject.toml")
    assert "[tool.ruff.lint]" in config and '"S"' in config and '"B"' in config
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "app", "worker.py", "sync_agent", "scripts", "tests", "migrate.py", "seed.py", "wsgi.py", "gunicorn.conf.py"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_e56_secret_scan_uses_gitleaks_with_history_and_allowlist():
    text = read(".github/workflows/ci.yml")
    assert "gitleaks" in text and "fetch-depth: 0" in text
    assert "allowlist" in read(".gitleaks.toml")


# ----------------------------------------------------------------------------------------------------------------
# E-15 / E-16 / E-30 / E-47 dependencies and images
# ----------------------------------------------------------------------------------------------------------------
def test_e15_lock_files_are_hash_pinned_and_complete():
    lock = read("requirements.lock")
    pinned = dict(re.findall(r"^([A-Za-z0-9_.\-]+)==([^\s\\]+)", lock, flags=re.M))
    lowered = {k.lower().replace("_", "-"): v for k, v in pinned.items()}
    for line in read("requirements.txt").splitlines():
        name, _, version = line.partition("==")
        assert lowered[re.sub(r"\[.*\]", "", name).lower().replace("_", "-")] == version, line
    for transitive in ("jinja2", "markupsafe", "itsdangerous", "blinker", "pillow", "click", "cffi", "fonttools"):
        assert transitive in lowered, transitive
    assert lock.count("--hash=sha256:") >= len(pinned)
    assert re.search(r"^markupsafe==", read("requirements.txt").lower(), flags=re.M)
    dev = read("requirements-dev.lock")
    for tool in ("pytest-cov==", "ruff==", "bandit==", "pip-audit=="):
        assert tool in dev


def test_e15_pins_match_installed_packages():
    from importlib import metadata

    for line in read("requirements.txt").splitlines():
        name, _, version = line.partition("==")
        assert metadata.version(re.sub(r"\[.*\]", "", name)) == version, line


def test_e16_e47_dockerfile_hardening():
    docker = read("Dockerfile")
    assert "--require-hashes" in docker and "@sha256:" in docker
    assert "FROM base AS runtime" in docker.split("FROM base AS test")[1]
    runtime = docker.split("FROM base AS runtime")[1]
    assert "--chown" not in runtime and "USER appuser" in runtime
    assert "curl" not in docker.replace("# dnsutils provides nslookup for the adapter DNS checks; no curl or libpq (psycopg[binary] is self-contained).", "")
    assert "libpq5" not in docker.replace("no curl or libpq", "")
    assert "gunicorn.conf.py" in runtime and "urllib.request" in runtime
    assert "AS test" in docker and "requirements-dev.lock" in docker


def test_e16_all_service_images_are_digest_pinned():
    for rel in ("docker-compose.yml", "docker-compose.prod.yml"):
        for name, svc in compose(rel)["services"].items():
            if "image" in svc and "build" not in svc:
                assert "@sha256:" in svc["image"], (rel, name)
    assert "@sha256:" in read("Dockerfile").splitlines()[3]


def test_e30_dev_image_includes_test_toolchain_and_docs_say_so():
    assert compose("docker-compose.yml")["services"]["app"]["build"]["target"] == "test"
    assert "requirements-dev.lock" in read("README.md")


def test_e47_gunicorn_config_tunes_workers_and_recycling():
    text = read("gunicorn.conf.py")
    for needle in ("max_requests = 1000", "max_requests_jitter", "graceful_timeout", "WEB_CONCURRENCY"):
        assert needle in text


# ----------------------------------------------------------------------------------------------------------------
# E-17 / E-18 / E-19 / E-31 / E-32 / E-33 / E-48 proxy, headers, caching
# ----------------------------------------------------------------------------------------------------------------
def test_e17_csp_has_no_third_party_script_host(client):
    csp = client.get("/login").headers["Content-Security-Policy"]
    assert "jsdelivr" not in csp
    for directive in ("base-uri 'self'", "object-src 'none'", "frame-ancestors 'none'"):
        assert directive in csp


def test_e18_static_urls_are_fingerprinted_and_only_fingerprinted_requests_are_immutable(client):
    html = client.get("/login").get_data(as_text=True)
    match = re.search(r'/static/css/brand\.css\?v=([0-9a-f]+)', html)
    assert match, "static URLs must carry a version fingerprint"
    plain = client.get("/static/css/brand.css")
    assert plain.status_code == 200 and "immutable" not in plain.headers["Cache-Control"] and "must-revalidate" in plain.headers["Cache-Control"]
    versioned = client.get(f"/static/css/brand.css?v={match.group(1)}")
    assert "immutable" in versioned.headers["Cache-Control"]


def test_e19_e31_e32_caddyfile_timeouts_single_header_owner_and_no_preload():
    caddy = read("Caddyfile")
    for needle in ("read_header", "read_body", "idle", "max_header_size", "defer", "Cross-Origin-Opener-Policy", "Cross-Origin-Resource-Policy", "conf.d"):
        assert needle in caddy, needle
    assert "preload" not in caddy
    for header in ("Content-Security-Policy", "X-Frame-Options", "Referrer-Policy"):
        assert not re.search(rf'^\s*{header}\s', caddy, flags=re.M), header
    assert "X-Request-ID" in caddy
    assert (ROOT / "caddy/conf.d/ratelimit.caddy.example").exists() and "caddy-ratelimit" in read("Dockerfile.caddy")


def test_e33_no_hardcoded_domains_in_proxy_and_prod_compose():
    for rel in ("Caddyfile", "docker-compose.prod.yml"):
        assert not re.search(r"storyzenic\.com", read(rel).replace("storyzenic-erp", ""), flags=re.I), rel
    assert "APP_DOMAIN must be set" in read("docker-compose.prod.yml")


def test_e48_prod_containers_are_hardened_and_caddy_gets_no_env_file():
    prod = compose("docker-compose.prod.yml")["services"]
    assert "env_file" not in prod["caddy"] and "env_file" not in prod["postgres"]
    for name in ("app", "worker", "caddy"):
        assert "no-new-privileges:true" in prod[name]["security_opt"] and prod[name]["cap_drop"] == ["ALL"], name
        assert prod[name]["init"] is True and prod[name]["mem_limit"], name
    assert prod["app"]["read_only"] is True and "/tmp" in prod["app"]["tmpfs"]
    assert "NET_BIND_SERVICE" in prod["caddy"]["cap_add"]


# ----------------------------------------------------------------------------------------------------------------
# E-20 / E-50 / E-51 / E-52 logging and health
# ----------------------------------------------------------------------------------------------------------------
def _load_gunicorn_conf():
    import importlib.util

    spec = importlib.util.spec_from_file_location("sz_gunicorn_conf", ROOT / "gunicorn.conf.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_e20_access_log_scrubs_path_tokens_and_drops_query_strings():
    conf = _load_gunicorn_conf()
    assert conf.scrub_path("/calendar/feed/SECRETTOKEN.ics") == "/calendar/feed/<redacted>"
    assert conf.scrub_path("/sign/abc123") == "/sign/<redacted>"
    assert conf.scrub_path("/crm/email/track/open/tok123") == "/crm/email/track/open/<redacted>"
    assert conf.scrub_path("/crm/email/unsubscribe/tok") == "/crm/email/unsubscribe/<redacted>"
    assert conf.scrub_path("/accounting") == "/accounting"
    assert "%(q)s" not in conf.access_log_format and "%(r)s" not in conf.access_log_format
    assert "x-forwarded-for" in conf.access_log_format and "x-request-id" in conf.access_log_format

    from gunicorn.config import Config
    from gunicorn.glogging import Logger

    class Resp:
        status = "200 OK"
        status_code = 200
        sent = 10
        headers = []

    class Req:
        headers = [("X-FORWARDED-FOR", "203.0.113.5"), ("X-REQUEST-ID", "req-1")]

    environ = {
        "REQUEST_METHOD": "GET",
        "RAW_URI": "/calendar/feed/SECRETTOKEN.ics?code=OAUTHCODE&state=abc",
        "PATH_INFO": "/calendar/feed/SECRETTOKEN.ics",
        "QUERY_STRING": "code=OAUTHCODE&state=abc",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "REMOTE_ADDR": "10.0.0.1",
    }
    cfg = Config()
    cfg.set("accesslog", "-")
    logger = conf.ScrubbingLogger(cfg)
    assert isinstance(logger, Logger)
    atoms = logger.atoms(Resp(), Req(), environ, __import__("datetime").timedelta(seconds=0.1))
    assert atoms["U"] == "/calendar/feed/<redacted>" and atoms["q"] == ""
    assert atoms["{x-forwarded-for}i"] == "203.0.113.5"
    line = conf.access_log_format % atoms
    assert "SECRETTOKEN" not in line and "OAUTHCODE" not in line and "/calendar/feed/<redacted>" in line and "203.0.113.5" in line and "req-1" in line
    assert "SECRETTOKEN" not in atoms["r"] and "OAUTHCODE" not in atoms["r"]


def test_e50_json_logging_and_pii_scrubbing(capsys):
    import logging

    from app.logging_config import JsonFormatter, configure_logging, safe_error_text, scrub_traceback

    message = "secret " + "user" + "@example.com"
    try:
        raise ValueError(message)
    except ValueError as exc:
        record = logging.LogRecord("storyzenic.x", logging.ERROR, __file__, 1, "boom", (), (type(exc), exc, exc.__traceback__))
    payload = json.loads(JsonFormatter().format(record))
    assert payload["level"] == "ERROR" and payload["logger"] == "storyzenic.x" and "traceback" in payload
    assert "user@example.com" not in payload["traceback"]
    assert configure_logging() is configure_logging()
    assert scrub_traceback(None) == ""

    class FakeDiag:
        message_primary = 'null value in column "x"'

    class FakePgError(Exception):
        diag = FakeDiag()

    assert "DETAIL" not in safe_error_text(FakePgError('null value\nDETAIL: Failing row contains (a@b.c)'))
    assert safe_error_text(FakePgError("x")).endswith('null value in column "x"')


def test_e50_500_handler_does_not_log_exception_message_details(app, monkeypatch):
    import logging

    secret = "person" + "@example.com"

    def boom():
        raise RuntimeError(f"leaks {secret}")

    records: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Collect()
    http_logger = logging.getLogger("storyzenic.http")
    http_logger.addHandler(handler)
    monkeypatch.setitem(app.view_functions, "healthz", boom)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    try:
        resp = app.test_client().get("/healthz")
    finally:
        http_logger.removeHandler(handler)
    assert resp.status_code == 500
    entry = json.loads(next(r for r in records if "unhandled_500" in r))
    assert entry["error"].startswith("RuntimeError")
    assert secret not in entry["traceback"] and "boom" in entry["traceback"]


def test_e51_worker_heartbeat_semantics_and_healthcheck(tmp_path, monkeypatch):
    import worker
    from scripts import worker_healthcheck as hc

    beat = tmp_path / "beat"
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", str(beat))
    monkeypatch.setattr(worker, "STEP_STATUS", {})
    worker.write_heartbeat({"ok": 3, "failed": 1})
    assert beat.read_text().endswith("ok=3 failed=1")
    assert hc.is_healthy(str(beat))
    old = beat.stat().st_mtime - 10_000
    os.utime(beat, (old, old))
    assert not hc.is_healthy(str(beat))
    assert not hc.is_healthy(str(tmp_path / "missing"))
    assert hc.max_age_seconds({"WORKER_POLL_SECONDS": "600"}) == 1860
    assert hc.max_age_seconds({}) == 300
    for rel in ("docker-compose.yml", "docker-compose.prod.yml"):
        assert "worker_healthcheck.py" in json.dumps(compose(rel)["services"]["worker"]["healthcheck"])


def test_e51_run_once_reports_failed_steps_so_heartbeat_is_not_refreshed(app, monkeypatch):
    import worker

    for name in (
        "run_sla_check", "run_device_health_check", "run_attendance_channel_health", "run_daily_absent_materialization",
        "run_unnotified_absence_scan", "run_red_flag_reminders", "run_payroll_autodraft", "run_payout_hold_escalation",
        "run_time_entry_guard", "run_running_timer_nudges", "run_gamification_auto_confirm", "run_automation_time_triggers", "run_clickup_reconcile", "run_clickup_drift_report", "run_goal_rollups",
        "run_lead_scoring", "scan_crm_dedupe_candidates", "run_youtube_metrics_refresh",
        "run_mailbox_sync", "run_outreach_sender", "run_outreach_dns_checks", "run_ai_jobs",
        "run_subscription_alerts", "run_monthly_retainer_drafts",
        "run_overdue_invoice_automations", "process_pending_automation_runs", "process_queued_integration_events", "refresh_expiring_oauth_tokens",
        "cleanup_stale_login_attempts", "purge_expired_operational_rows",
        "run_calendar_sync", "run_calendar_watch_renewal", "cleanup_retention", "run_retention_cleanup", "run_website_lead_intake",
        "run_chain_b_nudges", "run_chain_c_dunning", "run_chain_d_weekly_prospects", "run_weekly_ceo_report_job",
    ):
        monkeypatch.setattr(worker, name, lambda: (_ for _ in ()).throw(RuntimeError("down")))
    import app.crm_journey as journey

    monkeypatch.setattr(journey, "process_due_email_sequences", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(journey, "resume_pending_campaigns", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    with app.app_context():
        stats = worker.run_once()
    assert stats is None or stats is False or (not stats and stats["ok"] == 0 and stats["failed"] >= 10)


def test_e38_operational_tables_are_purged(app):
    import worker
    from app.db import db_cursor

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO api_idempotency_keys (scope, idempotency_key, status_code, response_json, created_at) VALUES ('e38', 'old', 200, '{}', NOW() - INTERVAL '45 days')")
            cur.execute("INSERT INTO api_idempotency_keys (scope, idempotency_key, status_code, response_json) VALUES ('e38', 'new', 200, '{}')")
            cur.execute("INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json, status, created_at) VALUES ('e38', 'old', 't', '{}', 'done', NOW() - INTERVAL '120 days')")
            cur.execute("INSERT INTO oauth_states (state, provider, user_id, code_verifier, redirect_after, expires_at) VALUES ('e38-state', 'x', (SELECT id FROM users ORDER BY id LIMIT 1), 'v', '/', NOW() - INTERVAL '3 hours')")
        purged = worker.purge_expired_operational_rows()
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT idempotency_key FROM api_idempotency_keys WHERE scope = 'e38'")
            left = [r["idempotency_key"] for r in cur.fetchall()]
            cur.execute("DELETE FROM api_idempotency_keys WHERE scope = 'e38'")
    assert purged["api_idempotency_keys"] >= 1 and purged["webhook_idempotency_events"] >= 1 and purged["oauth_states"] >= 1
    assert left == ["new"]


def test_e52_crypto_vault_logs_invalid_44_char_keys(monkeypatch, caplog):
    from app import crypto_vault

    with caplog.at_level("WARNING", logger="storyzenic.crypto_vault"):
        crypto_vault._fernet_from_raw("x" * 44)
    assert "not a valid Fernet key" in caplog.text


def test_e53_wsgi_dev_entrypoint_binds_loopback_only():
    assert 'host="127.0.0.1"' in read("wsgi.py") and "0.0.0.0" not in read("wsgi.py")


# ----------------------------------------------------------------------------------------------------------------
# E-21 / E-22 / E-43 / E-44 / E-45 host scripts
# ----------------------------------------------------------------------------------------------------------------
def test_e21_e22_e43_vps_hardening_script_is_safe():
    text = read("scripts/vps_hardening.sh")
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts/vps_hardening.sh")]).returncode == 0
    assert "00-storyzenic.conf" in text and "99-storyzenic" not in text
    assert "sshd -T" in text and "passwordauthentication no" in text
    assert not re.search(r"NOPASSWD:.*(\*|docker|systemctl)", text) and "usermod -aG sudo" not in text
    assert "sz-deploy" in text and "visudo -cf" in text
    assert "DEBIAN_FRONTEND=noninteractive" in text and "ufw limit 22/tcp" in text
    assert "unattended-upgrades" in text and "|| systemctl restart ssh" not in text
    assert "add $DEPLOY_USER to docker group" not in text


def test_e44_powershell_scripts_have_no_personal_paths_or_cli_tokens():
    keep = read("scripts/keep_erp_live.ps1")
    install = read("sync_agent/install_windows_task.ps1")
    assert "ADMIN" not in keep and ".gemini" not in keep and "-u root" not in keep and "STORYZENIC_ERP_PATH" in keep
    assert "--token" not in install and "DEVICE_TOKEN_FILE" in install and "icacls" in install
    assert "app.storyzenic.com" not in install and "192.168.1.201" not in install and "Mandatory = $true" in install


def test_e45_sync_agent_requires_token_https_and_declared_dependencies(tmp_path):
    from sync_agent.agent import validate_erp_url

    assert validate_erp_url("https://erp.example.test") == "https://erp.example.test"
    assert validate_erp_url("http://127.0.0.1:5050") == "http://127.0.0.1:5050"
    assert validate_erp_url("http://localhost:5050")
    with pytest.raises(ValueError, match="https"):
        validate_erp_url("http://erp.example.test")
    with pytest.raises(ValueError):
        validate_erp_url("file:///etc/passwd")
    assert "dev-k40-token-2026" not in read("sync_agent/agent.py")
    reqs = read("sync_agent/requirements.txt")
    assert "pyzk==" in reqs and "tzdata==" in reqs
    proc = subprocess.run([sys.executable, "-m", "sync_agent.agent", "--once"], cwd=ROOT, env={k: v for k, v in os.environ.items() if k != "DEVICE_TOKEN"}, capture_output=True, text=True)
    assert proc.returncode == 2 and "device token is required" in proc.stderr
    assert "sync_state.json" in read(".gitignore")


def test_e45_unknown_device_timezone_fails_loudly(tmp_path, monkeypatch):
    from sync_agent import agent as ag

    monkeypatch.setattr(ag, "QUEUE_FILE", tmp_path / "q.json")
    monkeypatch.setattr(ag, "STATE_FILE", tmp_path / "s.json")
    monkeypatch.setenv("DEVICE_TIMEZONE", "Mars/Olympus")
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: {"ok": True})
    with pytest.raises(RuntimeError, match="tzdata"):
        ag.run_sync_cycle("http://127.0.0.1:1", "tok", mock=True)


# ----------------------------------------------------------------------------------------------------------------
# E-23 seed guards, E-54 create_admin
# ----------------------------------------------------------------------------------------------------------------
def test_e23_seed_refuses_protected_environments_and_remote_hosts(monkeypatch):
    import seed

    for var, value in (("FLASK_ENV", "production"), ("FLASK_ENV", "staging"), ("ENV", "prod")):
        monkeypatch.delenv("FLASK_ENV", raising=False)
        monkeypatch.delenv("ENV", raising=False)
        monkeypatch.setenv(var, value)
        with pytest.raises(RuntimeError, match="protected environment"):
            seed.assert_seed_target_allowed("postgresql://u:p@localhost/db")
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    with pytest.raises(RuntimeError, match="non-local database host"):
        seed.assert_seed_target_allowed("postgresql://u:p@db.internal.example.test/db")
    monkeypatch.setenv("ALLOW_SEED_HOST", "1")
    seed.assert_seed_target_allowed("postgresql://u:p@db.internal.example.test/db")
    seed.assert_seed_target_allowed("postgresql://u:p@postgres/db")


def test_e23_cli_seed_issues_random_policy_compliant_passwords(scratch_db, test_db_url, monkeypatch, capsys):
    import seed
    from app.db import init_pool

    dsn, _ = scratch_db
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("SEED_DEMO", "1")
    monkeypatch.delenv("SEED_FIXED_PASSWORDS", raising=False)
    try:
        seed.run_seed(dsn)
    finally:
        init_pool(test_db_url)
    out = capsys.readouterr().out
    issued = re.findall(r"^\s{2}(\S+@\S+): (\S+)$", out, flags=re.M)
    assert len(issued) == 6 and all(len(pw) >= 10 for _, pw in issued)
    assert "StoryZenic!2026" not in out
    from werkzeug.security import check_password_hash

    with psycopg.connect(dsn) as conn:
        owner_hash = conn.execute("SELECT password_hash FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        wiki = conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0]
    assert not check_password_hash(owner_hash, "StoryZenic!2026")
    assert check_password_hash(owner_hash, dict(issued)["owner@storyzenic.com"])
    assert wiki > 0, "standalone seed must run its app-context steps (SOP wiki sync)"


def test_e54_create_admin_writes_audit_row_and_forces_password_change(scratch_db):
    from scripts.create_admin import create_owner_account

    dsn, _ = scratch_db
    uid = create_owner_account("new.owner@example.test", "New Owner", "Sup3r-secret-pass", database_url=dsn, force_pw_change=True)
    with psycopg.connect(dsn) as conn:
        force = conn.execute("SELECT force_pw_change FROM users WHERE id = %s", (uid,)).fetchone()[0]
        audit = conn.execute("SELECT actor_email, source, action FROM audit_log WHERE entity_type = 'user' AND entity_id = %s", (str(uid),)).fetchone()
        emp = conn.execute("SELECT COUNT(*) FROM employees WHERE user_id = %s", (uid,)).fetchone()[0]
    assert force is True and audit == ("cli", "cli", "owner_account_created") and emp == 1
    with pytest.raises(ValueError, match="already exists"):
        create_owner_account("new.owner@example.test", "New Owner", "Sup3r-secret-pass", database_url=dsn)
    assert os.access(ROOT / "scripts" / "create_admin.py", os.X_OK)


# ----------------------------------------------------------------------------------------------------------------
# E-24 / E-25 / E-26 / E-27 / E-28 test infrastructure
# ----------------------------------------------------------------------------------------------------------------
def test_e24_destructive_fixture_refuses_non_test_or_remote_or_protected_targets(monkeypatch):
    assert assert_safe_test_database("postgresql://u:p@localhost:5432/storyzenic_test") == "storyzenic_test"
    with pytest.raises(RuntimeError, match="must contain 'test'"):
        assert_safe_test_database("postgresql://u:p@localhost:5432/storyzenic_erp")
    with pytest.raises(RuntimeError, match="non-local"):
        assert_safe_test_database("postgresql://u:p@prod-db.example.test:5432/storyzenic_test")
    monkeypatch.setenv("TEST_DB_ALLOWED_HOSTS", "ci-db.example.test")
    assert_safe_test_database("postgresql://u:p@ci-db.example.test:5432/storyzenic_test")
    monkeypatch.setenv("FLASK_ENV", "production")
    with pytest.raises(RuntimeError, match="protected"):
        assert_safe_test_database("postgresql://u:p@localhost:5432/storyzenic_test")


def test_e25_seeded_users_are_restored_after_a_test_mutates_them(test_db_url, _seeded_user_snapshot):
    from tests.conftest import restore_seeded_users

    with psycopg.connect(test_db_url) as conn:
        conn.execute("UPDATE users SET password_hash = 'tampered', force_pw_change = TRUE, failed_login_attempts = 9 WHERE email = 'bd@storyzenic.com'")
    restore_seeded_users(test_db_url, _seeded_user_snapshot)
    with psycopg.connect(test_db_url) as conn:
        row = conn.execute("SELECT password_hash, force_pw_change, failed_login_attempts FROM users WHERE email = 'bd@storyzenic.com'").fetchone()
    assert row[0] != "tampered" and row[1] is False and row[2] == 0


def test_e26_every_state_changing_route_enforces_csrf(app):
    exempt = ("/api/v1/attendance/push", "/api/v1/webhooks/", "/api/v1/mcp", "/api/public/v1/website/", "/integrations/slack/events")
    client = app.test_client()
    checked = 0
    for rule in app.url_map.iter_rules():
        methods = rule.methods & {"POST", "PUT", "PATCH", "DELETE"}
        if not methods:
            continue
        path = re.sub(r"<[^>]+>", "1", rule.rule)
        if path.startswith(exempt):
            continue
        for method in methods:
            resp = client.open(path, method=method, json={})
            assert resp.status_code == 403, (method, rule.rule, resp.status_code)
            checked += 1
    assert checked > 50


def test_e26_anonymous_requests_cannot_reach_protected_state_changing_routes(app):
    public = ("/api/v1/attendance/push", "/api/v1/webhooks/", "/api/v1/mcp", "/api/public/v1/website/", "/integrations/slack/events", "/login", "/logout", "/sign/", "/crm/email/", "/api/theme", "/portal")
    client = app.test_client()
    token = get_csrf_from_html(client.get("/login").get_data(as_text=True))
    checked = 0
    for rule in app.url_map.iter_rules():
        methods = rule.methods & {"POST", "PUT", "PATCH", "DELETE"}
        path = re.sub(r"<[^>]+>", "1", rule.rule)
        if not methods or path.startswith(public) or "/integrations/oauth/" in path:
            continue
        for method in methods:
            resp = client.open(path, method=method, headers={"X-CSRF-Token": token}, json={})
            assert resp.status_code in (301, 302, 401, 403), (method, rule.rule, resp.status_code)
            checked += 1
    assert checked > 50


def test_e26_session_version_bump_revokes_existing_sessions(app, client):
    login_as(client, "editor2@storyzenic.com", "Editor!2026")
    with client.session_transaction() as sess:
        assert sess.get("user_id")
    with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as conn:
        conn.execute("UPDATE users SET session_version = session_version + 1 WHERE email = 'editor2@storyzenic.com'")
    assert client.get("/crm").status_code == 302
    with client.session_transaction() as sess:
        assert not sess.get("user_id")


def test_e27_e28_fixed_tests_use_specific_exceptions_and_utc_dates():
    for rel in ("tests/test_audit_fixes_batch6.py", "tests/test_stage1_foundation.py"):
        assert "pytest.raises(Exception)" not in read(rel), rel
    assert "date.today()" not in read("tests/test_audit_fixes_batch2.py")
    assert "date.today()" not in read("tests/test_nav_settings_calendar.py")
    assert "stats" in read("tests/test_hardening_p0_p1_p2.py")


# ----------------------------------------------------------------------------------------------------------------
# E-29 / E-46 / E-49 docs and ignore files
# ----------------------------------------------------------------------------------------------------------------
def test_e29_docs_are_consistent_with_repo():
    claude = read("CLAUDE.md")
    assert "001_access_and_people.sql" in claude and "001_core_access_people.sql" not in claude
    assert "create_admin.py" in claude and "setup_dml_role.sql" in claude
    assert "SUPERSEDED" in read("docs/audit/REAUDIT_VERIFICATION_REPORT.md")
    decisions = read("DECISIONS.md")
    assert "ADR-007" in decisions and "hr_settings` table" in decisions
    assert "markdown==3.7" not in read("PROGRESS.md") or "superseded" in read("PROGRESS.md").lower()
    assert "Superseded counts" in read("QA_QC_REPORT.md")
    assert (ROOT / "migrations/028_db_integrity_hardening.sql").exists()


def test_e46_ignore_files_cover_env_variants_keys_and_nested_pycache():
    git = read(".gitignore").splitlines()
    for pattern in (".env.*", "!.env.example", "**/__pycache__/", "*.key", "*.pem", "*.age", "sync_agent/sync_state.json", ".ruff_cache/"):
        assert pattern in git, pattern
    docker = read(".dockerignore").splitlines()
    for pattern in ("**/__pycache__/", "**/*.pyc", ".env.*", "!.env.example"):
        assert pattern in docker, pattern
    # The test image runs the suite, which reads these paths. Secrets and git metadata stay excluded.
    for pattern in (".github/", "Caddyfile", "*.md", "docs/*", "docker-compose*.yml", "requirements-dev.txt", ".git/"):
        if pattern == ".git/":
            assert pattern in docker, pattern
        else:
            assert pattern not in docker, pattern
    if (ROOT / ".git").exists() and shutil.which("git"):
        ignored = subprocess.run(["git", "check-ignore", ".env.local", ".env.production", "x.key", "sync_agent/sync_state.json"], cwd=ROOT, capture_output=True, text=True)
        assert ignored.stdout.split() == [".env.local", ".env.production", "x.key", "sync_agent/sync_state.json"]


def test_e49_env_example_documents_every_variable_the_code_reads():
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", read(".env.example"), flags=re.M))
    used: set[str] = set()
    pattern = re.compile(r"""environ(?:\.get)?\s*[\(\[]\s*["']([A-Z][A-Z0-9_]+)["']""")
    for rel in ("app", "worker.py", "sync_agent", "scripts", "migrate.py", "seed.py", "gunicorn.conf.py"):
        path = ROOT / rel
        files = [path] if path.is_file() else list(path.rglob("*.py"))
        for f in files:
            used |= set(pattern.findall(f.read_text(encoding="utf-8")))
    internal = {"TESTING", "ENV", "TEST_DATABASE_URL", "TEST_DB_ALLOWED_HOSTS", "DATABASE_URL", "GUNICORN_BIND", "WEB_CONCURRENCY", "GUNICORN_THREADS", "LOG_LEVEL", "MIGRATE_DATABASE_URL"}
    missing = sorted(v for v in used - documented - internal if not v.startswith(("INTEGRATION_", "PYTEST")))
    assert missing == [], missing
    dead = {"APP_TIMEZONE", "DEFAULT_SHIFT_START", "DEFAULT_SHIFT_END", "DEFAULT_WEEKLY_HOLIDAY"}
    assert not (dead & documented)
    assert "URL-safe" in read(".env.example") and "BACKUP_AGE_RECIPIENT=" not in read(".env.example")


def test_e29_e55_dev_docs_do_not_claim_seed_runs_on_every_start():
    readme = read("README.md")
    assert "docker compose run --rm app python seed.py" in readme
    assert "seed.py" not in json.dumps(compose("docker-compose.yml")["services"]["app"]["command"])
