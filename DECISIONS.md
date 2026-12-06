# Architecture Decision Records (DECISIONS.md)

## ADR-001: Stack & Conflict Resolution (2026-12-04)
- **Decision:** Build StoryZenic Digital ERP on **Python Flask + plain SQL (`psycopg` v3) + PostgreSQL 16 + Jinja2 + Vanilla JS + Docker Compose + Caddy**, per `StoryZenic Digital ERP Plan.md`. Ignore `v1.0.md` Frappe/MariaDB/Vue references and v1.0 exclusions of Finance/Payroll/Client Portal.
- **Inherited from v1.0.md:** Official product name **StoryZenic Digital**, environment-driven domains (`storyzenic.com` / `app.storyzenic.com`), default office shift `10:00-19:00 Asia/Dhaka` with Friday weekly holiday (configurable via `system_settings` / `shifts`; there is no `hr_settings` table), optional adapter layer for Telegram/Slack/Email/Drive/Framer/AI (disabled by default, mocked in tests), security & backup governance, and dual-language EN+BN 10-point SOPs.

## ADR-002: Local Docker Runtime via WSL2 Ubuntu (2026-12-04)
- **Context:** Windows host does not have Docker Desktop installed, while WSL2 `Ubuntu` has Docker Engine 29.1.3 and Docker Compose 2.40.3 active.
- **Decision:** Run `docker compose` via WSL2 `Ubuntu` mapped to the project directory. Publish `app` on port `5050` (avoiding port 8090 used by an unrelated container) and `postgres` on `5432` for local inspection and host test runs.

## ADR-003: Double-Entry Accounting & FX Precision (2026-12-04)
- **Decision:** Every `journal_entries` record balances in functional base currency (**BDT**, `debit_bdt` / `credit_bdt` `NUMERIC(14,2)`). Multi-currency invoices record `fx_rate_to_bdt` at invoice date; settlement posts cash received in BDT + gateway fee + automatic **FX Gain** (`4200`) or **FX Loss** (`5300`) so `SUM(debit_bdt) == SUM(credit_bdt)` holds strictly (`0.00` difference).
- **Voiding:** Voiding an invoice or transaction never deletes rows; it sets `status='voided'`, records `void_reason` + `voided_by`, and creates an equal-and-opposite reversing `journal_entry`.

## ADR-004: StoryZenic Brand Tokens on Loftique Shell (2026-12-04)
- **Decision:** Preserve Loftique's `brand.css` / `brand.js` layout structure, dark/light theme toggle, sidebar, drawer, modal, and SaaS icon set (`static/img/subs/`), while rebranding tokens to StoryZenic Digital's agency palette: dark obsidian surfaces (`#0b0d12`, `#131720`, `#1b202c`) with signature **StoryZenic Yellow** accent (`#facc15` / `#eab308` dark, `#ca8a04` light).

## ADR-005: Configurable Tax, Grace, Break & Overtime Rules (2026-12-04)
- **Decision:** Office shift defaults (`10:00–19:00 Asia/Dhaka`, Friday weekly holiday) are stored in `system_settings` / `shifts`. Grace period, break duration, overtime threshold/multiplier, payout budget ceiling (`%`), and tax withholding rules are editable settings in the UI/DB and never hardcoded.

## ADR-006: Testing Strategy & Isolation (2026-12-04)
- **Decision:** Automated `pytest` suite runs against PostgreSQL using isolated test schemas/transactions or a dedicated `storyzenic_test` database inside Postgres so seeded dev data and tests never interfere.

## ADR-007: Least-Privilege Runtime Database Role (2026-12-05)
- **Decision:** Production `app` and `worker` connect as `APP_DB_USER` (default `storyzenic_app`), not the bootstrap owner. A one-shot `migrate` service (owner credentials, `MIGRATE_DATABASE_URL`) applies schema changes and a one-shot `db-roles` service runs `scripts/setup_dml_role.sql` on every deploy (idempotent). The role has DML only: no DDL, no trigger changes, no `COPY ... PROGRAM`, no `DELETE`/`TRUNCATE` on financial history, read-only `schema_migrations`.
- **Consequence:** `APP_DB_PASSWORD` is a required production variable; after any restore (dumps are `--no-owner --no-acl`) re-run `migrate` + `db-roles`.

## ADR-008: Strict Migration Integrity (2026-12-05)
- **Decision:** Applied migrations are immutable: a checksum mismatch fails the run (`MIGRATE_ALLOW_CHECKSUM_DRIFT=1` is an explicit, logged opt-out). `migrate.py --check` verifies without changing the schema; the runner uses a try-lock with timeout, UTC session, `lock_timeout` and `statement_timeout`. Constraints in new migrations are added `NOT VALID` and validated only when data allows. Migrations are forward-only: rollback means previous image plus restore of the pre-deploy backup. The single exception is `025`, hardened before its first release; `SUPERSEDED_CHECKSUMS` in `migrate.py` accepts the earlier digest (ADR-028).

## ADR-009: Reproducible, Hash-Verified Supply Chain (2026-12-05)
- **Decision:** `requirements.lock` / `requirements-dev.lock` (uv, hashes, universal) are installed with `--require-hashes` in Docker and CI; base images, service images and CI tool images are pinned by digest, actions by commit SHA; Dependabot proposes updates; CI runs pip-audit weekly and on every push.

## ADR-010: Header and Cache Ownership (2026-12-05)
- **Decision:** Flask owns `X-Frame-Options`, `Content-Security-Policy`, `Referrer-Policy` and `Cache-Control` (per-route policy); Caddy owns only transport headers (HSTS without `preload`, `nosniff`, `Permissions-Policy`, COOP/CORP) written with `defer` so each header appears once. `.css`/`.js` URLs generated through `url_for('static', ...)` are fingerprinted with `?v=<content hash>` (hash of `static/css` and `static/js`); only fingerprinted requests are `immutable` (1 year), other static files use `max-age=3600, must-revalidate`. Inline scripts moved to per-request CSP nonces (ADR-014); `style-src 'unsafe-inline'` remains until inline styles are refactored (inline handlers were removed in round 2, ADR-027). Caddy no longer sets `Cache-Control` at all (round 2: it duplicated Flask's header and cached error responses for a year); Flask treats `?v=` as immutable only when it equals the current content hash. Caddy's `?`-prefixed fallback CSP applies only to responses Flask did not secure.

## ADR-011: Server-Side Session Registry (2026-12-05)
- **Context:** Signed cookies alone could not be revoked and had no server-enforced lifetime (A-02).
- **Decision:** The signed cookie carries `user_id`, `session_version` and a random `sid`; the table `auth_sessions` stores only a hash of `sid`. A request is valid only if the row exists, is not revoked, is younger than `SESSION_ABSOLUTE_HOURS` (12) and was seen within `SESSION_IDLE_MINUTES` (60). Logout revokes the row; password change, admin reset, deactivation and MFA changes bump `users.session_version` and revoke other sessions. Cookies without a registry row fail closed.
- **Consequence:** one forced re-login at deploy; one extra indexed query per authenticated request (`last_seen_at` refreshed at most once a minute). Throttle bypass for known devices uses a separate signed 30-day `sz_trusted` cookie.

## ADR-012: Mandatory TOTP for Privileged Roles (2026-12-05)
- **Decision:** Owner, Accounts and PM must enrol TOTP (`REQUIRE_MFA_DESIGNATIONS`, default `owner,accounts,pm`; empty under pytest and `ALLOW_INSECURE_DEV=1`). Enrolment issues 10 single-use recovery codes stored as HMAC-SHA256 (keyed by `SECRET_KEY`); the Owner can reset another user's MFA. Rotating `SECRET_KEY` therefore invalidates recovery codes.
- **Consequence:** unenrolled privileged users are confined to enrolment (JSON APIs answer 403 `mfa_enrollment_required`). An empty `REQUIRE_MFA_DESIGNATIONS` value disables the policy; leave it unset to keep the default.

## ADR-013: Vault KDF v2 and Purpose Subkeys (2026-12-05)
- **Decision:** `INTEGRATION_ENCRYPTION_KEY` that is not a valid 44-character Fernet key is stretched with scrypt (n=2^14, r=8, p=1, fixed salt) instead of bare SHA-256. Each purpose (`integration_creds`, `totp`, `bank_pii`) encrypts with an HKDF-SHA256 subkey. Decryption still accepts the base key, the legacy unsalted SHA-256 derivation and `INTEGRATION_ENCRYPTION_PREVIOUS_KEYS`; the `SECRET_KEY` fallback exists only in dev mode. Writes that cannot decrypt existing data never overwrite it.
- **Consequence:** forward-only. Ciphertext written after the upgrade cannot be read by pre-remediation code, so rollback means restoring the pre-deploy backup. Bank PII has no rotation tool: keep old keys as decrypt-only fallbacks.

## ADR-014: Fail-Closed Start-Up and CSP Nonces (2026-12-05)
- **Decision:** Production is the default, not an opt-in: unless `ALLOW_INSECURE_DEV=1` with `FLASK_ENV != production` (or the pytest harness), `create_app()` refuses to boot without a strong `SECRET_KEY`, a distinct `INTEGRATION_ENCRYPTION_KEY`, `DEVICE_PUSH_SHARED_SALT` and a non-default DB password; `Secure` cookies are forced; `app/secret_placeholders.py` rejects empty and `change-me*` values. The CSP uses a per-request nonce for `script-src` (no `'unsafe-inline'`).
- **Consequence:** new inline `<script>` tags must carry `nonce="{{ csp_nonce }}"`; `.env.example` ships empty secrets. Round 2 (ADR-027) made `script-src-attr` `'none'`, requires https `APP_BASE_URL`/`PUBLIC_SITE_URL`, real key entropy, and changed the default of `ALLOWED_APP_HOSTS` from the fixed `app.storyzenic.com` to the host of `APP_BASE_URL` (preflight requires it to contain `APP_DOMAIN` when set).

## ADR-015: Dual Control for Financial Settings and Money Corrections (2026-12-05)
- **Decision:** Financial system settings (`tax_withholding_percent`, `payout_budget_ceiling_percent`) and module settings (tax slabs, payout ceiling, festival bonus, VAT %, default currency, invoice prefix) are queued as approvals (HTTP 202); no caller, including the Owner, applies them directly (the Owner cannot change financial settings on their own; round 2 added the control parameters and the Owner-pair rule, ADR-021). The same pattern covers cash refunds and AR credits above `credit_note_approval_threshold_bdt`, expenses above `expense_approval_threshold_bdt`, FX rate corrections and large moves (Owner approves), payroll run voids, contract commercial terms, badge remaps and revision overage. Approvals expire after 14 days, are de-duplicated per entity/action and cannot be applied for entity types without a handler; the DB enforces non-NULL, distinct creator/approver with `CHECK`s (`*_v2`).
- **Consequence:** a single-person Owner setup needs a second user (Accounts or PM) with the approve permission. AR credits at or below the threshold still post immediately (set the threshold to 0 to remove that gap).

## ADR-016: Ledger Numbering, FX Rules and GL Scope (2026-12-05)
- **Decision:** Document numbers (`JE-YYYYMMDD-NNNNNNN`, `CN-`, `PO-YYYYMM-`, `TKT-`, invoices) come from the gapless transactional `document_counters` table, not sequences or random suffixes. `fx_rates` is append-only; corrections need an approved `fx_rate_change` with a reason. Journal lines must agree with `amount_fx * fx_rate` within `JOURNAL_FX_TOLERANCE_BDT` (0.50 BDT) and single-currency entries must also balance in transaction currency (deferred trigger). Manual FX overrides are limited to +-`fx_override_tolerance_percent` (5 %) of the reference rate; future-dated rates are ignored. Hardware/asset purchase and maintenance costs are tracked outside the GL (capitalise through POs or expenses when needed).
- **Consequence:** corrections are new dated rows, never edits; issued invoices and posted payments cannot be edited in place (void and re-issue).

## ADR-017: Least-Privilege Runtime Role Rollout and Destructive-SQL Policy (2026-12-05)
- **Decision:** Extends ADR-007. In addition to the role split, `DELETE` and `TRUNCATE` on financial and payroll history are blocked for every role by triggers (migrations `025`/`028`) and revoked from `APP_DB_USER` by `scripts/setup_dml_role.sql`; history foreign keys are `RESTRICT`. The remaining application deletes are operational tables (`auth_sessions`, `mfa_recovery_codes`, `login_attempts`, `rate_limit_events`, `oauth_states`, idempotency tables, `calendar_events`, `calendar_external_feeds`, `external_calendar_events`, `notifications`, retention purges); round 2 derives the REVOKE list from the catalog (ADR-028).
- **Consequence:** features that need to remove financial rows must void instead; after any restore re-run `migrate` and `db-roles`.

## ADR-018: Shared Rate Limiter, Suppression List and Conversion Guard (2026-12-05)
- **Decision:** Rate limits (MCP, public forms, expensive endpoints) use a PostgreSQL-backed sliding window (`rate_limit_events`, advisory-locked) so they hold across gunicorn workers. Unsubscribes write a global `email_suppressions` row consulted by every selector, enrolment and import. Proposal conversion is guarded by a row lock plus the `proposal_conversions(proposal_id)` primary key. Blueprints register input-error handlers that turn `ValueError`/`DataError` into HTTP 400.
- **Consequence:** limiter rows are purged hourly by the worker; limits are per database, not per edge IP (edge limiting remains optional via Caddy or Cloudflare).

## ADR-019: Attendance Ingestion Semantics (2026-12-05)
- **Decision:** `raw_punches.punch_time_utc` stores the uncorrected device time and is the dedupe key; the drift-corrected time is `corrected_time_utc` and is what recompute uses. Badge-to-employee mapping is per device (`device_user_map`), never automatic (suggestions only), and a remap of a mapped badge needs approval. Shifts are evaluated in `attendance.timezone` (default `Asia/Dhaka`). A payroll run locks the month's attendance. K40 targets are validated and `pyzk` never builds a shell command.
- **Consequence:** pre-upgrade rows were stored corrected, so a full re-pull of old history with non-zero drift can duplicate them once; terminals need a VLAN and comm key, and the agent host needs NTP.

## ADR-020: MCP Token Policy and BD-Conversion Workflow (2026-12-05)
- **Decision:** MCP tokens expire (default 90 days, maximum 365), default to read-only tools, can be CIDR-bound and need the user's password when bound to owner/accounts; website edits through MCP touch only the draft; free text is returned as untrusted data. A BD user converting an accepted proposal creates a **draft invoice** without a journal; Accounts issues it, so commissions stay pending until issued and paid; owner/accounts may convert `sent` proposals (audited as `override_unaccepted`).
- **Consequence:** all pre-existing tokens expire 90 days after migration `027`; revenue recognition stays under Accounts' dual-control invoice flow.

## ADR-021: Owner-Pair Rule for Control Parameters (2026-12-05, round 2)
- **Decision:** Approval thresholds (`expense_approval_threshold_bdt`, `credit_note_approval_threshold_bdt`), FX tolerances and limits (`fx_override_tolerance_percent`, `max_fx_variance_percent`, `fx_rate_max_change_percent`, `fx_rate_max_age_days`, `gateway_fee_tolerance_percent`), `payment_channels`, `payroll.payout_ceiling_blocks` and `system_setting` changes are approval-gated for every caller including the Owner, and an Owner must be on one side of the pair (the Owner approves, or the Owner requested it and a second approver decides). Thresholds are capped at BDT 500,000, tolerances at 20 % (fees 5 %). Every module setting must be classified as financial or immediate (a test fails for unclassified keys). Owner-only *increases* of thresholds were deliberately not added (an Owner-pair rule is enough).
- **Consequence:** a one-person Owner setup cannot change these values until a second approver exists; operators must keep `fx_rate_max_age_days` rates current or foreign-currency documents stop (`0` disables the check).

## ADR-022: Step-Up Re-Authentication Window (2026-12-05, round 2)
- **Decision:** Privileged admin operations (password/MFA reset, deactivate, access matrix, throttle clear) and decisions on payroll/bank/setting approvals require a password (+TOTP) proof younger than `STEP_UP_MAX_AGE_MINUTES` (15) recorded in the session, obtained through `POST /api/auth/reauth`, rather than asking for the password on every request. After an admin MFA reset the user needs a one-time 24 h `enrolment_code` plus the current password to enrol.
- **Consequence:** sessions created before the deploy re-authenticate once; the window is time-based, not per action (documented residual R2-AUTH-1).

## ADR-023: Fingerprinted Approvals with Lifecycle and Conflict Semantics (2026-12-05, round 2)
- **Decision:** `approvals` gain `cancelled`/`expired` statuses, a `request_fingerprint` (so several sibling requests such as FX-override payments on one invoice can be pending together, pinned to the reviewed balance) and a keyed `payload_digest` for dedupe. A different pending request from another user for the same entity/action returns 409 instead of superseding it; only the creator supersedes. Decisions need `<entity module>.approve` (or Owner) rather than `admin.approve`; unknown entity types fall back to the `admin` module and a test requires every `create_approval_request` entity type to be mapped (`device_user_map` is `attendance`).
- **Consequence:** clients must handle 409 with `pending_approval_id`; Accounts can no longer decide `clients`-module approvals.

## ADR-024: SECURITY DEFINER Functions for Numbering and FX Corrections (2026-12-05, round 2)
- **Decision:** `sz_next_document_number(key)` and `sz_fx_correct_rate(...)` (owned by the migration role) are the only way the runtime role advances a gapless counter or corrects a historical rate; the runtime role loses `UPDATE` on `document_counters` and `fx_rates`.
- **Consequence:** after migration `031` re-run `db-roles`; the app works before and after (it only calls the functions). Table owners can still set the correction GUC (documented residual R2-FIN-1).

## ADR-025: Per-Device Badge Namespaces (2026-12-05, round 2)
- **Decision:** Badge ids resolve per device (`device_user_map`); existing devices keep their legacy global badges as explicit rows and are then flagged `legacy_badge_fallback = FALSE`, so a second K40 no longer inherits `employees.device_user_id`. Unmapped badges queue for human mapping.
- **Consequence:** terminals added after the upgrade need their badges mapped per device; direct inserts keep the column default TRUE (a legacy fallback) unless created through the API.

## ADR-026: Worker Watchdog and Shared Failure Throttles (2026-12-05, round 2)
- **Decision:** A worker step that exceeds `WORKER_STEP_HARD_TIMEOUT_SECONDS` (900) terminates the process with exit code 70 so Docker restarts it; the healthcheck also fails after `WORKER_STEP_MAX_FAILING_SECONDS` (1800). Device-token and feed-token failure throttles use `rate_limit_events` (`thr:` prefix, shared by all workers, IPv6 per /64) with in-process fallback. Calendar RRULE expansion uses a bounded in-house expander instead of adding `python-dateutil`. Retention uses one window per table; `dead_letter` events are never auto-purged.
- **Consequence:** a hung-but-running worker needs an autoheal sidecar (Docker restarts only exited containers).

## ADR-027: Delegated Event Handlers and `script-src-attr 'none'` (2026-12-05, round 2)
- **Decision:** All inline `on*=` attributes were replaced by `data-click`/`data-change`/`data-input`/`data-submit`/`data-modal-open|close` handled by `static/js/csp-actions.js`; the CSP sends `script-src-attr 'none'` on every page and `img-src 'self' data:` except on `/site` and public-host pages.
- **Consequence:** new templates must not use inline handlers (call global functions through `data-click="fn(args)"`); the Caddy fallback CSP is `script-src 'self'; script-src-attr 'none'`. Inline *styles* remain allowed (residual R-WEB-1).

## ADR-028: Owner Credentials Out of the Runtime Containers and CI Coverage of the DML Role (2026-12-05, round 2)
- **Decision:** `app`/`worker` keep `env_file: .env` but blank `POSTGRES_USER`/`POSTGRES_PASSWORD` (and pin the development-only flags to `0`); preflight rejects dev flags, unsafe identifiers, wrong host lists and non-https URLs. `scripts/setup_dml_role.sql` derives its REVOKE list from the catalog (`trg_<table>_no_delete` triggers) plus an explicit list. CI has a `dml-role-suite` job that runs the whole suite with the app connected as the runtime role (`TEST_RUNTIME_DB_ROLE=1`), and the role test cannot skip in CI. Migration `025` was hardened before its first release (data-dependent abort guarded, `pg_temp` helper, audited auto-rejects); `migrate.py` keeps a `SUPERSEDED_CHECKSUMS` allowance for databases that applied the earlier text, and migration `034` drops the legacy helper. Bandit B608/B104/B704 sites carry justified `# nosec` comments so the baseline stays empty.
- **Consequence:** never remove the blanking; a new guarded table is covered automatically; a new `# nosec` needs a reason in review.

## ADR-029: Fail-Closed Backups and Root-Owned Deploy Checkout (2026-12-05, round 2)
- **Decision:** `backup.sh` aborts unless an age recipient or GPG passphrase is configured and the binary exists (plaintext only with `BACKUP_ALLOW_PLAINTEXT=1`, ignored in production, never uploaded), and requires `COMPOSE_FILE`. The `sz-deploy` wrapper requires a root-owned checkout, validates an optional ref, and derives `RELEASE` from the checked-out commit. The restore drill accepts a backup that predates the latest release when its manifest explains the lower migration count.
- **Consequence:** cron must set `COMPOSE_FILE` and the host backup file must hold an encryption key; the deploy user cannot edit the checkout.

## ADR-030: Ledger Posting Policy for Deductions and Assets (2026-12-05, round 2)
- **Decision:** Payroll deductions credit 5000 (payroll cost reduction) unless they are advance/loan recoveries (credit 1300); missing 2100/2200 accounts stop the run (409) instead of falling back. Asset purchases and maintenance stay memo-only unless the caller passes `post_to_ledger` (up to the expense threshold; larger amounts go through a vendor PO). Payroll for the current month needs `allow_open_month=true`.
- **Consequence:** a staff-advance recording flow is still missing (residual R2-FIN-1).

## ADR-031: Agent-Proposed Content Stays Pending; Marketing Consent Gate (2026-12-05, round 2)
- **Decision:** MCP-proposed client style-memory rules are `pending` until a human approves them; website-contact leads are `email_unverified` and excluded from campaigns/sequences until consent is confirmed; only `crm.approve` holders send live campaigns and only `website.approve` holders publish the site; e-sign links are e-mailed to the recipient and not returned to BD users.
- **Consequence:** owners must review pending style memory and unverified leads; give `crm.approve`/`website.approve` only to people allowed to mail the pipeline or publish.

## ADR-032: Runtime Role Cannot Lock `fx_rates`, and the Privileged Functions Are Not Public (2026-12-05, round 3)
- **Decision:** `SELECT … FOR UPDATE` on `fx_rates` requires `UPDATE`, which `APP_DB_USER` does not have, so FX-rate saves were failing in production. The route serializes a currency and date with `pg_advisory_xact_lock` and reads the row with a plain `SELECT`. Corrections stay on `sz_fx_correct_rate`. `EXECUTE` on `sz_next_document_number(text)` and `sz_fx_correct_rate(text, date, numeric, integer)` is revoked from `PUBLIC` and granted only to the runtime role. The functions reject an unexpected counter key, a non-positive FX rate, and an unknown currency; `p_by` is stored only when it is a real `users.id` and is not an authorization check. An empty `schema_migrations.checksum` is a mismatch unless `MIGRATE_ALLOW_CHECKSUM_DRIFT=1`. A superseded 025 digest is accepted but not rewritten; migration `039` backfills the audit and notification rows the earlier file did not write. Plaintext backups are refused when the compose filename contains `prod` or `BACKUP_ENV=production`, not when `FLASK_ENV` in the application `.env` says so. `restore_test.sh` requires `COMPOSE_FILE` before any `psql`.
- **Consequence:** re-run `db-roles` after `039` before starting `app`. Direct SQL that called `sz_next_document_number` with a key other than `invoice`, `journal_entry`, `credit_note`, `purchase_order` or `support_ticket` now errors. Set `BACKUP_ENV=production` on the backup host if the compose file is not named with `prod`.

