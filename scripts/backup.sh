#!/usr/bin/env bash
set -euo pipefail

# StoryZenic Digital ERP — Encrypted Daily Offsite PostgreSQL Backup (Google Drive via rclone)
COMPOSE_DIR="${COMPOSE_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
if [ -f "$COMPOSE_DIR/.env" ]; then
  while IFS='=' read -r _k _v; do
    _k="${_k%%#*}"
    _k="$(printf '%s' "$_k" | tr -d '\r' | xargs)"
    [ -z "$_k" ] && continue
    _v="$(printf '%s' "$_v" | tr -d '\r')"
    export "$_k=$_v"
  done < "$COMPOSE_DIR/.env"
fi

BACKUP_ROOT="${BACKUP_ROOT:-$COMPOSE_DIR/backups}"
DAILY_DIR="$BACKUP_ROOT/daily"
WEEKLY_DIR="$BACKUP_ROOT/weekly"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
PG_USER="${POSTGRES_USER:-storyzenic}"
PG_DB="${POSTGRES_DB:-storyzenic_erp}"
COMPOSE_FILE="${COMPOSE_FILE:-}"
COMPOSE_CMD="docker compose"
if [ -n "$COMPOSE_FILE" ]; then
  COMPOSE_CMD="docker compose -f $COMPOSE_FILE"
fi

mkdir -p "$DAILY_DIR" "$WEEKLY_DIR"
cd "$COMPOSE_DIR"

TMP_FILE="$DAILY_DIR/.storyzenic_${STAMP}.sql.gz.tmp"
OUT_FILE="$DAILY_DIR/storyzenic_${STAMP}.sql.gz"
trap 'rm -f "$TMP_FILE"' EXIT

echo "[backup] Dumping $PG_DB..."
$COMPOSE_CMD exec -T postgres pg_dump -U "$PG_USER" -d "$PG_DB" --no-owner --no-acl | gzip -9 > "$TMP_FILE"

# Verify gzip integrity before atomic promote
gzip -t "$TMP_FILE"
mv -f "$TMP_FILE" "$OUT_FILE"
ln -sfn "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"

UPLOAD_FILE="$OUT_FILE"
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && command -v age >/dev/null 2>&1; then
  ENC_FILE="${OUT_FILE}.age"
  age -r "$BACKUP_AGE_RECIPIENT" -o "${ENC_FILE}.tmp" "$OUT_FILE"
  mv -f "${ENC_FILE}.tmp" "$ENC_FILE"
  ln -sfn "$ENC_FILE" "$DAILY_DIR/latest.sql.gz.age"
  UPLOAD_FILE="$ENC_FILE"
  rm -f "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"
  echo "[backup] Encrypted with age -> $ENC_FILE (plaintext dump removed)"
elif [ -n "${BACKUP_GPG_PASSPHRASE:-}" ] && command -v gpg >/dev/null 2>&1; then
  ENC_FILE="${OUT_FILE}.gpg"
  printf '%s' "$BACKUP_GPG_PASSPHRASE" | gpg --batch --yes --symmetric --cipher-algo AES256 --passphrase-fd 0 -o "${ENC_FILE}.tmp" "$OUT_FILE"
  mv -f "${ENC_FILE}.tmp" "$ENC_FILE"
  ln -sfn "$ENC_FILE" "$DAILY_DIR/latest.sql.gz.gpg"
  UPLOAD_FILE="$ENC_FILE"
  rm -f "$OUT_FILE" "$DAILY_DIR/latest.sql.gz"
  echo "[backup] Encrypted with gpg AES256 -> $ENC_FILE (plaintext dump removed)"
elif [ "${FLASK_ENV:-development}" = "production" ]; then
  echo "[backup] ERROR: Production requires BACKUP_AGE_RECIPIENT or BACKUP_GPG_PASSPHRASE for encrypted backups." >&2
  exit 1
else
  echo "[backup] WARN: Encryption key unset in non-production mode; leaving plaintext gzip locally."
fi

# Daily Google Drive offsite sync via rclone
if [ -n "${RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
  echo "[backup] Uploading daily backup to ${RCLONE_REMOTE}/daily/ ..."
  rclone copy "$UPLOAD_FILE" "${RCLONE_REMOTE}/daily/"
  rclone delete --min-age 30d "${RCLONE_REMOTE}/daily/" || true
else
  echo "[backup] WARN: RCLONE_REMOTE or rclone not configured; skipping offsite Google Drive upload."
fi

# Retain 14 days of local daily dumps
find "$DAILY_DIR" -maxdepth 1 -name 'storyzenic_*.sql.gz*' -mtime +14 -delete

# Every Sunday, copy to weekly archive (keep 56 days / 8 weeks)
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
  if [ -n "${RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
    rclone copy "$WEEKLY_TARGET" "${RCLONE_REMOTE}/weekly/" || true
  fi
fi

echo "[backup] Completed: $UPLOAD_FILE"
