# StoryZenic Digital ERP — Hostinger KVM2 VPS Deployment & Recovery Runbook

## 1. Hostinger KVM2 Server Hardening (`scripts/vps_hardening.sh`)
Run once on a fresh Ubuntu 24.04 LTS KVM2 VPS as root:
1. Create a non-root deploy user with sudo + SSH authorized_keys.
2. Disable root SSH login and password authentication (`/etc/ssh/sshd_config`: `PermitRootLogin no`, `PasswordAuthentication no`).
3. Enable UFW allowing only `22/tcp`, `80/tcp`, and `443/tcp`. Never expose PostgreSQL (`5432`) or ZKTeco K40 (`4370`) to the public internet.
4. Enable `fail2ban` on `sshd`.
5. Install Docker Engine + Docker Compose plugin.

## 2. Environment & Caddy HTTPS Setup
1. Clone the repository into `/opt/storyzenic-erp`.
2. Copy `.env.example` to `.env` and populate strong secrets (`SECRET_KEY` >=32 chars, `INTEGRATION_ENCRYPTION_KEY` >=32 chars distinct from `SECRET_KEY`, `POSTGRES_PASSWORD`, `DEVICE_PUSH_SHARED_SALT`), `FLASK_ENV=production`, `APP_DOMAIN=app.storyzenic.com`, `PUBLIC_SITE_DOMAIN=storyzenic.com`, `APP_BASE_URL=https://app.storyzenic.com`, `SESSION_COOKIE_SECURE=1`, `TRUST_PROXY=1`.
3. Point DNS `A` record for `app.storyzenic.com` to the VPS IP.
4. Start the production stack with Caddy automatic TLS (never use dev `docker-compose.yml` in production):
   ```bash
   docker compose -f docker-compose.prod.yml up -d --build
   ```
5. Bootstrap your initial Owner account (migrations already create designations, default RBAC matrix, Chart of Accounts, and base FX rates with zero demo users):
   ```bash
   docker compose -f docker-compose.prod.yml exec app python scripts/create_admin.py --email owner@storyzenic.com --name "Your Name"
   ```
6. Verify HTTPS health check: `curl -fsS https://app.storyzenic.com/healthz`.

## 3. Nightly Backups & Offsite Sync (`scripts/backup.sh`)
- Keeps 14 days of nightly compressed `pg_dump` backups locally in `/opt/storyzenic-backups/daily/`.
- Keeps 8 weekly backups for offsite sync (rclone to Cloudflare R2 / Backblaze B2 / Google Drive).
- Install cron (`crontab -e`):
  ```cron
  0 2 * * * /opt/storyzenic-erp/scripts/backup.sh >> /var/log/storyzenic-backup.log 2>&1
  ```

## 4. Monthly Restore Drill (`scripts/restore_test.sh`)
A backup that has never been restored is not a backup. Run monthly against a disposable scratch database `storyzenic_restore_test`:
```bash
./scripts/restore_test.sh /opt/storyzenic-backups/daily/latest.sql.gz
```
The script restores into `storyzenic_restore_test`, checks row counts across `users`, `invoices`, `journal_entries`, and `raw_punches`, and drops the scratch database cleanly.

## 5. Under-2-Hour Rebuild Procedure
1. Provision replacement Ubuntu 24.04 VPS → run `scripts/vps_hardening.sh`.
2. Restore `.env` from password manager → `git clone` repo → `docker compose -f docker-compose.prod.yml up -d postgres`.
3. Restore latest offsite `.sql.gz` into `storyzenic_erp` → `docker compose -f docker-compose.prod.yml up -d`.
4. Verify `/healthz` and Trial Balance (`difference == 0.00`).


## Key Escrow & Encrypted Google Drive Backups (Production DR)

1. **Generate an `age` keypair** (recommended over symmetric GPG):
   ```bash
   sudo apt-get install -y age rclone
   age-keygen -o /root/storyzenic-backup.key
   chmod 600 /root/storyzenic-backup.key
   ```
   Copy the `age1...` public recipient into `.env` as `BACKUP_AGE_RECIPIENT=age1...`.
2. **Escrow the private key (`AGE-SECRET-KEY-1...`) offline** in at least two secure locations (e.g., owner's Bitwarden/1Password vault + encrypted USB/printed sheet in office safe). **Never** store the private decryption key on the same Google Drive bucket as the backups.
3. **Configure Google Drive via `rclone`:**
   ```bash
   rclone config  # create remote named `gdrive`
   ```
   Set `RCLONE_REMOTE=gdrive:storyzenic-erp-backups` in `.env`.
4. **Daily cron + Monthly restore drill:**
   ```cron
   15 2 * * * COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml /opt/storyzenic-erp/scripts/backup.sh >> /var/log/storyzenic-backup.log 2>&1
   0 4 1 * * COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml BACKUP_AGE_IDENTITY=/root/storyzenic-backup.key /opt/storyzenic-erp/scripts/restore_test.sh /opt/storyzenic-backups/daily/latest.sql.gz.age >> /var/log/storyzenic-restore.log 2>&1
   ```
