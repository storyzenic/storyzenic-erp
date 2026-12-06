# StoryZenic Digital ERP — Progress Tracker

> **Current state (security and quality remediation, 2026-12-05):** the phase logs below are historical; test counts quoted in them (27/33/37/44/48/68) are superseded:
> run `pytest -q` (CI prints the authoritative summary and coverage). 212 audit findings were addressed across five areas (165 fixed, 47 mitigated with documented residual risk);
> see [docs/CHANGELOG.md](docs/CHANGELOG.md), [docs/security/SECURITY_MODEL.md](docs/security/SECURITY_MODEL.md), [docs/MIGRATION_GUIDE.md](docs/MIGRATION_GUIDE.md) and
> [docs/OPERATIONS_MANUAL_STEPS.md](docs/OPERATIONS_MANUAL_STEPS.md). The "Security & Quality Remediation" entry at the end of this file lists the migrations, tests and decisions.

**Last Updated:** 2026-12-05 (round-2 remediation consolidated)
**Current Stage:** Post-audit remediation rounds 1 and 2 merged (areas A-E, migrations `024`-`034`); pending manual operations steps (secret rotation, DB role rollout, re-authorisations, VPS/K40/GitHub settings)

> **Historical log:** the checklist below records what was true when each stage shipped. Several facts there are superseded and kept only as history: the dev compose has no `caddy` service any more (production lives in `docker-compose.prod.yml`), `markdown`/`bleach` are pinned to 3.11.4/6.4.0 in `requirements.txt`, test counts (27/33/37/44/48/68/118) are snapshots, and the readiness score of 94/100 is from the 2026-12 re-audit before the two remediation rounds.

## Stage Checklist
- [x] **Step 0: Environment & Reference Bootstrap**
  - Extracted `loftique-frontend-demo.zip` into `.vendor/loftique-demo`
  - Cloned `anthropics/claude-plugins-official` and `Trac-Systems/intercom` into `.vendor/`
  - Verified WSL2 Docker Engine 29.1.3 & Docker Compose 2.40.3 operational
- [x] **Stage 1: Foundation, Database, Auth, RBAC & StoryZenic Shell**
  - `docker-compose.yml` (`app`, `postgres`, `worker`, `caddy` prod profile), `Dockerfile`, `.env.example`, `Caddyfile`
  - Full 9-group SQL schema migrations (`001`–`004`) + `migrate.py`
  - Auth (`scrypt`, rate limiting, `HttpOnly`/`SameSite=Lax` cookies, CSRF), DB-driven `access_rules` RBAC
  - Immutable `audit_log` (with PostgreSQL `BEFORE UPDATE OR DELETE` trigger) + Dual-Control `approvals` (`creator_id <> approver_id`)
  - Rebranded StoryZenic Digital dark-mode shell with Yellow accents + `seed.py` + EN/BN SOP-01
- [x] **Stage 2: CRM, Clients, Contracts, Production Pipeline & Team Capacity**
  - CRM Leads, Framer HMAC webhook, Proposal builder, 1-click conversion → Client + Contract v1 + Project + Deposit Invoice + BD Commission
  - Versioned contracts (`contract_versions`) + Dual-Control retainer credit adjustments
  - 7-stage Kanban (`footage_received` → `final_delivery`), links-only asset history, revision overage PM approval guard, 80%/100% SLA worker alerts
  - 4-week editor capacity heatmap & smart assignment suggestions + EN/BN SOP-02
- [x] **Stage 3: Multi-Currency Accounting, Payroll Engine, ZKTeco K40 Attendance & Assets**
  - Agency Chart of Accounts, multi-currency invoices, Wise/Payoneer/Bank settlements with automatic FX Gain/Loss (`4200`/`5300`), Dual-Control Void + reversing journals, Trial Balance (`diff == 0.00`), Account Ledger, Expenses, Project Profitability, Subscriptions Register with Loftique SaaS icons & 14-day alerts
  - Effective-dated Pay Profiles, Bonuses/Deductions, Project Payout Budget Ceiling red flag, Monthly Payroll Run + immutable Payslips
  - ZKTeco K40 `pyzk` pull module + standalone LAN Sync Agent (`sync_agent/agent.py`) with offline queue + mock generator + `/api/v1/attendance/push` + midnight-crossing shift engine
  - Hardware & Software License Assets + EN/BN SOP-03
- [x] **Stage 4: White-Labeled Client Portal, Executive BI, QA & VPS Runbook**
  - White-labeled Client Portal (`/portal`) hiding internal editor names by default
  - Executive BI (`/bi`) with Chart.js revenue & AR aging charts, MRR, TAT, on-time delivery %, attendance %, pay % of revenue
  - `DEPLOY_VPS.md`, `scripts/vps_hardening.sh`, `scripts/backup.sh`, `scripts/restore_test.sh`, EN/BN SOP-04, `README.md`
  - Full `pytest` suite (`27 passed`) + live DB backup/restore drill
- [x] **Studio-Grade UI/UX Overhaul (`story-zenic-website-v2-main` Alignment)**
  - Extracted `story-zenic-website-v2-main.zip` into `.vendor/storyzenic-web-v2/` and copied `static/brand/*.svg` + `static/img/marks/*.svg`
  - Upgraded `brand.css`, `brand.js`, and `base.html`: exact `#030406` / `#090b0f` / `#FFF33E` tokens (`#8f7200` light contrast), `Inter` + `Space Grotesk` + `tabular-nums`, `localStorage('sz-theme')` dark/light toggle, lockup switcher, `Ctrl+K` quick-jump command modal, slide-in toast stack, and dark-mode `.sz-mark` icon contrast filter
  - Upgraded all templates: ambient login & portal glow, Production 7-stage Kanban with SLA progress bars + link attachment modal, theme-synced Chart.js (`260px` responsive containers) on `/bi`, `StudioMetricsBand` KPI cards, and SVG marks across Production, CRM, Capacity, Subscriptions, and Admin AI adapters
- [x] **Phase A: Deep Gap Analysis & Architecture Plan**
  - Inspected `storyzenic-erp` (`001`–`004` + blueprints/adapters) and `story-zenic-website-v2-main` (`project.ts`, `siteSettings.ts`, `studio-showcase-data.ts`, `api/contact`, `api/indexnow`)
  - Documented Frappe/Odoo modules, encrypted Integration Hub, MCP Server (`/api/v1/mcp`), and Website Studio CMS in `docs/EXPANSION_ANALYSIS.md`
- [x] **Phase B: Frappe & Odoo Enterprise Modules (`005`+ & `007`)**
  - Universal `chatter_messages` + `scheduled_activities` with `@mentions`, Activity Scheduler, and `window.szOpenChatter(...)` modal across Leads, Contracts, Deliverables, Invoices, Support Tickets
  - No-Code Workflow `automation_rules` + `automation_runs` (`lead.created`, `deliverable.stage_changed`, `attendance.late`, `invoice.overdue`) with JSON predicates, idempotency, and 3-attempt `dead_letter` retry queue in `worker.py`
  - Branded HTML-to-PDF Print Views (`/print/...`) and `fpdf2` binary `%PDF` downloads (`/pdf/...`) for Proposals, Invoices, and Payslips
  - Auditable Tokenized Web E-Sign (`/sign/<token>`), Client Helpdesk Tickets (`/helpdesk` + `/portal`), EN/BN Wiki (`/wiki`), Leave & Holiday Calendar + Dual-Control Shift Swaps (`/leave-calendar`), and Vendors & Purchase Orders (`/vendors` posting to `5400`/`2010` AP + void reversals)
- [x] **Phase C: External Integrations Hub, Plugins & MCP Server**
  - Encrypted Credential Vault (`app/crypto_vault.py` Fernet AES-128 + HMAC) in `/integrations` covering Slack, Telegram (`telegram_user_links`), Discord, Gmail, Custom SMTP/IMAP + SPF/DKIM/DMARC DNS checker, Google Drive, HubSpot, Framer replay, Vercel, IndexNow, Sanity, and AI Gateway
  - Allowlisted Sandboxed Micro-Plugin Registry (`/integrations/plugins`, rejecting unapproved handlers)
  - JSON-RPC 2.0 MCP Server (`/api/v1/mcp`) with Bearer tokens, RBAC permission checks, and `audit_log` tracking
- [x] **Phase D: Main Public Website Studio CMS (`/website` + Public API)**
  - CMS CRUD for Site Settings, Portfolio Projects, Creator Roster, Services, Testimonials, and Contact Submissions Inbox with 1-click "Convert to CRM Lead"
  - Seeded real `story-zenic-website-v2-main` data (`STUDIO_METRICS`, `REAL_YOUTUBE_PROJECTS`, `CREATOR_ROSTER`, `AUDIENCE_SEGMENTS`)
  - Headless CORS Public JSON API (`/api/public/v1/website/*`) + Vercel Deploy Hook / IndexNow Ping / Sanity Sync bridges + Live Preview modal
- [x] **Phase E: Always-Live Localhost & Full E2E QA/QC Gate**
  - Added `scripts/keep_erp_live.ps1` + README always-live docs + EN/BN `05-integrations-website-studio.md` SOPs
  - Verified full `pytest` suite (`33 passed`), Playwright E2E across all 21 ERP routes + `/portal`, Dark/Light theme switching, zero console/page/HTTP errors, and documented in `QA_QC_REPORT.md`
- [x] **Phase 1: Unslop Audit (`erkamyaman/unslop-anything`)**
  - Cloned `erkamyaman/unslop-anything` into `.vendor/unslop-anything/` and scanned templates/CSS/JS via `detect.js`
  - Fixed `:focus-visible` keyboard outlines, `aria-label` hydration across inputs, removed `hover-scale` transforms, added `@media (prefers-reduced-motion: reduce)`, refined tracked-caps labels & login task heading, created `.unslop-anything/chart.md` & `docs/UNSLOP_AUDIT.md`
- [x] **Phase 2: Executive Command Center (`/`)**
  - Role-scoped real-time MRR (BDT/USD), deliverables, SLA risk, editor utilization %, today's attendance, overdue AR, pending approvals, integration health, scheduled activities, and chatter feed in `app/blueprints/core.py` & `templates/dashboard.html`
  - Per-user customizable layout (`user_dashboard_layouts`) + upgraded `Ctrl+K` Command Palette with live record search (`/api/command/search`)
- [x] **Phase 3: Zero-Hardcode Module Settings Engine (`008`)**
  - Added `module_settings`, `custom_field_definitions`, `custom_field_values` (`app/settings_engine.py`, `app/blueprints/settings_api.py`) + reusable `window.szOpenModuleSettings` drawer across modules
  - Refactored `worker.py`, `production.py`, `payroll.py`, `accounting.py`, `attendance.py`, and `enterprise.py` to read operational policies dynamically
- [x] **Phase 4: Live Visual Website Studio Canvas (`/website/editor`) & Same-Server Hosting (`/site` + `storyzenic.com`)**
  - Dual-host isolation in `app/__init__.py` + `Caddyfile`; live public site `/site` (`templates/public_site.html`) using local creator/brand assets & inline CRM contact form
  - Split-screen WYSIWYG builder (`/website/editor`) with Desktop/Tablet/Mobile toggles, drag-and-drop section reordering, live style & animation studio controls, Draft/Publish, and `website_revisions` 1-click Rollback
- [x] **Phase 5: 44-Provider Integration Library & Live OAuth2 Gateway**
  - Expanded `PROVIDER_CATALOG` to 44 categorized & searchable providers (`migrations/010_provider_categories.sql`)
  - Implemented PKCE + CSRF `state` OAuth2 start/consent-gateway/callback flow (`/integrations/oauth/<provider>/start`, `/gateway/<provider>`, `/callback`), Fernet token encryption, and `worker.py` token auto-refresh
- [x] **Phase 6: Rebuild, Expand Pytest + Playwright QC & Keep `localhost:5050` Live**
  - Applied migrations `008`–`010` + idempotent `seed.py` (44 integration providers & zero-hardcode defaults)
  - Verified full `pytest -v` suite (`37 passed`), Playwright live browser QC across `/`, `/website/editor`, `/site`, `/integrations` (including Live OAuth Gateway), and Module Settings drawers
  - Updated EN/BN SOP-06 and `QA_QC_REPORT.md`; `scripts/keep_erp_live.ps1` keeping `http://localhost:5050` & `http://localhost:5050/site` continuously live
- [x] **Industry Benchmark, UI Polish, Deep BI, & Agentic Studio Bridge (`011`–`012`)**
  - **Phase 0:** Documented cross-research synthesis (`RecReview`, `Scoro/COR/Productive`, `farmerswife/Cirkus`, `cgwire/Kitsu`, `Frame.io/Slack/Drive/Grok MCP`) in `docs/INDUSTRY_BENCHMARK_ARCHITECTURE.md`
  - **Phase 1:** Added `5px` custom dark/light scrollbars, 36px SVG icon badges + live module counts on `/`, and server-side sanitized Markdown SOP Viewer (`markdown==3.7` + `bleach==6.2.0` in `app/markdown_utils.py`) with auto-TOC, copy-code headers, EN/BN switcher, side-by-side comparison, Print CSS, and Live Preview in `/wiki`
  - **Phase 2 (`011_industry_erp_features.sql`):** Implemented RecReview Client-Wait SLA Pause Engine (`sla_paused_at` / `sla_paused_seconds`) in `production.py` & `worker.py`, Scoro Sold-vs-Consumed Burn Rate % & >85% Over-Servicing Alerts, farmerswife Workstation/Gear Bookings with `409` overlap conflict rejection + Resource Timeline in `/assets`, and Kitsu Timecode Video Review (`review_comments`) + Convert Unresolved to Revision Round in `/production` & `/portal`
  - **Phase 3 (`app/analytics_service.py`):** Expanded `/bi`, `/bi/api/summary`, and `/bi/export.csv` with Date Range (`7d/30d/90d/YTD/All`), Currency (`BDT/USD`), Client Profitability & Effective Hourly Rate Matrix, 90-Day Bookings-vs-Earned-vs-Cash Forecast, AR Aging, FX Gain/Loss trend, Retainer Burn Health, Editor Efficiency Leaderboard (Internal TAT excluding client wait), Stage Bottlenecks, CRM Source ROI, and Punctuality/OT
  - **Phase 4 (`012_agentic_workflow_bridge.sql`):** Built Client Style Memory Bank (`/clients`), Frame.io Review Webhook (`/api/v1/webhooks/review` with idempotency), Slack Interactive Actions (`/api/v1/webhooks/slack/actions`), and expanded `app/mcp_server.py` to 13 RBAC-scoped tools (`attach_deliverable_link`, `get_client_style_memory`, `append_client_style_memory`, `get_editor_availability`, `advance_deliverable_stage`, `log_review_comment`, `get_analytics_summary`)
  - **Phase 5:** Applied `011`–`012`, updated `seed.py`, published EN/BN SOP-07, passed full `pytest -v` (**44 passed**), and verified live Playwright renders across Dark & Light themes (`0` console/page/HTTP errors)
- [x] **Navigation Shell Overhaul, Unified Settings Hub, Deep Sub-Modules & Master Calendar (`013`)**
  - **Phase 1:** Replaced redundant `Ctrl+K` inputs with single topbar search pill, dynamic breadcrumbs, live Asia/Dhaka `BST` clock, `+ New` quick create dropdown, enriched Notification Bell popover (pending approvals + SLA alerts + mentions), Account dropdown, 5 collapsible accordion sidebar groups, pinned bottom `Settings Hub`, and balanced 5-col KPI row (`.sz-grid-5`)
  - **Phase 2:** Built role-protected Unified Settings Hub (`/settings` via `app/blueprints/settings_hub.py` + `templates/settings.html`) covering Organization/Branding, all 10 `module_settings` policies, Custom Fields Studio (including `contract`), Security/Audit posture, and `/settings/export.json` backup snapshot
  - **Phase 3:** Upgraded functional sub-module tabs across CRM (+ Bulk Assign), Clients (Retainer Burn & Chatter Comms), Production (Filtered List, Review Studio Queue, SLA Monitor, Templates), Accounting (Overview & Cashflow), Payroll, Attendance, Assets, Helpdesk, and Wiki
  - **Phase 4 (`013_master_calendar.sql`):** Built Unified Master Studio Calendar (`/calendar`, Month/Week/Day/Agenda grids, custom events + deliverable SLAs + CRM activities + gear bookings + leaves/Fridays + role-scoped finance due dates, `/calendar/export.ics`, tokenized `.ics` feed, and 2 MCP calendar tools)
  - **Phase 5:** Applied `013`, updated `seed.py`, published EN/BN SOP-08, passed **48/48** pytest cases, fixed light-mode `.br-btn` contrast & `.br-nav-item` button styling, and kept `http://localhost:5050` & `/site` live


- [x] **Industrial-Grade Hardening (v1.0.0 — P0 + P1 + P2 Remediation & Re-Audit)**
  - **Sprint 1 (12 P0 Blockers):** `worker.py` app context + heartbeat/healthcheck; fail-closed HMAC webhooks + 300s replay + `slack_user_links`; MCP/Telegram escalation closed; zero inline-`onclick` XSS across 12 templates; `docker-compose.prod.yml` + `.dockerignore` + `Dockerfile` non-root `appuser` + `MultiFernet` vault + fail-fast prod boot; `ProxyFix` + PostgreSQL `login_attempts` + uniform errors + open-redirect guard; `FOR UPDATE` row locking + overpayment guard + `btree_gist` `EXCLUDE` on `asset_bookings`; payslip `snapshot_json["lines"]`; Custom Fields end-to-end across all 7 entities; encrypted daily Google Drive `backup.sh` + strict `restore_test.sh`.
  - **Sprint 2 (21 P1 Defects):** Migration `014` auto-indexes all FKs + hot composites + `ON DELETE RESTRICT` + immutability triggers (`journal_lines`, `payslips`); Accounting/Payroll TDS `2200` + Open AR partial settlement fix + Dual-Control payroll approval/disbursement + CRM `post_balanced_journal()`; RBAC/IDOR closures across Production, MCP, Calendar, Chatter, Plugins, Attendance, Helpdesk & Portal; `db.py` fork-safety/timeouts + `flask.g` RBAC cache + JSON/HTML error handlers; `/site` trailing-dot host isolation, strict CORS, honeypot/rate-limit, SEO (`/robots.txt`, `/sitemap.xml`, `/llms.txt`, canonical/OG/JSON-LD); Mobile `390×844` zero-overflow & Light Mode WCAG `>=4.5:1` contrast + 96% unslop reduction; K40 chunking/watermark + Noto Sans Bengali PDF fonts + OAuth2/6 email adapters + VPS/Caddy/CI.
  - **Sprint 3 (P2 Completeness):** Migration `015` Fiscal Period Lock (BD FY), Credit Notes, Bank/PRC/C-Form reconciliation, BD VAT/AIT fields, `session_version` instant revocation + offboarding token revocation, `bleach` tightening, 60s `/site` cache & immutable `/static/*` caching.
  - **Verification Gate:** `68/68` Pytest PASSED; live worker healthy (`0 RuntimeError`s); Playwright 4-viewport × Dark/Light sweep (`0` console/page/HTTP/overflow errors); DR backup/restore PASS (`tb_diff = 0.00`); 35-worker load test `0` errors; Readiness Score **`94 / 100`** (`docs/audit/REAUDIT_VERIFICATION_REPORT.md`).

- [x] **Security & Quality Remediation (2026-12-05, audit areas A-E, migrations `024`-`029`)**
  - **A (auth, `024_a_auth_hardening.sql`):** server-side session registry (`auth_sessions`, 12 h absolute / 60 min idle, revocation), mandatory TOTP for Owner/Accounts/PM with recovery codes, throttling before password hashing plus trusted-device cookie, per-request CSP nonce, fail-closed start-up and placeholder rejection, vault KDF v2 with HKDF purpose keys, typed system/module settings with two-person approval for financial keys, approval payload masking and encryption, row scoping for dashboard/calendar/custom fields. ADR-011 to ADR-015.
  - **B (accounting, `025_b_accounting_integrity.sql`):** gapless `document_counters`, append-only FX rates with approved corrections, per-line FX consistency and single-currency balance trigger, credit-note/expense/payroll-void/contract/PO dual-control flows, payroll all-or-nothing with attendance lock, TDS handling and remittance, BI definitions net of VAT, DB triggers for immutability and closed periods, encrypted licence keys. ADR-015, ADR-016.
  - **C (attendance/calendar, `026_c_attendance_calendar.sql`):** validated K40 targets and no shell execution, encrypted comm keys and feed URLs, per-device watermarks and uncorrected-time dedupe key, `device_user_map` with approval-gated remap, push/webhook hardening, business-timezone shift engine, manager-only calendar management with encrypted feeds, expiring ICS tokens, OAuth refresh backoff, hardened sync agent and Windows installer. ADR-019.
  - **D (CRM/MCP, `027_d_crm_mcp.sql`):** validators and DB CHECKs for leads/proposals, draft-invoice conversion by BD, MCP token expiry/scopes/rate limits/password step-up, untrusted-text wrapping, campaign claim/batching/suppression list, DB-backed rate limiter, integration config whitelists and live-mode step-up, webhook secret hygiene, allow-listed asset-link hosts. ADR-018, ADR-020.
  - **E (infra, `028_db_integrity_hardening.sql`, `029_indexes_and_bootstrap_cleanup.sql`):** least-privilege runtime DB role with one-shot `migrate`/`db-roles` (ADR-007, ADR-017), DELETE/TRUNCATE guards, strict migration checksums, hash-locked dependencies, hardened compose/Dockerfile/Caddy, gated CI with Dependabot, rebuilt backup/restore/VPS-hardening scripts, central JSON logging, retention purges, test-database safety guards. ADR-008 to ADR-010.
  - **Tests:** `tests/test_remediation_a.py` to `tests/test_remediation_e.py` plus edited legacy tests where the old assertion encoded the vulnerable behaviour (listed in the per-area notes); the full suite passes against PostgreSQL 16 (run `pytest -q`).
  - **Docs added:** `docs/CHANGELOG.md`, `docs/MIGRATION_GUIDE.md`, `docs/OPERATIONS_MANUAL_STEPS.md`, `docs/security/SECURITY_MODEL.md`, `docs/security/SQL_REVIEW.md` (all 35 `S608` sites reviewed, none unsafe); README and `.env.example` refreshed.
  - **Open items (round 1):** (bandit baseline regenerated in round 2) rotate secrets, enter real FX rates, enable GitHub settings, K40 VLAN/comm key (all in `docs/OPERATIONS_MANUAL_STEPS.md`); residual risks in `docs/security/SECURITY_MODEL.md` section 14.

- [x] **Security & Quality Remediation, round 2 (2026-12-05, areas A2-E2, migrations `030`-`034`)**
  - A fresh audit of the remediated code produced 141 findings (A 24, B 37, C 38, D 22, E 20): 112 fixed, 28 mitigated, 1 `wont-fix` (plaintext K40 protocol). Per-finding tables: `/tmp/audit/status2_*.md`; summary and breaking changes: `docs/CHANGELOG.md`, `docs/MIGRATION_GUIDE.md` section 5.7; residual risks: `docs/security/SECURITY_MODEL.md` sections 14 and 16.
  - **A2 (`030_a2_auth_round2.sql`):** step-up re-authentication, one-time MFA enrolment code, Owner-pair rule for control settings, per-module approval decisions, `script-src-attr 'none'` with delegated handlers, vault salt and `scripts/reencrypt_vault.py`, key-entropy and https start-up checks. **B2 (`031_b2_accounting_round2.sql`):** FX staleness and first-rate/reference approvals, `sz_*` SECURITY DEFINER functions, fingerprinted/cancellable approvals, TDS remittance register, subscriptions register, payroll open-month flag. **C2 (`032_c2_attendance_calendar_round2.sql`):** per-device badge namespaces, `ZK_ALLOWED_PORTS` and resolve-and-pin, ingest age limits and recompute queue, shared failure throttles, calendar visibility and token binding, worker watchdog, hardened Windows installer. **D2 (`033_d2_crm_mcp_round2.sql`):** campaign approval and creator scoping, marketing consent gate, e-sign link delivery, `website.approve`, MCP untrusted wrapping/pending style memory/idempotent writes, Slack workspace binding.
  - **E2 (`034_e2_infra_cleanup.sql`, hardening of `025`):** owner credentials blanked in `app`/`worker`; bandit annotations and empty baseline; fail-closed encrypted backups; `dml-role-suite` CI job; preflight host/URL/flag checks; catalog-driven REVOKE list; self-contained test image; Dependabot scope, `sync_agent/requirements.lock`, `ci/tools/Dockerfile`; `sz-deploy` ownership model; rate-limit override and pinned Caddy build; docs consolidated (this pass also fixed the stale notes: Owner cannot change financial settings directly, empty `REQUIRE_MFA_DESIGNATIONS` disables MFA, `ALLOWED_APP_HOSTS` defaults to the `APP_BASE_URL` host and is validated by preflight, `device_user_map` mapped to `attendance`, one retention window per table).
  - **Tests:** `tests/test_remediation2_{a,b,c,d,e}.py` plus edited legacy tests where the old assertion encoded the vulnerable behaviour (listed in the per-area notes); run `pytest -q`.
  - **Decisions:** ADR-021 to ADR-031 in `DECISIONS.md`.
  - **Open items:** manual steps in `docs/OPERATIONS_MANUAL_STEPS.md` Phase 2b (re-authorise Outlook/Google, re-run the agent installer, set `ACME_EMAIL`/`BACKUP_AGE_RECIPIENT`/`SLACK_TEAM_ID`, record FX rates, review consent and style-memory queues, optional vault re-encryption).

- [x] **Security & Quality Remediation, round 3 area E (2026-12-05, migration `039`)**
  - FX-rate saves no longer take `FOR UPDATE` on `fx_rates` (advisory lock + plain `SELECT`). `sz_next_document_number` / `sz_fx_correct_rate` are not executable by `PUBLIC`; inputs are checked; migration `039` backfills the 025 audit/notification delta and does not rewrite a superseded checksum. Empty migration checksums fail closed. Plaintext backups follow `BACKUP_ENV` and the compose filename, not `FLASK_ENV` in `.env`. `restore_test.sh` requires `COMPOSE_FILE`. `sz-deploy` resolves branch names to `origin/<name>` and refuses a group-writable checkout. `sync_agent/requirements.lock` pins `future` and CI installs it with `--require-hashes`. `ZKTECO_PULSE_ALLOW_HTTP_KEY` is pinned to `0` and rejected by preflight. The Docker `test` target includes the files the suite reads and CI runs `pytest -q` in it. Coverage is branch coverage of the repo tree (including `scripts/` and `gunicorn.conf.py`). `TEST_SHUFFLE_SEED` stays opt-in: seed `3` is not order-independent. ADR-032.

