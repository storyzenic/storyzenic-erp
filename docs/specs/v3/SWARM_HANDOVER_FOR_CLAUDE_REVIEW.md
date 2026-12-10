# StoryZenic Digital ERP v3 — Swarm Verification & Handover Report

**Branch:** `feat/erp-v3-implementation`  
**HEAD Verified:** `40edbaf` (`feat(v3-phase6): mobile 375px bottom nav, PWA shell, /api/v1 native readiness, OpenAPI, 058_ux_api`)  
**Verification DB:** `storyzenic_erp_test_ver` (pytest / migration / TCP DML probes) and `storyzenic_erp_test_ver_pw` (Playwright UI sweeps)

---

## 1. Commit History (`11dab6e^..HEAD`)

Verbatim output of `git log --oneline 11dab6e^..HEAD`:

```text
40edbaf feat(v3-phase6): mobile 375px bottom nav, PWA shell, /api/v1 native readiness, OpenAPI, 058_ux_api
cfbeefc feat(v3-phase5): unified CRM v3, AI Queue, Overview tiles, automation chains A-D, CEO report
57d1826 feat(v3-phase4): resumable ClickUp importer, offline fixtures, drift report
daa3224 feat(v3-phase3): Calendly webhooks, Google Calendar two-way sync, site Get-a-call
d597d08 feat(v3-phase2): gamification points ledger, incentive tiers, leaderboard, payroll & attendance cutover
7da9370 feat(v3-phase1): Board v3 ClickUp parity, auto time tracking, and Workload matrix
60b290a feat(v3-phase0b): v3 shell nav, palette, inline edit UIs, lead AI draft/Slack reuse
11dab6e feat(v3-phase0a): edit framework, goal/KR/client/deliverable edits, website lead intake behind QUICK_WINS_V3
```

| Phase | Commit | Scope |
| :--- | :--- | :--- |
| Phase 0A | `11dab6e` | Edit framework (`app/edit_framework.py`), inline PATCH endpoints, website lead intake, `051_v3_quick_wins.sql` |
| Phase 0B | `60b290a` | v3 shell nav (`app/nav_v3.py`), command palette, inline-edit UIs, lead AI draft/Slack reuse |
| Phase 1 | `7da9370` | Board v3 ClickUp parity (`052`, `053`), auto time tracking & capacity/workload matrix (`054`) |
| Phase 2 | `d597d08` | Gamification points ledger, incentive tiers, leaderboard, payroll & attendance cutover (`055`) |
| Phase 3 | `daa3224` | Calendly webhooks, Google Calendar two-way sync, CRM meetings, public `/site` Get-a-call (`056`) |
| Phase 4 | `57d1826` | Resumable ClickUp importer (Steps A–F), offline fixtures, parallel drift monitor (`057`) |
| Phase 5 | `cfbeefc` | Unified CRM v3, AI Queue & read-only Q&A, Overview KPI tiles, Automation Chains A–D, CEO report |
| Phase 6 | `40edbaf` | Mobile 375px responsive shell, bottom nav, static-only PWA (`sw.js`), `/api/v1` native app readiness, OpenAPI 3.1 (`058`) |

---

## 2. Database Migrations (`051`–`058`) & Verification Summary

All v3 migrations (`051` through `058`) are idempotent SQL, enforce constraints via `NOT VALID` followed by `VALIDATE CONSTRAINT`, contain zero runtime DDL, and are documented in `docs/MIGRATION_GUIDE.md`:

| # | File | Summary |
| :--- | :--- | :--- |
| `051` | `migrations/051_v3_quick_wins.sql` | Creates `assignment_rules` (round-robin/load-balance, seeded `Website leads` rule); adds `archived_at`/`archived_by`, `goals.description`, `goal_key_results.owner_user_id`/`updated_at`, `internal_tasks.lead_id`/`due_at`, `website_submissions` intake/company fields & `needs_review` status |
| `052` | `migrations/052_work_status_v3.sql` | Creates `work_statuses` (10 ClickUp statuses), `status_transition_rules`, `tags`, `deliverable_tags`, `internal_task_tags`; adds `deliverables.status`, `deliverable_stages.from_status`/`to_status`, `clients.task_prefix`, `deliverables.seq` |
| `053` | `migrations/053_work_types_checklists.sql` | Creates `work_types` (5 types) & `subtask_types` (8 types); seeds checklist templates (`Long form`, `Short form`, `Demo`, `Thumbnail`); adds `deliverables.work_type_key` & `deliverable_subtasks` (`subtask_type_key`, `estimate_minutes`, `points_override`) |
| `054` | `migrations/054_time_capacity_v3.sql` | Widens `time_entries.source` (`'auto'`), adds `subtask_id`/`replaces_entry_id`/`auto_stopped`; creates `timesheet_weeks` (no-delete trigger), `employee_capacity` (Friday=0), `capacity_overrides` |
| `055` | `migrations/055_points_ledger.sql` | Adds `revisions.cause`/`cause_set_by`/`cause_set_at`/`fault_scope`; creates immutable `point_awards`, append-only `point_award_events`, `point_disputes`, `incentive_schemes`, `incentive_tiers` + immutability triggers |
| `056` | `migrations/056_scheduling.sql` | Creates `meetings`, `webhook_receipts`, `calendar_watch_channels`; widens `assignment_rules.module` (`crm`, `scheduling`, `meetings`) & `external_object_links` (`calendly`, `meeting`); adds `leads.no_show_count`, `internal_tasks.meeting_id`/`reminder_at`/`task_kind`, `external_calendar_events.owner_user_id` |
| `057` | `migrations/057_clickup_import.sql` | Widens `external_object_links.entity_kind` (`subtask`, `checklist_item`, `comment`, `time_entry`); creates `clickup_import_runs` & `clickup_import_issues` |
| `058` | `migrations/058_ux_api.sql` | Creates `user_preferences`, `api_devices`, `api_refresh_tokens`, `api_idempotency_keys` (`user_id` scoping); idempotently adds `archived_at`/`archived_by` on `internal_tasks`, `organizations`, `crm_people`, `leads` |

### Migration & Runtime DML Verification
- **Empty DB twice & Legacy v1 fixture twice:** Verified in `tests/test_v3_phase0_migration.py`, `tests/test_v3_phase1_migration.py`, `tests/test_v3_phase2_migration.py`, `tests/test_v3_phase3_migration.py`, `tests/test_v3_phase4_migration.py`, and `tests/test_v3_phase6_migration.py` (all pass on HEAD `40edbaf`; applying twice emits `[]` on second run).
- **Checksum integrity on HEAD (`40edbaf`):** `python migrate.py --check` -> `[migrate] Checksum verification passed.`
- **TCP Runtime DML Role (`scripts/setup_dml_role.sql`):** Verified via TCP (`sz_runtime_test@127.0.0.1:5432/storyzenic_erp_test_ver`, without `?host=`) across every phase's new tables (`meetings`, `webhook_receipts`, `calendar_watch_channels`, `assignment_rules`, `clickup_import_runs`, `clickup_import_issues`, `external_object_links`, `user_preferences`, `api_devices`, `api_refresh_tokens`, `api_idempotency_keys`) confirming `SELECT`/`INSERT` succeed while `DELETE FROM audit_log`, `DELETE FROM point_awards`, and `CREATE TABLE` are refused (`InsufficientPrivilege`). Additionally `test_057_dml_runtime_role_tcp_probe` passed inside `tests/test_v3_phase4_migration.py`.

---

## 3. Feature Flags & Adapter Defaults (`.env.example`)

Verified in `.env.example` (lines 335–345) on HEAD `40edbaf`:

```ini
335:QUICK_WINS_V3=off
338:BOARD_STATUS_MODEL=legacy
341:GAMIFICATION_ENGINE=off
343:CALENDLY_WEBHOOKS=off
345:CRM_UI=v2
```

- All 5 v3 feature flags default to `off` / `legacy` / `v2`, preserving v2 runtime behavior until explicitly enabled.
- All external adapters (`PushNotificationAdapter` FCM/APNs, ClickUp API client, Google Calendar, Calendly live webhooks, AI gateways, YouTube Data API) stay disabled/sandboxed by default with zero real external HTTP calls executed during automated tests.

---

## 4. Verification Outputs on HEAD (`40edbaf`)

### 4.1 All ERP v3 Suites (`pytest -q -rs tests/test_v3_*.py`)

Command:
```bash
PATH=/home/storyzenic/.venvs/sz-erp/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
ALLOW_INSECURE_DEV=1 \
SECRET_KEY=ci-test-secret-key-not-for-production-0001 \
INTEGRATION_ENCRYPTION_KEY=ci-test-encryption-key-not-for-production-0002 \
DEVICE_PUSH_SHARED_SALT=ci-test-device-salt-0003 \
TEST_DATABASE_URL='postgresql://storyzenic@localhost:5432/storyzenic_erp_test_ver?host=/var/run/postgresql' \
/home/storyzenic/.venvs/sz-erp/bin/pytest -q -rs tests/test_v3_*.py
```

Verbatim output:
```text
...............................................s........................ [ 37%]
.................................s...................................... [ 74%]
.................................................                        [100%]
=========================== short test summary info ============================
SKIPPED [1] tests/test_v3_phase0_migration.py:152: runs in the TEST_RUNTIME_DB_ROLE=1 suite
SKIPPED [1] tests/test_v3_phase1_migration.py:585: runs in the TEST_RUNTIME_DB_ROLE=1 suite
191 passed, 2 skipped in 258.29s (0:04:18)
```

### 4.2 RBAC Parity, Portal Teardown & Remediation 2 on HEAD (`40edbaf`)

Command:
```bash
pytest -q -rs tests/test_v2_rbac_parity.py tests/test_v2_portal_teardown.py tests/test_remediation2_e.py -k 'not test_r_e_04_application_statements_work_as_the_dml_role'
```

Verbatim output:
```text
..........................................                               [100%]
42 passed, 1 deselected in 157.34s (0:02:37)
```
*(Confirms `test_r_e_sql_review_table_matches_ruff_s608`, `test_every_env_var_read_by_the_code_is_in_env_example`, `test_migration_guide_and_readme_cover_every_migration_and_stale_claims_are_gone`, `ruff`, `bandit`, RBAC parity, and portal teardown pass on HEAD.)*

### 4.3 Linting, Security, S608 & Migration Check on HEAD (`40edbaf`)

- **`ruff check app worker.py sync_agent scripts tests migrate.py seed.py wsgi.py gunicorn.conf.py`:**
  ```text
  All checks passed!
  ```
- **`bandit -q -r app worker.py sync_agent scripts migrate.py seed.py wsgi.py gunicorn.conf.py -ll --baseline .bandit-baseline.json`:**
  Exit code `0` (`True`, zero unreviewed findings).
- **`ruff check --isolated --select S608 --output-format concise app`:**
  `Found 82 errors.` (exact 82/82 1:1 match with `docs/security/SQL_REVIEW.md`).
- **`python migrate.py --check`:**
  ```text
  [migrate] Checksum verification passed.
  ```
- **Template CSP & Hygiene:** `check_templates_csp.py` confirmed `0` inline `on*=` attributes across `templates/*.html` (only non-executable `<script type="application/ld+json">` in `public_site.html`). Windows `git check-ignore .env.local .env.production x.key sync_agent/sync_state.json` exited `0`.

### 4.4 Full Regression & WSL Environment Exclusions

- During Phase 0–6 stage exit gates, `tests/test_remediation_e.py` (except `test_e01_e06` and `test_e46`), `tests/test_v2_payroll_*.py`, `tests/test_v2_payslip_pdf.py`, `tests/test_v2_reconcile_scenarios.py`, `tests/test_v2_clickup_sync.py`, `tests/test_v2_crm_backfill.py`, `tests/test_v2_dedupe.py`, `tests/test_v2_scoring.py`, `tests/test_v2_outreach_caps.py`, `tests/test_v2_outreach_approval.py`, `tests/test_v2_sequence_stops.py`, `tests/test_v2_ai_fallback.py`, `tests/test_v2_ai_injection.py`, `tests/test_v2_automation_compat.py`, `tests/test_v2_automation_engine.py`, and `tests/test_nav_settings_calendar.py` all passed.
- **3 WSL Environment Exclusions:**
  1. `test_e01_e06_dml_role_script_grants_dml_but_not_ddl_or_history_deletes`: WSL PostgreSQL requires `?host=/var/run/postgresql` peer-auth for the `storyzenic` superuser role, which rejects socket connections as ephemeral `sz_*` test roles; verified instead via `psql -f scripts/setup_dml_role.sql` + TCP (`127.0.0.1:5432`, no `?host=`) DML probes as `sz_runtime_test`.
  2. `test_r_e_04_application_statements_work_as_the_dml_role`: Same WSL Unix socket peer-auth constraint; covered via the TCP DML probes above.
  3. `test_e46_gitignore_blocks_local_env_and_key_files`: Fails inside WSL worktree paths when `.git` is a Windows gitfile pointer; verified directly on Windows via `git check-ignore .env.local .env.production x.key sync_agent/sync_state.json` (exit `0`).

---

## 5. Playwright Visual & Functional Verification Screenshots (150 Artifacts)

All 150 PNG screenshots were verified on disk under `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\` across Dark & Light themes at Desktop (`1440x900`) and Mobile (`375x812`) with zero console errors, zero page errors, zero HTTP 5xx, and zero horizontal overflow (`scrollWidth == innerWidth`):

### Phase 0B (31 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\clients_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\clients_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\clients_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\clients_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\goals_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\goals_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\goals_edit_modal_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\goals_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\goals_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\overview_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\overview_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\overview_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\overview_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\palette_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\production_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\production_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\production_drawer_edit_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\production_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\production_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_hr_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_hr_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_hr_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_hr_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_rules_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_rules_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_rules_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\settings_rules_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\website_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\website_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\website_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase0b\website_light_mobile.png`

### Phase 1 (26 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\capacity_8w_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\capacity_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\capacity_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\capacity_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\capacity_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\production_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\production_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\production_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\production_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\production_task_view_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\settings_work_config_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\settings_work_config_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\settings_work_config_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\settings_work_config_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_my_week_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_my_week_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_my_week_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_my_week_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_reports_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_reports_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_reports_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_reports_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_team_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_team_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_team_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase1\time_team_light_mobile.png`

### Phase 2 (20 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\inbox_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\inbox_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\inbox_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\inbox_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\overview_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\overview_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\overview_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\overview_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_admin_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_admin_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_admin_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_admin_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_editor_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_editor_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_editor_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\points_editor_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\profile_points_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\profile_points_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\profile_points_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase2\profile_points_light_mobile.png`

### Phase 3 (17 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\calendar_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\calendar_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\calendar_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\calendar_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\crm_meetings_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\crm_meetings_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\crm_meetings_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\crm_meetings_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\integrations_calendly_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\integrations_calendly_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\integrations_calendly_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\integrations_calendly_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\site_hero_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\site_public_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\site_public_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\site_public_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase3\site_public_light_mobile.png`

### Phase 4 (4 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase4\integrations_clickup_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase4\integrations_clickup_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase4\integrations_clickup_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase4\integrations_clickup_light_mobile.png`

### Phase 5 (32 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\ai_queue_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\ai_queue_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\ai_queue_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\ai_queue_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_meetings_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_meetings_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_meetings_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_meetings_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_org_1_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_org_1_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_org_1_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_org_1_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_person_1_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_person_1_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_person_1_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_person_1_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_pipeline_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_pipeline_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_pipeline_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\crm_pipeline_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\outreach_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\outreach_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\outreach_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\outreach_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_admin_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_admin_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_admin_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_admin_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_pm_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_pm_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_pm_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase5\overview_pm_light_mobile.png`

### Phase 6 (20 files)
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\admin_approvals_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\admin_approvals_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\attendance_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\attendance_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\crm_pipeline_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\crm_pipeline_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\inbox_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\inbox_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\inbox_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\inbox_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\more_drawer_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\more_drawer_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\overview_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\overview_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\production_dark_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\production_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\production_light_desktop.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\production_light_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\time_dark_mobile.png`
- `C:\Users\hp\.gemini\antigravity\brain\6aa1d401-22c4-4134-80e8-513472374aed\screenshots\phase6\time_light_mobile.png`

---

## 6. Remaining External / Manual Operator Steps Before Production Cutover

1. **Calendly Paid Plan & Webhook Subscription (Q6):** Verify Calendly Standard+ workspace plan, create the inbound webhook subscription targeting `<APP_BASE_URL>/api/v1/webhooks/calendly`, and configure `CALENDLY_WEBHOOK_SIGNING_KEY` plus OAuth/PAT credentials in `/integrations`.
2. **Live ClickUp API/MCP Token & Cutover (D1):** Authorize the live ClickUp API token / MCP credentials in `/integrations`, run Step A (Inventory) and Step B (Mapping) sign-off, operate parallel drift monitoring (`run_clickup_drift_report`) for 2–4 weeks, and execute Step F (Cutover) only after observing 5 consecutive zero-drift days.
3. **Owner-Set Subtask Point Values (D7):** `subtask_types.points` defaults to `0`; the Owner must configure production subtask point values via the dual-control approval workflow before activating `GAMIFICATION_ENGINE=on`.
4. **Sakib Employee Code Confirmation (`055_points_ledger.sql`):** Confirm Sakib's canonical `employee_code` and verify/apply his custom incentive tier scheme (`200 -> 5000`, `250 -> 10000`) if his record was created post-migration.
5. **HR Policy Rule Values & Second-Person Approval (ADR-043):** Submit production HR policy values (`late grace` 15–20 min and `Friday lunch BDT`) and complete second-person dual-control approval before live payroll generation.
6. **Attendance/Payroll Engine Shadow Sign-Off & Gradual Flag Activation:** Complete a 1-month `ATTENDANCE_ENGINE=shadow` diff review and operator sign-off before switching `ATTENDANCE_ENGINE=v2` and `PAYROLL_ENGINE=v2`, then gradually activate `QUICK_WINS_V3=on`, `BOARD_STATUS_MODEL=v3`, `GAMIFICATION_ENGINE=shadow` -> `on`, `CALENDLY_WEBHOOKS=on`, and `CRM_UI=v3`.
