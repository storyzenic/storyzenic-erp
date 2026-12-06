"""Plain SQL migration runner for StoryZenic Digital ERP with advisory lock & SHA-256 checksums.

Usage:
    python migrate.py            apply pending migrations (strict checksum verification)
    python migrate.py --check    verify applied checksums only; never changes the schema

Environment:
    MIGRATE_DATABASE_URL            optional owner/superuser DSN used only for migrations (falls back to DATABASE_URL)
    MIGRATE_ALLOW_CHECKSUM_DRIFT=1  opt out of the strict checksum check (logs a warning instead of failing)
    MIGRATE_LOCK_TIMEOUT_SECONDS    how long to wait for the advisory lock (default 300)
    MIGRATE_DDL_LOCK_TIMEOUT        PostgreSQL lock_timeout for each migration session (default 30s)
    MIGRATE_STATEMENT_TIMEOUT       PostgreSQL statement_timeout for each migration session (default 15min)
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import time as _time
from pathlib import Path

import psycopg
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("storyzenic.migrate")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_LOCK_KEY = 789123456
_TRUTHY = ("1", "true", "yes")


class MigrationError(RuntimeError):
    """Raised when migrations cannot be applied or verified safely."""


def _is_production() -> bool:
    return (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower() == "production"


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    if _is_production():
        raise MigrationError("DATABASE_URL must be set when FLASK_ENV=production.")
    user = os.environ.get("POSTGRES_USER", "storyzenic")
    pw = os.environ.get("POSTGRES_PASSWORD", "storyzenic_dev_pass")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    db = os.environ.get("POSTGRES_DB", "storyzenic_erp")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def get_migration_database_url() -> str:
    """DSN with schema-owner rights; the runtime app may use a DML-only role via DATABASE_URL."""
    return os.environ.get("MIGRATE_DATABASE_URL") or get_database_url()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _allow_drift() -> bool:
    return os.environ.get("MIGRATE_ALLOW_CHECKSUM_DRIFT", "0").strip().lower() in _TRUTHY


def _connect(dsn: str) -> psycopg.Connection:
    for attempt in range(10):
        try:
            return psycopg.connect(dsn, autocommit=False)
        except psycopg.OperationalError:
            if attempt == 9:
                raise
            logger.warning("database not reachable yet (attempt %s/10); retrying", attempt + 1)
            _time.sleep(1.5)
    raise MigrationError("unreachable")


def _session_settings(cur: psycopg.Cursor) -> None:
    lock_timeout = os.environ.get("MIGRATE_DDL_LOCK_TIMEOUT", "30s")
    statement_timeout = os.environ.get("MIGRATE_STATEMENT_TIMEOUT", "15min")
    cur.execute("SELECT set_config('timezone', 'UTC', false)")
    cur.execute("SELECT set_config('lock_timeout', %s, false)", (lock_timeout,))
    cur.execute("SELECT set_config('statement_timeout', %s, false)", (statement_timeout,))


def _acquire_lock(cur: psycopg.Cursor) -> None:
    timeout = float(os.environ.get("MIGRATE_LOCK_TIMEOUT_SECONDS", "300"))
    deadline = _time.monotonic() + timeout
    while True:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        if cur.fetchone()[0]:
            return
        if _time.monotonic() >= deadline:
            raise MigrationError(f"Could not acquire the migration advisory lock within {timeout:.0f}s; another runner is stuck.")
        logger.warning("waiting for migration advisory lock held by another runner")
        _time.sleep(2.0)


SUPERSEDED_CHECKSUMS: dict[str, frozenset[str]] = {
    # 025 was hardened before its first production release (data-dependent abort, pg_temp helper, audited auto-rejects).
    # Databases that stored the earlier digest keep passing verification. The successor digest is not written back:
    # that would claim the new file's DML ran. Migration 039 backfills the audit_log and notification rows.
    "025_b_accounting_integrity.sql": frozenset({"4e3d1ccd9281eeefaf41bddf6c10858067a9cfa88317ee207866ea17ab474520"}),
}


def _verify_checksum(cur, conn, version: str, stored: str, digest: str, *, read_only: bool) -> bool:
    """Return True if the migration is consistent with the repository file."""
    if not stored:
        message = f"Migration checksum mismatch for {version}: stored checksum is empty"
        if _allow_drift():
            logger.warning("%s (ignored: MIGRATE_ALLOW_CHECKSUM_DRIFT=1)", message)
            if not read_only:
                logger.warning("back-filling missing checksum for legacy migration %s", version)
                cur.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s", (digest, version))
                conn.commit()
            return True
        raise MigrationError(message)
    if stored == digest:
        return True
    if stored in SUPERSEDED_CHECKSUMS.get(version, frozenset()):
        logger.info(
            "migration %s matches superseded checksum %s; successor digest is not recorded",
            version,
            stored[:12],
        )
        return True
    message = f"Migration checksum mismatch for {version}: expected {stored[:12]}, got {digest[:12]}"
    if _allow_drift():
        logger.warning("%s (ignored: MIGRATE_ALLOW_CHECKSUM_DRIFT=1)", message)
        return True
    raise MigrationError(message)


def run_migrations(database_url: str | None = None, *, check_only: bool = False) -> list[str]:
    dsn = database_url or get_migration_database_url()
    applied_now: list[str] = []

    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            _session_settings(cur)
            conn.commit()
            # Session-scoped advisory lock serializes concurrent container startups.
            _acquire_lock(cur)
            try:
                if not check_only:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS schema_migrations (
                            version TEXT PRIMARY KEY,
                            checksum TEXT NOT NULL DEFAULT '',
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
                        )
                        """
                    )
                    cur.execute("ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum TEXT NOT NULL DEFAULT ''")
                    conn.commit()

                cur.execute("SELECT version, checksum FROM schema_migrations")
                already_applied = {row[0]: (row[1] or "") for row in cur.fetchall()}

                for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    version = path.name
                    sql = path.read_text(encoding="utf-8").lstrip("\ufeff")
                    digest = _sha256_text(sql)
                    if version in already_applied:
                        _verify_checksum(cur, conn, version, already_applied[version], digest, read_only=check_only)
                        continue
                    if check_only:
                        raise MigrationError(f"Pending migration not applied: {version}")
                    logger.info("applying %s", version)
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                        (version, digest),
                    )
                    conn.commit()
                    applied_now.append(version)
            finally:
                try:
                    conn.rollback()
                    cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
                    conn.commit()
                except psycopg.Error:
                    logger.warning("failed to release migration advisory lock", exc_info=True)
    finally:
        conn.close()

    return applied_now


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[migrate] %(levelname)s %(message)s")
    args = list(sys.argv[1:] if argv is None else argv)
    check_only = "--check" in args
    try:
        applied = run_migrations(check_only=check_only)
    except (MigrationError, psycopg.Error) as exc:
        print(f"[migrate] ERROR: {exc}", file=sys.stderr)
        return 1
    if check_only:
        print("[migrate] Checksum verification passed.")
    elif applied:
        print(f"[migrate] Applied {len(applied)} migration(s): {', '.join(applied)}")
    else:
        print("[migrate] Schema already up to date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
