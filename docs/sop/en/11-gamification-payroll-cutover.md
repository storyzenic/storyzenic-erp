# SOP-11: Gamification Points Ledger, Incentive Tiers & Payroll Cutover

> **Purpose:** Govern editor performance points (`GAMIFICATION_ENGINE`), revision cause attribution, cause disputes, incentive tier payouts in payroll, and pre-cutover verification (`GET /attendance/api/v2/shadow-diff`).

## 1. Feature Flag & Safe Cutover (`GAMIFICATION_ENGINE`)

- **`GAMIFICATION_ENGINE=off` (default):** Keeps v2 and Phase 1 behaviour untouched. No points are awarded, confirmed, or added to payroll.
- **`GAMIFICATION_ENGINE=shadow`:** Computes and displays provisional/confirmed points, revision fault attribution, `/points` leaderboard, and the Profile **Points** tab without writing any BDT incentive lines to payroll.
- **`GAMIFICATION_ENGINE=on`:** Full cutover. Confirmed uncounted points automatically generate `"Performance incentive (X pts)"` bonus lines in Payroll v2 (`PAYROLL_ENGINE=v2`).

## 2. Points Rules (R1 to R12)

1. **First Delivery Award (R1–R3):** Moving a deliverable to `DELIVERED` for the first time creates a `provisional` award using `work_types.points`. Reopening and re-delivering the same task never double-awards points (`UNIQUE (source_kind, source_id, employee_id)`).
2. **Typed Subtasks (R4):** Subtasks with a `subtask_type_key` earn `provisional` points on first `DELIVERED` (if `done`) or immediately when marked `done` while the deliverable is already `DELIVERED`.
3. **Revision Cause & Fault Scope (R5–R6, R11):** Moving `DELIVERED` to `CLIENT'S FEEDBACK` or `IN REVISION` requires a **revision cause**:
   - `editor_error`: Forfeits provisional awards selected in `fault_scope` (`main` deliverable and/or specific `subtask_ids`).
   - `client_change`, `scope_change`, `technical`, `other`: Keeps all provisional points intact.
   - **Non-Self Rule (R11):** An employee whose own points on that deliverable or its subtasks are affected cannot set the revision cause (`403`). Another `production.approve` user (e.g., another PM or Admin) must set it.
4. **Rejection, Completion & Auto-Confirm (R7–R9):** Moving to `REJECTED` forfeits provisional points. Moving to `COMPLETED` (including fast-track) confirms all provisional points immediately. Otherwise, the `gamification_auto_confirm` worker step confirms provisional awards after `gamification.auto_confirm_days` (default `7`).
5. **Manual Adjustments & Work Type Lock (R10, R12):** Positive or negative manual adjustments (`POST /points/api/adjustments`) require dual-control approval (creator cannot approve; beneficiary cannot approve). Changing `work_type_key` after `IN PROGRESS` requires `production.approve` plus a written reason.

## 3. Cause Disputes

- An employee whose `editor_error` revision forfeited points can **Contest** once per task from their Profile **Points** tab (`POST /points/api/disputes`).
- A user with `people.approve` who did **not** set the original `revision_cause` decides **Reinstate** (appends a `reinstated` ledger event without mutating history and posts to the task Activity feed) or **Uphold**.

## 4. Leaderboard Privacy & Incentive Tiers (`/points`)

- **Privacy:** All staff can view `/points` ranks, confirmed vs provisional bars, deliveries, and points needed for the next tier. BDT payout amounts and `editor_fault_count` are stripped server-side for everyone except the row owner (`is_self`) and `payroll.view:all` roles (`Owner`, `Accounts`).
- **Default Tiers (monthly confirmed uncounted points):** `40+` → `2,000 BDT` (Tier 1), `50+` → `4,000 BDT` (Tier 2), `60+` → `7,000 BDT` (Tier 4), `80+` → `10,000 BDT` (Tier 5), `100+` → `13,000 BDT` (Tier 6). Custom employee schemes (when configured via dual-control `POST /settings/api/incentive-schemes`) override the default scheme.
- **Payroll Void Release:** Finalizing a payroll run stamps `counted_in_run_id`. Voiding that run voids the generated `points_incentive` pay item and releases `counted_in_run_id` so those confirmed points roll cleanly into the replacement run.

## 5. Attendance Cutover Audit (`GET /attendance/api/v2/shadow-diff`)

- Before switching `ATTENDANCE_ENGINE` to `v2`, HR/Admin (`attendance.approve`) inspects `GET /attendance/api/v2/shadow-diff?month=YYYY-MM` and verifies `diff_count == 0` (or documents every difference) across all active staff.
