"""Phase 5 Exit Test: CRM backfill from v1 fixture (organizations, people dedupe, pipeline stage FK)."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg

import migrate
from tests.conftest import assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def test_crm_backfill_on_v1_snapshot_and_duplicate_contact_emails(test_db_url):
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v2_p5_backfill"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')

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
                sql = f.read_text(encoding="utf-8").lstrip("\ufeff")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (f.name, migrate._sha256_text(sql)))
            conn.commit()

        snapshot_sql = (ROOT / "tests" / "fixtures" / "v1_snapshot.sql").read_text(encoding="utf-8")
        with psycopg.connect(dsn) as conn:
            conn.execute(snapshot_sql)
            # Inject two clients and two contacts sharing the same case-variant email to test backfill dedupe.
            c_a = conn.execute("INSERT INTO clients (company_name, status) VALUES ('Alpha Channel', 'active') RETURNING id").fetchone()[0]
            c_b = conn.execute("INSERT INTO clients (company_name, status) VALUES ('Beta Brand', 'churned') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO contacts (client_id, full_name, email, phone) VALUES (%s, 'Shared Agent', 'Agent@Studio.Example', '+111')", (c_a,))
            conn.execute("INSERT INTO contacts (client_id, full_name, email, phone) VALUES (%s, 'Shared Agent 2', 'agent@studio.example', '+222')", (c_b,))
            conn.commit()

        migrate.run_migrations(dsn)

        with psycopg.connect(dsn) as conn:
            total_clients = conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
            linked_clients = conn.execute("SELECT COUNT(*) FROM clients WHERE organization_id IS NOT NULL").fetchone()[0]
            assert linked_clients == total_clients and total_clients >= 2

            # Duplicate email merged into one crm_people row and linked to both client orgs
            people_rows = conn.execute("SELECT id FROM crm_people WHERE email_lower = 'agent@studio.example'").fetchall()
            assert len(people_rows) == 1
            pid = people_rows[0][0]
            links = conn.execute("SELECT COUNT(*) FROM organization_people WHERE person_id = %s", (pid,)).fetchone()[0]
            assert links == 2

            # Every lead satisfies the new pipeline stage FK
            bad_leads = conn.execute(
                """
                SELECT COUNT(*) FROM leads l
                LEFT JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
                WHERE s.stage_key IS NULL
                """
            ).fetchone()[0]
            assert bad_leads == 0
            assert conn.execute("SELECT COUNT(*) FROM pg_constraint WHERE NOT convalidated").fetchone()[0] == 0
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
