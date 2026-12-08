# StoryZenic Digital ERP — Full QA / QC Report (Phases 1–6)

> **Historical document:** this report describes the 2026-12-04/05 state (readiness figures such as 94/100, "118 passed, 0 skipped" and the package pins below are historical snapshots, not current facts). Current pins are in `requirements.txt`/the locks, the current suite is whatever `pytest -q` reports, and migrations `024`-`034` plus two remediation rounds are summarised in `docs/CHANGELOG.md`.

> **Superseded counts:** the test totals in this report (48 / 68 / 118) are historical snapshots. The suite is now larger and CI (`.github/workflows/ci.yml`) prints the
> authoritative pytest summary and coverage on every run; migrations `016`-`023`, `028` and `029` exist. Per-suite tables below omit several test files.
> Remediation (2026-12-05, migrations `024`-`029`) is summarised in `docs/CHANGELOG.md`; run `pytest -q` for the current suite size instead of relying on any figure below.

> **Post-Audit Hardening Update (2026-12-05, Migrations `016`–`022`):** Remediated all Critical, High, and PoC findings verified against PostgreSQL 16 (`118 passed, 0 failed, 0 skipped`, `pip-audit` 0 CVEs). Highlights: fail-closed `SECRET_KEY` regardless of `FLASK_ENV`, production core schema bootstrap in migration `022` + `scripts/create_admin.py` (`seed.py` now dev-only via `SEED_DEMO=1`), MFA setup session-hijack guard + step replay protection + verify rate-limiting, K40 UTC watermark conversion fix, DB-enforced issued-invoice JE & closed-period triggers, `TRUNCATE audit_log` prohibition trigger, draft invoice issue flow, cash-refund credit-note cap, payroll rejection propagation & deduction payout block, `Idempotency-Key` deduplication on money endpoints, PO & fiscal-period reopen dual-control, dashboard chatter RBAC filtering, and strict settings write permissions. Known lower-priority architectural backlog (e.g., splitting `enterprise.py`, adding OpenAPI docs, `SKIP LOCKED` worker scaling, and full BD AIT/TDS calculations) remains documented in the audit tracker.

**Date:** 2026-12-04  
**Environment:** Windows + WSL2 Docker Compose (`postgres:16-alpine`, Flask 3.1 / Gunicorn 23, Background `worker.py`)  
**Live ERP URL:** `http://localhost:5050` (`http://127.0.0.1:5050/healthz` → `{"db":true,"status":"ok"}`)  
**Live Public Website URL (Same-Server):** `http://localhost:5050/site` (and `storyzenic.com` via `Caddyfile`)

---

## 1. Automated Pytest Suite Summary

- **Command:** `docker compose exec -T app pytest -v`
- **Outcome:** **48 passed, 0 failed, 0 skipped**

| Test Suite | Tests | Verified Scope |
| :--- | :---: | :--- |
| `tests/test_stage1_foundation.py` | 12 | Healthz, CSRF enforcement, RBAC matrix isolation across all 6 roles, immutable `audit_log` DB trigger, Dual-Control self-approval rejection |
| `tests/test_stage2_production_crm.py` | 3 | CRM lead → proposal → 1-click Client/Contract/Project/Invoice/Commission conversion, 7-stage Kanban & revision overage PM guard, 80%/100% SLA worker alerts |
| `tests/test_stage3_accounting_payroll_k40.py` | 3 | USD invoice FX gain/loss journals & Trial Balance `0.00` balance, Payroll run + immutable payslips + payout ceiling red flag, K40 punch dedup & midnight-crossing shift |
| `tests/test_stage4_portal_bi_e2e.py` | 3 | Client Portal `client_id` isolation & hidden editor names, Executive BI metrics & optional adapters disabled by default, Owner render sweep across all 21 internal routes |
| `tests/test_qa_security_invariants.py` | 7 | Dual-Control invoice void reversal (`diff == 0.00`), Dual-Control retainer credit adjustment, video upload blocking (links-only), Framer HMAC verification & idempotency, BD commission status transition, subscriptions worker + static SVG/PNG asset 200 OK checks, K40 LAN Sync Agent offline queue buffering |
| `tests/test_enterprise_expansion.py` | 6 | Chatter `@mentions` & Activity Scheduler, Automation Rules (`lead.created` + `dead_letter` retries), Branded HTML Print & `%PDF` binaries + Web E-Sign immutability, Helpdesk + Wiki EN/BN SOPs + Leave Calendar / Dual-Control Shift Swaps + Vendors/PO AP Journals (`0.00` TB), Encrypted Integrations Vault + Allowlisted Plugins + MCP JSON-RPC 2.0 RBAC, Website Studio CMS + Public CORS API + Lead Conversion |
| `tests/test_phase2_to_phase5.py` | 4 | Command Center KPIs & per-user layout persistence + `/api/command/search`, Zero-Hardcode `module_settings` & custom fields altering ticket SLA live, Website Visual Canvas Draft/Publish/Rollback & `storyzenic.com` strict host isolation (`404` on `/crm` & `/admin`), 44-Provider Library & Live Browser OAuth2 start/consent/callback/refresh + anti-replay `403` + zero secret leakage |
| `tests/test_industry_erp_and_workflow.py` | 7 | Sanitized `/wiki` Markdown rendering (XSS stripped, TOC, Live Preview), Dashboard SVG icon launcher badges, RecReview Client-Wait SLA pause/resume + due extension, Workstation `409` overlap conflict rejection, Timecode Review (`MM:SS`) pinning + Convert to Revision Round, `/bi` USD range filters + `/bi/export.csv`, Client Style Memory CRUD, Frame.io Review Webhook idempotency, Slack Interactive SLA action, & 13 MCP JSON-RPC 2.0 tools |
| `tests/test_nav_settings_calendar.py` | 4 | Navigation API + balanced `.sz-grid-5`, `/settings` RBAC (`editor` `403`, `owner` `200`) + Org save + Custom Field Studio toggle + JSON snapshot, deep sub-module tabs across 9 modules + CRM bulk assign, Master Calendar CRUD + strict editor finance isolation + `.ics` export & tokenized feed + MCP calendar tools |

---

## 2. Playwright Live Browser & UI/UX QC

Verified live against `http://127.0.0.1:5050` across:
- **`/` (Executive Command Center):** Real-time MRR, Deliverables, SLA Risk, Approvals, Attendance, Integrations, Charts, Activities, Customize Layout modal, and `Ctrl+K` live record search.
- **`/website/editor` & `/site`:** Split-screen WYSIWYG Canvas iframe, Desktop/Tablet/Mobile viewport toggles, Style/Motion sliders, and Live Public StoryZenic Website rendering local creator/brand assets & inline contact form.
- **`/integrations` & Live OAuth2 Gateway:** 44 categorized & searchable providers, live browser consent flow (`/integrations/oauth/<provider>/start` → `/gateway/<provider>` → `/callback`), encrypted token masking, and zero raw tokens in DOM.
- **Module Settings Drawers & Unslop Compliance:** `:focus-visible` keyboard ring, `aria-label` input hydration, `prefers-reduced-motion: reduce`, zero horizontal scroll overflow, zero console/page errors, zero failed asset/network requests.
- **Industry Benchmark Upgrade & Agentic Bridge:** Verified live `/wiki` (`sop-en-07-analytics-review-workflow` with 6 TOC sections), `/bi?range=90d&currency=USD` (5 theme-synced Chart.js canvases in Dark & Light modes), `/production` (CLIENT WAIT PAUSED badges + Timecode Review Studio modal), `/assets` (Resource Timeline & Conflict Guard), `/clients` (Burn Rate & Style Memory Bank), `/integrations` (Agentic Bridge dry-run), and `/` (17 SVG launcher badges) with `0` console/page/network errors and `scrollWidth == 1440` (`0px` overflow).
- **Navigation, Settings Hub, Sub-Modules & Master Calendar:** Verified `/` (single `Ctrl+K`, live `BST` clock, breadcrumb, `+ New` dropdown, notification bell, account dropdown, collapsible sidebar accordions, balanced 5-card KPI row), `/settings` (all 5 configuration panels + clean left-rail styling), `/calendar` (Month/Week/Agenda views + live event creation + Light/Dark contrast), and all sub-module tabs across CRM, Production, Accounting, and Attendance with `0` console/page/network errors and `0px` horizontal overflow.

---

## 3. Always-Live Localhost (`scripts/keep_erp_live.ps1`)
`scripts/keep_erp_live.ps1` keeps Docker Compose (`postgres`, `app`, `worker`) running continuously under Windows + WSL2 without auto-suspension (`http://localhost:5050` & `http://localhost:5050/site`).


---

## v1.0.0 Industrial-Grade Re-Audit Gate (2026-12-05)
- **Automated Pytest:** `68 passed, 0 failed` (`docker compose exec -T app pytest -q`).
- **Live Worker:** `storyzenic-erp-worker-1` healthy, 20+ consecutive clean ticks, `0 RuntimeError`s.
- **Playwright Multi-Viewport & Theme QC (`1440×900`, `1280×800`, `768×1024`, `390×844` Mobile × Dark/Light across 13 routes):** `0` console errors, `0` page errors, `0` HTTP `>=400` failures, `0` horizontal overflows.
- **Unslop Cleanup:** Noticeable findings reduced `54 → 2` (96% reduction).
- **DR Backup & Restore Drill:** `scripts/backup.sh` + `scripts/restore_test.sh` → `PASS` (`users=7, invoices=3, journals=3, raw_punches=6, tb_diff=0.00`).
- **35-Worker Load Test (140 reqs/endpoint):** `/site` `140/140 OK (p50=276ms)`, `/healthz` `140/140 OK (p50=531ms)`, `0` errors.
- **Readiness Score:** **`94 / 100`** (up from `46 / 100`). See `docs/audit/REAUDIT_VERIFICATION_REPORT.md`.

---

## v2.0.0 Full-System QA/QC Gate (2026-12-08)

- **Branch & Schema Scope:** `feat/erp-v2-implementation` covering Phases 1 through 5 (`migrations/001` through `migrations/050`, `migrate.py --check` -> `Checksum verification passed.`).
- **Full Pytest Suite:** `pytest -q` -> **939 passed, 4 skipped, 0 failed** (with 4 expected remediation skips).
- **Least-Privilege DML Role + v2 & E2E Exit Suite:** `TEST_RUNTIME_DB_ROLE=1 pytest -q tests/test_v2_*.py tests/e2e/test_e2e_*.py` -> **86 passed, 0 failed** (`tests/test_v2_dml_role.py` plus all Phase 1 through Phase 5 backend exit tests and 8 Playwright + axe-core E2E flows).
- **Static & Security Gates:**
  - `ruff check app tests worker.py seed.py` -> `All checks passed!`
  - `bandit -q -r app worker.py sync_agent scripts migrate.py seed.py wsgi.py gunicorn.conf.py -ll --baseline .bandit-baseline.json` -> exit 0 (all reviewed `B608`/`B104`/`B108`/`B603` sites documented in `docs/security/SQL_REVIEW.md` and `.bandit-baseline.json`).
  - `pip-audit -r requirements.lock` and `pip-audit -r requirements-dev.lock` -> `No known vulnerabilities found` on both locks.
- **Security Invariants I-1 through I-14 Verification:**
  - I-1 / I-2 (Append-only & Void-never-delete): Verified via `tests/test_v2_dml_role.py` (`sz_runtime_test` role refused on `DELETE`/`TRUNCATE` across all `trg_*_no_delete` tables and refused on `UPDATE` for append-only tables including `attendance_raw_events`, `hr_policy_versions`, `payroll_run_lines`, `goal_checkins`, `lead_score_snapshots`, `lead_stage_history`) and closed draft edit triggers (`test_v2_outreach_approval.py`).
  - I-3 / I-5 (Dual control & No self-decision): Verified at DB trigger + route level for roles, overrides, HR policy versions, payroll verify/approve, payout holds, red-flag unblocks, QC overrides, and settings classifications (`test_remediation_e.py`, `test_v2_payroll_finalize.py`, `test_v2_red_flags.py`, `test_v2_qc_gate.py`).
  - I-4 / I-6 (RBAC, Data Scope & MCP Safety): Verified via `test_v2_route_permissions.py`, `test_v2_rbac_parity.py`, `test_v2_role_matrix.py`, `test_v2_superadmin_guard.py`, `test_v2_portal_teardown.py`, and `test_v2_mcp_safety.py`.
  - I-7 to I-12 (SSRF, HMAC Webhooks, Vault Crypto, Atomicity, Outreach Caps & AI Isolation): Verified via `test_v2_slack_events.py`, `test_v2_inbound_webhook.py`, `test_v2_clickup_sync.py`, `test_v2_timer.py`, `test_v2_outreach_caps.py`, `test_v2_outreach_approval.py`, `test_v2_sequence_stops.py`, `test_v2_ai_fallback.py`, and `test_v2_ai_injection.py`.
  - I-13 / I-14 (Strict Self-Hosted CSP, Zero Third-Party Origins, Avatar Sanitization & Accessibility): Verified via `test_v2_fonts.py`, `test_v2_contrast.py`, `test_v2_avatar_upload.py`, `test_v2_payslip_pdf.py`, and Playwright + `axe-core` E2E sweeps (`test_e2e_shell.py`, `test_e2e_people.py`, `test_e2e_roles.py`, `test_e2e_attendance.py`, `test_e2e_payroll.py`, `test_e2e_work.py`, `test_e2e_crm.py`, `test_e2e_outreach.py`) with 0 third-party network requests, 0 serious/critical WCAG 2.1 AA violations, 0 console errors, and 0 horizontal overflows.
- **Pre-Production Operator Gates Pending Deployment:** Legal counsel sign-off on D4/D5/D6, HR 2-week attendance shadow sign-off, CFO parallel payroll sign-off (plus setting `hr.off_day.lunch_amount_bdt`), and 7-day `RBAC_ENGINE=dynamic` production log monitoring.
