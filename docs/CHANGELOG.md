# Changelog

All notable changes to StoryZenic Digital ERP are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Upgrade instructions for breaking changes: [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md). Manual follow-ups: [OPERATIONS_MANUAL_STEPS.md](OPERATIONS_MANUAL_STEPS.md).

## [Unreleased] - ERP v3 Audit Remediation, round 4

Migrations `062_payroll_void_integrity.sql` to `065_points_go_live.sql`; decision `ADR-052`.

### Security
- **Live integrations (M3):** every change to a live connection needs the Owner and the password, including the save forms and the OAuth start and callback. The kill switch still needs no password.
- **Entity access (M1):** each entity type has an explicit rule and an unknown type is refused.
- **Webhooks (L3):** a ClickUp binding can only touch links of its own list, and a webhook secret needs at least 16 characters.
- **Public site (L5):** values in the JSON-LD block are escaped as JSON.
- **HSTS (L8):** the public marketing domain no longer sends `includeSubDomains`, so other hosts under it are not forced to HTTPS. The ERP domain keeps it.

### Fixed
- **Payroll void (H1, N1):** voiding a run releases its late penalties and cancels its payout holds. The void is refused when a hold was already paid or a later run already refunded the penalty.
- **Points go-live (H4):** work delivered in `shadow` and completed after the switch to `on` pays once. Work finished in shadow still never pays.
- **Open months (H2):** while `GAMIFICATION_ENGINE=on`, a payroll month can be finalized only after it has ended.
- **Leaderboard (UX1, UX3):** totals and delivery counts use payable confirmations and show the same work once.
- **Board v3 (H3):** `deliverables.stage` follows `status` in both board models, so SLA alerts, capacity, reports, goals and ClickUp agree. Rejected work no longer counts as delivered.
- **Chat attendance (M5, N2):** Telegram uses the Dhaka day, `/leave` gets the right reply, and late chat leave notices are kept.
- **Webhooks (M4):** a ClickUp or generic event that failed halfway is retried instead of being dropped as a duplicate.
- **Deploy (H5):** `sz-deploy` keeps the rate-limited Caddy build and validates the Caddy configuration before it restarts anything.
- **Service worker (L4):** `sw.js` threw on load because its header comment ended early, so no browser ever registered it. It now loads, and keeps one version of each static file.
- **Worker (L9):** lead scores are recalculated every 10 minutes instead of every minute.

### Added
- Preflight refuses unknown feature flag values and warns about combinations that pay nothing (L7).
- `scripts/check_points_schemes.py` lists the custom incentive schemes and confirms who owns Sakib's (M6).

### Upgrade notes
- Run `scripts/vps_hardening.sh` as root once on each server: it installs the new `sz-deploy` wrapper.
- Run `scripts/setup_dml_role.sql` again after 065 (the `db-roles` service does this on deploy).
- The static shell cache becomes active in browsers for the first time.

## [Unreleased] - ERP v3 Audit Remediation (High, Medium and Low findings)

Migrations `059_points_engine_mode.sql`, `060_api_token_hardening.sql`, `061_incentive_scheme_history.sql`; decision `ADR-051`.

### Security
- **Payroll points (H1):** the points incentive counts only one payroll month, stamps sub-tier awards so they never roll over, and never pays awards created or confirmed while `GAMIFICATION_ENGINE=shadow`. Leaderboard and profile totals match payroll in `on` mode.
- **`/api/v1` refresh (H2):** refresh tokens are bound to `session_version` and revoked by every session revocation; a replayed rotated token revokes its family and is audited; the `mfa` claim comes only from the original login.
- **Bearer step-up (H3):** approval decisions over Bearer need a fresh login; a refreshed token no longer counts as recent authentication.
- **CEO report (H4):** the finance block is removed server-side for callers without `accounting.view`.

### Fixed
- **Playbooks (M1):** chains A to D are off by default; an operator enables each one in Settings.
- **CEO report (M2):** `GET` never stores, pushes or emails; `POST` needs CSRF and `bi.edit`, and the Generate button only shows to holders.
- **Client auto-send (M3):** the email goes out after the database commit and is recorded in `audit_log`.
- **ClickUp importer (M4):** attachment links must be on `production.allowed_link_domains`.
- **Incentive schemes (M5):** re-approval supersedes the old scheme and keeps its tiers; tiers and schemes cannot be deleted.
- **Points adjustments (M6):** self-requests are refused at request and at apply time.
- **Low:** Avg Days to Pay shows on the organization page; leaderboard hides other people's scheme names; Q&A attendance counts respect scope; the service worker controls app pages from `/sw.js`; ADR-046 names `sz.point_dispute_reinstate`.

### Upgrade notes
- Playbooks stay off after upgrade unless `automations.playbooks_enabled` was already stored; review it in Settings.
- Run `scripts/setup_dml_role.sql` again after 061.
- Native clients holding refresh tokens issued before 060 must sign in again.
- Points earned before 059, or in shadow mode, are never paid. This is the owner decision recorded in ADR-051.

## [Unreleased] - ERP v3 Phase 6: Mobile 375px Polish, Static-Only PWA Shell & `/api/v1` Native Readiness

Migration `058_ux_api.sql`; decision `ADR-050`. Preserves v2/v3 feature-flag parity while enabling 375 px mobile ergonomics, installable static-shell PWA, and `/api/v1/*` JSON endpoints.

### Added
- **375 px Responsive Shell & Bottom Navigation (`static/css/v3-mobile.css`, `static/js/v3-mobile.js`, `templates/{base,production,time,admin,attendance,crm_pipeline,overview,inbox}.html`):** Added `640 px` / `1024 px` breakpoints, table-to-card `data-label` collapse below `640 px` with zero horizontal overflow, `>= 44 px` phone tap targets, touch-swipe column switching & status-chip/long-press quick status picker on boards, full-screen mobile task/deal drawers, mobile quick actions on `/time` and `/attendance` (Check-in/out, Explain Late, Leave Request), Dark/Light theme parity, `prefers-reduced-motion` support, and role-scoped bottom navigation (`Home`, `Tasks`, `Inbox`, `Time`, `More` drawer) on authenticated pages. Fixed `templates/inbox.html` script block name to `{% block extra_scripts %}`.
- **Installable Static-Shell PWA (`static/manifest.webmanifest`, `static/sw.js`):** Added Web App Manifest with existing SVG brand icons and a strict static-only service worker caching `/static/` shell assets only (explicit network-only bypass for `/api/*`, non-GET requests, and HTML navigations).
- **Schema, `/api/v1` Auth & Endpoints (`migrations/058_ux_api.sql`, `app/api_v1_auth.py`, `app/blueprints/api_v1.py`, `app/adapters/__init__.py`, `app/openapi_gen.py`, `docs/api/openapi.json`):** Added `user_preferences`, `api_devices`, `api_refresh_tokens`, `api_idempotency_keys`, Bearer+refresh token auth with MFA & per-device revoke, shared `{"error": {"code", "message", "fields"}}` envelope, cursor pagination + `updated_since`, `Idempotency-Key` replay safety, disabled-by-default FCM/APNs `PushNotificationAdapter`, and OpenAPI 3.1 generator.
- **Tests & SOPs (`tests/test_v3_phase6_{migration,api,mobile}.py`, `docs/sop/{en,bn}/15-mobile-pwa-api-v1.md`):** Added Phase 6 migration, `/api/v1` contract, and mobile/PWA/CSP tests plus dual-language EN/BN SOP-15.

## [Unreleased] - ERP v3 Phase 5: CRM v3 UI, Playbooks (Chains A-D), AI Queue & Executive Overview (behind `CRM_UI=v2|v3`, default `v2`)

Decision `ADR-049`. With `CRM_UI=v2` (default), v2 CRM, Outreach, AI Command Center, and Overview behaviour remain unchanged and no `crm-v3` assets are loaded.

### Added
- **Automation v2 Playbooks & Reporting (`app/playbooks_v3.py`, `app/automation_engine.py`, `worker.py`, `app/settings_engine.py`):** Added 14 Phase 5 Automation v2 triggers and 8 actions with `FORBIDDEN_AUTOMATION_ACTIONS` and `cur=cur` transaction safety, switchable code-defined Chains A–D (`automations.playbooks_enabled`, `onboarding.start_on='deposit'`, `clients.auto_send_client_ids`), YouTube prospecting refresh (`crm.youtube_daily_quota_units`) + BD review queue, `POST /payroll/api/v3/attendance-close` -> Engine v2 payroll draft, and Monday 10:00 `Asia/Dhaka` / on-demand `generate_weekly_ceo_report`.
- **CRM v3, Outreach, AI Q&A & Overview APIs (`app/crm_service.py`, `app/outreach_engine.py`, `app/ai_center.py`, `app/blueprints/{crm,outreach,ai_center,bi,payroll,production,accounting}.py`):** Added `/crm/api/v3/deals/board` & `/move` (422 `missing_required_fields`, `lost_reason` guard), `/crm/api/v3/records/<kind>/<id>` (`deal|person|organization|client`) + `/log-call`, `/crm/api/v3/contacts` (AND/OR filter), `/crm/api/v3/views`, `/crm/api/v3/contacts/import-preview`, `/crm/export.csv` (`crm.export`), `/crm/api/v3/proposals/<id>/sign`, `/outreach/api/v3/{sequences,youtube-searches,prospect-queue}`, `POST /ai/api/v3/qa` (strictly read-only RBAC-scoped Q&A), and `/overview/api/v3/{summary,ceo-report}` (money tiles hidden without `accounting.view`).
- **CRM v3 UI (`static/css/crm-v3.css`, `static/js/crm-v3.js`, `templates/base.html`, `crm_pipeline.html`, `crm_org_detail.html`, `crm_person_detail.html`, `crm_organizations.html`, `crm_people.html`, `crm.html`, `outreach.html`, `outreach_inbox.html`, `ai_center.html`, `overview.html`):** Built Deals Board + Table toggle with missing-next-activity red & aging orange badges, missing-fields move modal, 3-column Record View (inline edit, unified activity stream, Client Health, Quick Actions), Saved Views + AND/OR filters + Column Picker + CSV Import Dedupe Preview + Export, consolidated Sequences/Mailboxes/YouTube Prospecting, **AI Queue** + read-only Q&A, and role-scoped Executive Overview + Weekly CEO Report card, all CSP-clean (`script-src-attr 'none'`) with Dark/Light contrast parity and `375px` mobile support.
- **Tests & SOPs (`tests/test_v3_phase5_{chains,ui}.py`, `docs/sop/{en,bn}/14-crm-v3-automation-chains.md`):** Added Phase 5 backend chains and UI/CSP/contrast/flag/RBAC tests plus dual-language EN/BN SOP-14.

## [Unreleased] - ERP v3 Phase 4: ClickUp Importer, Parallel Drift Monitor & Retirement (Steps A-F)

Migration `057_clickup_import.sql`; decision `ADR-048`. The ClickUp external adapter remains disabled/sandboxed by default with zero external HTTP calls unless explicitly enabled with live encrypted credentials.

### Added
- **Schema (`057_clickup_import.sql`, `scripts/setup_dml_role.sql`, `docs/MIGRATION_GUIDE.md`):** Extended `external_object_links.entity_kind` CHECK with `'subtask'`, `'checklist_item'`, `'comment'`, and `'time_entry'`; created `clickup_import_runs` (`status`, `phase` `A`–`F`, `cursor_json`, `counts_json`, `mapping_json`) and `clickup_import_issues` with `NOT VALID` -> `VALIDATE` constraints.
- **Importer, Pacer & Drift Report (`app/clickup_import.py`, `worker.py`):** Implemented Steps A–F (`run_inventory`, `build_mapping_proposal`/`approve_mapping`, `run_dry_run`, resumable idempotent `run_import` with `include_closed=true`, subtasks, checklists, 25/page comments, time entries, `is_valid_external_link` links-only attachments, `"imported from ClickUp"` activity rows, `cursor_json` resume after HTTP 429, and `ClickUpRatePacer` strictly `< 80` req/min), worker `clickup_drift_report` (`run_clickup_drift_report`) notifying My Inbox on status mismatches and missing tasks, and `run_cutover` (final delta + binding retirement + 5-day zero-drift readiness check).
- **Endpoints & UI (`app/blueprints/integrations.py`, `templates/integrations.html`):** Added RBAC + CSRF protected `/integrations/api/clickup/import/*` endpoints (`inventory`, `mapping`, `runs/<id>/approve-mapping`, `dry-run`, `run`, `drift-report`, `cutover`, `issues/<id>/resolve`, `runs`) and CSP-clean ClickUp Retirement panel in Integrations Hub (`script-src-attr 'none'`).
- **Offline Fixtures, Tests & SOPs (`tests/fixtures/clickup/`, `tests/test_v3_phase4_*.py`, `docs/sop/{en,bn}/13-clickup-import-retirement.md`):** Recorded offline ClickUp fixtures, migration + DML role tests, end-to-end Steps A–F / 429 resume / pacing / drift / CSP tests, and dual-language EN/BN ClickUp import and retirement SOPs.

## [Unreleased] - ERP v3 Phase 3: Calendly webhooks, Google Calendar two-way sync, Meetings & Get-a-call (behind `CALENDLY_WEBHOOKS`, default `off`)

Migration `056_scheduling.sql`; decision `ADR-047`. With `CALENDLY_WEBHOOKS=off` (default), `/api/v1/webhooks/calendly` returns `404` and external adapters perform zero outbound HTTP calls.

### Added
- **Schema (`056_scheduling.sql`):** `meetings`, `webhook_receipts` (operational 90-day retention; non-financial), `calendar_watch_channels`, `assignment_rules` widened for `'scheduling'`/`'meetings'` (ADR-039), `external_object_links` widened for `'calendly'`/`'meeting'`, `leads.no_show_count`, `internal_tasks.meeting_id`/`reminder_at`/`task_kind`, `external_calendar_events.owner_user_id`, `.env.example` (`CALENDLY_WEBHOOKS=off`, `CALENDLY_WEBHOOK_SIGNING_KEY=`), `scripts/setup_dml_role.sql`, and `docs/MIGRATION_GUIDE.md` row 056.
- **Calendly Webhooks & CRM Meetings (`app/scheduling_service.py`, `app/blueprints/integrations.py`, `app/blueprints/crm.py`, `templates/crm_meetings.html`):** `POST /api/v1/webhooks/calendly` (HMAC-SHA256 + 3-minute replay window `401`, `webhook_receipts` dedupe `200`, `invitee.created`/`invitee.canceled` reschedule+cancel/`invitee_no_show.created`/`routing_form_submission.created`), prep task 2h before with 15m reminder & `_untrusted()` approve-first AI brief, outcome task 30m after end, and `/crm/meetings` outcome logging (`POST /crm/api/meetings/<id>/outcome`).
- **Google Calendar Two-Way Sync & Workload Hook (`app/calendar_sync.py`, `worker.py`, `app/blueprints/capacity.py`, `app/blueprints/calendar_mod.py`):** `POST /api/v1/webhooks/google-calendar` (`token_hash` verification), encrypted `sync_token_encrypted` incremental pull with `410` full resync, Calendly-Google dedupe via `external_object_links`, colleague privacy (`"Busy"` masking for others' personal events), `push_meeting_to_google_calendar`, worker `calendar_watch_renewal` (48h expiry threshold) + 90-day `webhook_receipts` purge, Master Calendar `Meetings` layer, and `/api/v3/workload` meeting-hour deduction.
- **Main Site Get-a-call & Integrations Panel (`app/blueprints/website.py`, `templates/public_site.html`, `static/js/site.js`, `templates/integrations.html`):** `/site` `"Get a call"` CTA and post-contact `"Book a call now"` link with `name`/`email`/`utm_*` Calendly prefill (D9), plus Settings > Integrations > Calendly Webhook setup & encrypted connect endpoint (`POST /integrations/api/calendly/connect`).
- **Dual-language SOPs:** Added `docs/sop/en/12-scheduling-calendly-gcal.md` and `docs/sop/bn/12-scheduling-calendly-gcal.md`.

### Changed
- `docs/security/SQL_REVIEW.md` section A updated against `ruff check --isolated --select S608 app` (68 sites: added `app/scheduling_service.py:472` and `app/blueprints/crm.py:1938`, updated shifted line numbers).

## [Unreleased] - ERP v3 Phase 2: Gamification, points ledger, incentive tiers & cutovers (behind `GAMIFICATION_ENGINE`, default `off`)

Migration `055_points_ledger.sql`; decision `ADR-046`. With `GAMIFICATION_ENGINE=off`, v2/Phase 1 production and payroll behaviour remain untouched.

### Added
- **Schema (`055_points_ledger.sql`):** Extended `revisions` with `cause`, `cause_set_by`, `cause_set_at`, and `fault_scope` JSONB; added immutable `point_awards`, append-only `point_award_events`, `point_disputes`, `incentive_schemes`, and `incentive_tiers` (default scheme seeded; conditional custom scheme for Sakib); added DB no-delete/transition triggers and updated `scripts/setup_dml_role.sql` + `docs/security/SECURITY_MODEL.md`.
- **Gamification Engine & Cutovers (`app/gamification.py`, `app/payroll_engine.py`, `app/attendance_engine.py`, `worker.py`):** Implemented Rules R1–R12 (`provisional` on first `delivered` and `done` typed subtasks, `fault_scope` selective forfeiture, non-self `cause_set_by`, `work_type_key` lock after `in_progress`, `gamification_auto_confirm` worker step, dual-control `points_adjustment` & `incentive_scheme_change` approvals, once-per-task `point_disputes`), payroll v2 incentive calculation & payslip PDF `"Performance incentive (X pts)"` + void release (`GAMIFICATION_ENGINE=on`), `gamification.auto_confirm_days` & `gamification.enabled` settings, and `GET /attendance/api/v2/shadow-diff`.
- **UI & SOPs (`templates/points.html`, `templates/people_profile.html`, `templates/production.html`, `static/js/board-v3.js`):** Added `/points` leaderboard & `/points/api/leaderboard` with server-side BDT/fault stripping, Profile **Points** tab with tier progress bar & Contest action, Board v3 `fault_scope` picker & R12 prompt, `/overview` & `/inbox` widgets, and dual-language SOPs (`docs/sop/en/11-gamification-payroll-cutover.md`, `docs/sop/bn/11-gamification-payroll-cutover.md`).

## [Unreleased] - ERP v3 Phase 1: ClickUp-parity board, auto time & workload (behind `BOARD_STATUS_MODEL`, default `legacy`)

Migrations `052_work_status_v3.sql`, `053_work_types_checklists.sql`, `054_time_capacity_v3.sql`; decision `ADR-045`. With `BOARD_STATUS_MODEL=legacy`, `/production` keeps the v2 7-stage board and drawer unchanged.

### Added
- **Schema (`052`–`054`):** `work_statuses` (10 ClickUp statuses), `deliverables.status`, `status_transition_rules`, `clients.task_prefix` + `deliverables.seq` task codes, `tags`/`deliverable_tags`/`internal_task_tags`, `work_types`, `subtask_types`, template checklists (`Long form`, `Short form`, `Demo`, `Thumbnail`), `time_entries` auto/subtask/void-replacement columns, `timesheet_weeks`, `employee_capacity`, and `capacity_overrides`.
- **Board v3 UI (`templates/production.html`, `static/css/board-v3.css`, `static/js/board-v3.js`):** 10-status Kanban behind `{% if is_board_v3 %}` with collapsed `COMPLETED`/`REJECTED` strips, WIP limits, quick add (`POST /production/api/v3/quick-add`), clean ClickUp cards, Group by, filters, Shift+click bulk bar, keyboard shortcuts (`S`, `A`, `P`, `D`, `T`, `Enter`), List/Table/Calendar/Gantt/Workload/Activity views, 2-pane Wide Task View (`GET /production/api/v3/deliverables/<id>/detail`), and §3.3 transition prompt modals (`POST /production/api/v3/deliverables/<id>/transition`).
- **Time Tracking UI (`templates/time.html`, `static/js/time-v3.js`):** `My week` grid with inline cell add and Submit Week, `Team` live tracking & approval tab, `Reports` tab with CSV export, and `Edit` (atomic void + replace with reason) modal (`PATCH /work/api/v3/time/entries/<id>`).
- **Workload UI (`templates/capacity.html`, `static/js/workload-v3.js`):** 2-week daily / 8-week weekly utilization matrix with WCAG-compliant load/capacity bands, click-for-day-tasks detail, drag-to-reassign (`POST /capacity/api/v3/workload/reassign`), unassigned task tray with suggestions, 4-week free capacity footer, and inline capacity edit (`PATCH /capacity/api/v3/capacity/<employee_id>`).
- **Dual-language SOPs:** Added `docs/sop/en/10-board-v3-time-workload.md` and `docs/sop/bn/10-board-v3-time-workload.md`.

## [Unreleased] - ERP v3 Phase 0B: quick wins UI, website lead AI/Slack & SOPs (behind `QUICK_WINS_V3`, default `off`)

Decision `ADR-044`. With `QUICK_WINS_V3=off`, v2 navigation, templates, and manual lead intake behaviour remain unchanged and no v3 assets are loaded.

### Added
- **Grouped navigation & `Ctrl/Cmd+K` palette (`app/nav_v3.py`, `app/blueprints/shell_v3.py`, `static/js/shell-v3.js`):** Grouped sidebar (`Home`, `Work`, `Sales`, `Team`, `Money`, `System`) filtered by `view` and `decide()`, role-filtered `+ New` menu, and rate-limited `GET /api/v3/palette/search` checking `can_access_entity` on every returned record.
- **Inline edit UI (`static/js/inline-edit.js`, `static/css/v3-ui.css`):** Shared `SZEdit` controls wired behind `quick_wins_v3` across Goals/Key Results (edit, archive/restore, copy to next period, target-change history), Clients (`accounting.edit`-gated billing fields), Production deliverable drawer (controlled reason after delivery), Website submissions (`intake_status` chips and deal links), and Settings (HR rule values dual-control form + CRM assignment rules editor), with zero inline `on*=` handlers.
- **Website lead AI draft & Slack reuse (`app/lead_intake.py`):** After committing the deal and first-response task, queues and runs an approve-first `outreach_draft` job via `app/ai_center.py` (`_untrusted()` inputs, deterministic template fallback when AI is disabled, never auto-sent) and triggers `NotificationAdapter.send_slack` (`websub:<id>:slack`, disabled no-op by default), both error-tolerant so failures never break lead creation.
- **Dual-language SOPs:** Added `docs/sop/en/09-erp-v3-quick-wins.md` and `docs/sop/bn/09-erp-v3-quick-wins.md`.

## [Unreleased] - ERP v3 Phase 0A: quick wins backend (behind `QUICK_WINS_V3`, default `off`)

Migration `051_v3_quick_wins.sql`; decisions `ADR-039` to `ADR-043`. With the flag off every new endpoint answers 404 and v2 behaviour is unchanged.

### Added
- **Editable-field framework (`app/edit_framework.py`):** per-entity allow-lists, `decide()` with scope, 400 on unknown fields, 409 on a stale `updated_at`, reason for controlled fields, audit row in the same transaction, field history.
- **Inline edit APIs:** `GET`/`PATCH /production/api/deliverables/<id>` (no financial fields), `GET`/`PATCH /clients/api/clients/<id>` (billing fields need `accounting.edit`).
- **Goals:** full goal edit through `decide(goals, edit)` with team scope, archive/restore, copy to the next period; key result edit (target changes need a reason and are logged as target history), owner, archive/restore.
- **Website lead intake (`app/lead_intake.py`):** contact form to person, organization, deal, owner (new `assignment_rules`, round robin or load balance, skipping approved leave) and a first-response task due in `crm.first_response_hours` working hours; repeat e-mails reuse the person and open deal; free mail domains make no organization; spam goes to `needs_review`. Worker step `website_lead_intake` retries pending rows. Rule API: `GET /crm/api/assignment-rules`, `PATCH /crm/api/assignment-rules/<id>`.
- **HR rule values:** `GET`/`POST /settings/api/hr/rule-values` (late grace 15 to 20 minutes, Friday lunch BDT) files a dual-control HR policy version (202 for every caller).
- **Settings:** `crm.first_response_hours` (2) and `crm.free_mail_domains` (Immediate).

### Changed
- `docs/security/SQL_REVIEW.md` section A refreshed against `ruff check --isolated --select S608 app` (64 sites, six new in the edit framework and lead intake; line numbers of v2 sites updated).

## [v2.0.0] - StoryZenic Digital ERP v2.0 (2026-12-08)

Full 5-phase v2.0 platform upgrade across migrations `041` through `050`, keeping rollback feature flags and pre-production counsel/shadow sign-off gates intact (`ADR-033` to `ADR-038`).

### Phase 1: Access, Portal Teardown, People Profiles & Design System (`041`, `042`, `047`)
- **Dynamic RBAC (`RBAC_ENGINE=dynamic|legacy`):** Replaced hardcoded `designation_code` and `require_roles(` gates with DB-driven `roles`, `app_modules`, `role_permissions`, `user_permission_overrides`, `decide()`, `scope_sql()`, and `in_scope()`, plus Role Builder UI (`/settings/roles`) and superadmin removal guard.
- **Client Portal Teardown:** Retired client logins (`042_portal_teardown.sql`), deleted `portal` blueprint/template, and mounted `410 Gone` tombstone on `/portal` and `/portal/<path:rest>`.
- **People Directory & Profiles:** Added `/people` & `/people/<id>`, departments, skills, isolated `spawn` WebP avatar processing (`AVATAR_STORAGE_DIR`), encrypted identity docs & dual-control payout methods, and worker startup backfill (`migrate_legacy_identity`, `migrate_payout_last4`).
- **Self-Hosted Design System:** Bundled local Inter, JetBrains Mono, and Hind Siliguri fonts in `static/fonts/` (`MANIFEST.md`), removed external CDN font origins, tightened CSP (`font-src 'self'`), and added `Ctrl+K` prefix search (`>`, `#`, `@`).

### Phase 2: Attendance Channels & HR Engines (`043`, `044`, `045`)
- **Channel Intake & Reconciler (`ATTENDANCE_ENGINE=legacy|shadow|v2`):** Added Slack Events API v0 HMAC adapter (replay + retry dedupe + delete retract), Telegram webhook adapter, web check-in CIDR adapter, append-only `attendance_raw_events`, and deterministic 22-step `reconcile_day()` with K40 `door_after_checkin` guard.
- **Late Streaks, Overtime, Off-Day & Red Flags:** Added immutable `hr_policy_versions` with past-month diff simulation, cross-month late streak counter & locked penalty reversals (`hr.late.penalty_mode = deduct|warning_only`), overtime threshold/rounding/cap/supersede workflow, Friday/holiday off-day awards, daily `run_unnotified_absence_scan` with `held_outage` protection & MFA non-self unblock, and EN/BN `app/i18n.py` strings.

### Phase 3: Payroll Automation & English Payslips (`046`)
- **Payroll v2 (`PAYROLL_ENGINE=legacy|v2`):** Added `payroll_run_lines` & `payroll_payout_holds`, pre-journal draft/verified workflow with `inputs_sha256` & `lines_sha256` determinism/supersession, fixed_30 divisor, Bangladesh progressive slab / flat TDS, 8-step atomic finalization (`SELECT ... FOR UPDATE`), worker `payroll_autodraft` & `payout_hold_escalation` (7th-working-day statutory deadline), and separate release disbursement journals after non-self red-flag unblock.
- **English-Only Payslips (`ADR-036`):** Explicit owner decision overrode spec D3 so `payslips.document_language` stamps `'en'` and `build_payslip_pdf()` generates English-only PDFs with South Asian lakh formatting and `lines_sha256[:12]` verification footer (`Cache-Control: no-store`, `404` out-of-scope isolation).

### Phase 4: Work Management, Goals, Automation v2 & ClickUp Sync (`048`, `049`)
- **Work Views & Dependable Delivery:** Added `/production` 5 views (Board, List, Table, SVG `static/js/gantt.js`, Calendar) + `saved_views`, keyboard drag-and-drop, WIP limits, 3-pass QC checklist gate & 15-char audited override, cross-kind `task_dependencies` cycle guard, Bangladesh working-day date cascade (`final_delivery` immutable), single-running-timer enforcement & `/time`, Goals/OKRs tree (`/goals`), `/overview`, `/inbox`, and nested `/wiki` (`<= 5` levels).
- **Automation v2, Inbound Webhooks, ClickUp & MCP:** Added v2 condition trees (`<= 3` depth, allow-list paths + deny-list), 20 triggers, 17 actions, `chain_depth <= 3`, `max_runs_per_hour`, runtime permission re-check, HMAC inbound webhooks (`/api/v1/webhooks/in/<slug>`), two-way ClickUp sync (`/api/v1/webhooks/clickup/<binding_id>`), and 14 new read/draft MCP tools (`MCP_TOOLS`).

### Phase 5: CRM, Outreach, AI Command Center & Custom Fields (`050`)
- **CRM v2:** Added `organizations`, `crm_people`, `organization_people`, `crm_pipelines`, `crm_pipeline_stages`, `lead_stage_history`, `lead_scoring_rules`, `lead_score_snapshots`, `crm_dedupe_candidates`, normalized domain / `UC` YouTube ID / URL dedupe (`409` + `?force=1`), audited merges, deterministic scoring, Attio 3-column `/crm/organizations/<id>` & `/crm/people/<id>`, `/crm/pipeline` guardrails (`won` requires signed e-sign or paid deposit), and `YouTubeDataAdapter` quota-capped metrics sync.
- **Outreach & Unibox:** Added `outreach_mailboxes` (vault-encrypted creds + DNS preflight gate), `outreach_send_counters` atomic daily-cap reservation, `outreach_drafts` (`trg_outreach_drafts_reapproval` + SHA-256 send-time match), `List-Unsubscribe` headers, `/outreach`, `/outreach/inbox` Unibox, and automatic reply/bounce (3+ in 24h pauses mailbox)/unsubscribe sequence stops.
- **AI Command Center & Settings:** Added approve-first `/ai` (`_untrusted()` wrapping, strict per-template JSON schema validation, deterministic `fallback_done` template mode at $0, monthly USD budget gate, approve-never-sends), `user`/`record_ref` custom fields, and Settings Hub toggles for `ai.*`, `outreach.*`, and `crm.youtube_daily_quota_units`.

### Pre-Production Operator Sign-Off Gates
- Retain `RBAC_ENGINE=legacy`, `ATTENDANCE_ENGINE=legacy` -> `shadow`, and `PAYROLL_ENGINE=legacy` in `.env` until pre-production checks finish:
  1. Counsel sign-off recorded in `DECISIONS.md` for D4 (payout hold withholding), D5 (late-streak deduction scale), and D6 (7th-working-day statutory deadline) before switching `hr.late.penalty_mode=deduct`.
  2. HR sign-off after 2 full working weeks in `ATTENDANCE_ENGINE=shadow`.
  3. CFO reconciliation sign-off on one full parallel month before enabling `PAYROLL_ENGINE=v2` (and configuring `hr.off_day.lunch_amount_bdt` before the first live draft).
  4. 7-day production log observation after switching `RBAC_ENGINE=dynamic`.

## [Unreleased] - Round 3 areas A3 to D3 (2026-12-05)

Third-round follow-up. Migrations `035` to `038`. Area E is the next section. Tests: `tests/test_remediation3_{a,b,c,d}.py`.

### A3 — authentication, settings, vault (`035_a3_auth_round3.sql`)
- A password change no longer refreshes step-up for an MFA account unless the request includes a current, unused TOTP or recovery code. The proof is `auth_sessions.step_up_at` plus `totp_proven`; a cookie timestamp alone is not enough. The JSON field is `step_up`.
- Settings approvals (`system_setting`, `module_settings`) are one pending request per key fingerprint. A second user with a different value gets HTTP 409. Each user may hold at most 8 pending settings requests (`SETTINGS_PENDING_CAP`).
- `production.allowed_link_domains` is dual-controlled. An empty list denies every asset and brief URL. Link checks resolve the host and reject non-global answers, lookup failures and rebinding suffixes.
- A Fernet key whose decoded bytes are low-entropy is refused at boot and in preflight. `scripts/reencrypt_vault.py --apply` binds TOTP blobs to `uid` and re-encrypts `enc:v1:` values in `approvals.payload_json`.
- Preflight requires https `APP_BASE_URL` and `PUBLIC_SITE_URL` even when `APP_DOMAIN` is unset. `SharedFailureThrottle` fails closed when `rate_limit_events` cannot be read or written.

### B3 — accounting and payroll (`036_b3_accounting_round3.sql`)
- New subscriptions stay unpayable until a second person approves the terms. The payment account must be 1010, 1020 or 1030. Existing rows stay payable. A renewal above the expense threshold returns 202.
- The 24-hour expense cap no longer skips a caller-supplied category. Renewals are `source = subscription_renewal` and are judged against the creator's non-voided spend.
- FX max-age applies to backdated documents. Pending FX rates are one per currency and date and are rechecked when approved. Payroll accrual journals use month end and that day's rate.
- Slab TDS stacks one-off pay across the Bangladesh fiscal year and withholds only the incremental tax. Cash-collected and FX reports include cash refunds. Monthly earned revenue subtracts credit notes on the credit-note date.
- TDS remittances dedupe on the challan and use the 24-hour cap. Open-month payroll is Owner-only and locks placeholder `payroll_hold` days. A payee cannot disburse their own run. Advance and loan recoveries credit 1300 only for `kind` `staff_advance` or `staff_loan`, and only up to that account's posted net debit.

### C3 — attendance and calendar (`037_c3_attendance_calendar_round3.sql`)
- Ingest responses include `rejected_indices` and `locked_days_skipped`. `rejected_details` is capped at 1000, not 20.
- A feed toggle that omits `is_active` does not re-enable a paused feed or clear its backoff.
- Device registration and badge mapping need a recent password proof (403 `reauth_required`). The first mapping on an API-registered device returns 202 unless punches already tie that badge to the target employee. Token issue and rotation notify the owner.
- Punches older than the previous sync (or older than 24 hours on a first sync) store drift 0 and `drift_unknown`. The Windows installer writes `ZK_ALLOWED_PORTS` when `-DevicePort` is not 4370. Unread info/warn notifications expire on `NOTIFICATION_RETENTION_DAYS`.

### D3 — CRM, e-sign, website, integrations (`038_d3_crm_mcp_round3.sql`)
- New e-sign links store a mailbox-code hash and require that code. The recipient must be the stored lead or client address unless the Owner has a recent login. Staff mailboxes are rejected. Legacy links with an empty hash still sign without a code.
- A BD conversion without a verified mailbox-bound signature inserts the contract as `paused`. Owner/accounts conversion is unchanged. The BD deposit invoice stays `draft`.
- Settings, projects, creators, services and testimonials require `website.approve`. Omitted settings keys stay as stored. A project with no status is inserted as `draft`.
- Sequences created without `crm.approve` are inactive. Live sequence runs need `crm.approve`. `dry_run` counts due steps or previews a campaign and does not send, claim the campaign, or insert deliveries.
- `email_unverified` defaults to TRUE. Framer and MCP leads are unverified until consent. Import is the consent action. Final-delivery links stay off the portal until `client_approved_at`.
- Telegram sandbox and a disabled bot return the code and say it was not sent; a live bot omits the code (502 on a failed send, no code in the body). Frame.io style rules are inserted `pending`. A failed Slack action rolls back its idempotency row. Live SMTP uses a 5 second DNS timeout and a 30 second send deadline.

## [Unreleased] - Round 3 area E (2026-12-05)

Infrastructure follow-up. Migration `039_e3_infra_round3.sql`. Tests: `tests/test_remediation3_e.py`.

- FX-rate `POST` no longer row-locks `fx_rates` (the runtime role has no `UPDATE`; `SELECT … FOR UPDATE` was returning 500). It uses `pg_advisory_xact_lock` and a plain `SELECT`.
- `EXECUTE` on `sz_next_document_number` and `sz_fx_correct_rate` is revoked from `PUBLIC` and granted to the runtime role by `db-roles`. Re-run `db-roles` after this migration. The counter function accepts only `invoice`, `journal_entry`, `credit_note`, `purchase_order` and `support_ticket`.
- An empty migration checksum fails the runner unless `MIGRATE_ALLOW_CHECKSUM_DRIFT=1`. A database that applied the earlier text of `025` keeps that digest; `039` inserts the missing audit and notification rows.
- `BACKUP_ALLOW_PLAINTEXT=1` is ignored when the compose filename contains `prod` or `BACKUP_ENV=production`. `FLASK_ENV` in the application `.env` is not a production signal. `restore_test.sh` requires `COMPOSE_FILE`.
- `sync_agent/requirements.lock` pins `future==1.0.0` so `pip install --require-hashes` succeeds. CI installs that lock in a fresh venv.
- `ZKTECO_PULSE_ALLOW_HTTP_KEY` is pinned to `0` on `app`/`worker` and rejected by preflight.
- The Docker `test` image contains the files the suite reads; CI runs `pytest -q` in it. Coverage is branch coverage of the repo tree, including `scripts/` and `gunicorn.conf.py` (gate stays 70%). `TEST_SHUFFLE_SEED` is not set in CI: seed `3` fails five order-coupled tests on the shared database.

## [Unreleased] - Round 2: second independent audit (2026-12-05)

A fresh audit of the remediated code produced 141 findings (0 Critical, 5 High, 38 Medium, 94 Low, 4 Info): 112 fixed, 28 mitigated with a documented remainder
([security/SECURITY_MODEL.md](security/SECURITY_MODEL.md) sections 14 and 16), 1 `wont-fix` (R-C-37, the plaintext K40 protocol is a device-firmware limit). Migrations `030` to `034` are new;
tests live in `tests/test_remediation2_{a,b,c,d,e}.py`.

| Area | Scope | Findings | Fixed | Mitigated | Wont-fix | Migration |
| :--- | :--- | :-- | :-- | :-- | :-- | :--- |
| A2 | Authentication, authorisation, CSP, vault | 24 | 19 | 5 | 0 | `030_a2_auth_round2.sql` |
| B2 | Accounting, payroll, approvals, FX | 37 | 31 | 6 | 0 | `031_b2_accounting_round2.sql` |
| C2 | Attendance, sync agent, calendar, worker | 38 | 30 | 7 | 1 | `032_c2_attendance_calendar_round2.sql` |
| D2 | CRM, e-mail, e-sign, website, MCP, integrations | 22 | 15 | 7 | 0 | `033_d2_crm_mcp_round2.sql` |
| E2 | Infrastructure, CI, scripts, docs | 20 | 17 | 3 | 0 | `034_e2_infra_cleanup.sql` (plus a hardening edit of `025`) |

### Breaking changes (details and upgrade steps: [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md) section 5.7)
- **A2:** the nine control settings (thresholds, FX tolerances, payment channels, payout ceiling blocks, revision overage lock) are approval-gated for everyone and need an Owner on one side; privileged admin actions need a fresh password/TOTP proof (`STEP_UP_MAX_AGE_MINUTES`, `POST /api/auth/reauth`); `POST /api/auth/mfa/setup` always needs `current_password` and, after an admin MFA reset, the one-time `enrolment_code`; approval decisions need `<entity module>.approve`; **CSP `script-src-attr 'none'`: inline `on*=` handlers were replaced by `data-click`/... (`static/js/csp-actions.js`)**; strict start-up checks https URLs and key entropy; external links are https-only; clients no longer see draft invoices.
- **B2:** FX rate lookups fail (422) when the latest rate is older than `fx_rate_max_age_days` (default 14); invoices need lines or a total, no future issue date; payroll for the open month needs `allow_open_month=true`; deductions credit 5000 (not 1300) unless advance/loan; credit-note and expense splitting is judged cumulatively; PO bill/pay separation; TDS remittance register with approval above the threshold; approvals can be cancelled and expire; idempotency keys are per user.
- **C2:** per-device badge resolution (legacy badges frozen into `device_user_map`); K40 ports must be in `ZK_ALLOWED_PORTS` (default 4370); the pulse webhook requires the signed timestamp in production (`ZKTECO_PULSE_REQUIRE_TIMESTAMP`); Outlook/Google connections must be re-authorised; the Windows agent installer copies the agent to `%ProgramData%` (re-run it on every attendance PC); calendar feeds refuse `http://`; a worker step beyond 900 s exits the process; the register page shows the last 30 days.
- **D2:** only `crm.approve` holders send live campaigns; website-contact leads need consent confirmation before marketing; e-sign links are e-mailed (not returned to BD); contract creation is owner/accounts only and contract-term changes need approval; `website.approve` for publish/rollback/bridge; MCP tool text is wrapped as untrusted, agent style-memory rules are `pending` until approved; Slack actions need `SLACK_TEAM_ID` in production; editing a live connection needs owner + password.
- **E2:** `ACME_EMAIL` is required by the prod compose; `backup.sh` refuses to run without encryption or `COMPOSE_FILE`; preflight rejects dev-only flags, bad host lists and non-https URLs; Caddy no longer writes `Cache-Control`; `sz-deploy` needs a root-owned checkout; migration `025` was hardened before its first release.

### Added
- **Env vars:** `STEP_UP_MAX_AGE_MINUTES`, `MFA_RECOVERY_PEPPER`, `INTEGRATION_ENCRYPTION_SALT`, `INTEGRATION_ENCRYPTION_DROP_LEGACY`, `ATTENDANCE_MAX_PUNCH_AGE_DAYS`, `ZK_ALLOWED_PORTS`, `ZKTECO_PULSE_ALLOW_HTTP_KEY`, `WORKER_STEP_HARD_TIMEOUT_SECONDS`, `WORKER_STEP_MAX_FAILING_SECONDS`, `DEVICE_COMM_KEY_FILE`, `DEVICE_TRANSPORT`, `ACME_EMAIL`, `BACKUP_ALLOW_PLAINTEXT` (host file), `TEST_RUNTIME_DB_ROLE`, `TEST_SHUFFLE_SEED`; all in `.env.example`/`backup.env.example`.
- **Scripts and CI:** `scripts/reencrypt_vault.py`; CI job `dml-role-suite` (whole suite as the runtime DB role); `docker-compose.ratelimit.yml` and a digest-pinned `Dockerfile.caddy`; `ci/tools/Dockerfile` (Dependabot mirror of the CI tool images); `sync_agent/requirements.lock` audited in CI; `.gitattributes`; a self-contained Docker `test` target.
- **API:** `POST /accounting/api/subscriptions[/<id>/edit]`, `POST /admin/api/approvals/<id>/cancel`, `GET /admin/api/approvals?limit=&offset=`, `POST /admin/api/users/<id>/clear-login-throttle`, `POST /api/auth/reauth`, `POST /crm/api/leads/<id>/confirm-consent`, `POST /clients/api/style-memory/<id>/review`.

### Fixed (area E2)
- R-E-01 owner DB credentials blanked for `app`/`worker`; R-E-02 bandit baseline/annotations and CI steps that no longer skip each other; R-E-03 fail-closed backups; R-E-04 runtime-role CI coverage; R-E-05/R-E-19 migration `025` data-dependent abort, `pg_temp` helper, audited auto-rejects and migration `034`; R-E-06 Caddy cache header; R-E-07 token routes verified against the URL map; R-E-08 `sz-deploy`; R-E-09 preflight checks; R-E-10 dev flags pinned and ignored in production; R-E-11/R-E-13 runbook, SOP and drill fixes; R-E-12 rate-limit zone paths and pinned build; R-E-14 catalog-driven REVOKE list; R-E-15 date-independent payroll test; R-E-16 test image; R-E-17 `seed.py` token output; R-E-18 supply-chain scope; R-E-20 operational nits. Docs pass: stale notes below corrected, and `device_user_map` mapped to the `attendance` approval module.

## [Unreleased] - Security and quality remediation, round 1 (2026-12-05)

Closes 212 audit findings across five areas (1 Critical, 12 High, 91 Medium, 108 Low): 165 fixed, 47 mitigated with a documented remainder
(see [security/SECURITY_MODEL.md](security/SECURITY_MODEL.md) section 14), none left unaddressed. Migrations `024` to `033` are new; the test suite grew with
`tests/test_remediation_{a,b,c,d,e}.py` (run `pytest -q` for the current size).

| Area | Scope | Findings | Fixed | Mitigated | Migration |
| :--- | :--- | :-- | :-- | :-- | :--- |
| A | Authentication, authorisation, sessions, CSRF, headers, crypto | 20 | 17 | 3 | `024_a_auth_hardening.sql` |
| B | Accounting, payroll, enterprise, approvals, PDF, BI, assets | 45 | 35 | 10 | `025_b_accounting_integrity.sql` |
| C | Attendance, K40 sync agent, calendar, worker, automation | 50 | 41 | 9 | `026_c_attendance_calendar.sql` |
| D | CRM, production, website, integrations, MCP | 41 | 35 | 6 | `027_d_crm_mcp.sql` |
| E | Infrastructure, CI, DevSecOps, quality, docs | 56 | 37 | 19 | `028_db_integrity_hardening.sql`, `029_indexes_and_bootstrap_cleanup.sql` |

### Added
- **A (auth):** server-side session registry `auth_sessions` with 12 h absolute and 60 min idle expiry and revocation on logout/password/MFA change; mandatory TOTP enrolment for Owner, Accounts, PM (`REQUIRE_MFA_DESIGNATIONS`); 10 single-use MFA recovery codes; Owner-only MFA reset; trusted-device cookie for throttle bypass; per-request CSP nonce; dashboard/layout validation; `get_json_object()` helper; owner/accounts-only audited approval payload endpoint.
- **A (crypto):** vault v2 (scrypt-stretched passphrase keys, per-purpose HKDF subkeys `integration_creds`/`totp`/`bank_pii`); bank details inside approval payloads are always encrypted and scrubbed after the decision.
- **B (accounting):** gapless `document_counters`; dual-control flows for credit notes/cash refunds, expenses above threshold (`approve-pay`/`reject`), FX rate corrections, payroll run voids (`void-request`), contract commercial terms, purchase-order payment (`/pay`) and voids; `POST /payroll/api/tds/remit`; append-only `fx_rates`; closed-period and money-immutability triggers; module settings for FX tolerance and approval thresholds; paginated ledger; BI `fx_warnings`.
- **C (attendance/calendar):** `device_user_map` (per-device badge mapping), encrypted device comm keys and calendar feed URLs, per-device watermarks and incremental pulls, worker retention (`INTEGRATION_EVENT_RETENTION_DAYS`, `NOTIFICATION_RETENTION_DAYS`, `RAW_PUNCH_RETENTION_DAYS`) and provider calendar sync interval, feed revoke endpoint, pause/resume for feeds, queue HMAC sidecar and lock for the sync agent, ACL-restricted token file.
- **D (CRM/MCP):** `rate_limit_events`, `proposal_conversions`, `email_suppressions`; MCP token expiry, CIDR allow-lists, scopes, rate limits, password step-up; campaign batching and daily cap; Telegram one-time verification; `production.allowed_link_domains` enforcement; shared validators (`app/safe_input.py`, `app/rate_limit.py`, `app/site_urls.py`).
- **E (infra):** one-shot `migrate` and `db-roles` services and the least-privilege runtime role (`scripts/setup_dml_role.sql`); `scripts/preflight_env.py`; hash-locked dependencies (`requirements*.lock`); multi-stage Dockerfile with a `test` target; hardened prod compose (read-only roots, `cap_drop: ALL`); gated CI (ruff, bandit baseline, pip-audit, coverage, hadolint, Trivy, shellcheck, gitleaks, compose/Caddy validation); Dependabot; `Dockerfile.caddy` and an optional rate-limit snippet; central JSON logging (`app/logging_config.py`); host-only `backup.env`; key-escrow, restore-drill and rollback runbook; route-level CSRF/anonymous-access test sweeps; 84+ infrastructure tests.
- **Docs:** README refresh, `docs/MIGRATION_GUIDE.md`, `docs/OPERATIONS_MANUAL_STEPS.md`, `docs/security/SECURITY_MODEL.md`, `docs/security/SQL_REVIEW.md`, this changelog, a complete `.env.example`.

### Changed (breaking: see the migration guide)
- **A:** everyone is signed out once at deploy; financial settings (`tax_withholding_percent`, `payout_budget_ceiling_percent`, tax slabs, payout ceiling, festival bonus, VAT %, default currency, invoice prefix) now return HTTP 202 and need a second approver; `POST /settings/api/<module>` needs Owner or `<module>.approve`; strict start-up requires strong secrets unless explicit dev mode; `SESSION_COOKIE_SECURE` forced on; `script-src` has no `'unsafe-inline'` (inline scripts need nonces); Owner no longer passes `portal`, `client` passes only `portal`; stricter settings validation (400 instead of silent acceptance); `create_admin.py` forces a password change.
- **B:** new document-number formats; FX rate and invoice validation (mandatory rate, +-5 % override window, positive lines); credit notes/expenses/PO voids/contract terms need approval above thresholds; payroll runs need `allow_future_month` for future months, fail whole on missing FX, lock attendance; TDS withheld on single payouts; BI revenue is net of VAT and nets credit notes (CSV numbers no longer prefixed with `'`); chatter posting needs `edit`.
- **C:** `raw_punches.punch_time_utc` is the uncorrected device time (corrected time in `corrected_time_utc`); device API returns `has_comm_key`, never the key; device addresses/names/tokens validated; push/webhook caps, HTTPS requirement, device-identification rules; no auto-mapping of badges; calendar management restricted to owner/pm or `integrations.edit`; naive times are `Asia/Dhaka`; tokenised ICS feed expires after 90 days; sync agent requires explicit token, IP and https; `install_windows_task.ps1` needs `-ErpUrl`/`-DeviceIp`; worker heartbeat only from a healthy single leader.
- **D:** BD conversion creates a draft invoice that Accounts issues; BD users scoped to own/unassigned leads; manual `won`/`deposit_paid` rejected; campaigns send once and unsubscribe is GET-confirm + POST; all MCP tokens expire 90 days after migration `027` and default to read-only tools; integration config whitelists and live-mode step-up; Frame.io/Slack need dedicated signing secrets; asset links https-only on an allow-listed host list; wiki heading ids are `sop-<slug>`; `APP_BASE_URL`/`PUBLIC_SITE_URL` mandatory real https URLs in production.
- **E:** production app/worker run as `APP_DB_USER` (`APP_DB_PASSWORD` required); checksum drift in migrations is an error; `DELETE`/`TRUNCATE` on financial history blocked for every role and issued-invoice/posted-payment money frozen; migration `029` removes invented bootstrap FX rates (enter real rates); static assets fingerprinted; Caddy no longer owns CSP/X-Frame-Options; dev compose has no Caddy and seeding is explicit; `seed.py` refuses production and random per-run passwords.

### Fixed
- **A:** login throttling flooding and bypass (A-01, A-06), stale/copied sessions (A-02), approvals leaking bank data (A-03), unvalidated system settings (A-04, A-14), missing MFA enforcement (A-05), calendar/dashboard/custom-field IDOR and SLA leakage (A-08, A-09), reauth throttling (A-10), CSRF token comparison and prefix matching (A-11), vault KDF (A-13), audit atomicity (A-15), caching of session pages (A-16), role-matrix cross grants (A-17), portal brief limits (A-18), 500 errors on bad JSON (A-19), PII in error logs (A-20).
- **B:** payroll partial-failure and missing FX (B-01), void with credit notes/payments (B-02), FX integrity and approvals (B-03, B-11, B-06), gateway fee cap (B-05), idempotency races (B-07), per-line FX consistency (B-08), audit-in-transaction (B-09), rounding (B-10), credit-note VAT split (B-12), period handling (B-14, B-32), payroll void/reversal (B-16), deduction carry-forward (B-17), profile proration (B-18), payroll visibility (B-19, B-20), contract/retainer integrity (B-21), vendor bill/pay with AIT/TDS (B-22), BI definitions (B-23), attendance lock (B-24), PO void rules (B-27), gapless numbering and Dhaka dates (B-28), error mapping (B-29), money CHECKs (B-30), ledger/list pagination (B-35), VAT and prefix validation (B-36), PDF content (B-37), allocation and chatter validation (B-41, B-42), approval dedupe and expiry (B-43), payout items (B-44).
- **C:** device command injection (C-01, C-11), inline-handler and `javascript:` XSS (C-02, C-03), Pulse bridge SSRF and key leakage (C-04), feed URL exposure (C-05), payroll-locked punch corrections (C-06), agent queue loss (C-07, C-34), token salt (C-08), shift timezone and drift handling (C-13, C-14, C-16), badge mapping (C-17, C-18, C-49), mock endpoints (C-19), attendance scoping (C-20), comm key storage (C-21), correction validation (C-22), calendar authz, parsing, pagination, reconciliation and OAuth backoff (C-23 to C-31, C-33, C-35, C-36, C-46, C-50), installer privileges (C-32), absent materialisation (C-37), late automations (C-39), UTC timestamps (C-44).
- **D:** `javascript:` channel URLs and e-mail header injection (D-01, D-10), proposal input and conversion races (D-02, D-03), MCP expiry, rate limits, draft-only edits and prompt-injection hardening (D-04 to D-07), integration test side effects and config injection (D-08, D-09), campaign double-send and suppression (D-11, D-12), website section validation (D-13, D-21), BD scoping (D-15), overage dual control (D-16), webhook hardening (D-17), Markdown sanitising (D-23), SSRF and response caps (D-24, D-26), outbox claiming (D-27), stage/idempotency rules (D-30, D-31), unsubscribe prefetch safety (D-41), hardcoded domains (D-35).
- **E:** shared DB owner role in production (E-01), placeholder secrets (E-02), dev/prod compose separation (E-03, E-04, E-55), bootstrap FX rates (E-05), DB guards and dual-control NULL bypass (E-06, E-07, E-08), migration checksum and runner locks (E-09, E-39), release/rollback runbook (E-10), backup consistency and permissions (E-11, E-40, E-41, E-42), CI hardening (E-12, E-14, E-16), SSH hardening and deploy wrapper (E-21, E-22), hardening script (E-43), test DB safety and fixture restore (E-24, E-25), test coverage gaps (E-26, E-27), sync agent defaults (E-45), `.dockerignore`/`.gitignore` (E-46), worker heartbeat (E-51), silent exceptions (E-52), admin CLI audit (E-54), secret scanning (E-56).

### Security
- Residual risks of the mitigated findings are catalogued with owners in [security/SECURITY_MODEL.md](security/SECURITY_MODEL.md) section 14. Highlights: `style-src` `'unsafe-inline'` (inline handlers and `script-src-attr` were closed in round 2), tokens in URL paths, edge rate limiting needs the optional Caddy build or Cloudflare, K40 protocol is plaintext (VLAN + comm key), `pyzk` unmaintained, tax-slab policy unspecified, single-approver AR credits below the threshold.
- All dynamic-SQL sites flagged by `S608` (41 after round 2) were reviewed and are safe: [security/SQL_REVIEW.md](security/SQL_REVIEW.md).

### Removed
- Environment variables `MIGRATE_STRICT_CHECKSUM`, `APP_TIMEZONE`, `DEFAULT_SHIFT_START`, `DEFAULT_SHIFT_END`, `DEFAULT_WEEKLY_HOLIDAY` (never read), `TESTING` as a process variable; `DATABASE_URL` and backup secrets from `.env.example`.
- `SECRET_KEY` decryption fallback outside dev mode; OAuth `client_secret` as webhook HMAC key; `comm_key` in device API responses; hardcoded K40 IP skip (replaced by `ZK_WORKER_SKIP_IPS`); fixed default sync-agent token and IP; auto-mapping of device users; invented bootstrap FX rates; `invoice_number_seq` usage.

### Documentation review notes
Differences found between the per-area notes and the merged code while writing these documents (docs follow the code):
- Passphrase-style encryption keys are stretched with **scrypt** (area A); area D's notes mention PBKDF2, which is not in the merged code.
- Static assets are fingerprinted with a **content hash** of `static/css|js` for `.css`/`.js` URLs only (not `mtime`), and unversioned static files use `max-age=3600, must-revalidate` (area E's notes say mtime and 300 s). `DECISIONS.md` ADR-010 was corrected.
- `/admin/api/settings` always queues financial keys for approval, including for the Owner (area B's residual "Owner can still change directly" no longer applies).
- `purge_expired_operational_rows` does not delete `integration_events` (area E's notes); `cleanup_retention` and `run_retention_cleanup` did, so round 1 pruned `integration_events` and `webhook_idempotency_events` by two jobs with the shorter window winning. **Resolved in round 2:** one window per table (`RETENTION_INTEGRATION_EVENTS_DAYS`, legacy `INTEGRATION_EVENT_RETENTION_DAYS`, default 90; `RETENTION_WEBHOOK_EVENTS_DAYS`, legacy `RETENTION_WEBHOOK_DAYS`, default 30).
- `REQUIRE_MFA_DESIGNATIONS` set to an empty string disables the requirement; leave it unset to get the default.
- Round 1: `ALLOWED_APP_HOSTS` was not derived from `APP_DOMAIN`, was not checked by `scripts/preflight_env.py` and defaulted to `app.storyzenic.com`. **Resolved in round 2:** unset, it defaults to the host of `APP_BASE_URL`; when set, preflight requires it to contain `APP_DOMAIN`.
- `device_user_map` approvals were not in `APPROVAL_ENTITY_MODULE`, so visibility/decision checks used module `admin`. **Resolved in round 2:** mapped to `attendance` (a test covers every entity type).
- `create_admin.py` forces a password change for every new Owner (not only `--from-env`); `DEPLOY_VPS.md` was corrected.
- The round-1 `.bandit-baseline.json` predated the merge and made the CI step fail. **Resolved in round 2:** all B608/B104/B704 sites carry justified `# nosec` comments; the baseline is regenerated and empty.
- Owner and financial settings: the Owner can **not** change financial settings directly (always 202 + approval); `REQUIRE_MFA_DESIGNATIONS` set to an empty string disables the requirement (documented in `.env.example`, README and the migration guide).

## Earlier history
Phase logs (stages 1 to 4, expansion phases, industrial-grade hardening) are in [../PROGRESS.md](../PROGRESS.md); decisions in [../DECISIONS.md](../DECISIONS.md); the original audit reports are summarised in [audit/REAUDIT_VERIFICATION_REPORT.md](audit/REAUDIT_VERIFICATION_REPORT.md) (superseded).
