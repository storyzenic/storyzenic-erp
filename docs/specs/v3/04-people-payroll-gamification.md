# 04. People, Payroll and Gamification

Covers D5 (tiers), D6 (revision rule), D7 (point split), D8 (leaderboard), and the cutover of the v2 attendance and payroll engines.

## 4.1 The rule in one paragraph

When the PM marks a video **Delivered**, its main assignee earns the work type's points: long form 4, short form 2, demo video 1. The points are provisional. If the client sends it back and the PM records the cause as the editor's error, the points are forfeited. If the cause is the client's change of mind (or scope, or a technical issue outside the editor), the points stay. When the task is **Completed** (or 7 days pass after Delivered with no feedback), the points are confirmed. Each month, the confirmed total decides the incentive: only the highest tier reached pays.

## 4.2 Award rules

| # | Rule |
|---|---|
| R1 | Award at the first move into `delivered`. Points = the work type's points at that moment (snapshot), so later edits to the point table never change past awards. |
| R2 | One award per deliverable per person per source. Redelivery after a revision never awards again. |
| R3 | Main assignee (`assigned_editor_id`) gets the work type points. If the task was reassigned, the assignee at delivery gets them. |
| R4 | A subtask with a type earns that type's points for the subtask's assignee, provisional when the parent is delivered and the subtask is `done`, confirmed with the parent. |
| R5 | On `delivered → client_feedback/in_revision`, the PM must pick a cause: `editor_error`, `client_change`, `scope_change`, `technical`, `other`. For `editor_error` the PM ticks who was at fault: main assignee (default) and/or specific subtasks. Only those awards are forfeited. |
| R6 | Once an award is forfeited it stays forfeited, unless a dispute reverses the cause (4.6). |
| R7 | `rejected` forfeits all provisional awards on the task. |
| R8 | Confirmation at `completed`, or automatically 7 days after `delivered` with no feedback (setting `gamification.auto_confirm_days`, default 7). |
| R9 | After confirmation, points are final. Later fixes the client asks for become a new task. |
| R10 | Manual adjustments (plus or minus, with reason) go through a dual-control approval (`points_adjustment`, module `people`). |
| R11 | The person who sets the cause cannot be the person whose points it affects. If the PM is also the assignee, another user with `production.approve` sets it. |
| R12 | Work type cannot change after `in_progress` without PM rights and a reason (audit). This stops "split into shorts to farm points". |

## 4.3 Incentive tiers (D5)

Default scheme, effective-dated, editable in Settings as a financial setting (dual control, Owner on one side, HTTP 202):

| Tier | Min points in month | Incentive (BDT) |
|---|---|---|
| None | 0 | 0 |
| 1 | 40 | 2,000 |
| 2 | 50 | 4,000 |
| 4 | 60 | 7,000 |
| 5 | 80 | 10,000 |
| 6 | 100 | 13,000 |

Per-employee schemes replace the default for that person. From the owner's sheet: Sakib, 200 points → 5,000 BDT, 250 points → 10,000 BDT. A person on a custom scheme is judged only on their own tiers.

Only the highest tier reached pays. Tiers do not add up. Tier numbers follow the owner's sheet, where Incentive 3 is Sakib's custom tier, so the default scheme has no Tier 3.

Month attribution (default for open question Q1): a payroll month counts every award confirmed on or before its cutoff and not yet counted. Provisional awards at cutoff wait for the next month. The leaderboard shows both the confirmed figure (what pays) and the provisional figure (what may pay).

## 4.4 Payroll line

- At payroll draft, the engine sums confirmed, uncounted points per employee, finds the tier, and writes one `pay_items` row: `source_type='bonus'`, `bonus_or_deduction_kind='points_incentive'`, description "Performance incentive: 62 points, tier 60", amount in BDT. It marks the awards as counted in that run.
- The payroll run's existing dual approval covers the line. Voiding the run releases the awards for the next run (void, never delete).
- Journal posting follows the existing payroll posting (expense against salaries payable).
- Payslip (English, ADR-036): one line "Performance incentive (62 pts)".
- A red flag that blocks salary (unnotified leave) blocks the incentive line too, and releases with it when HR unblocks.

## 4.5 Leaderboard and profile (D8)

Leaderboard (`/points`, also a widget on Overview and My Inbox):

- Everyone with a login sees: rank, avatar, name, confirmed points, provisional points (lighter bar), deliveries this month, distance to the next tier ("8 points to Tier 4").
- Amounts in BDT are sent by the server only to the employee themself and to roles with `payroll.view` scope `all`. Hidden fields never reach the browser.
- Month picker; default current month.
- Editor-fault counts are visible to management only.

Profile, new **Points** tab:

- This month: progress bar across the person's tiers.
- Monthly history: points, tier, incentive (amount only for self and management).
- Award list: task code and title (link), work type, points, state, cause if forfeited.

## 4.6 Disputes

The affected employee can contest a cause once per task, with a note. A user with `people.approve` who is not the PM who set it decides. If reversed, a new event reinstates the award; nothing is edited in place. Both steps are in the audit log and in the task's Activity.

## 4.7 Worked example

Rakib, March:

- 5 long form delivered; one went back for `editor_error` → 4 × 4 = 16.
- 8 short form → 16.
- 4 demo videos → 4.
- 3 thumbnail subtasks at an owner-set 2 points → 6.
- Confirmed total 42 → Tier 1 → 2,000 BDT.

Sakib, same month, 205 confirmed points on his custom scheme → 5,000 BDT.

## 4.8 Data model sketch

Full DDL goes in migration 053 ([08](08-schema-roadmap-tests.md)).

- `point_awards`: id, employee_id, source_kind (`deliverable`, `subtask`, `adjustment`), source_id, points (snapshot, immutable), state (`provisional`, `confirmed`, `forfeited`, `reversed`), delivered_at, confirmed_at, counted_in_run_id, created_at. Trigger: no DELETE; `points` immutable; state moves only provisional → confirmed or forfeited, forfeited → reinstated only by a dispute event; confirmed → reversed only with a payroll void.
- `point_award_events`: append-only log of every state change with actor, reason, revision cause.
- `incentive_schemes` and `incentive_tiers`: scheme per default or per employee, effective-dated.
- `revisions.cause`, `revisions.cause_set_by`, `revisions.fault_scope` (main, subtask ids).

## 4.9 Attendance and payroll engine cutover

The owner's attendance rules are already encoded in the HR policy JSON (migration 044). What remains is turning them on safely:

1. Set the policy values the owner gave: grace (15 to 20 minutes, owner's pick), Friday lunch amount (`off_day.lunch_amount_bdt`, currently `null`), overtime approval rule. Each change is a new effective-dated policy version.
2. Make sure Settings shows these as plain fields ("Late grace, minutes", "Friday lunch, BDT"), not raw JSON. Build that form if the Settings Hub does not have it.
3. Run `ATTENDANCE_ENGINE=shadow` for one full month. Compare legacy and v2 per person per day; every difference gets a reason or a fix.
4. Switch `ATTENDANCE_ENGINE=v2`, then `PAYROLL_ENGINE=v2` from the next payroll month. Keep the legacy path for one more month as rollback.
5. Late explanation flow: keep the existing red flag respond and unblock routes. No time limit on explanations (owner rule).
6. Multi-channel attendance: Slack primary, K40 as door guard, new channels added as adapters (WhatsApp or a mobile check-in button with location as the next candidates).

## 4.10 Role defaults

| Action | CEO / Super Admin | CFO + Accounts + HR | PM | Editor | BD | Social / Content |
|---|---|---|---|---|---|---|
| See leaderboard points | Yes | Yes | Yes | Yes | Yes | Yes |
| See others' incentive amounts | Yes | Yes | No | No | No | No |
| Set revision cause | Yes | No | Yes (own projects) | No | No | No |
| Decide a dispute | Yes | Yes (HR) | No | No | No | No |
| Edit point tables and tiers (with approval) | Yes | Yes | No | No | No | No |
| Request a manual adjustment | Yes | Yes | Yes | No | No | No |

All defaults are editable in the Role Builder.
