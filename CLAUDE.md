# StoryZenic Digital ERP

## Project Identity
- **Product Name:** StoryZenic Digital (never "StoryZenic OS")
- **Stack:** Python Flask, plain SQL via `psycopg` (no ORM), PostgreSQL 16, Jinja2 + Vanilla JS, Docker Compose (`app`, `postgres`, `worker`), Caddy
- **Timezone:** Store all timestamps in **UTC**; render in **`Asia/Dhaka`** (default shift 10:00–19:00, weekly holiday Friday, configurable in settings)
- **Domains:** Driven strictly by environment variables (`APP_BASE_URL`, `PUBLIC_SITE_URL`, `ALLOWED_ORIGINS`) — zero hardcoded domains in infrastructure (a few fallbacks in app code, migration 006 and demo seed data are documented in `docs/security/SECURITY_MODEL.md` R-DATA-1)

## Architecture & Directory Map
- `app/` — Flask application package (`__init__.py`, `db.py`, `auth.py`, `rbac.py`, `audit.py`, `approvals.py`, `utils.py`, `adapters/`, `blueprints/`)
- `migrations/` — Numbered plain SQL migrations (`001_access_and_people.sql`, etc.) run by `migrate.py`
- `templates/` — Jinja2 templates sharing `base.html` StoryZenic shell (dark-mode first with yellow `#eab308` accent, light mode toggle)
- `static/` — `brand.css`, `brand.js`, `accounting.css`, `chart.umd.min.js`, `img/subs/` (reused from Loftique demo)
- `worker.py` — Background loop for SLA alerts (80%/100%), retainer drafts, subscription renewal alerts, and local K40 sync
- `sync_agent/` — Standalone LAN sync agent (`agent.py`) + shared `zk_pull.py` module + `mock_k40.py`
- `scripts/` — `backup.sh`, `restore_test.sh`, `vps_hardening.sh`, `create_admin.py`, `setup_dml_role.sql`, `preflight_env.py`, `worker_healthcheck.py`, `check_points_schemes.py`, `keep_erp_live.ps1`
- `docs/sop/en/` & `docs/sop/bn/` — Dual-language 10-point SOPs
- `tests/` — Pytest unit, integration, financial invariant, and E2E suites

## Non-Negotiable Engineering Rules
1. **Links Only:** Never accept video file uploads; deliverables store metadata and external URLs only.
2. **Void, Never Delete:** Financial records are never deleted; voiding sets status=`voided`, writes `audit_log`, and posts reversing `journal_entries`.
3. **Dual-Control Approvals:** Sensitive changes (`pay_profile`, `bank_details`, `bonus_deduction`, `punch_correction`, `invoice_void`, `retainer_adjustment`, `revision_overage`, `credit_note` (cash refunds and large AR credits), `fx_rate_change`, `payroll_run_void`, `contract_version` (commercial terms), `system_setting`/`module_settings` (financial keys), `device_user_map` (badge remap), `subscription_change`, `tds_remittance` (above the threshold), `fx_settlement_override` (pinned to the reviewed balance)) and expenses above `expense_approval_threshold_bdt` require a second user: `approvals` rows where `creator_id != approver_id` (also enforced by DB `CHECK`s). Decisions need `<entity module>.approve`. Financial settings return HTTP 202 for every caller including the Owner, and control parameters (thresholds, FX tolerances, payment-channel fees, payout ceiling blocks) need an Owner on one side of the pair. Approvals can be cancelled and expire; a conflicting request from another user answers 409.
4. **Double-Entry Accounting:** Every money movement creates balanced `journal_entries` + `journal_lines` (`SUM(debit) == SUM(credit)`).
5. **External Adapters:** Telegram, Slack, Email, Drive, Framer, and AI providers live behind disabled-by-default adapter interfaces; tests never make real external calls.
6. **Never Delete Financial History:** invoices, payments, journals, payroll, approvals, expenses, purchase orders, credit notes, commissions and `audit_log` are never deleted or truncated (triggers refuse it and the runtime DB role has no `DELETE`); void instead. The production runtime role cannot run DDL either: schema changes go in a new numbered migration.
7. **Security Conventions:** inline `<script>` tags must carry `nonce="{{ csp_nonce }}"` (no `'unsafe-inline'` scripts) and **templates must not use inline `on*=` handlers** (CSP `script-src-attr 'none'`; use `data-click`/`data-change`/`data-input`/`data-submit`/`data-modal-open|close` from `static/js/csp-actions.js`); new module settings must be classified in `IMMEDIATE_MODULE_SETTINGS` or `FINANCIAL_MODULE_SETTINGS`; privileged admin endpoints use `@require_recent_auth`; row-level access for generic entity APIs goes through `app.entity_access.can_access_entity`; every `entity_type` passed to `create_approval_request` must be in `APPROVAL_ENTITY_MODULE`; JSON endpoints read bodies with `app.utils.get_json_object()`; audit entries for changes pass `cur=cur` so they commit with the change; SQL is parameterised (identifiers only from literals or allow-lists, see `docs/security/SQL_REVIEW.md`); outbound HTTP goes through `safe_http_request`; external links go through `is_valid_external_link` and `production.allowed_link_domains`; new state-changing routes need CSRF (or an exempt prefix with its own authentication) and server-side RBAC.

## Key Commands
- Start stack (WSL2 Docker): `docker compose up -d --build`
- Run migrations: `python migrate.py` (or inside container: `docker compose exec app python migrate.py`)
- Seed demo data (local only; needs `SEED_DEMO=1`, refuses production/non-local DB): `SEED_DEMO=1 python seed.py` or `docker compose run --rm app python seed.py`
- Run all tests: `pytest -v` (inside Docker: `docker compose exec -T app pytest -q`; the dev image includes the dev toolchain)
- Lint and static analysis (as CI): `ruff check app worker.py sync_agent scripts tests migrate.py seed.py wsgi.py gunicorn.conf.py` and `bandit -q -r app worker.py sync_agent scripts migrate.py seed.py wsgi.py gunicorn.conf.py -ll --baseline .bandit-baseline.json` (exits 0 with the empty baseline: annotate a reviewed finding with `# nosec B608  # reason`, never regenerate the baseline to hide it)
- Re-list dynamic SQL after touching queries: `ruff check --isolated --select S608 app` and update `docs/security/SQL_REVIEW.md`
- After changing a dependency regenerate `requirements.lock` / `requirements-dev.lock` (see README)

## Documentation Map
`README.md` (setup, production essentials, ops notes), `DEPLOY_VPS.md` (runbook), `docs/MIGRATION_GUIDE.md`, `docs/OPERATIONS_MANUAL_STEPS.md`, `docs/security/SECURITY_MODEL.md`, `docs/security/SQL_REVIEW.md`, `docs/CHANGELOG.md`, `DECISIONS.md`, `PROGRESS.md`, `.env.example` (every env var, keep it complete: `tests/test_remediation_e.py` fails otherwise).
