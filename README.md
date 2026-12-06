# StoryZenic Digital ERP

Internal ERP for **StoryZenic Digital**, a creative video production agency serving international YouTube creators and brands:
CRM, production pipeline, client portal, multi-currency accounting, payroll, ZKTeco K40 attendance, master calendar, integrations hub,
public website CMS and an MCP bridge.

## Tech Stack
- **Backend:** Python 3.12 + Flask 3.1 + plain SQL via `psycopg` v3 (no ORM; every value is bound with `%s`)
- **Database:** PostgreSQL 16 (`NUMERIC(14,2)` money plus currency codes, UTC timestamps, `Asia/Dhaka` rendering)
- **Frontend:** server-rendered Jinja2 templates, vanilla JS, Chart.js
- **Packaging:** Docker Compose. Dev: `app`, `postgres`, `worker`. Prod: `postgres`, `migrate`, `db-roles`, `app`, `worker`, `caddy`
- **Hardware sync:** ZKTeco K40 via `pyzk`: LAN sync agent (`sync_agent/agent.py`) plus a mock generator (`sync_agent/mock_k40.py`)

## Documentation Map
| Document | Purpose |
| :--- | :--- |
| [DEPLOY_VPS.md](DEPLOY_VPS.md) | Server hardening, first deploy, backups, restore drill, release and rollback |
| [docs/MIGRATION_GUIDE.md](docs/MIGRATION_GUIDE.md) | Upgrading an existing deployment to the remediated release: breaking changes (rounds 1, 2 and 3), migrations 024-039, checklist, rollback |
| [docs/OPERATIONS_MANUAL_STEPS.md](docs/OPERATIONS_MANUAL_STEPS.md) | Ordered manual tasks the code cannot do (rotate secrets, VPS, K40 network, GitHub settings) |
| [docs/security/SECURITY_MODEL.md](docs/security/SECURITY_MODEL.md) | Authn/authz, sessions, CSRF, CSP, crypto, audit, dual control, MCP, K40, webhooks, residual risks |
| [docs/security/SQL_REVIEW.md](docs/security/SQL_REVIEW.md) | Review of every dynamic-SQL site flagged by ruff `S608` |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | Remediation summary by area |
| [DECISIONS.md](DECISIONS.md), [PROGRESS.md](PROGRESS.md) | Architecture decisions and project history |
| `docs/sop/en/`, `docs/sop/bn/` | English and Bangla operating procedures |
| [.env.example](.env.example), [backup.env.example](backup.env.example) | Every environment variable the code reads, grouped and commented |

## Quick Start (local Docker, development only)
```bash
cp .env.example .env
docker compose up -d --build
docker compose run --rm app python seed.py     # optional demo data (see below)
```
Open `http://localhost:5050`. `docker-compose.yml` is for local development only (insecure-dev secrets via `ALLOW_INSECURE_DEV=1`, `--reload`,
bind-mounted source, no TLS). Production uses `docker-compose.prod.yml` exclusively ([DEPLOY_VPS.md](DEPLOY_VPS.md)).

Running Python on the host instead of Docker: create a virtualenv from `requirements-dev.lock`, point `DATABASE_URL` at a local PostgreSQL 16,
and either export real secrets or `ALLOW_INSECURE_DEV=1` (the app is fail-closed otherwise, see below), then `python migrate.py`.

### Always-Live Localhost on Windows + WSL2
```powershell
.\scripts\keep_erp_live.ps1 -ErpPath /home/<user>/storyzenic-erp   # or set STORYZENIC_ERP_PATH
```

### Local demo accounts
`seed.py` creates local demo users (`owner@`, `accounts@`, `pm@`, `editor@`, `editor2@`, `bd@storyzenic.com`, `client@creatorhub.example`) for local development
and pytest only. From the CLI it generates a random password per account and prints it once (`SEED_FIXED_PASSWORDS=1` for throw-away demos).
It refuses `FLASK_ENV`/`ENV` of `production`/`staging` and non-local database hosts (override: `ALLOW_SEED_HOST=1`). Never run it on a server.

## Production Essentials
The app is **fail-closed**: unless `ALLOW_INSECURE_DEV=1` and `FLASK_ENV` is not `production` (or the pytest harness is active), `create_app()` refuses to boot
without the secrets below, and `docker-compose.prod.yml` plus `scripts/preflight_env.py` refuse to start the stack. Empty values, `change-me*` values and known dev
defaults are rejected. `.env.example` ships empty secrets for that reason.

| Variable | Requirement |
| :--- | :--- |
| `SECRET_KEY` | >= 32 chars, random |
| `INTEGRATION_ENCRYPTION_KEY` | >= 32 chars, different from `SECRET_KEY`; a Fernet key is recommended; escrow it offline (backups do not contain it) |
| `DEVICE_PUSH_SHARED_SALT` | >= 16 chars |
| `POSTGRES_PASSWORD` | owner role (migrations, backups only): >= 16 chars, URL-safe (`A-Z a-z 0-9 . _ ~ -`) |
| `APP_DB_USER` / `APP_DB_PASSWORD` | runtime role: >= 16 chars, URL-safe, different from the owner password |
| `APP_DOMAIN`, `PUBLIC_SITE_DOMAIN`, `ACME_EMAIL` | hostnames served by Caddy; mailbox for Let's Encrypt notices (required by the prod compose) |
| `APP_BASE_URL`, `PUBLIC_SITE_URL` | real `https://` URLs (the app will not boot with unset/localhost/http values; the `APP_BASE_URL` host must equal `APP_DOMAIN`) |
| `ALLOWED_APP_HOSTS`, `ALLOWED_ORIGINS` | optional: ERP host allow-list (default: the host of `APP_BASE_URL`; when set it must contain `APP_DOMAIN`, checked by preflight) and https CORS origins |
| `STEP_UP_MAX_AGE_MINUTES`, `MFA_RECOVERY_PEPPER`, `INTEGRATION_ENCRYPTION_SALT` | optional hardening: re-authentication window (15), dedicated MFA recovery-code key, per-deployment vault salt (see `.env.example`) |

Forced by the prod compose for `app`/`worker`: `FLASK_ENV=production`, `SESSION_COOKIE_SECURE=1`, `TRUST_PROXY=1`, `ENCRYPT_EMPLOYEE_BANK_PII=1`, `ALLOW_MOCK_OAUTH=false`, the development-only flags `ALLOW_MOCK_ATTENDANCE`/`ALLOW_INSECURE_DEV`/`ALLOW_SEED_HOST`/`ZK_ALLOW_LOOPBACK` set to `0`, and the owner credentials `POSTGRES_USER`/`POSTGRES_PASSWORD` blanked (the containers read `.env` through `env_file` but never hold the schema-owner login). `scripts/preflight_env.py` (run by the `migrate` service) also rejects dev flags in `.env`, a `ALLOWED_APP_HOSTS` without `APP_DOMAIN`, http URLs/origins and non-identifier DB names.

### Role-based database wiring
- `migrate` (one-shot, owner role via `MIGRATE_DATABASE_URL`) applies migrations; `db-roles` (one-shot) runs `scripts/setup_dml_role.sql` to create/refresh the
  runtime role `APP_DB_USER`.
- `app` and `worker` connect only as that role: DML yes; DDL, `DISABLE TRIGGER`, `COPY ... PROGRAM` no; `DELETE`/`TRUNCATE` on financial history
  (journals, invoices, payments, payroll, approvals, `audit_log`, ...) no; `schema_migrations` read-only.
- The REVOKE list is derived from the catalog (every table with a `trg_<table>_no_delete` trigger) plus an explicit list; CI runs the whole suite as this role (`dml-role-suite`, `TEST_RUNTIME_DB_ROLE=1`). Re-run `db-roles` after migrations `031` and `039` so the runtime role keeps `EXECUTE` on `sz_next_document_number` and `sz_fx_correct_rate`.
- After any restore (dumps use `--no-owner --no-acl`) re-run `migrate` and `db-roles`. Code that needs DDL or deletes a protected table fails with
  `permission denied` in production by design.

### First Owner and MFA
```bash
docker compose -f docker-compose.prod.yml exec app python scripts/create_admin.py --email owner@your-domain.example --name "Your Name"
```
The Owner must change the password at first sign-in. **Owner, Accounts and PM must then enrol a TOTP authenticator** (`/mfa-enroll`) and store the
10 single-use recovery codes shown once; until they do, every page redirects to enrolment and JSON APIs answer 403 `mfa_enrollment_required`.
The set of designations is `REQUIRE_MFA_DESIGNATIONS` (default `owner,accounts,pm`; leave unset: setting it to an empty value **disables** the requirement, so do not set it empty in production). The Owner can reset another user's MFA
(`POST /admin/api/users/<id>/reset-mfa`; the response carries a one-time `enrolment_code`, valid 24 h, that the user needs with their current password to enrol again: relay it out-of-band) and unlock a throttled account (`POST /admin/api/users/<id>/clear-login-throttle`). Sessions last 12 h absolute / 60 min idle and are revocable server-side. Privileged admin actions (password/MFA reset, deactivate, access matrix, sensitive approval decisions) ask for the password (+TOTP) again after `STEP_UP_MAX_AGE_MINUTES` (default 15, `POST /api/auth/reauth`).

Financial settings (tax withholding, payout ceiling, tax slabs, VAT, default currency, invoice prefix, festival bonus and the control parameters: expense/credit-note thresholds, FX tolerances, `fx_rate_max_age_days`, payment-channel fees, payout ceiling blocks, revision overage lock) are **two-person for everyone, including the Owner**: the change returns
HTTP 202 with a pending approval that another user holding the module's approve permission must decide (the Owner cannot change them directly). The control parameters additionally need an Owner on one side of the pair. A single-person Owner setup therefore needs a second approver. Approval decisions need `<entity module>.approve` (for example badge remaps: `attendance.approve`), and requests can be cancelled or expire.

`crm.approve` (live campaign send, Owner by default) and `website.approve` (publish, rollback, bridge actions) are separate permissions: grant them only to people allowed to mail the whole pipeline or publish the site.

## Security Model (summary)
Server-side session registry with idle/absolute expiry and per-user revocation; scrypt passwords with throttling before hashing; mandatory TOTP for privileged roles;
CSRF token on every state-changing request (exempt only token/HMAC-authenticated machine endpoints); per-request nonce CSP without `unsafe-inline` scripts and with `script-src-attr 'none'` (no inline `on*=` handlers: templates use `data-click` etc. from `static/js/csp-actions.js`);
server-side RBAC on every route plus row scoping (editors, BD, portal clients); dual-control approvals with matching DB `CHECK` constraints; append-only
financial history enforced by triggers and by a least-privilege DB role; Fernet/HKDF vault for credentials, TOTP secrets and bank data; MCP tokens that expire,
are scope-limited and rate-limited; K40 ingestion with salted token hashes, validated device addresses and no shell execution. Details and residual risks:
[docs/security/SECURITY_MODEL.md](docs/security/SECURITY_MODEL.md).

## Running Tests, Lint and Audits Locally
Tests create and drop the database named by `TEST_DATABASE_URL` (its name must contain `test`, host must be local, `FLASK_ENV` must not be production).
```bash
docker compose exec -T app pytest -q          # the dev image is built from the `test` Dockerfile target
# or on the host (virtualenv with the hash-pinned dev lock; PostgreSQL 16 running locally):
pip install --require-hashes -r requirements-dev.lock
export DATABASE_URL=postgresql://USER:PASSWORD@localhost:5432/storyzenic_erp
export TEST_DATABASE_URL=postgresql://USER:PASSWORD@localhost:5432/storyzenic_test
export ALLOW_INSECURE_DEV=1                   # or export SECRET_KEY, INTEGRATION_ENCRYPTION_KEY, DEVICE_PUSH_SHARED_SALT (CI does)
pytest -q                                     # the suite size changes often: run it instead of trusting a number in a document

ruff check app worker.py sync_agent scripts tests migrate.py seed.py wsgi.py gunicorn.conf.py
bandit -q -r app worker.py sync_agent scripts migrate.py seed.py wsgi.py gunicorn.conf.py -ll --baseline .bandit-baseline.json   # exits 0: reviewed sites carry `# nosec B608  # reason`, the baseline is empty
pip-audit --require-hashes --disable-pip -r requirements.lock && pip-audit --require-hashes --disable-pip -r requirements-dev.lock && pip-audit --require-hashes --disable-pip -r sync_agent/requirements.lock
TEST_RUNTIME_DB_ROLE=1 pytest -q              # optional: run the app as the production DML role (needs psql), as the CI job `dml-role-suite` does
python migrate.py && python migrate.py --check   # applies, then verifies checksums without changing the schema
```
Coverage gate: `pytest --cov` fails below 70 % branch coverage (`pyproject.toml`, `branch = true`, `tests/` omitted from the measured tree). Route-level CSRF and anonymous-access sweeps live in `tests/test_remediation_e.py`: a new
state-changing route must be CSRF-protected or added to the documented exempt prefixes in `app/__init__.py`.

### Dependencies
`requirements.txt` / `requirements-dev.txt` list direct pins; `requirements.lock` / `requirements-dev.lock` are hash-verified full sets installed with `--require-hashes`
(Docker and CI). After changing a dependency regenerate both locks: `uv pip compile requirements.txt --generate-hashes --python-version 3.12 --universal --no-header -o requirements.lock`
(same for `requirements-dev.txt`). `sync_agent/requirements.txt` is the manifest of the standalone Windows agent; `sync_agent/requirements.lock` is its hash-pinned lock (install with `--require-hashes`, audited in CI).

## Continuous Integration (`.github/workflows/ci.yml`)
Runs on push, pull request and weekly. Jobs: **test-and-security** (`ruff check app worker.py sync_agent scripts tests migrate.py seed.py wsgi.py gunicorn.conf.py`, bandit against `.bandit-baseline.json`, pip-audit of the three locks, `pip install --require-hashes -r sync_agent/requirements.lock` in a fresh venv, fresh and idempotent
`migrate.py` plus `--check`, `pytest -v --cov` with the 70 % branch-coverage gate; the steps run even when an earlier one failed, so one failure cannot hide the others), **dml-role-suite** (the whole suite as the production runtime DB role: `TEST_RUNTIME_DB_ROLE=1 pytest -q`), **container-and-config** (hadolint, compose, Caddyfile and rate-limit-build validation, runtime and `test` image builds, `pytest -q -p no:cacheprovider` inside the test image, Trivy HIGH/CRITICAL gate),
**shell-scripts** (`shellcheck -x scripts/*.sh`) and **secret-scan** (tracked `.env` files, gitleaks over history). Actions and tool images are pinned by SHA or digest; Dependabot
(`.github/dependabot.yml`) proposes weekly updates for pip (root and `sync_agent/`), Docker (including `ci/tools/Dockerfile`, a mirror of the CI tool-image digests that a test keeps in sync with `ci.yml`), compose and Actions. The container jobs were validated statically only; the first run on GitHub is
their real test.

## Non-Negotiable Rules Enforced in Code and DB
- **Links Only:** no binary video uploads; deliverables accept validated external `http/https` links (asset links: https only, host on `production.allowed_link_domains`).
- **Void, Never Delete:** voiding posts reversing double-entry entries and keeps history. Triggers block `DELETE`/`TRUNCATE` on journals, payslips, invoices, payments,
  payroll, approvals and other financial history; issued-invoice money fields and posted-payment amounts are frozen; the runtime DB role has no `DELETE` on those tables.
- **Dual Control:** approvals, pay items/profiles, payroll runs and voids, expenses above threshold, purchase orders, credit notes, FX rate corrections, punch corrections,
  device remaps, revision overage, subscription changes, TDS remittances and financial settings require a non-NULL creator different from the approver in Python and in PostgreSQL `CHECK` constraints
  (added `NOT VALID`, validated when existing data allows).
- **Double-Entry Accounting:** every money movement posts balanced journals in base currency (and transaction currency for single-currency entries), enforced by a
  deferred trigger; lines cannot be added to closed periods; document numbers come from gapless `document_counters`.
- **Immutable Audit Log:** triggers block `UPDATE`, `DELETE` and `TRUNCATE` on `audit_log`; audit rows are written in the same transaction as the change.

## Operational Notes
### Attendance and ZKTeco K40
- Register devices in Attendance, Devices tab (needs `attendance.edit`). The address must be a valid IP or hostname (loopback, link-local, multicast rejected;
  optional `ZK_ALLOWED_NETWORKS` CIDR allow-list). The comm key is stored encrypted and never returned. Supplied device tokens must be >= 32 chars; names are unique.
- Device ports must be listed in `ZK_ALLOWED_PORTS` (default only 4370); badges resolve **per device** (a second terminal needs its badges mapped); punches older than `ATTENDANCE_MAX_PUNCH_AGE_DAYS` (400) are rejected. The Pulse webhook requires its signed timestamp in production.
- The supported path is the LAN **sync agent** on a PC next to the terminal. Isolate terminals on their own VLAN and set a non-zero comm key: the K40 protocol is plaintext.
  Enable NTP on the agent host (clock drift is measured against it). Install with `sync_agent/install_windows_task.ps1 -ErpUrl https://... -DeviceIp ...` (re-run it on every PC to update: it copies the agent to `%ProgramData%\StoryZenic\agent-app`); the token and comm key live in
  ACL-restricted files (`DEVICE_TOKEN_FILE`, `DEVICE_COMM_KEY_FILE`), the ERP URL must be https unless loopback; `python -m sync_agent.agent --replay-dead-letter` replays rejected punches.
- Push endpoint `/api/v1/attendance/push` and the Pulse webhook require HTTPS in production, accept at most 1000 punches per request and report bad punches in `rejected`.
  Set `DEVICE_PUSH_SHARED_SALT` before issuing tokens; changing it invalidates every device token.
- Direct VPS-to-K40 polling (`ENABLE_DIRECT_K40_WORKER_SYNC=1`) needs VPN reachability and is incremental (per-device watermark, minimum interval, tick budget).
- Device badges are never auto-mapped to employees (suggestions only); re-mapping an already mapped badge needs dual-control approval. A punch correction cannot be approved for a
  payroll-locked day. Shifts are evaluated in `attendance.timezone` (default `Asia/Dhaka`).
- `mock-sync` and mock punches exist only under tests or `ALLOW_MOCK_ATTENDANCE=1` (ignored when `FLASK_ENV=production`).

### Master calendar
Feeds (ICS, https/webcal only) and provider sync (Google, ClickUp, Outlook) are manager-only (`owner`/`pm` or `integrations.edit`), one-way imports pulled by the worker (feeds with backoff,
providers every `CALENDAR_PROVIDER_SYNC_MINUTES`; Outlook/Google connections must be re-authorised after the round-2 scope change). Each feed has a `visibility` (`shared`/`restricted`: restricted events show as "Busy" and stay out of tokenised exports). Feed URLs are stored encrypted and never returned. Naive event times are `Asia/Dhaka`. The tokenised `.ics` export excludes finance,
CRM and personal items, expires after 90 days and a new token revokes the previous one.

### CRM, e-mail and public website
BD users see only their own and unassigned leads and commissions. Leads that arrive through the public contact form are `email_unverified` and excluded from campaigns and sequences until consent is confirmed (`POST /crm/api/leads/<id>/confirm-consent`); live campaigns need `crm.approve`; e-sign links are e-mailed to the recipient (`sign_url` is returned only to owner/accounts). Only `accepted` proposals convert (owner/accounts may convert `sent` ones, audited); a BD conversion creates a **draft
invoice** that Accounts must issue. Campaigns send once, in batches (`CRM_CAMPAIGN_BATCH_SIZE`, `CRM_EMAIL_DAILY_CAP`), and unsubscribing suppresses the address globally; set
`EMAIL_POSTAL_ADDRESS`. Unsubscribe confirmation is GET, the action is POST. The public contact form has a honeypot and per-IP/global rate limits; add a CAPTCHA if abuse persists.

### MCP bridge (`/api/v1/mcp`)
Tokens expire (default 90 days, maximum 365), default to read-only tools, can be bound to CIDRs, and owner/accounts-bound tokens need the user's password to mint. Limits: 60 requests/min,
20 writes/min, 64 KB body, no batch requests. `update_website_content` edits only the draft. Free text returned to the model (leads, production, SLA and calendar tools) is wrapped as untrusted data, agent-proposed client style-memory rules stay `pending` until a human approves them, and write tools accept an `idempotency_key`. Review tokens under Integrations.

### Worker
Run exactly one `worker` container (leader advisory lock; only the leader writes the heartbeat checked by `scripts/worker_healthcheck.py`). It handles SLA alerts, retainers,
automation and integration outboxes, OAuth refresh, calendar sync, CRM sequences and campaigns, and retention purges (`RETENTION_*_DAYS`, see `.env.example`; one window per table, `RETENTION_EMAIL_DELIVERIES_DAYS` defaults to 400 with a minimum of 30). A step stuck beyond `WORKER_STEP_HARD_TIMEOUT_SECONDS` (900) makes the process exit (Docker restarts it); the healthcheck fails after `WORKER_STEP_MAX_FAILING_SECONDS` (1800) of repeated failures.

## Known Limitations
See "Residual risks" in [docs/security/SECURITY_MODEL.md](docs/security/SECURITY_MODEL.md). Notable: `style-src` still allows `'unsafe-inline'` (inline handlers are gone and `script-src-attr` is `'none'`),
e-sign and calendar-feed tokens live in URL paths, edge rate limiting needs the optional Caddy build or Cloudflare, `pyzk` 0.9 is unmaintained, and tax-slab policy needs accountant sign-off.
