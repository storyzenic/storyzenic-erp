# SOP-10: Production Board v3, Auto Time Tracking & Workload

> **Purpose:** Standardize daily production tracking on the 10-status ClickUp-parity Board v3 (`BOARD_STATUS_MODEL=v3`), automatic and manual time tracking on `/time`, and team workload planning on `/capacity`.

## 1. Feature Flag & Safe Cutover (`BOARD_STATUS_MODEL`)

- **`BOARD_STATUS_MODEL=legacy` (default):** Keeps the v2 7-stage Kanban and drawer on `/production` while keeping `deliverables.stage` and `deliverables.status` synchronized during transitions.
- **`BOARD_STATUS_MODEL=v3`:** Enables the 10-status ClickUp-parity Board v3 (`static/css/board-v3.css`, `static/js/board-v3.js`) and 2-pane Wide Task View.

## 2. The 10 Statuses & Transition Rules (`/production`)

1. **Statuses in order:** `TO DO`, `AWAITING ASSETS`, `IN PROGRESS`, `IN REVIEW`, `IN REVISION`, `DELIVERED`, `CLIENT'S FEEDBACK`, `COMPLETED`, `REJECTED`, `ON-HOLD`.
2. **Collapsed closed columns:** `COMPLETED` and `REJECTED` appear as narrow strips with item counts; click a strip to expand or collapse it.
3. **Transition guards & prompts:**
   - `AWAITING ASSETS` → `TO DO`: Requires a valid external footage link (`https://...`, links-only; no video file uploads) and starts the SLA clock.
   - Any → `IN PROGRESS` or `IN REVISION`: Requires an assignee and auto-starts the assignee's timer when the assignee moves the card (or sends a one-tap start notification when a PM moves it).
   - `IN REVIEW` → `DELIVERED`: Requires a review link and a completed 3-pass QC checklist (or PM/Admin override with a 15+ char reason). Pauses the SLA clock while waiting on the client.
   - `DELIVERED` → `CLIENT'S FEEDBACK` or `IN REVISION`: Increments the client revision counter, asks the PM for a **revision cause** (`editor_error`, `client_change`, `scope_change`, `technical`, `other`), checks contract revision overage, and resumes SLA by adding paused seconds to `due_at`. Internal fixes from `IN REVIEW` never count as client revisions.
   - Any → `COMPLETED`: Requires a final delivery link or recorded client approval.
   - Any → `REJECTED` / `ON-HOLD`, or reopening `COMPLETED` / `REJECTED`: Requires a reason (reopening is PM/Admin only and reverses any generated pay item by voiding, never deleting).
   - Moving into a column at its **WIP limit** prompts for an override note.

## 3. Board Views, Filters, Shortcuts & Wide Task View

- **Views:** `Board`, `List`, `Table`, `Calendar`, `Gantt`, `Workload`, and `Activity` (`Reviews` and `Deliverable Templates` sit inside the header tools modal so the tab bar holds views only).
- **Group & Filter:** Group by status, assignee, client, priority, or due week, or enable assignee swimlanes. Filter by **Me**, search text, assignee, client, work type, priority, due bucket, tag, or overdue subtasks, and save personal or shared views.
- **Quick Actions & Multi-Select:** Use `+ Add task` at the bottom of open columns (`POST /production/api/v3/quick-add`), `Shift+Click` multiple cards for bulk actions, or press keyboard shortcuts on a focused card: `S` (status), `A` (assignee), `P` (priority), `D` (due date), `T` (start/stop timer), `Enter` (open Wide Task View).
- **Wide Task View:** Left pane holds inline properties, colored status selector, links-only attachments, Markdown brief, custom fields, typed subtasks, template checklists, and revision history. Right pane shows the unified **Activity** stream (`All`, `Comments` with `@mentions`, `History`).

## 4. Auto & Manual Time Tracking (`/time`)

- **Automatic rules:** Starting a timer stops any previous running timer (one active timer per person). Timers auto-stop when leaving active statuses (`IN REVIEW`, `DELIVERED`, `ON-HOLD`, `COMPLETED`, `REJECTED`), on reassignment, or at attendance check-out (`auto_stopped=true`), with 19:00 and 21:00 `Asia/Dhaka` overtime reminders and a 16-hour runaway cap.
- **My week:** Grid of tasks by day; click any cell to log time, navigate weeks, and click **Submit Week** (`timesheet_weeks`).
- **Team & Reports:** PM/HR view live running timers, hours today/week, missing working days, and **Approve Week**. Reports break down hours by client (with revenue/hr), work type (actual vs estimate), person, and task, with CSV export.
- **Void-and-Replace Edit:** Clicking **Edit** on a completed entry voids the old row and creates a replacement linked via `replaces_entry_id` with a required reason (`PATCH /work/api/v3/time/entries/<id>`). Current and previous weeks are self-service; older weeks or closed payroll months queue an approval request (`202`).

## 5. Workload & Capacity Planning (`/capacity`)

- **Purpose:** *"Who can take the next video, who is overloaded this week, and how much new client work we can accept."*
- **Matrix:** Toggle **2-Week Daily** or **8-Week Weekly**. Cells show `load / capacity h` and band color (`<50%` Available grey, `50–90%` Optimal green, `90–110%` Near limit amber, `>110%` Overloaded red). Capacity excludes Fridays, public holidays, approved leave, and calendar meetings; load spreads remaining estimates (25% floor while open) across working days.
- **Reassign, Reschedule & Capacity Edit:** Click a cell to inspect that day's tasks, drag a card from a cell or the **Unassigned Open Tasks** right tray onto a person row to reassign (automatically stopping the old assignee's timer), edit weekday/date capacity inline (`PATCH /capacity/api/v3/capacity/<employee_id>`), and check the **4-week free capacity** footer before committing new client volume.
