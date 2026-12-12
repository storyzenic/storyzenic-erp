# StoryZenic Digital ERP — VPS Deployment, Upgrade & Recovery Runbook

Target: Ubuntu 24.04 LTS VPS (for example Hostinger KVM2, 8 GB RAM). Production runs **only** from
`docker-compose.prod.yml`; never use the dev `docker-compose.yml` on a server.

Upgrading a running deployment from before the security remediation (migrations `024`-`034`, mandatory `APP_DB_PASSWORD`, MFA, approvals, round-2 breaking behaviours): follow
[docs/MIGRATION_GUIDE.md](docs/MIGRATION_GUIDE.md) first. Manual secret rotation, VPS, K40 network and GitHub tasks: [docs/OPERATIONS_MANUAL_STEPS.md](docs/OPERATIONS_MANUAL_STEPS.md).

## 1. Server Hardening (`scripts/vps_hardening.sh`)
Run once on a fresh VPS as root (`DEPLOY_USER`, `APP_DIR` and `SWAP_SIZE_GB` can be overridden):
1. Creates a non-root deploy user with your `authorized_keys` and **no** blanket sudo or `docker` group membership.
   Deployments run through the root-owned wrapper `/usr/local/sbin/sz-deploy` (`sudo` rule limited to that path),
   because `docker compose *` in sudoers or `docker` group membership is root-equivalent. Treat the deploy SSH key like a root key.
   Ownership model: `/opt/storyzenic-erp` is a **root-owned checkout** (the deploy user cannot edit it, otherwise `sudo sz-deploy` would run files that user controls).
   The wrapper refuses to run unless the checkout directory is uid 0 and not group/world writable, and `docker-compose.prod.yml` and `Dockerfile` are owned by uid 0 and not group/world writable (the hardening script `chmod 755`s an existing checkout). It optionally fetches and checks out a
   ref (`sudo sz-deploy v1.4.0`, `sudo sz-deploy main`, or `sudo sz-deploy origin/main`; a bare branch name is resolved to `refs/remotes/origin/<name>` after `git fetch`, so a detached HEAD cannot redeploy a stale local branch; the ref is validated), derives `RELEASE` from the checked-out commit (so every deploy has its own
   image tag and a rollback target), validates the Caddy configuration in a throwaway container (a refused config stops the deploy before anything restarts)
   and runs `docker compose -f docker-compose.prod.yml up -d --build --remove-orphans`. When `caddy/conf.d/ratelimit.caddy` exists it adds
   `-f docker-compose.ratelimit.yml` by itself. The wrapper is installed by the hardening script, so **re-run `scripts/vps_hardening.sh` as root after a release that changes it**.
2. Writes `/etc/ssh/sshd_config.d/00-storyzenic.conf` (`PermitRootLogin no`, `PasswordAuthentication no`). The file is `00-*` on purpose:
   sshd keeps the **first** value of each keyword, so `50-cloud-init.conf` would override a `99-*` file. The script runs `sshd -t`,
   reloads, then asserts the effective values with `sshd -T` and aborts if they are not active. It refuses to touch SSH when the deploy
   user has no key (lock-out guard).
3. UFW: `22/tcp` (rate limited with `ufw limit`), `80/tcp`, `443/tcp` only. Docker-published ports bypass UFW, so never add `ports:` for PostgreSQL
   (`5432`) or the K40 (`4370`); the prod compose publishes only Caddy.
4. Enables `fail2ban`, `unattended-upgrades` and `chrony`. Installs `age`, `rclone`, `ufw`.
5. Install Docker Engine + Compose plugin yourself (`https://get.docker.com`).

## 2. Environment, Roles & First Deploy
1. Clone into `/opt/storyzenic-erp`; `cp .env.example .env`; `chmod 600 .env`.
2. Fill the **required production variables** (the stack refuses to start otherwise: `docker-compose.prod.yml` uses `:?`, the `migrate`
   service runs `scripts/preflight_env.py`, and `create_app()` fails closed):

   | Variable | Requirement |
   | :--- | :--- |
   | `FLASK_ENV` | `production` (forced by the prod compose) |
   | `SECRET_KEY` | >= 32 chars, random, never a `change-me*` placeholder |
   | `INTEGRATION_ENCRYPTION_KEY` | >= 32 chars, different from `SECRET_KEY`, escrowed offline (backups do not contain it) |
   | `DEVICE_PUSH_SHARED_SALT` | >= 16 chars |
   | `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | owner role used only by `migrate`, `db-roles` and backups; password >= 16 chars, **URL-safe** (`A-Z a-z 0-9 . _ ~ -`) because it is embedded in a URL |
   | `APP_DB_USER` (default `storyzenic_app`), `APP_DB_PASSWORD` | least-privilege runtime role used by `app` and `worker`; password >= 16 chars, URL-safe, different from the owner password |
   | `APP_DOMAIN`, `PUBLIC_SITE_DOMAIN` | ERP and public-site hostnames (no domain is hardcoded) |
   | `ACME_EMAIL` | mailbox that receives Let's Encrypt expiry/renewal notices (Caddy `email`); required by the prod compose |
   | `APP_BASE_URL`, `PUBLIC_SITE_URL` | **mandatory `https://` URLs of real hosts**: `https://<APP_DOMAIN>` / `https://<PUBLIC_SITE_DOMAIN>` (the app refuses to boot otherwise; preflight also requires the `APP_BASE_URL` host to equal `APP_DOMAIN`) |
   | `ALLOWED_APP_HOSTS` | optional; defaults to the host of `APP_BASE_URL`. When set it must contain `APP_DOMAIN` (preflight enforces this; an unlisted host makes every non-public route answer 404 while `/healthz` stays green); remove `localhost` |
   | `ALLOWED_ORIGINS` | optional comma-separated **`https://`** origins for the public API CORS allow-list (no localhost) |
   | `SESSION_COOKIE_SECURE`, `TRUST_PROXY`, `ENCRYPT_EMPLOYEE_BANK_PII`, `ALLOW_MOCK_OAUTH` | forced to safe values by the prod compose |
   | `ALLOW_MOCK_ATTENDANCE`, `ALLOW_INSECURE_DEV`, `ALLOW_SEED_HOST`, `ZK_ALLOW_LOOPBACK`, `ZKTECO_PULSE_ALLOW_HTTP_KEY` | development-only or unsafe flags: pinned to `0` for `app`/`worker` by the prod compose; the mock/loopback flags are ignored by the code when `FLASK_ENV=production`; preflight rejects them when set in `.env` (as it does `DEVICE_PUSH_ALLOW_HTTP=1`) |

   `.env` is injected into `app`/`worker` with `env_file`, but their `environment:` block blanks `POSTGRES_USER`/`POSTGRES_PASSWORD`, so the schema-owner credentials exist
   only in `migrate`, `db-roles`, `postgres` and the backup scripts. Do not remove that blanking. `scripts/preflight_env.py` also checks that `POSTGRES_USER`, `POSTGRES_DB`
   and `APP_DB_USER` are plain identifiers (they are embedded unescaped in `DATABASE_URL`).

   Optional integrations, retention windows and worker settings are documented in `.env.example`. Generate secrets with
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
3. Point the DNS `A` records of `APP_DOMAIN`, `PUBLIC_SITE_DOMAIN` and `www.<PUBLIC_SITE_DOMAIN>` to the VPS.
4. Start the stack (build tag `RELEASE` is optional, default `local`):
   ```bash
   RELEASE=$(git rev-parse --short HEAD) docker compose -f docker-compose.prod.yml up -d --build
   ```
   Startup order: `postgres` → `migrate` (one-shot, owner role, `python migrate.py`) → `db-roles` (one-shot, creates/updates the
   DML-only role via `scripts/setup_dml_role.sql`) → `app` → `worker`/`caddy`. The runtime role cannot run DDL, disable triggers, `COPY ... PROGRAM`,
   or `DELETE`/`TRUNCATE` financial history (`audit_log`, journals, payslips, invoices, payments, payroll, approvals ...); `schema_migrations` is read-only.
5. Create the first Owner (the password is read interactively, or from `ADMIN_INITIAL_PASSWORD` with `--from-env`; the Owner must change it at first login unless `--no-force` is given; an `audit_log` row is written). After the forced password change the Owner is sent to MFA enrolment (`/mfa-enroll`): enrol an authenticator app and store the 10 recovery codes. Owner, Accounts and PM always need MFA; sessions last 12 h absolute / 60 min idle:
   ```bash
   docker compose -f docker-compose.prod.yml exec app python scripts/create_admin.py --email owner@your-domain.example --name "Your Name"
   ```
6. Verify with a real ERP route, not only `/healthz` (a wrong host allow-list leaves `/healthz` green and every other route 404):
   `curl -sI https://<APP_DOMAIN>/login` must answer `200` with a single `Content-Security-Policy` header; `curl -fsS https://<APP_DOMAIN>/healthz` is the liveness probe only.

### First-run checklist (security)
- Create a second approver (Accounts or PM) and enrol MFA for Owner, Accounts and PM: financial settings, credit notes, large expenses, FX corrections and payroll voids need two people.
- Run exactly one `worker` container (leader lock; the healthcheck reads its heartbeat).
- Check `curl -sI https://<APP_DOMAIN>/login` returns one `Content-Security-Policy` with a `nonce-` script source.
- Put K40 terminals on an isolated VLAN with a comm key and use the sync agent (`sync_agent/install_windows_task.ps1 -ErpUrl ... -DeviceIp ...`); see the operations checklist.

### First-run checklist (accounting)
- **Enter real FX rates** for USD, EUR and GBP in `/accounting` (Accounts or Owner role) before issuing any foreign-currency invoice.
  Migration `029` removes the invented placeholder rates that migration `022` once inserted (only for currencies without an operator-entered rate);
  invoice creation fails closed until a rate exists.
- Confirm the Chart of Accounts, fiscal period and payroll settings with the company accountant.
- Run a backup and a restore drill (sections 3 and 4) before go-live.

### Upgrading an existing deployment to the least-privilege role (one time)
1. Add `APP_DB_PASSWORD` (URL-safe, >= 16 chars, different from `POSTGRES_PASSWORD`) and optionally `APP_DB_USER` to `.env`.
2. `docker compose -f docker-compose.prod.yml up -d --build` — `migrate` applies pending migrations (including `028`/`029`), `db-roles` creates the role,
   and `app`/`worker` reconnect as that role. No data migration is required.
3. If migration reports `Migration checksum mismatch`, an already-applied migration file was edited. Never edit applied migrations; restore the file from git.
   Only for legacy databases whose history was knowingly altered, set `MIGRATE_ALLOW_CHECKSUM_DRIFT=1` temporarily and investigate.
4. For ad-hoc maintenance as owner use `docker compose -f docker-compose.prod.yml run --rm migrate python migrate.py --check` (checksum verification only).

## 3. Nightly Backups & Offsite Sync (`scripts/backup.sh`)
- Secrets live in a host-only, root-owned file that is never passed to the web containers:
  ```bash
  sudo install -d -m 700 /etc/storyzenic && sudo install -m 600 backup.env.example /etc/storyzenic/backup.env
  sudoedit /etc/storyzenic/backup.env   # BACKUP_ROOT, BACKUP_AGE_RECIPIENT (or BACKUP_GPG_PASSPHRASE), RCLONE_REMOTE, BACKUP_HEALTHCHECK_URL ...
  ```
  `backup.sh` reads that file first and `/opt/storyzenic-erp/.env` second (variables already exported by the caller win).
- **Backups fail closed**: `backup.sh` aborts unless `BACKUP_AGE_RECIPIENT` (preferred) or `BACKUP_GPG_PASSPHRASE` is set and the matching binary exists.
  It refuses to run without `COMPOSE_FILE`. A plaintext dump is possible only with `BACKUP_ALLOW_PLAINTEXT=1` when the compose filename does not contain `prod` and `BACKUP_ENV` is not `production` (`FLASK_ENV` in the application `.env` is not consulted) and is
  **never uploaded** offsite.
- Dumps go to `BACKUP_ROOT` (default `/opt/storyzenic-erp/backups`, mode `700`; files are `600`): 14 days of dailies kept locally and **30 days offsite**
  (`rclone delete --min-age 30d`), 8 weeklies (56 days, local and offsite), each with a `.manifest` of row counts. The script uses `umask 077`, a `flock` lock, a free-space check, removes partial/plaintext files on any failure,
  and pings `BACKUP_HEALTHCHECK_URL` (healthchecks.io style; `/fail` on error) so a missing or failed run raises an alert.
- Cron (`sudo crontab -e`; **`COMPOSE_FILE` is required** so the prod stack is backed up, not the dev file):
  ```cron
  15 21 * * * COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml /opt/storyzenic-erp/scripts/backup.sh >> /var/log/storyzenic-backup.log 2>&1
  ```
  (21:15 UTC = 03:15 Asia/Dhaka.)

## 4. Monthly Restore Drill (`scripts/restore_test.sh`)
A backup that has never been restored is not a backup. The drill restores into the scratch database `storyzenic_restore_test` on the compose
PostgreSQL instance (run it off-peak), then asserts: `users > 0`, `schema_migrations` count is at least the repo's migration count, every journal entry
balances (`tb_diff == 0.00`), and row counts are not lower than the backup's manifest. A backup taken before a release has fewer migrations than the repo:
when its manifest is present the drill prints a warning ("predates the latest release") and compares with the manifest instead of failing; without a manifest it fails.
It always drops the scratch database and shreds then removes decrypted files (`mktemp` directory under `RESTORE_TMPDIR`, default `/tmp`; point it at a tmpfs such as
`/dev/shm` if the dump fits in RAM).
```bash
sudo COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml BACKUP_AGE_IDENTITY=/root/storyzenic-backup.key \
  /opt/storyzenic-erp/scripts/restore_test.sh                      # newest backup in $BACKUP_ROOT/daily
sudo ... restore_test.sh /opt/storyzenic-erp/backups/daily/storyzenic_<STAMP>.sql.gz.age   # a specific backup
```
Encrypted backups are `*.sql.gz.age` (or `*.sql.gz.gpg`); the `latest.sql.gz` link exists only in non-production plaintext mode.
Cron (04:00 UTC would be office hours in Dhaka, so use a night slot):
```cron
30 21 1 * * COMPOSE_DIR=/opt/storyzenic-erp COMPOSE_FILE=docker-compose.prod.yml BACKUP_AGE_IDENTITY=/root/storyzenic-backup.key /opt/storyzenic-erp/scripts/restore_test.sh >> /var/log/storyzenic-restore.log 2>&1
```
Monitor both logs (or the healthcheck URL); a failing drill must be treated as an incident.

## 5. Release, Upgrade & Rollback
Migrations are forward-only (some are lossy, for example `016`), so **rollback means "previous image + restore the pre-deploy backup"**.
1. **Pre-flight:** `git fetch && git log --oneline HEAD..origin/main`; read new migrations in `migrations/`.
2. **Back up now** and prove it: run `scripts/backup.sh`, then `scripts/restore_test.sh` against that file. Note the current image tag (`docker image ls storyzenic-erp`).
3. **Build & deploy:** either `sudo /usr/local/sbin/sz-deploy <tag-or-origin/branch>` (fetches, checks out, sets `RELEASE` to the short commit and starts the stack), or as root
   `git pull --ff-only`, `RELEASE=$(git rev-parse --short HEAD) docker compose -f docker-compose.prod.yml build --pull` and `RELEASE=... docker compose -f docker-compose.prod.yml up -d`. `migrate` runs once with a 30 s DDL `lock_timeout`
   and 15 min `statement_timeout` (`MIGRATE_DDL_LOCK_TIMEOUT`, `MIGRATE_STATEMENT_TIMEOUT`); if a long transaction blocks DDL, it fails fast instead of stalling the app.
   `app` has a 60 s `start_period` and depends on `migrate`/`db-roles` completing.
4. **Smoke test:** `curl -sI https://<APP_DOMAIN>/login` (200 + CSP), `/healthz`, login, Trial Balance difference `0.00`, `docker compose -f docker-compose.prod.yml logs --tail=100 app worker`.
5. **Rollback:** `docker compose -f docker-compose.prod.yml down` (keep volumes), check out the previous tag, `RELEASE=<previous> ... up -d postgres`, restore the pre-deploy backup
   into a fresh database (section 6), then `up -d`. Do not run an older image against a newer schema without restoring.

## 6. Under-2-Hour Rebuild Procedure
1. Provision a replacement Ubuntu 24.04 VPS → run `scripts/vps_hardening.sh`.
2. Restore `.env` and `/etc/storyzenic/backup.env` from the password manager; restore the age private key from escrow; `git clone` the repo; `docker compose -f docker-compose.prod.yml up -d postgres`.
3. Decrypt and restore the newest offsite backup (`rclone copy <remote>/daily/<file> .`). The shell does not have the `.env` variables, so load them first:
   ```bash
   set -a; . ./.env; set +a      # POSTGRES_USER / POSTGRES_DB for the commands below
   age -d -i /root/storyzenic-backup.key -o restore.sql.gz storyzenic_<STAMP>.sql.gz.age      # gpg: gpg --decrypt -o restore.sql.gz <file>.gpg
   docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS $POSTGRES_DB;" -c "CREATE DATABASE $POSTGRES_DB;"
   gunzip -c restore.sql.gz | docker compose -f docker-compose.prod.yml exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" --set ON_ERROR_STOP=1
   shred -u restore.sql.gz
   ```
4. Dumps use `--no-owner --no-acl`, so run the `migrate` and `db-roles` services again to recreate grants, then start everything:
   `docker compose -f docker-compose.prod.yml up -d`.
5. Verify `/healthz` and Trial Balance (`difference == 0.00`).

## 7. Key Escrow & Encrypted Offsite Backups (Production DR)
1. **Generate an `age` keypair** (recommended over symmetric GPG):
   ```bash
   sudo apt-get install -y age rclone
   age-keygen -o /root/storyzenic-backup.key
   chmod 600 /root/storyzenic-backup.key
   ```
   Put the `age1...` public recipient into `/etc/storyzenic/backup.env` as `BACKUP_AGE_RECIPIENT`.
2. **Escrow the private key (`AGE-SECRET-KEY-1...`) offline** in at least two secure locations. **Never** store it on the same drive/bucket as the backups.
   Also escrow `INTEGRATION_ENCRYPTION_KEY` (encrypted integration credentials and bank PII cannot be recovered without it).
3. **Configure the offsite remote** (`rclone config`) and set `RCLONE_REMOTE` in `/etc/storyzenic/backup.env`. Offsite dailies older than 30 days and weeklies older than 56 days are pruned.
4. **Trade-off:** the private key path in `backup.env.example` (`/root/storyzenic-backup.key`) is on the same host as the local backups, so an attacker who owns the VPS can
   decrypt the local copies; encryption protects the offsite copies and stolen disks. For stronger protection keep the key only in escrow and supply it
   (`BACKUP_AGE_IDENTITY`) just for restore drills, or move it to a mounted secret that is not left on the server. The same host, same key pair is also why drills should run as root only.

## 8. Operations Notes
- **Logs:** gunicorn writes access logs without query strings and with calendar-feed/e-sign/tracking tokens redacted (`gunicorn.conf.py`); client IP comes from `X-Forwarded-For`, request ids from Caddy.
- **Rate limiting:** stock Caddy has no per-IP limiter. For `/login`, `/mfa-verify`, `/change-password`, `/api/auth/*`, `/api/public/*` and `/api/v1/*` copy
  `caddy/conf.d/ratelimit.caddy.example` to `caddy/conf.d/ratelimit.caddy` (git-ignored) and start with the override that builds Caddy from `Dockerfile.caddy`
  (digest-pinned bases, plugin pinned by tag): `docker compose -f docker-compose.prod.yml -f docker-compose.ratelimit.yml up -d --build`. CI validates the example with that build.
  `sz-deploy` adds the override whenever that file exists. A manual `docker compose` command must name both files, because stock Caddy exits on the `rate_limit` directive.
  Server timeouts and a 2 MB body limit are always on.
- **Container hardening:** `no-new-privileges`, `cap_drop: [ALL]`, read-only root filesystems with a `/tmp` tmpfs, memory/PID limits (`APP_MEM_LIMIT`, `WORKER_MEM_LIMIT`, `POSTGRES_MEM_LIMIT`).
- **Image hygiene:** base images are digest-pinned; Dependabot proposes refreshes weekly (also for `ci/tools/Dockerfile`, which mirrors the tool-image digests used by `ci.yml`;
  `tests/test_remediation2_e.py` fails when the two disagree, so bump both together). Rebuild monthly with `build --pull` even without code changes.
