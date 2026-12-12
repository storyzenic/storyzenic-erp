# 03. Production: ClickUp-Parity Board, Tasks, Time Tracking, ClickUp Import

Covers owner decisions D1 (replace ClickUp), D2 (10 statuses and colors), D3 (auto + manual time), D4 (dark default).

## 3.1 Status model

The team's ClickUp list "Team" uses ten statuses. v3 uses the same ten, in the same order, with the same colors. Statuses live in a table, not in code, so labels and colors can be edited in Settings without a deploy. Keys are fixed because rules hang on them.

| Order | Key | Label | Color token | Starting hex (match to the team's ClickUp with a color picker) | Category | SLA clock |
|---|---|---|---|---|---|---|
| 1 | `to_do` | TO DO | `--st-todo` | `#F2C94C` yellow | open | running (once assets are in) |
| 2 | `awaiting_assets` | AWAITING ASSETS | `--st-awaiting` | `#4B5563` dark grey | waiting_client | not started |
| 3 | `in_progress` | IN PROGRESS | `--st-progress` | `#3B82F6` blue | active | running |
| 4 | `in_review` | IN REVIEW | `--st-review` | `#F97316` orange | review | running |
| 5 | `in_revision` | IN REVISION | `--st-revision` | `#EC4899` pink | active | running |
| 6 | `delivered` | DELIVERED | `--st-delivered` | `#22C55E` green | waiting_client | paused |
| 7 | `client_feedback` | CLIENT'S FEEDBACK | `--st-feedback` | `#EF4444` red | active | running |
| 8 | `completed` | COMPLETED | `--st-completed` | `#15803D` dark green | done | stopped |
| 9 | `rejected` | REJECTED | `--st-rejected` | `#111827` black, light border | closed | stopped |
| 10 | `on_hold` | ON-HOLD | `--st-hold` | transparent, `#9CA3AF` outline | waiting_client | paused |

Rules for color use:

- Status color is for the status chip, the column header dot and the card's left edge only. The brand yellow `#eab308` stays for primary buttons and focus. TO DO yellow and brand yellow sit close, so TO DO uses a lighter, less saturated value and never appears on a button.
- Chip text color is computed for contrast (WCAG AA 4.5:1): dark text on yellow, green and outline chips; white text on blue, pink, red, dark green and black. Both themes get their own value per token in `brand.css`.

## 3.2 Mapping from the seven v2 stages

Rough Cut, Sound & Color and Internal QC stop being columns (D2). They become checklist items or subtasks inside the card.

| v2 stage | v3 status | What else happens in the backfill |
|---|---|---|
| `footage_received` | `to_do` | Default checklist created for the work type. |
| `rough_cut` | `in_progress` | Checklist item "Rough cut" left open. |
| `sound_color` | `in_progress` | "Rough cut" ticked, "Sound & color" open. |
| `internal_qc` | `in_review` | Existing QC checklist rounds kept. |
| `client_review` | `delivered` | SLA pause state carried over (`sla_paused_at`). |
| `revisions` | `in_revision` | Revision count and overage flags unchanged. |
| `final_delivery` | `completed` | `delivered_at` unchanged. |

There is no v2 source for `awaiting_assets`, `client_feedback`, `rejected` or `on_hold`. They start empty.

Implementation note: the v2 `stage` column has a DB `CHECK` (migration 003). Add a new `status` column, backfill it from `stage`, keep both in step with a trigger while the flag `BOARD_STATUS_MODEL=legacy|v3` is `legacy`, and keep writing `stage` after v3 is the default (ADR-052 reversed the original plan to stop). Never drop history rows in `deliverable_stages`; add `from_status`/`to_status` columns beside them.

## 3.3 Transitions and the rules that ride on them

Any status can move to any other, as in ClickUp, except where a rule below blocks it. Blocked moves snap the card back and show the reason.

| Move | Rule |
|---|---|
| any → `awaiting_assets` | Allowed. If the SLA had started, it pauses. |
| `awaiting_assets` → `to_do` | Needs at least one footage link (links only, through `is_valid_external_link`). Sets `footage_received_at` and starts the SLA clock. |
| → `in_progress`, → `in_revision` | Needs an assignee. Starts the assignee's timer (3.7). |
| `in_review` → `delivered` | The 3-pass QC gate must pass or be overridden with a reason (existing `check_or_override_qc_gate`). Needs a review link. Pauses the SLA. Creates **provisional points** ([04](04-people-payroll-gamification.md)). |
| `delivered` → `client_feedback` or `in_revision` | Counts one client revision round. Asks the PM for the **revision cause** (editor error, client change, scope change, technical, other). Runs the overage check against `included_revisions_snapshot`. Resumes the SLA with the paused time added to `due_at`. |
| `in_review` → `in_revision` or `in_progress` | Internal fix. Never counts as a client revision; no cause prompt. |
| `client_feedback` → `in_revision` | Picked up by the editor. Starts the timer. |
| → `completed` | Needs a final delivery link, or the client's approval recorded in Client Review. Confirms points. Creates the editor pay item for per-project pay profiles (existing `_maybe_generate_editor_pay_item`, trigger renamed from `final_delivery` to `completed`). |
| → `rejected` | Needs a reason. Forfeits provisional points with reason `rejected`. Owner or PM only. |
| → `on_hold` | Needs a reason. Pauses the SLA and stops timers. |
| Out of `completed` or `rejected` | PM or Super Admin only, with reason. Reverses any pay item through void, never delete. |
| Revision overage flagged | Card cannot leave `in_revision` until the PM approves the charge (existing rule). |
| WIP limit full | Move needs a note (existing rule, now keyed by status). |

Editors keep a narrower set by default: `to_do → in_progress → in_review`, `client_feedback → in_revision → in_review`. The PM role gets everything. Both lists are stored per role in a `status_transition_rules` table (migration 051) and edited in the Role Builder, with these as defaults.

## 3.4 Work types, subtasks and checklists

**Work types** replace the free-text `deliverable_type`. Seed values, all editable in Settings:

| Key | Label | Points | Default estimate | Default SLA | Default checklist |
|---|---|---|---|---|---|
| `long_form` | Long form video | 4 | 12 h | 72 h | Long form |
| `short_form` | Short form video | 2 | 3 h | 24 h | Short form |
| `demo_video` | Demo video | 1 | 2 h | 24 h | Demo |
| `thumbnail_pack` | Thumbnail pack | 0 | 1 h | 24 h | Thumbnail |
| `internal` | Internal task | 0 | none | none | none |

**Checklist templates** (seed, editable):

- Long form: Footage check, Rough cut, Sound & color, Graphics and captions, Internal QC pass 1, pass 2, pass 3, Export and review link.
- Short form: Hook selected, Cut, Captions, Sound, QC, Export.
- Demo: Brief check, Cut, QC, Export.

**Subtasks** stay one level deep. Each has a type from an editable list, with its own points (D7). Seed types, points left for the owner to set: Thumbnail, Script, Color grade, Sound design, Motion graphics, Captions, Shorts cutdown, Research. Subtasks get assignee, due date, estimate, status (`todo, in_progress, done, cancelled`), time entries and comments. Time rolls up to the parent.

**Task codes**: every client gets a short prefix (editable) and a running number, so tasks read like the team's ClickUp names: "Holy #136". Stored as `client_code` + `seq`, unique per client, assigned on create.

**Tags**: real `tags` and `deliverable_tags` tables. Migrate the bracketed tags appended to `notes` by the v2 bulk action.

## 3.5 Board

Card, top to bottom, matching the owner's ClickUp screenshot:

1. Task code and title (two lines max).
2. Client name, small and muted.
3. Row of icons: assignee avatar(s), due date (red when overdue, orange within 24 h), priority flag (P1 red, P2 orange, P3 blue, P4 grey), subtask count "3/7", tracked time "2h 10m" with a play button.
4. Status chip only in List and Table views; on the board the column already says it.
5. Small badges only when true: revision round "R2/2", SLA "At risk", "Overage", "Blocked".

Board behaviour:

- Group by status (default), assignee, client, priority or due week. Swimlanes by assignee optional.
- Closed columns (COMPLETED, REJECTED) collapsed to a narrow strip with the count; click to expand.
- Each column: count, WIP limit if set, "+ Add task" at the bottom for quick add (title only, rest inline later).
- Drag to move. Drag inside a column to rank (existing `board_rank`).
- Filters: Me, assignee, client, work type, priority, due, tag, "has overdue subtasks". Saved views per user and shared (existing `saved_views`).
- Multi-select with Shift+click; bulk bar for status, assignee, priority, due, tag.
- Keyboard on a focused card: `S` status, `A` assignee, `P` priority, `D` due date, `T` start/stop timer, `Enter` open.
- Optimistic update; on server refusal the card returns and a toast states the rule.
- Live refresh every 30 seconds or on focus (no websockets needed at this team size).

## 3.6 Task view

Opening a card shows a wide panel (full page on mobile) replacing the four-tab drawer.

Left pane:

- Title (inline edit), status dropdown with colors, assignees, start and due dates, priority, work type, client and project, estimate, tracked time with timer button.
- Links: footage, review versions, final (links only).
- Description (Markdown).
- Custom fields (migration 050 definitions).
- Subtasks: inline add, drag to reorder, each row with type, assignee, due, status, time.
- Checklists: from the template, add items, tick, assign an item.
- Revision history: round, cause, who set it, points effect.

Right pane: one Activity stream: status changes, field edits (from `audit_log`), comments with @mentions, review comments, time entries, automation actions. Filter: All, Comments, History.

## 3.7 Time tracking (D3)

Automatic rules:

| Event | Effect |
|---|---|
| Card enters `in_progress` or `in_revision` and the actor is the assignee | Start the assignee's timer on that card. |
| Same, but the actor is someone else (a PM dragging) | Notify the assignee with a one-tap "Start timer". Do not start a timer for an absent person. |
| Assignee starts a timer on another card | Previous timer stops (one running timer per person, existing unique index). |
| Card leaves for `in_review`, `delivered`, `on_hold`, `completed` or `rejected` | Stop the running timer on that card. |
| Card reassigned | Stop the old assignee's timer on it. |
| Attendance check-out (Slack "out" or other channel) | Stop the person's timer at the check-out time, marked `auto_stopped`. |
| 19:00 local with a timer running | Notify: "Still working? This counts toward overtime." Again at 21:00. |
| Timer hits the 16-hour cap | Existing guard stops it and flags it for review. |

Manual:

- Start, stop, add an entry for any past range, edit start, end, note and billable flag.
- An edit is a void plus a replacement in one transaction, with `replaces_entry_id` and a reason, so history stays intact. The UI shows it as one "Edit".
- Entries in the current or previous week: self-service. Older entries, or any week inside a closed payroll month: needs approval by the PM or HR.

Views on `/time`:

- **My week**: grid of days × tasks; type into a cell to add time; the running timer pinned on top.
- **Team** (PM, HR): who is tracking now, hours today and this week, missing days, unsubmitted weeks.
- **Reports**: by client (billable hours, revenue per hour), by work type (average hours for a long form vs the estimate), by person (tracked vs office hours), estimate vs actual per task. CSV export.

Feeds: Workload uses estimates and tracked time; project profitability uses billable hours; overtime claims after 19:00 prefill from time entries and still need the existing approval.

## 3.8 Views

Board, List (grouped by status, like ClickUp List), Table (spreadsheet with inline edit), Calendar, Gantt (existing `gantt.js`), Workload ([06](06-ux-editability-mobile.md)), Activity (feed across all tasks). The Reviews, SLA and Templates tabs move into filters and Settings so the tab bar holds views only.

## 3.9 ClickUp import and retirement (D1)

Constraints: 100 API requests per minute per token on the likely plan; closed tasks and subtasks must be requested explicitly; comments page 25 at a time; subtask custom fields need their own call; Time in Status needs an admin-enabled ClickApp; attachments must become links (no file uploads, CLAUDE.md rule 1).

| Step | What | Output | Owner action |
|---|---|---|---|
| A. Inventory | Read spaces, folders, lists, statuses, custom fields, members, task counts per status. Read only. | Inventory report. | Authorize a ClickUp token. |
| B. Mapping | Status names map one to one (same ten). Members to employees by email. List or task-name prefix ("Holy #136") to client. Custom fields to v3 custom fields. Tags to tags. | Mapping file for sign-off. | Approve the mapping. |
| C. Dry run | Import into a scratch database. | Counts per status, unmatched people, tasks without a client, duplicates, failures. | Fix gaps in ClickUp or the mapping. |
| D. Import | Tasks with `include_closed=true` and subtasks, checklists, comments (paged), time entries, links. History becomes Activity rows marked "imported from ClickUp". Idempotent by `clickup_id_map`. Paced at 80 requests/minute by the worker. | Imported data, import report. | None. |
| E. Parallel run, 2 to 4 weeks | Existing two-way sync binding on. Daily drift report (status mismatches, missing tasks). From week 2, new tasks are created in the ERP only. | Daily drift report in My Inbox. | Team works in the ERP. |
| F. Cutover | Final delta import, webhook off, binding archived. | Cutover report. | Owner makes ClickUp read-only, exports a CSV backup, cancels the plan when ready. |

Rough sizing: about 4 calls per task (task, comments, subtask fields, time). 1,000 tasks ≈ 4,000 calls ≈ 50 minutes at 80/minute. The import runs as a resumable worker job.

Exit criteria for retiring ClickUp: zero drift for 5 working days; every active task has an assignee, client and due date; every member has logged in and moved a card; owner sign-off.
