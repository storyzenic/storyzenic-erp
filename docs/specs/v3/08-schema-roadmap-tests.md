# 08. Schema, Settings, Roadmap and Tests

Migrations continue from 050. Every migration follows the v2 rules: numbered plain SQL, idempotent guards (`IF NOT EXISTS`, `ON CONFLICT DO NOTHING`), constraints added `NOT VALID` then validated, no DDL from the runtime role, grants updated in `scripts/setup_dml_role.sql`, financial history never deletable. Run each one on an empty database and on the legacy fixture (the v2 validation method recorded at the top of `docs/specs/v2/02-schema-migrations.md`).

## 8.1 Migrations

> **Numbering decided in ADR-039 (DECISIONS.md), in implementation order:** `051_v3_quick_wins.sql` (Phase 0, built), `052_work_status_v3`, `053_work_types_checklists`, `054_time_capacity_v3` (Phase 1), `055_points_ledger` (Phase 2), `056_scheduling` (Phase 3, alters `assignment_rules` from 051), `057_clickup_import` (Phase 4), `058_ux_api` (Phase 6, whatever is left). The file names below are the original sketch; their content still applies under the new numbers.

### 051_work_status_v3.sql (Phase 1)

- `work_statuses`: `key` PK, `label`, `color_dark`, `color_light`, `category` CHECK (`open, waiting_client, active, review, done, closed`), `sla_mode` CHECK (`not_started, running, paused, stopped`), `sort_order`, `is_active`. Seed the 10 rows of [03](03-production-clickup-parity.md) 3.1.
- `deliverables.status` TEXT REFERENCES `work_statuses(key)`; backfill from `stage` with the 3.2 mapping; then `SET NOT NULL`.
- `deliverable_stages.from_status`, `to_status` (nullable, filled for new rows).
- `status_transition_rules`: `role_code`, `from_status`, `to_status`, unique triple. Seed PM all moves, editor defaults from 3.3.
- `clients.task_prefix` (unique, 2 to 12 chars, uppercase), `deliverables.seq` with unique (`client_id`, `seq`); backfill seq by `created_at` per client and prefix from the client name.
- `tags`, `deliverable_tags`, `internal_task_tags`; backfill from bracketed `[tag]` text that the v2 bulk action appended to `notes`.
- Stage and status stay in step through the app's transition function while `BOARD_STATUS_MODEL=legacy`; add a test that fails on any mismatch.

### 052_work_types_checklists.sql (Phase 1)

- `work_types`: `key` PK, `label`, `points` NUMERIC(6,2) CHECK >= 0, `default_estimate_minutes`, `default_sla_hours`, `checklist_template_id` REFERENCES `checklist_templates`, `is_active`. Seed 3.4 values.
- `deliverables.work_type_key` REFERENCES `work_types`. Backfill `'YouTube Video'` and blanks to `long_form`, list every backfilled row in the migration report for PM review. **No points are created for anything delivered before go-live.**
- `subtask_types`: `key`, `label`, `points` (seed 0 until the owner sets them), `is_active`.
- `deliverable_subtasks`: add `subtask_type_key`, `estimate_minutes`, `points_override` (NULL or >= 0; set only through an approval).
- Seed checklist templates Long form, Short form, Demo in the existing `checklist_templates` and `checklist_template_items` (migration 048).

### 053_points_ledger.sql (Phase 2)

- `revisions`: add `cause` CHECK (`editor_error, client_change, scope_change, technical, other`), `cause_set_by`, `cause_set_at`, `fault_scope` JSONB (main assignee flag and subtask ids). CHECK: `cause_set_by` is not the faulted employee's user (enforced in the app, tested).
- `point_awards`: as [04](04-people-payroll-gamification.md) 4.8. Unique (`source_kind`, `source_id`, `employee_id`) for non-adjustment rows.
- `point_award_events`: append-only.
- Triggers: refuse DELETE on both tables; refuse UPDATE of `points`, `employee_id`, `source_*`; allow only the state moves in 4.8.
- `incentive_schemes` (`id`, `name`, `employee_id` NULL for default, `effective_from`), `incentive_tiers` (`scheme_id`, `label`, `min_points`, `amount_bdt`), unique (`scheme_id`, `min_points`). Seed the default scheme and Sakib's scheme only after the owner confirms the employee record (seed by employee code, skip if absent).
- Grants: runtime role gets SELECT, INSERT, UPDATE on these tables and no DELETE. Add them to the financial-history list in `docs/security/SECURITY_MODEL.md`.
- Code, same phase: add `points_adjustment` and `incentive_scheme_change` to `APPROVAL_ENTITY_MODULE` (`app/approvals.py:53`), module `people`.

### 054_time_capacity_v3.sql (Phase 1)

- `time_entries.source` CHECK gains `auto`. Add `subtask_id` (subtask entries also carry `deliverable_id` for rollup; CHECK `subtask_id IS NULL OR deliverable_id IS NOT NULL`), `replaces_entry_id`, `auto_stopped`.
- `timesheet_weeks`: `employee_id`, `week_start`, `status` (`open, submitted, approved, reopened`), `approved_by`, unique (`employee_id`, `week_start`).
- `employee_capacity`: `employee_id`, `weekday` 0 to 6, `minutes`, `effective_from`. `capacity_overrides`: `employee_id`, `on_date`, `minutes`, `reason`. Seed from `employees.weekly_capacity_hours` spread over the working days.

### 055_scheduling.sql (Phase 3)

- `meetings`: `provider` (`calendly, google_calendar, manual`), `external_uri`, unique (`provider`, `external_uri`), `event_type_name`, `starts_at`, `ends_at`, `status` (`scheduled, canceled, no_show, completed`), `host_user_id`, `lead_id`, `person_id`, `organization_id`, `join_url`, `cancel_url`, `reschedule_url`, `answers_json`, `utm_json`, `rescheduled_from_id`, timestamps. URLs validated as https.
- `webhook_receipts`: `provider`, `receipt_key`, unique pair, `payload_sha256`, `received_at`. Pruned after 90 days by the worker (not financial).
- `calendar_watch_channels`: `user_id`, `provider`, `calendar_id`, `channel_id` unique, `resource_id`, `token_hash`, `expires_at`, `sync_token_encrypted`.
- `assignment_rules`: `module`, `name`, `condition_json`, `strategy` (`round_robin, load_balance`), `user_pool` (array of user ids or a role code), `last_assigned_user_id`, `is_active`.
- `external_object_links.provider` CHECK gains `calendly`; `entity_kind` gains `meeting`.

### 056_clickup_import.sql (Phase 4)

- Reuse `external_object_links` (migration 049) as the id map; extend `entity_kind` with `subtask`, `checklist_item`, `comment`, `time_entry`.
- `clickup_import_runs`: `status`, `phase` (A to F of 3.9), `cursor_json` for resume, `counts_json`, `started_at`, `finished_at`, `error`.
- `clickup_import_issues`: `run_id`, `remote_id`, `kind`, `message`, `resolved_at`.

### 057_ux_api.sql (Phases 0 and 6)

- `user_preferences`: `user_id` PK, `theme`, `density`, `pinned_items` JSONB, `default_views` JSONB (check first whether v2 stores theme elsewhere and reuse it).
- `archived_at`, `archived_by` on goals, key results, internal tasks, organizations, people, deals where missing.
- `api_devices`: `user_id`, `device_id`, `platform`, `push_token_encrypted`, `last_seen_at`, `revoked_at`.

## 8.2 Settings and flags

New module settings with their required classification (CLAUDE.md rule 7):

| Key | Class | Default |
|---|---|---|
| `production.auto_timer` | Immediate | `true` |
| `production.auto_assign` | Immediate | `false` |
| `production.stale_hours` | Immediate | `{"in_progress": 8, "in_review": 4}` |
| `crm.first_response_hours` | Immediate | `2` |
| `crm.free_mail_domains` | Immediate | common list |
| `onboarding.start_on` | Immediate | `"deposit"` |
| `gamification.auto_confirm_days` | Financial | `7` |
| `gamification.enabled` | Financial | `false` |
| Work type points, subtask type points, incentive schemes | Financial (approval, Owner on one side) | seeds above |

Feature flags (env, each added to `.env.example`, or `tests/test_remediation_e.py` fails):

| Flag | Values | Default |
|---|---|---|
| `QUICK_WINS_V3` | `off`, `on` | `off`; Phase 0 edits, goal/KR archive, website lead intake, HR rule values form (ADR-040) |
| `BOARD_STATUS_MODEL` | `legacy`, `v3` | `legacy` until Phase 1 sign-off |
| `GAMIFICATION_ENGINE` | `off`, `shadow`, `on` | `off`; `shadow` computes and shows points without payroll lines |
| `CRM_UI` | `v2`, `v3` | `v2` until Phase 5 sign-off |
| `CALENDLY_WEBHOOKS` | `off`, `on` | `off` |

## 8.3 Roadmap

Sizes are rough implementation chats: S = 1, M = 2 to 3, L = 4 or more.

| Phase | Scope | Depends on | Size |
|---|---|---|---|
| **0. Quick wins** | Editable-field framework; deliverable `PATCH`; goal and KR edit UI on `decide()`; client edit; website contact to deal with assignment rule (small part of 055); sidebar regroup and Ctrl+K palette; HR rule values set (grace, Friday lunch). | none | M |
| **1. Board v3** | 051, 052, 054. Status model, card, task view, typed subtasks, checklists, task codes, tags, auto and manual time, My week, Workload. | 0 | L |
| **2. Gamification and engine cutover** | 053. Revision cause, points ledger, tiers, leaderboard, profile tab, payroll line. Attendance shadow month then v2; payroll v2. | 1 | M |
| **3. Scheduling** | 055. Calendly webhook, meetings, prep and outcome tasks, Google two-way, "Get a call" on the site. | 0 | M |
| **4. ClickUp import and retirement** | 056. Steps A to F. Inventory and mapping (A, B) can start during Phase 1; import needs Phase 1 live. | 1 | M plus 2 to 4 weeks parallel run |
| **5. CRM and chains** | Sales navigation, deal board and record page, sequences page, AI Queue, Overview tiles, chains A to D, weekly CEO report. | 0, 3 | L |
| **6. Mobile and API** | 057. Responsive core flows, bottom nav, installable shell, `/api/v1` coverage, token auth for apps, OpenAPI. | 1, 5 | M |

Suggested order: 0 → 1 → (2 and 3 in parallel) → 4 → 5 → 6.

## 8.4 Tests

Every phase keeps the existing gates green: `pytest`, `ruff check ...`, `bandit ... --baseline .bandit-baseline.json`, the S608 list in `docs/security/SQL_REVIEW.md`, and migrations on an empty and a legacy database.

Phase 0:

- Each editable field: allowed role saves, scope `own` cannot edit others, unknown field 400, stale `updated_at` 409, audit row written in the same transaction.
- Goals: manager with `team` scope edits a team goal; editor cannot; KR target change logged.
- Website contact: new email creates person, organization, deal, owner and task; repeat email reuses the person and open deal; free mail domain creates no organization; spam path creates no deal; round robin skips a person on leave.

Phase 1:

- Mapping: each of the 7 v2 stages backfills to the right status (fixture per stage).
- Rules from 3.3, one test each: footage link needed for `to_do`; QC gate on `in_review → delivered`; SLA pauses on `delivered` and `on_hold` and extends `due_at` by the paused time; revision count only from `delivered`; internal fix never counts; overage blocks leaving `in_revision`; WIP note; pay item on `completed`; reopening `completed` voids the pay item.
- Role transition rules: editor cannot move to `completed`; PM can.
- Timer: auto start for the assignee only; PM drag notifies instead; one running timer; stops on leaving active statuses, on reassign, on check-out; edit creates void plus replacement atomically; old-week edit needs approval.
- Workload: capacity excludes Friday, holidays, approved leave and meetings; load spreads remaining estimate across working days; drag reassign stops the old timer.
- UI: no inline `on*=` handlers in new templates (existing CSP tests), status chips pass contrast in both themes.

Phase 2:

- Points: R1 to R12 from 4.2, one test each. Tier: 39 → none, 40 → 2,000, 79 → 7,000, 100 → 13,000; Sakib's scheme 205 → 5,000, 250 → 10,000. Only highest tier pays. Provisional at cutoff rolls to next month. Red-flag block holds the incentive line. Payroll void releases awards.
- Ledger triggers: DELETE refused; UPDATE of points refused; illegal state move refused (owner role probes, as in the v2 validation run).
- Runtime role: no DELETE on point tables.
- Leaderboard JSON for a normal user contains no amounts for others.
- Attendance shadow: legacy vs v2 diff report generated; zero unexplained diffs before switching.

Phase 3:

- Calendly signature: valid passes; wrong key, altered body, old timestamp all 401; duplicate delivery processed once.
- `invitee.created`: new person, existing person with open deal, host mapping, prep and outcome tasks at the right times (Asia/Dhaka display, UTC storage).
- Reschedule pair links meetings; cancel and no-show create follow-ups.
- Google: watch renewal picks channels expiring within 48 hours; invalid sync token triggers a full resync; Calendly-created Google event dedupes to one meeting.
- No real HTTP in tests (adapters disabled, fixtures only).

Phase 4:

- Importer against recorded ClickUp fixtures: closed tasks and subtasks included; comments paged; idempotent re-run creates nothing new; resume from cursor after a simulated 429; rate pacing stays under 80 per minute; attachments stored as links only.
- Drift report flags a status mismatch and a missing task.

Phase 5:

- Deal board stage with required fields opens the form; deal with no next activity shows red.
- Chain A end to end on a fixture: signed proposal → client, project, deliverables with working-day dates, PM, draft invoice, welcome draft in AI Queue, nothing sent.
- Chain B stale and feedback-overdue nudges fire once per window.
- Chain C payroll draft includes overtime, Friday pay and lunch, late penalty, per-project items and points incentive, and cannot approve itself.
- Chain D enrolment respects caps and unsubscribes.

Phase 6:

- Core flows at 375 px (Playwright screenshots): no horizontal scroll, tap targets at least 44 px.
- Every core flow has a JSON endpoint with the shared error shape, cursor pagination and idempotency key handling.
- Service worker caches no API responses.

## 8.5 Definition of done per phase

1. Migrations pass on empty and legacy databases; runtime role probes pass.
2. Tests above written first and passing; full suite green; ruff and bandit clean.
3. Feature flag defaults to the old behaviour until owner sign-off.
4. `docs/CHANGELOG.md`, `PROGRESS.md`, `DECISIONS.md` (new ADR per decision), `.env.example`, and the SOPs (`docs/sop/en`, `docs/sop/bn`) updated.
5. Browser check of every changed page in dark and light, desktop and 375 px, with screenshots in the PR.
6. Nothing pushed to `main`, merged or deployed without the owner's approval.
