# SOP-13: ClickUp Import, Parallel Run & Retirement (Steps A-F)

> **Purpose:** Safely migrate production tasks, subtasks, checklists, comments, time entries, and links from ClickUp into StoryZenic Digital ERP (`Production` Board v3), run a monitored parallel period, and retire ClickUp without losing history or breaking rate limits.

## 1. Live ClickUp API / MCP Token Activation

By default, the ClickUp adapter is **disabled / sandboxed** and makes zero external HTTP calls.

1. Open **Settings -> Integrations Hub** (`/integrations`) as the Owner (`super_admin`).
2. Locate the **ClickUp Tasks** provider card.
3. Either click **Connect ClickUp Tasks** (OAuth2 flow) or paste the ClickUp Personal API Token into **Access Token (Encrypted)** along with **Workspace ID** and **List ID**, keep **Sandbox** unchecked only when ready for live calls, enter your password confirmation, and click **Save Encrypted**.
4. Verify connectivity in read-only mode using **A. Inventory** before running any import.
5. For AI/MCP read-only inspection, issue a scoped token under **MCP Server & Tokens** (`/integrations#tab-mcp`) bound to the operator's ERP role.

## 2. Six-Step Migration & Cutover Sequence (Steps A-F)

Execute in order from **Integrations Hub -> ClickUp Importer, Parallel Drift Monitor & Cutover** (`/integrations#clickup-import`):

1. **Step A — Inventory (`POST /integrations/api/clickup/import/inventory`):**
   - Reads spaces, folders, lists, statuses, custom fields, members, and task counts per status (including closed tasks). Read-only against ClickUp.
2. **Step B — Mapping & Owner Sign-Off (`POST /integrations/api/clickup/import/mapping` & `.../approve-mapping`):**
   - Maps ClickUp statuses 1:1 to the 10 `work_statuses` (`to_do`, `awaiting_assets`, `in_progress`, `in_review`, `in_revision`, `delivered`, `client_feedback`, `completed`, `rejected`, `on_hold`).
   - Maps members to `employees` by `work_email`, list names or task prefixes (such as `"HOLY #136"`) to `clients` (`task_prefix`), custom fields to `custom_field_definitions`, and tags to `tags`.
   - Owner reviews unmatched people/statuses and approves the mapping.
3. **Step C — Dry Run (`POST /integrations/api/clickup/import/dry-run`):**
   - Computes counts per status, unmatched people, tasks without a resolved client, duplicate IDs, and rejected attachment URLs without writing any production `deliverables`.
   - Fix missing employee emails, client prefixes, or invalid attachment links before Step D.
4. **Step D — Resumable Import (`POST /integrations/api/clickup/import/run`):**
   - Imports tasks with `include_closed=true`, subtasks (`deliverable_subtasks`), checklists (`deliverable_checklist_items`), comments paged 25 at a time (`chatter_messages`), time entries (`time_entries`), history rows marked `"imported from ClickUp"`, and attachments **as links only** (`asset_links` validated via `is_valid_external_link`; unsafe/local links are rejected into `clickup_import_issues`).
   - Idempotent via `external_object_links` (`provider='clickup'`). Paced strictly below **80 requests/minute** (`75` req/min default).
   - If ClickUp returns HTTP `429`, the run pauses (`status='paused_rate_limit'`) with a saved `cursor_json` checkpoint; click **D. Import / Resume** to continue from the exact task and comment page.
5. **Step E — Parallel Run & Daily Drift Report (`worker.py` `clickup_drift_report`):**
   - Run for 2 to 4 weeks with the ClickUp list binding active. From Week 2, create all new tasks in StoryZenic Digital ERP only.
   - The background worker (`run_clickup_drift_report`) compares ERP vs ClickUp on active bindings, flags status mismatches (`status_mismatch`) and missing tasks (`missing_in_erp`, `missing_in_clickup`) into `clickup_import_issues`, and posts alerts to **My Inbox** (`/inbox`).
6. **Step F — Cutover & Retirement (`POST /integrations/api/clickup/import/cutover`):**
   - Runs a final delta import, disables/archives the `clickup_list_bindings` row, and logs the Step F cutover summary report.
   - Afterwards, the Owner sets ClickUp lists to read-only, exports a full CSV/JSON backup from ClickUp, and cancels the ClickUp subscription.

## 3. Exit Criteria Before Retiring ClickUp

Do not proceed to Step F final retirement until all four gates are satisfied:

1. **Five consecutive working days of zero drift** recorded across Step E drift runs (`zero_drift_5_days_met = true`) and `0` unresolved `clickup_import_issues`.
2. Every active deliverable in `/production` has an **assignee**, **client**, and **due date**.
3. Every team member has signed into StoryZenic Digital ERP and moved at least one card on the Board.
4. Explicit **Owner sign-off** recorded on the cutover run.
