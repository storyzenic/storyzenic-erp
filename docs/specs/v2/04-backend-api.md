# 4. Backend: Blueprints, Routes, Worker Jobs, Automation v2, MCP

## 4.0 Rules for every new route

These are the repository's existing rules from `CLAUDE.md`, restated so a reviewer can check each route against them.

| Concern | Rule |
|---|---|
| Auth | `@require_module(module, action)` from `app/rbac.py`, which calls `decide()` from 3.6 once `RBAC_ENGINE=dynamic` |
| Step-up | `@require_recent_auth` on every approve, verify, unblock, role, settings, payout method and export route |
| Body | `get_json_object()`; strings through `app/safe_input.py` validators; unknown keys rejected with 400 |
| Writes | One `db_cursor(commit=True)` per request. `log_audit(..., cur=cur)` inside the same transaction |
| Dual control | Financial writes create an `approvals` row and return HTTP 202 with `approval_id`. Each new `entity_type` is registered in `APPROVAL_ENTITY_MODULE` in `app/approvals.py` |
| Idempotency | `Idempotency-Key` header accepted on every POST that creates rows; stored the way `mcp_server._idempotent_store` already does |
| Records | Any route taking an id checks `can_access_entity` (`app/entity_access.py`) after the module check |
| Errors | `{"error": "<message>", "code": "<snake_case>"}`. 400 validation, 403 permission, 404 not found or out of scope (never reveal existence), 409 state conflict, 422 business rule, 429 throttled |
| Lists | `?limit=` (max 200) and `?cursor=` (opaque, base64 of the last sort key). No offset paging on tables expected to grow |
| Outbound HTTP | `safe_http_request` only |
| Links | `is_valid_external_link` plus `production.allowed_link_domains` for every URL a user can type |
| Templates | No inline handlers, nonce on inline scripts, `data-click` actions |

## 4.1 Blueprint map

19 blueprints are registered today in `app/__init__.py:397-434`, counting `auth_bp` and `mcp_bp`. v2.0 removes one, adds five and extends nine.

| Blueprint | File | Status | Module keys |
|---|---|---|---|
| `portal_bp` | `app/blueprints/portal.py` | **Removed** (3.7) | |
| `people_bp` | `app/blueprints/people.py` | New | `people` |
| `goals_bp` | `app/blueprints/goals.py` | New | `goals` |
| `work_bp` | `app/blueprints/work.py` | New | `production`, `time` |
| `outreach_bp` | `app/blueprints/outreach.py` | New | `outreach` |
| `ai_bp` | `app/blueprints/ai_center.py` | New | `ai` |
| `attendance_bp` | existing | Extended | `attendance` |
| `payroll_bp` | existing | Extended | `payroll` |
| `crm_bp` | existing | Extended | `crm` |
| `bi_bp` | existing | Extended with Executive Overview | `overview`, `bi` |
| `enterprise_bp` | existing | Automation v2 (guarded by `admin`, as `/automations` is today), nested wiki | `admin`, `wiki` |
| `integrations_bp` | existing | Slack events, ClickUp webhook, inbound webhooks | `integrations` |
| `settings_hub_bp` | existing | Settings Hub v2, Role Builder | `settings` |
| `production_bp` | existing | Priority, milestones, checklists in the deliverable drawer | `production` |
| `core_bp` | existing | Command palette search, My Inbox (4.2.13) | `inbox` |

Shared services live outside blueprints so routes, worker jobs and MCP tools call the same code:

| Module | Responsibility |
|---|---|
| `app/attendance_engine.py` | `reconcile_day`, channel adapters, late streak, overtime, off-day awards (3.1 to 3.4) |
| `app/red_flags.py` | Scan, transitions, unblock, hold release (3.5) |
| `app/payroll_engine.py` | Rates, lines, draft build, rebuild, finalize (3.3) |
| `app/policy.py` | Policy lookup, settings to policy version, validation |
| `app/permissions.py` | `decide`, scope resolvers, Role Builder guardrails (3.6). `app/rbac.py` keeps the decorators |
| `app/work_service.py` | Tasks, dependencies and date cascade, timer, templates |
| `app/goal_metrics.py` | Metric registry for key results |
| `app/crm_service.py` | Organizations, people, dedupe, scoring, pipeline moves |
| `app/outreach_engine.py` | Mailbox caps, send scheduling, IMAP sync, reply classification rules |
| `app/ai_center.py` | Job queue, prompt templates, provider calls through the existing `AIGatewayAdapter`, fallbacks |
| `app/automation_engine.py` | Extended in place for v2 (4.3) |
| `app/clickup_sync.py` | Two-way sync, extracted from `calendar_sync.sync_clickup_tasks` |

## 4.2 Routes

Permission column: `module.action`. **R** = `@require_recent_auth`. **A** = returns 202 and creates an `approvals` row. **I** = honours `Idempotency-Key`.

### 4.2.1 People and profiles (`people_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/people` | `people.view` | Directory, filtered by scope |
| GET | `/people/<employee_id>` | `people.view` | Profile page. Tabs: overview, skills, attendance, compensation, documents, goals. Compensation tab hidden when the viewer lacks `payroll.view` at a scope covering the employee, or when the salary block applies (3.5.3) |
| PATCH | `/people/api/<employee_id>` | `people.edit` | Display name, bio, department, manager, workstation, language. Manager change runs the cycle trigger |
| POST | `/people/api/<employee_id>/avatar` | `people.edit` or self | Multipart, one file. See 4.2.2 |
| DELETE | `/people/api/<employee_id>/avatar` | `people.edit` or self | Sets status `removed` |
| GET | `/people/avatars/<sha256>.webp` | logged in | Served from the app volume with `Cache-Control: private, max-age=86400`, `X-Content-Type-Options: nosniff` |
| PUT | `/people/api/<employee_id>/skills` | `people.edit` or self (levels only for self) | |
| POST | `/people/api/<employee_id>/identity-docs` | `people.approve` R I | Encrypts the number, stores last 4 |
| GET | `/people/api/<employee_id>/identity-docs/<id>/reveal` | `people.approve` R | Returns the decrypted number once, writes `audit_log` `identity_doc_revealed` |
| POST | `/people/api/<employee_id>/payout-methods` | `people.edit` or self R A I | Creates a `pending` row; activation needs a second user. Entity type `employee_payout_method` |
| POST | `/people/api/<employee_id>/emergency-contacts` | `people.edit` or self | |
| GET | `/people/api/departments` | `people.view` | |
| POST | `/people/api/departments` | `people.manage_settings` | |
| GET | `/people/red-flags` | `people.approve` | Open and held flags, newest first |
| POST | `/people/api/red-flags` | `people.approve` R | Manual flag, `flag_type` `manual_hr` or `policy_breach` |
| POST | `/people/api/red-flags/<id>/confirm` | `people.approve` R | `held_outage` → `open` |
| POST | `/people/api/red-flags/<id>/unblock` | `people.approve` R | Body: `category`, `absence_treatment`, `reason`, optional `punch_correction_id` (3.5.4) |
| POST | `/people/api/red-flags/<id>/void` | `people.approve` R | |
| POST | `/people/api/red-flags/<id>/respond` | self | Employee acknowledgement and free-text response |

### 4.2.2 Avatar upload pipeline

The only binary upload in the product. Every step is mandatory and tested.

1. `MAX_CONTENT_LENGTH` for this route only: 600 KB. Larger requests get 413 before parsing.
2. Exactly one part named `avatar`. Sniff magic bytes: JPEG `FF D8 FF`, WebP `RIFF....WEBP`. The declared content type is ignored.
3. Decode with Pillow in a `ProcessPoolExecutor` worker with a 3 s timeout and `Image.MAX_IMAGE_PIXELS = 16_000_000`. Any decoder error returns 422.
4. Re-encode: `ImageOps.exif_transpose`, centre-crop to square, resize to 512 × 512, save as WebP quality 82 with no metadata (EXIF, XMP and ICC dropped). The original bytes are discarded and never written to disk.
5. Reject the result if it exceeds 512 KB (the database CHECK also enforces it).
6. Write to `/data/avatars/<sha256>.webp` with `O_EXCL`, insert `employee_avatars`, mark the previous active row `replaced`, set `employees.avatar_id`, audit.

`requirements.txt` gains `Pillow` (pinned). The app container's 2 GB limit absorbs one 16 MP decode at a time; the process pool has one worker.

### 4.2.3 Attendance (`attendance_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/attendance` | `attendance.view` | Existing page gains state badges and conflict flags |
| GET | `/attendance/api/days` | `attendance.view` | Scoped list with `verification_state`, `conflict_flags`, channel keys |
| POST | `/attendance/api/check` | `attendance.create` (own) | Web channel check-in or check-out. Writes `attendance_raw_events` via the `web` adapter. 404 when the channel is disabled |
| GET | `/attendance/api/channels` | `attendance.manage_settings` | Registry with health |
| PATCH | `/attendance/api/channels/<id>` | `attendance.manage_settings` R | Role, priority, enable, config. Secrets through `crypto_vault`. Changing the primary channel is FINANCIAL (A) because it changes how lateness is measured |
| GET/POST | `/attendance/api/identities` | `attendance.manage_settings` R | Link an employee to a Slack or Telegram subject with `valid_from` |
| POST | `/attendance/api/outages` | `attendance.manage_settings` R | HR-declared outage |
| GET | `/attendance/api/late-explanations` | `attendance.view` | Own list, or review queue with `attendance.approve` |
| POST | `/attendance/api/late-explanations` | `attendance.create` (own) I | No deadline. 422 when the day has `late_minutes = 0` |
| POST | `/attendance/api/late-explanations/<id>/decide` | `attendance.approve` R | `excused` or `unexcused` with note |
| POST | `/attendance/api/late-explanations/<id>/withdraw` | submitter | |
| GET | `/attendance/api/overtime` | `attendance.view` | Own candidates, or approval queue |
| POST | `/attendance/api/overtime/<id>/decide` | `attendance.approve` R | `approved_minutes` or reject with note |
| POST | `/attendance/api/overtime/bulk-decide` | `attendance.approve` R | Max 50 ids, all-or-nothing |
| GET | `/attendance/api/off-day-awards` | `attendance.view` | |
| POST | `/attendance/api/off-day-awards/<id>/verify` | `attendance.approve` R | `hr_verified` or `rejected` |
| POST | `/attendance/api/corrections` | existing | Accepts `correction_type = 'channel_conflict'` |
| GET | `/attendance/api/streaks/<employee_id>` | `attendance.view` | Current counter, live penalties, the dates behind each |

### 4.2.4 Payroll (`payroll_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| POST | `/payroll/api/runs` | `payroll.create` R I | **Changed:** creates a `draft`, never a finalized run (D11) |
| GET | `/payroll/api/runs/<id>` | `payroll.view` | Run, totals, warnings, per-employee lines |
| POST | `/payroll/api/runs/<id>/rebuild` | `payroll.create` R | Forces a rebuild now |
| POST | `/payroll/api/runs/<id>/verify` | `payroll.approve` R | 422 on any blocking warning |
| POST | `/payroll/api/runs/<id>/approve` | Super Admin R | **Changed:** finalizes (3.3.5). The old "approve means paid" behaviour moves to `/disburse` |
| POST | `/payroll/api/runs/<id>/disburse` | `payroll.approve` R | Existing disbursement logic, skipping held payslips |
| POST | `/payroll/api/runs/<id>/void` | existing | Unchanged guards |
| GET | `/payroll/api/holds` | `payroll.approve` | Held payouts with statutory deadline |
| POST | `/payroll/api/holds/<id>/pay` | `payroll.approve` R | Only when `released`. Posts the disbursement journal |
| GET | `/payroll/payslips/<id>.pdf?lang=en\|bn\|bilingual` | `payroll.view` scoped | 4.2.5 |
| GET | `/payroll/api/policy` | `payroll.view` | Current and upcoming policy versions |

### 4.2.5 Bangla payslip PDF

`app/pdf_engine.py` changes (D9):

- Register `HindSiliguri-Regular.ttf` and `HindSiliguri-SemiBold.ttf` from `static/fonts/` (OFL), keep Inter for Latin.
- `pdf.set_text_shaping(use_shaping_engine=True, script="beng", language="ben")` for Bangla runs. `uharfbuzz` is added to `requirements.txt`, pinned.
- Numerals: Bangla mode renders amounts with Bangla digits (০১২৩৪৫৬৭৮৯) and the lakh grouping used in Bangladesh (`1,23,456.00`). English mode uses Western digits and the same grouping.
- Layout: one A4 page per payslip. Header with company name in both scripts, employee block, a lines table generated from `payroll_run_lines` with the arithmetic column (`quantity × rate × multiplier`), totals, held notice when `payout_held`, footer with `lines_sha256` (first 12 characters) for tamper checks.
- Golden test: render a fixed fixture to PNG at 150 dpi, compare against a committed reference with a perceptual diff threshold. A shaping regression (broken conjuncts such as ক্ষ or ন্ত) fails CI.

### 4.2.6 Goals (`goals_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/goals` | `goals.view` | Tree by period, roll-up bars |
| POST | `/goals/api/goals` | `goals.create` | Company-level goals: Super Admin only |
| PATCH | `/goals/api/goals/<id>` | `goals.edit` | Owner or Super Admin |
| POST | `/goals/api/goals/<id>/key-results` | `goals.edit` | `metric_key` must exist in the registry; params validated by the metric's schema |
| POST | `/goals/api/key-results/<id>/checkins` | `goals.edit` | Manual metrics only. Auto metrics return 409 |
| GET | `/goals/api/metrics` | `goals.view` | Registry listing with parameter schemas |

Roll-up: KR progress = `clamp((current - baseline) / (target - baseline), 0, 1)` for `increase` and `decrease` (the signs cancel), and `1` or `0` for `maintain` depending on whether `current` is within the metric's tolerance. Goal progress = weighted mean of its KRs and child goals (child goal weight 1). Computed on read, never stored.

### 4.2.7 Work management (`work_bp`, `production_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/production` | `production.view` | Existing page, now rendered with the five views: `?view=board\|list\|table\|gantt\|calendar&saved=<id>`. The URL stays so bookmarks keep working |
| GET | `/time` | `time.view` | Timesheet: week grid of `time_entries`, running timer, scoped team view for `team` and `all` |
| GET | `/work/api/items` | `production.view` | One query layer for all five views. Filters: assignee, client, project, stage, priority, due range, type, tags. Sort and group keys from an allow-list |
| GET/POST/PATCH/DELETE | `/work/api/saved-views[/<id>]` | `production.view` | Owner edits; role sharing needs `production.manage_settings` |
| POST | `/work/api/tasks` | `production.create` | Internal task |
| PATCH | `/work/api/tasks/<id>` | `production.edit` | |
| POST | `/work/api/subtasks` | `production.edit` | Parent is a deliverable or internal task |
| PATCH | `/work/api/rank` | `production.edit` | Board drag. Body `{kind, id, before_id, after_id}`; new rank is the midpoint, rebalanced when the gap drops below 1e-6 |
| POST | `/work/api/bulk` | `production.edit` | `{action: assign\|set_priority\|set_due\|shift_working_days\|add_tag, ids: [...]}`, max 200 ids, one transaction, one `audit_log` row per record. Stage moves are not bulk actions because each runs the stage guards |
| POST | `/work/api/dependencies` | `production.edit` | Cycle check in the DB trigger; 422 with the cycle path |
| POST | `/work/api/dependencies/preview-cascade` | `production.edit` | Dry run of a date shift (4.2.8) |
| POST | `/work/api/checklists/<deliverable_id>/items/<item_id>/toggle` | `production.edit` | |
| POST | `/work/api/templates/<id>/instantiate` | `production.create` I | Project + start date; creates every item in one transaction |
| POST | `/work/api/timer/start` | `time.create` | 409 when a timer is already running (unique index) |
| POST | `/work/api/timer/stop` | `time.create` | |
| POST | `/work/api/time-entries` | `time.create` | Manual entry, max 16 h, not in the future |
| POST | `/work/api/time-entries/<id>/void` | `time.approve` or self within 24 h | Reason required |
| GET | `/work/api/time-in-status` | `production.view` | From `v_deliverable_time_in_status`; p50 and p90 per stage |

**QC gate.** `advance_deliverable_stage` (shared by the UI, MCP and ClickUp sync) refuses `internal_qc → client_review` while any required checklist item for the current revision round is unchecked. A user with `production.approve` can override with a reason of at least 15 characters, which inserts a `deliverable_qc_overrides` row. Existing SLA pause and revision overage logic run unchanged after the gate.

**Legacy hours.** The existing log-hours action writes a `time_entries` row with `source = 'legacy_log_hours'`, so capacity and profitability read one table.

### 4.2.8 Friday-aware date cascade

When a blocker's due date moves by `Δ` working days, every downstream item moves by the same `Δ`, computed on the working calendar (Friday and `holidays` skipped). Algorithm: topological order over `task_dependencies` from the changed node; for each blocked item, `new_start = max(current_start, add_working_days(blocker_due, lag + 1))`, `new_due = add_working_days(new_start, duration)`. The preview endpoint returns the full change list. The apply step requires confirmation when any item would pass its client `due_at`, and never moves a deliverable whose stage is `final_delivery`.

### 4.2.9 CRM (`crm_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/crm/organizations` | `crm.view` | Table view with tier, niche, LTV, owner |
| POST | `/crm/api/organizations` | `crm.create` I | Returns 409 with `dedupe_candidates` on domain, YouTube channel id or channel URL match; `?force=1` with a reason creates anyway |
| PATCH | `/crm/api/organizations/<id>` | `crm.edit` | |
| POST | `/crm/api/organizations/<id>/merge` | `crm.approve` R | Merges into target: moves people, leads, clients, activities; sets `merged_into_id`; audit with both snapshots |
| GET/POST/PATCH | `/crm/api/people[/<id>]` | `crm.*` | Email uniqueness on the lower-cased address |
| GET | `/crm/api/dedupe` | `crm.view` | Open candidates |
| POST | `/crm/api/dedupe/<id>/decide` | `crm.approve` | `merge` or `dismiss` |
| GET | `/crm/pipeline` | `crm.view` | Kanban by stage with weighted value and aging badges |
| POST | `/crm/api/leads/<id>/move` | `crm.edit` | Validates `required_fields` of the target stage and `next_action` when the stage requires it. Entering `won` also needs a signed `esign_requests` row for one of the lead's proposals or a paid deposit invoice, checked in `crm_service.move_lead`. Writes `lead_stage_history`; fires `lead.stage_changed` |
| GET/POST/PATCH | `/crm/api/scoring-rules[/<id>]` | `crm.manage_settings` | |
| GET | `/crm/api/leads/<id>/score` | `crm.view` | Latest snapshot with breakdown |

**Lead score.** `score = clamp(Σ points of matching active rules, 0, 100)`. Attributes are dotted paths into a fixed lead context (`organization.subscriber_tier`, `organization.niche`, `organization.upload_cadence_per_month`, `lead.estimated_budget_usd`, `lead.source`, `person.email_unverified`, `engagement.replied_30d`, ...). The breakdown lists every rule that matched and its points. A snapshot is written only when the score or `rules_sha256` changes.

**Dedupe keys.** Organization: lower-cased registrable domain, YouTube channel id `UC` + 22 characters, normalised channel URL (`https`, no `www`, no trailing slash, handle lower-cased). Person: lower-cased email. Lead: same organization plus an open stage. Fuzzy name matching is out of scope for v2.0.

### 4.2.10 Outreach and inbox (`outreach_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET/POST/PATCH | `/outreach/api/mailboxes[/<id>]` | `outreach.manage_settings` R | Credentials through `crypto_vault`. Enabling runs a DNS check first and refuses on any `fail` |
| POST | `/outreach/api/mailboxes/<id>/pause` | `outreach.edit` | |
| GET | `/outreach/api/dns/<domain>` | `outreach.view` | Latest SPF, DKIM, DMARC, MX result |
| GET | `/outreach` | `outreach.view` | Tabs: draft review queue, sequences, mailboxes and DNS health |
| PATCH | `/outreach/api/drafts/<id>` | `outreach.edit` | Edit resets approval (DB trigger) |
| POST | `/outreach/api/drafts/<id>/approve` | `outreach.approve` | Stores `approved_content_sha256`. The approver may be the creator for human-written drafts; AI drafts need a human approver by definition |
| POST | `/outreach/api/drafts/<id>/reject` | `outreach.approve` | |
| GET | `/outreach/inbox` | `outreach.view` | Unified email threads (Unibox), `needs_reply` first, scoped to the user's mailboxes and leads unless `all` |
| POST | `/outreach/api/threads/<id>/categorize` | `outreach.edit` | Human category overrides AI and rules |
| POST | `/outreach/api/threads/<id>/reply` | `outreach.create` | Creates an `outreach_drafts` row with `origin = 'human'`, then the same approval and send path |

**Send path.** Only the worker sends. A draft is sendable when `status = 'approved'` and `sha256(subject + body) == approved_content_sha256`. The sender picks a mailbox from the sequence pool that is enabled, `healthy` or `unknown`, inside its send window in its own time zone, under today's cap, and at least `min_gap_seconds` since its last send. It increments `outreach_send_counters` with `UPDATE ... SET sent_count = sent_count + 1 WHERE sent_count < :cap RETURNING`, so two workers cannot overshoot. Every message carries `List-Unsubscribe` and `List-Unsubscribe-Post` headers pointing at the existing `/api/v1/webhooks/email/unsubscribe/<token>` route.

**Stop rules.** An inbound reply on a thread linked to an enrollment stops it with `replied`. A bounce stops it with `bounced` and marks the address. An unsubscribe stops every enrollment for that address. Three hard bounces in 24 hours on one mailbox set `health = 'paused'`.

### 4.2.11 AI Command Center (`ai_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/ai` | `ai.view` | Queue, review, spend this month |
| POST | `/ai/api/jobs` | `ai.create` I | `job_type`, `entity_kind`, `entity_id`. Dedupe by the in-flight unique index |
| POST | `/ai/api/jobs/<id>/approve` | `ai.approve` | Applies the output: enrichment fields to the organization, draft text to `outreach_drafts` (still `pending_review`), summary to chatter |
| POST | `/ai/api/jobs/<id>/reject` | `ai.approve` | Note required |
| GET | `/ai/api/budget` | `ai.view` | Spend vs `ai.monthly_budget_usd` |

Rules the code enforces:

- Approving an AI job never sends anything. An outreach draft created from it still needs its own approval in the `/outreach` review queue.
- Every job's input is built from database fields only, wrapped with the existing `_untrusted()` pattern from `app/mcp_server.py`, and prefixed with a system instruction that the content is data. Fetched web pages are not part of v2.0 inputs. `evidence_urls` are links a human opens.
- Public channel statistics come from the YouTube Data API v3 (`channels.list`, `playlistItems.list`, `videos.list`) through a new `youtube_data` provider in the adapter catalogue (`app/adapters/__init__.py`, category `crm`, API key only), called with `safe_http_request` and capped by `crm.youtube_daily_quota_units`. The worker step `youtube_metrics_refresh` writes `subscriber_count`, `upload_cadence_per_month`, `avg_video_minutes` and `metrics_refreshed_at` on organizations with a `youtube_channel_id`. AI jobs read those stored fields, never the raw API response. Without a key the fields stay manual.
- Output must parse against a per-template JSON schema. A parse failure is a `failed` job, not partial data.
- Provider calls go through `AIGatewayAdapter` (`app/adapters/__init__.py`, providers `gemini`, `claude`, `grok`) with the default model chosen per provider in the Settings Hub. The current adapter only records events; v2.0 adds the HTTP call through `safe_http_request` with a 30 s timeout.
- **No-key fallback.** When the gateway is disabled or the monthly budget is spent, jobs complete as `fallback_done` with deterministic output: enrichment from stored fields, outreach drafts from the sequence template with merge fields, reply classification from rules (`ooo` by auto-reply headers, `bounce` by DSN, `unsubscribe` by keywords). The UI labels them "Template" instead of "AI".
- Cost is recorded per job from the provider's usage fields. The worker refuses to start a job that would push the month over budget.

### 4.2.12 Settings Hub and Role Builder (`settings_hub_bp`)

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/settings` | `settings.view` | Sections: Company, Office and Attendance, HR Policy, Payroll, Roles, Channels, Integrations, Automations, Outreach, AI, Appearance |
| PATCH | `/settings/api/<module>/<key>` | `<module>.manage_settings` R | Existing path. IMMEDIATE keys apply; FINANCIAL keys return 202 A |
| POST | `/settings/api/hr/policy-versions` | `payroll.manage_settings` R A | Bundles several `hr.*` changes and an `effective_from` into one approval. On approval a `hr_policy_versions` row is inserted |
| POST | `/settings/api/hr/policy-versions/simulate` | `payroll.manage_settings` | Runs the payroll engine in a rolled-back transaction for a chosen past month with the proposed policy and returns the per-employee delta. Writes nothing. The approval request embeds this result so the checker sees the money impact |
| GET | `/settings/roles` | Super Admin | Role list and matrix editor |
| POST | `/settings/api/roles` | Super Admin R | Create or clone |
| PUT | `/settings/api/roles/<id>/permissions` | Super Admin R | Full replacement of the grant set; diff written to audit |
| POST | `/settings/api/roles/<id>/archive` | Super Admin R | 409 when users still hold the role |
| PUT | `/settings/api/users/<id>/role` | Super Admin R | Bumps `session_version`, so the user's next request re-authenticates |
| PUT | `/settings/api/users/<id>/overrides` | Super Admin R | Reason and optional expiry required |

New setting keys (all registered in `MODULE_DEFAULTS` with validators in `app/settings_engine.py`):

| Key | Default | Class |
|---|---|---|
| `hr.*` (every key inside `policy_json`) | seed values in `044` | FINANCIAL; `hr.overtime.multiplier` below 2.00 and `hr.late.penalty_mode` also OWNER_ONLY |
| `payroll.autodraft_day` | 1 | FINANCIAL |
| `payroll.autodraft_time_local` | `06:00` | IMMEDIATE |
| `attendance.primary_channel` | `slack` | FINANCIAL |
| `ai.monthly_budget_usd` | 25 | FINANCIAL |
| `ai.default_provider` | `claude` | IMMEDIATE |
| `outreach.global_daily_cap` | 150 | IMMEDIATE |
| `automations.max_chain_depth` | 3 | IMMEDIATE |
| `ui.density` | `comfortable` | IMMEDIATE, per user |
| `production.wip_limits` | `{}` (stage key to integer) | IMMEDIATE. A drag into a full column asks for a reason, stored in `deliverable_stages.note` |
| `crm.youtube_daily_quota_units` | 2000 | IMMEDIATE |

### 4.2.13 My Inbox (`core_bp`)

`/inbox` is the personal triage queue every role gets, in the Linear sense. It is not email; email threads live in `/outreach/inbox`.

| Method | Path | Permission | Notes |
|---|---|---|---|
| GET | `/inbox` | `inbox.view` | One list, newest first, filtered by what the user may act on |
| GET | `/inbox/api/items` | `inbox.view` | Same data as JSON, cursor paged |
| POST | `/inbox/api/notifications/read` | `inbox.view` | Marks `notifications` rows read, own rows only |

Item sources, each shown only when `decide()` allows the underlying action: pending `approvals` the user can decide (never their own), late explanations to review, overtime and off-day items to decide, red flags (`people.approve`), payroll runs waiting for verify or approve, AI jobs in `awaiting_review`, outreach drafts in `pending_review`, chatter mentions of the user, and the user's unread `notifications`. Each item links to the page where the decision happens; the inbox itself never approves anything.

## 4.3 Automation Engine v2

### 4.3.1 Rule document

`engine_version = 2` rules store everything in `trigger_event`, `trigger_config_json`, `condition_json` and `actions_json`. v1 rules are untouched and keep running through the current `_execute_rule_action`.

```json
{
  "name": "Overdue cut escalates to PM and creates a task",
  "trigger_event": "deliverable.sla_at_risk",
  "trigger_config": {"hours_before_due": 12},
  "condition": {
    "all": [
      {"field": "deliverable.priority", "op": "lte", "value": 2},
      {"any": [
        {"field": "contract.billing_type", "op": "eq", "value": "retainer"},
        {"field": "deliverable.revision_count", "op": "gte", "value": 2}
      ]}
    ]
  },
  "actions": [
    {"type": "notify_slack", "config": {"channel": "#production", "message": "{{deliverable.title}} due in {{hours_left}}h"}},
    {"type": "create_internal_task", "config": {"title": "Unblock {{deliverable.title}}", "assignee": "project.pm", "due_in_working_days": 0}},
    {"type": "set_deliverable_priority", "config": {"priority": 1}, "on_error": "continue"}
  ],
  "max_runs_per_hour": 30
}
```

| Element | Rule |
|---|---|
| Condition tree | `all` / `any` nodes nested to depth 3, at most 20 leaves. A v1 condition (flat `all`, flat `any`, or one leaf) is a valid v2 condition with the same meaning |
| Leaf operators | v1 set (`eq`, `neq`, `in`, `contains`, `gte`, `lte`) plus `nin`, `gt`, `lt`, `exists`, `changed_to`, `changed_from` (the last two need the trigger to supply `previous`) |
| Field paths | Dotted paths into the trigger's payload. Each trigger registers an allow-list of paths; unknown paths fail validation at save time |
| Templates | `{{path}}` from the same allow-list, HTML-escaped for email, Slack-escaped for Slack. No expressions |
| Actions | 1 to 6 (DB CHECK). Executed in order. `on_error`: `stop` (default) or `continue` |

### 4.3.2 Trigger catalog

| Trigger | Source | Payload highlights |
|---|---|---|
| `deliverable.stage_changed` | existing | from, to, deliverable, project, client |
| `deliverable.created` | new, service layer | deliverable, project |
| `deliverable.sla_at_risk` | new, worker time trigger | hours_left |
| `deliverable.overdue` | new, worker | hours_overdue |
| `deliverable.stale_in_stage` | new, worker; `trigger_config.hours` | stage, seconds_in_stage |
| `deliverable.revision_overage` | new, existing overage guard | revision_count, included |
| `invoice.overdue` | existing | |
| `invoice.paid` | new | amount, currency |
| `lead.created` | existing | |
| `lead.stage_changed` | new | from, to, weighted_value |
| `lead.stale` | new, worker; stage `max_age_days` | days_in_stage |
| `lead.score_changed` | new | old, new |
| `attendance.late` | existing | |
| `attendance.red_flag_opened` | new | employee (name, department only) |
| `overtime.pending` | new | employee, minutes |
| `payroll.draft_ready` | new | month, warning counts (never amounts) |
| `outreach.reply_received` | new | category, lead |
| `webhook.received` | new, inbound endpoint | endpoint slug, validated body |
| `clickup.task_updated` | new | binding, mapped fields |
| `schedule.daily` | new; `trigger_config.time_local` | date |

Time-based triggers are evaluated by one worker step that remembers the last fire per `(rule, entity)` in `automation_runs.idempotency_key` (`time:<rule>:<entity>:<window>`), so each entity fires once per window.

Payloads for people triggers carry no salary, no NID, no bank data and no red-flag reason. A unit test asserts the payload allow-lists contain no field from a deny-list (`*_bdt`, `*salary*`, `*encrypted*`, `nid`, `reason`).

### 4.3.3 Action catalog

| Action | v | Effect | Guard |
|---|---|---|---|
| `notify_slack`, `notify_discord`, `notify_telegram`, `send_email`, `create_activity`, `webhook_post` | 1 | Unchanged | Existing |
| `notify_user` | 2 | In-app notification to a user, a role or `project.pm` | |
| `create_internal_task` | 2 | Inserts `internal_tasks` | `production.create` of the rule owner |
| `assign_deliverable` | 2 | Sets `assigned_editor_id` | Capacity check from `capacity_bp` must pass |
| `set_deliverable_priority` | 2 | | |
| `apply_checklist_template` | 2 | | |
| `post_chatter_note` | 2 | Existing chatter table | |
| `update_lead_stage` | 2 | Through `crm_service.move_lead` with all stage guards | |
| `enroll_in_sequence` | 2 | Creates an enrollment; every message still needs draft approval when the sequence requires it | |
| `queue_ai_job` | 2 | Inserts `ai_jobs` | Budget check |
| `clickup_push` | 2 | Queues an outbound sync | Binding enabled |
| `wait` | 2 | Pauses the run `minutes` (max 4,320) | Implemented with `next_retry_at` |

Never available to automations: anything that posts a journal, changes payroll, approves or verifies anything, unblocks a red flag, changes roles or settings, or sends an outreach draft that is not approved. Actions run with the permissions of the rule's `updated_by` user, re-checked at run time; if that user lost the permission, the step fails with `permission_revoked`.

### 4.3.4 Execution

1. A trigger calls `trigger_automations(event, payload, previous=None, chain_depth=0)` (existing signature extended). Matching v2 rules insert an `automation_runs` row with `chain_depth` and one `automation_run_steps` row per action, `idempotency_key = "<run_id>:<step_no>"`.
2. `process_pending_automation_runs` (existing worker step) claims runs with the existing lease, executes steps in order, and records each step's output.
3. Retries use the existing backoff and `dead_letter` status, per step. A run is `succeeded` when every step is `succeeded` or `skipped`.
4. An action that emits an event passes `chain_depth + 1`. At `automations.max_chain_depth` (CHECK caps it at 3) the event is recorded but triggers nothing.
5. A rule that would exceed `max_runs_per_hour` records the run as `skipped` with reason `rate_limited`.

### 4.3.5 Inbound webhook

`POST /api/v1/webhooks/in/<slug>`, no session, CSRF exempt like the other `/api/v1/webhooks/*` routes.

| Check | Failure |
|---|---|
| Endpoint exists and `is_enabled` | 404 |
| `Content-Length <= max_body_bytes` | 413 |
| Source IP in `allowed_cidrs` when the list is non-empty | 403 |
| `X-SZ-Timestamp` within `replay_window_seconds` of now | 401 |
| `X-SZ-Signature: v1=<hex>` equals `HMAC_SHA256(secret, "<timestamp>.<raw body>")`, compared with `hmac.compare_digest`. During a rotation the previous secret is accepted for 24 h | 401 |
| `X-SZ-Event-Id` present; `in:<slug>:<event id>` not yet in `automation_runs.idempotency_key` | 200 with `{"duplicate": true}` |
| Body is a JSON object and validates against `payload_schema_json` (subset: `type`, `required`, `properties`, `maxLength`, `enum`) | 422 |

On success the route fires `webhook.received` and returns 202. The secret is shown once at creation and stored through `crypto_vault`.

### 4.3.6 ClickUp two-way sync

Today `calendar_sync.sync_clickup_tasks` pulls tasks with due dates into the Master Calendar. v2.0 keeps that and adds task sync for bound lists.

**Inbound.** `POST /api/v1/webhooks/clickup/<binding_id>`:

1. Verify `X-Signature` as hex `HMAC_SHA256(webhook_secret, raw_body)` with `hmac.compare_digest`. On mismatch return **400**, following ClickUp's guidance, and write a rate-limited security log line.
2. ClickUp signs without a timestamp, so replay protection is a dedupe key per history item: `INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type) VALUES ('clickup', '<webhook_id>:<history_item id>', ...) ON CONFLICT DO NOTHING`. The table and its `UNIQUE (provider, idempotency_key)` already exist (migration `012`) and the worker already purges it.
3. Map the event (`taskCreated`, `taskUpdated`, `taskStatusUpdated`, `taskAssigneeUpdated`, `taskDueDateUpdated`, `taskDeleted`) through the binding's `status_map_json` and `field_map_json`. Assignees map by email to `employees.work_email`.
4. Echo suppression: if the hash of the mapped remote fields equals `local_synced_sha256`, the change is our own push coming back and is ignored.
5. Conflict: when both sides changed since `last_synced_at`, apply `conflict_policy`. `manual` sets `sync_state = 'conflict'` and shows the diff in Settings Hub.
6. Stage changes call `advance_deliverable_stage`, so SLA pause, the QC gate and revision overage all apply. A refused transition marks the link `conflict` instead of forcing the stage.
7. `taskDeleted` unlinks; it never deletes an ERP deliverable.

**Outbound.** Changes to linked items enqueue `integration_events` (`provider = 'clickup'`, `event_type = 'task.push'`). The integration outbox worker sends `PUT /api/v2/task/{id}` through `safe_http_request`, reading `X-RateLimit-Remaining` and `X-RateLimit-Reset` and backing off at zero. The client-side budget defaults to 60 requests per minute, well below the 100 per minute per token documented for Free, Unlimited and Business plans, leaving room for the reconcile pull and manual use of the same token.

**Reconcile.** Every 15 minutes, each enabled binding pulls tasks updated since `last_full_sync_at` using the existing paginated pull, to catch missed webhooks.

## 4.4 Worker jobs

All steps run inside the existing `run_once()` tick under the leader advisory lock, through `_run_step`, so the watchdog and `STEP_STATUS` cover them. Each step bounds its batch so one tick stays well under the watchdog limit.

| Step name | Function | Cadence | Batch | Core |
|---|---|---|---|---|
| `absent_materialization` | existing, now calls `reconcile_day` | every tick | existing | yes |
| `attendance_channel_health` | `run_attendance_channel_health` | every tick | all channels | yes |
| `unnotified_absence_scan` | `run_unnotified_absence_scan` | once per working day after cutoff | all staff | yes |
| `red_flag_reminders` | `run_red_flag_reminders` | daily 10:30 local | | no |
| `payroll_autodraft` | `run_payroll_autodraft` | every tick; builds once, rebuilds on hash change | one month | yes |
| `payout_hold_escalation` | `run_payout_hold_escalation` | daily | | yes |
| `time_entry_guard` | `run_time_entry_guard` | every tick | stops timers running 12 h, notifies owner | no |
| `automation_time_triggers` | `run_automation_time_triggers` | every tick | 500 entities | no |
| `automation_outbox` | existing, step-aware | every tick | existing | yes |
| `clickup_reconcile` | `run_clickup_reconcile` | 15 min | 1 binding per tick | no |
| `goal_rollups` | `run_goal_rollups` | hourly | all auto KRs | no |
| `lead_scoring` | `run_lead_scoring` | every tick for dirty leads, nightly full | 200 | no |
| `crm_dedupe_scan` | `run_crm_dedupe_scan` | nightly | full | no |
| `youtube_metrics_refresh` | `run_youtube_metrics_refresh` | nightly, oldest `metrics_refreshed_at` first | stops at the daily quota | no |
| `mailbox_sync` | `run_mailbox_sync` | 5 min | 1 mailbox per tick | no |
| `outreach_sender` | `run_outreach_sender` | every tick | 10 messages | no |
| `outreach_dns_checks` | `run_outreach_dns_checks` | daily | all domains | no |
| `ai_jobs` | `run_ai_jobs` | every tick | 2 jobs, 30 s timeout each | no |
| `migrate_legacy_identity` | one-off, guarded by a `system_settings` marker | first tick after deploy | all | no |
| `migrate_payout_last4` | one-off, same guard | first tick after deploy | all | no |
| `retention_cleanup` | existing, extended with the rules in 2.11 | existing | existing | yes |

"Core" steps join `CORE_STEPS`, so a failure stops the heartbeat refresh and `scripts/worker_healthcheck.py` marks the container unhealthy. Non-core steps log and continue.

Memory: the heaviest new step is `mailbox_sync` (IMAP fetch of headers plus bodies capped at 50 KB each, 200 messages per pass). Peak stays well inside the worker's 768 MB limit. `ai_jobs` streams nothing and holds one response at a time.

## 4.5 MCP tools

The 15 existing tools in `MCP_TOOLS` (`app/mcp_server.py`) stay. Each new tool declares `module` and `action`, so token scoping, `MCP_READ_ONLY_TOOLS` and `decide()` apply automatically. Text from the database comes back through `_untrusted()`.

| Tool | Module.action | Writes | Notes |
|---|---|---|---|
| `list_my_work` | `production.view` | no | Deliverables, tasks and subtasks for the token's user, scope-filtered |
| `start_timer` | `time.create` | yes, I | Own timer only |
| `stop_timer` | `time.create` | yes | |
| `get_attendance_summary` | `attendance.view` | no | Own, or scoped; no pay figures |
| `submit_late_explanation` | `attendance.create` | yes, I | Own days only |
| `list_overtime_queue` | `attendance.approve` | no | Read-only. Approval is not exposed |
| `get_goals_progress` | `goals.view` | no | |
| `search_organizations` | `crm.view` | no | |
| `create_organization` | `crm.create` | yes, I | Returns dedupe candidates instead of creating on a match |
| `get_pipeline_summary` | `crm.view` | no | Counts and weighted values by stage |
| `queue_ai_job` | `ai.create` | yes, I | Queues only |
| `list_ai_review_queue` | `ai.view` | no | |
| `create_outreach_draft` | `outreach.create` | yes, I | Lands in `pending_review`. Never sends |
| `get_time_in_status` | `production.view` | no | |

Deliberately not exposed through MCP: payroll verify, approve or disburse; red flag unblock; overtime or late explanation decisions; role, override or settings changes; outreach approval or send; identity documents; payout methods. A test fails if any `MCP_TOOLS` entry uses `module` `payroll` or `people` with an action other than `view`, or uses `action` `approve` at all.
