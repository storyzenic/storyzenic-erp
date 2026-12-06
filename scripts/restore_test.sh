#!/usr/bin/env bash
set -euo pipefail
umask 077

# StoryZenic Digital ERP - backup restore & ledger integrity drill.
# Restores into the scratch database `storyzenic_restore_test` on the compose Postgres instance (run off-peak) and
# asserts schema completeness, row counts against the backup manifest and a balanced ledger.
# Usage: restore_test.sh [BACKUP_FILE]   (default: newest file in $BACKUP_ROOT/daily)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
COMPOSE_DIR="${COMPOSE_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
# shellcheck source=scripts/lib_env.sh
. "$SCRIPT_DIR/lib_env.sh"
load_env_file "${BACKUP_ENV_FILE:-/etc/storyzenic/backup.env}"
load_env_file "$COMPOSE_DIR/.env"

BACKUP_ROOT="${BACKUP_ROOT:-$COMPOSE_DIR/backups}"
SCRATCH_DB="storyzenic_restore_test"
PG_USER="${POSTGRES_USER:-storyzenic}"
COMPOSE_FILE="${COMPOSE_FILE:-}"
if [ -z "$COMPOSE_FILE" ]; then
  echo "[restore-test] ERROR: COMPOSE_FILE is required (docker-compose.prod.yml on a server); refusing to run psql or DROP DATABASE." >&2
  exit 1
fi
COMPOSE_CMD=(docker compose -f "$COMPOSE_FILE")

BACKUP_FILE="${1:-}"
if [ -z "$BACKUP_FILE" ]; then
  # shellcheck disable=SC2012
  BACKUP_FILE="$(ls -t "$BACKUP_ROOT"/daily/storyzenic_*.sql.gz "$BACKUP_ROOT"/daily/storyzenic_*.sql.gz.age "$BACKUP_ROOT"/daily/storyzenic_*.sql.gz.gpg 2>/dev/null | head -n 1 || true)"
fi
if [ -z "$BACKUP_FILE" ] || [ ! -f "$BACKUP_FILE" ]; then
  echo "[restore-test] ERROR: Backup file not found: ${BACKUP_FILE:-<none in $BACKUP_ROOT/daily>}" >&2
  exit 1
fi

cd "$COMPOSE_DIR"
WORK_DIR="$(mktemp -d "${RESTORE_TMPDIR:-/tmp}/sz_restore_XXXXXX")"
chmod 700 "$WORK_DIR"
cleanup() {
  if command -v shred >/dev/null 2>&1; then
    find "$WORK_DIR" -type f -exec shred -u {} + >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK_DIR"
  "${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS $SCRATCH_DB;" >/dev/null 2>&1 || true
}
trap cleanup EXIT

RESTORE_SRC="$BACKUP_FILE"
if [[ "$BACKUP_FILE" == *.age ]]; then
  RESTORE_SRC="$WORK_DIR/restore.sql.gz"
  age -d -i "${BACKUP_AGE_IDENTITY:?BACKUP_AGE_IDENTITY required to decrypt .age backup}" -o "$RESTORE_SRC" "$BACKUP_FILE"
elif [[ "$BACKUP_FILE" == *.gpg ]]; then
  RESTORE_SRC="$WORK_DIR/restore.sql.gz"
  printf '%s' "${BACKUP_GPG_PASSPHRASE:?BACKUP_GPG_PASSPHRASE required to decrypt .gpg backup}" | gpg --batch --yes --decrypt --passphrase-fd 0 -o "$RESTORE_SRC" "$BACKUP_FILE"
fi

gzip -t "$RESTORE_SRC"

MANIFEST=""
BASE_NAME="$(basename "$BACKUP_FILE")"
STAMP_PART="${BASE_NAME#storyzenic_}"
STAMP_PART="${STAMP_PART%%.sql.gz*}"
CANDIDATE="$(dirname "$BACKUP_FILE")/storyzenic_${STAMP_PART}.manifest"
[ -f "$CANDIDATE" ] && MANIFEST="$CANDIDATE"

echo "[restore-test] Creating scratch DB $SCRATCH_DB..."
"${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS $SCRATCH_DB;" >/dev/null
"${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d postgres -c "CREATE DATABASE $SCRATCH_DB;" >/dev/null

echo "[restore-test] Restoring $BACKUP_FILE..."
gunzip -c "$RESTORE_SRC" | "${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d "$SCRATCH_DB" --set ON_ERROR_STOP=1 >/dev/null

echo "[restore-test] Running strict integrity assertions..."
RESULT="$("${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d "$SCRATCH_DB" -t -A -F'|' -c "
  SELECT
    (SELECT COUNT(*) FROM users),
    (SELECT COUNT(*) FROM invoices),
    (SELECT COUNT(*) FROM journal_entries),
    (SELECT COUNT(*) FROM audit_log),
    (SELECT COUNT(*) FROM schema_migrations),
    (SELECT COUNT(*) FROM raw_punches),
    (SELECT COALESCE(SUM(debit_bdt) - SUM(credit_bdt), 0.00) FROM journal_lines),
    (SELECT COUNT(*) FROM (SELECT journal_entry_id FROM journal_lines GROUP BY journal_entry_id HAVING SUM(debit_bdt) <> SUM(credit_bdt)) u);
")"

IFS='|' read -r USERS INVOICES JOURNALS AUDITS MIGRATIONS PUNCHES TB_DIFF UNBALANCED <<< "$RESULT"
echo "[restore-test] Counts: users=$USERS invoices=$INVOICES journals=$JOURNALS audit_log=$AUDITS schema_migrations=$MIGRATIONS raw_punches=$PUNCHES tb_diff=$TB_DIFF unbalanced_entries=$UNBALANCED"

fail() { echo "[restore-test] FAIL: $1" >&2; exit 1; }

EXPECTED_MIGRATIONS="$(find -L "$COMPOSE_DIR/migrations" -maxdepth 1 -name '*.sql' | wc -l | tr -d ' ')"
[ "${USERS:-0}" -gt 0 ] || fail "users count is 0"
[ -n "${PUNCHES:-}" ] || fail "raw_punches table missing or unreadable"
if [ "${MIGRATIONS:-0}" -lt "$EXPECTED_MIGRATIONS" ]; then
  if [ -n "$MANIFEST" ]; then
    echo "[restore-test] WARN: backup has schema_migrations=$MIGRATIONS, the repo has $EXPECTED_MIGRATIONS (backup predates the latest release; compared with its manifest instead)." >&2
  else
    fail "schema_migrations=$MIGRATIONS but repo has $EXPECTED_MIGRATIONS migrations and no manifest is available to explain it"
  fi
fi
[ "${UNBALANCED:-1}" -eq 0 ] || fail "$UNBALANCED journal entries are unbalanced"
awk -v d="${TB_DIFF:-1}" 'BEGIN { exit (d == 0 ? 0 : 1) }' || fail "Trial Balance out of balance (tb_diff=$TB_DIFF)"

if [ -n "$MANIFEST" ]; then
  IFS='|' read -r M_USERS M_INVOICES M_JOURNALS M_AUDITS M_MIGRATIONS < "$MANIFEST"
  [ "$USERS" -ge "${M_USERS:-0}" ] || fail "users=$USERS < manifest $M_USERS"
  [ "$INVOICES" -ge "${M_INVOICES:-0}" ] || fail "invoices=$INVOICES < manifest $M_INVOICES"
  [ "$JOURNALS" -ge "${M_JOURNALS:-0}" ] || fail "journal_entries=$JOURNALS < manifest $M_JOURNALS"
  [ "$AUDITS" -ge "${M_AUDITS:-0}" ] || fail "audit_log=$AUDITS < manifest $M_AUDITS"
  [ "$MIGRATIONS" -ge "${M_MIGRATIONS:-0}" ] || fail "schema_migrations=$MIGRATIONS < manifest $M_MIGRATIONS"
  echo "[restore-test] Manifest comparison passed ($MANIFEST)."
else
  echo "[restore-test] WARN: no manifest next to the backup; skipped row-count comparison." >&2
fi

echo "[restore-test] PASS: Backup verified (users=$USERS, journals=$JOURNALS, audit_log=$AUDITS, tb_diff=$TB_DIFF) and scratch DB cleaned up."
echo "[restore-test] NOTE: after a real restore re-run the db-roles service (scripts/setup_dml_role.sql) to recreate runtime grants."
