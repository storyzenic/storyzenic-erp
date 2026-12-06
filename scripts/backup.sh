#!/usr/bin/env bash
set -euo pipefail
umask 077

# StoryZenic Digital ERP - encrypted daily offsite PostgreSQL backup (rclone + age/gpg).
# Settings: host-only ${BACKUP_ENV_FILE:-/etc/storyzenic/backup.env}, then $COMPOSE_DIR/.env (legacy). Variables already
# exported by the caller win. See backup.env.example and DEPLOY_VPS.md.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
COMPOSE_DIR="${COMPOSE_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
# shellcheck source=scripts/lib_env.sh
. "$SCRIPT_DIR/lib_env.sh"
load_env_file "${BACKUP_ENV_FILE:-/etc/storyzenic/backup.env}"
load_env_file "$COMPOSE_DIR/.env"

BACKUP_ROOT="${BACKUP_ROOT:-$COMPOSE_DIR/backups}"
DAILY_DIR="$BACKUP_ROOT/daily"
WEEKLY_DIR="$BACKUP_ROOT/weekly"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
PG_USER="${POSTGRES_USER:-storyzenic}"
PG_DB="${POSTGRES_DB:-storyzenic_erp}"
COMPOSE_FILE="${COMPOSE_FILE:-}"
# Production is not FLASK_ENV from the application .env (that file ships as development; containers force
# production themselves). A compose filename containing "prod", or BACKUP_ENV=production in the host backup
# file, is production. Plaintext is refused in that case even when BACKUP_ALLOW_PLAINTEXT=1.
_backup_production=0
_backup_env="$(printf '%s' "${BACKUP_ENV:-}" | tr '[:upper:]' '[:lower:]')"
case "$_backup_env" in
  prod|production) _backup_production=1 ;;
esac
_compose_base="${COMPOSE_FILE##*/}"
_compose_base="$(printf '%s' "$_compose_base" | tr '[:upper:]' '[:lower:]')"
case "$_compose_base" in
  *prod*) _backup_production=1 ;;
esac
ALLOW_PLAINTEXT=0
if [ "${BACKUP_ALLOW_PLAINTEXT:-0}" = "1" ] && [ "$_backup_production" -ne 1 ]; then
  ALLOW_PLAINTEXT=1
fi
if [ -z "$COMPOSE_FILE" ] && [ "$ALLOW_PLAINTEXT" -ne 1 ]; then
  echo "[backup] ERROR: COMPOSE_FILE is required (docker-compose.prod.yml on a server); refusing to back up the dev stack." >&2
  exit 1
fi
COMPOSE_CMD=(docker compose)
if [ -n "$COMPOSE_FILE" ]; then
  COMPOSE_CMD=(docker compose -f "$COMPOSE_FILE")
fi

mkdir -p "$DAILY_DIR" "$WEEKLY_DIR"
chmod 700 "$BACKUP_ROOT" "$DAILY_DIR" "$WEEKLY_DIR"
cd "$COMPOSE_DIR"

ping_healthcheck() {
  local suffix="${1:-}"
  if [ -n "${BACKUP_HEALTHCHECK_URL:-}" ] && command -v curl >/dev/null 2>&1; then
    curl -fsS -m 10 --retry 2 -o /dev/null "${BACKUP_HEALTHCHECK_URL}${suffix}" || echo "[backup] WARN: healthcheck ping failed" >&2
  fi
}

TMP_FILE="$DAILY_DIR/.storyzenic_${STAMP}.sql.gz.tmp"
OUT_FILE="$DAILY_DIR/storyzenic_${STAMP}.sql.gz"
ENC_FILE=""
SUCCESS=0
cleanup() {
  if [ "$SUCCESS" -ne 1 ]; then
    rm -f "$TMP_FILE" "$OUT_FILE" "${ENC_FILE:+$ENC_FILE.tmp}" "$DAILY_DIR/.storyzenic_${STAMP}.manifest.tmp"
    ping_healthcheck /fail
    echo "[backup] FAILED; partial files removed." >&2
  fi
}
trap cleanup EXIT

exec 9>"$BACKUP_ROOT/.backup.lock"
if ! flock -n 9; then
  SUCCESS=1
  echo "[backup] Another backup is already running; exiting." >&2
  exit 0
fi

MIN_FREE_MB="${BACKUP_MIN_FREE_MB:-1024}"
FREE_MB="$(df -Pm "$BACKUP_ROOT" | awk 'NR==2 {print $4}')"
if [ "${FREE_MB:-0}" -lt "$MIN_FREE_MB" ]; then
  echo "[backup] ERROR: only ${FREE_MB}MB free in $BACKUP_ROOT (< ${MIN_FREE_MB}MB)." >&2
  exit 1
fi

HAVE_AGE=0; command -v age >/dev/null 2>&1 && HAVE_AGE=1
HAVE_GPG=0; command -v gpg >/dev/null 2>&1 && HAVE_GPG=1
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && [ "$HAVE_AGE" -ne 1 ] && [ -z "${BACKUP_GPG_PASSPHRASE:-}" ]; then
  echo "[backup] ERROR: BACKUP_AGE_RECIPIENT is set but the 'age' binary is not installed." >&2
  exit 1
fi

if [ -z "${BACKUP_AGE_RECIPIENT:-}" ] && [ -z "${BACKUP_GPG_PASSPHRASE:-}" ] && [ "$ALLOW_PLAINTEXT" -ne 1 ]; then
  echo "[backup] ERROR: Backups must be encrypted: set BACKUP_AGE_RECIPIENT or BACKUP_GPG_PASSPHRASE (BACKUP_ALLOW_PLAINTEXT=1 is accepted only when the compose file is not a production stack and BACKUP_ENV is not production; plaintext is never uploaded offsite)." >&2
  exit 1
fi
if [ -z "${BACKUP_AGE_RECIPIENT:-}" ] && [ -n "${BACKUP_GPG_PASSPHRASE:-}" ] && [ "$HAVE_GPG" -ne 1 ] && [ "$ALLOW_PLAINTEXT" -ne 1 ]; then
  echo "[backup] ERROR: BACKUP_GPG_PASSPHRASE is set but the 'gpg' binary is not installed." >&2
  exit 1
fi

echo "[backup] Recording row-count manifest..."
MANIFEST="$DAILY_DIR/storyzenic_${STAMP}.manifest"
"${COMPOSE_CMD[@]}" exec -T postgres psql -U "$PG_USER" -d "$PG_DB" -t -A -F'|' -c "
  SELECT (SELECT COUNT(*) FROM users), (SELECT COUNT(*) FROM invoices), (SELECT COUNT(*) FROM journal_entries),
         (SELECT COUNT(*) FROM audit_log), (SELECT COUNT(*) FROM schema_migrations);
" > "$MANIFEST.tmp"
mv -f "$MANIFEST.tmp" "$MANIFEST"

echo "[backup] Dumping $PG_DB..."
"${COMPOSE_CMD[@]}" exec -T postgres pg_dump -U "$PG_USER" -d "$PG_DB" --no-owner --no-acl | gzip -9 > "$TMP_FILE"

gzip -t "$TMP_FILE"
mv -f "$TMP_FILE" "$OUT_FILE"
ln -sfn "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"

UPLOAD_FILE=""
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && [ "$HAVE_AGE" -eq 1 ]; then
  ENC_FILE="${OUT_FILE}.age"
  age -r "$BACKUP_AGE_RECIPIENT" -o "${ENC_FILE}.tmp" "$OUT_FILE"
  mv -f "${ENC_FILE}.tmp" "$ENC_FILE"
  ln -sfn "$ENC_FILE" "$DAILY_DIR/latest.sql.gz.age"
  UPLOAD_FILE="$ENC_FILE"
  rm -f "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"
  echo "[backup] Encrypted with age -> $ENC_FILE (plaintext dump removed)"
elif [ -n "${BACKUP_GPG_PASSPHRASE:-}" ] && [ "$HAVE_GPG" -eq 1 ]; then
  ENC_FILE="${OUT_FILE}.gpg"
  printf '%s' "$BACKUP_GPG_PASSPHRASE" | gpg --batch --yes --symmetric --cipher-algo AES256 --passphrase-fd 0 -o "${ENC_FILE}.tmp" "$OUT_FILE"
  mv -f "${ENC_FILE}.tmp" "$ENC_FILE"
  ln -sfn "$ENC_FILE" "$DAILY_DIR/latest.sql.gz.gpg"
  UPLOAD_FILE="$ENC_FILE"
  rm -f "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"
  echo "[backup] Encrypted with gpg AES256 -> $ENC_FILE (plaintext dump removed)"
elif [ "$ALLOW_PLAINTEXT" -eq 1 ]; then
  UPLOAD_FILE="$OUT_FILE"
  echo "[backup] WARN: BACKUP_ALLOW_PLAINTEXT=1 and no encryption key: leaving a plaintext gzip locally (mode 600); it is never uploaded offsite."
else
  echo "[backup] ERROR: no usable encryption method (age recipient or gpg passphrase with the matching binary); refusing to keep a plaintext dump." >&2
  rm -f "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"
  exit 1
fi

if [ "$UPLOAD_FILE" = "$OUT_FILE" ]; then
  echo "[backup] WARN: plaintext backup; offsite upload skipped."
elif [ -n "${RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
  echo "[backup] Uploading daily backup to ${RCLONE_REMOTE}/daily/ ..."
  rclone copy "$UPLOAD_FILE" "${RCLONE_REMOTE}/daily/"
  rclone copy "$MANIFEST" "${RCLONE_REMOTE}/daily/" || echo "[backup] WARN: manifest upload failed" >&2
  rclone delete --min-age 30d "${RCLONE_REMOTE}/daily/" || echo "[backup] WARN: remote daily pruning failed" >&2
else
  echo "[backup] WARN: RCLONE_REMOTE or rclone not configured; skipping offsite upload."
fi

find "$DAILY_DIR" -maxdepth 1 \( -name 'storyzenic_*.sql.gz*' -o -name 'storyzenic_*.manifest' \) -mtime +14 -delete

if [ "$(date -u +%u)" -eq 7 ]; then
  WEEKLY_EXT="${UPLOAD_FILE##*.}"
  if [[ "$UPLOAD_FILE" == *.sql.gz.* ]]; then
    WEEKLY_EXT="sql.gz.${UPLOAD_FILE##*.}"
  elif [[ "$UPLOAD_FILE" == *.sql.gz ]]; then
    WEEKLY_EXT="sql.gz"
  fi
  WEEKLY_TARGET="$WEEKLY_DIR/storyzenic_weekly_${STAMP}.${WEEKLY_EXT}"
  cp "$UPLOAD_FILE" "$WEEKLY_TARGET"
  find "$WEEKLY_DIR" -maxdepth 1 -name 'storyzenic_weekly_*' -mtime +56 -delete
  if [ "$UPLOAD_FILE" != "$OUT_FILE" ] && [ -n "${RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
    rclone copy "$WEEKLY_TARGET" "${RCLONE_REMOTE}/weekly/" || echo "[backup] WARN: weekly upload failed" >&2
    rclone delete --min-age 56d "${RCLONE_REMOTE}/weekly/" || echo "[backup] WARN: remote weekly pruning failed" >&2
  fi
fi

SUCCESS=1
ping_healthcheck
echo "[backup] Completed: $UPLOAD_FILE"
