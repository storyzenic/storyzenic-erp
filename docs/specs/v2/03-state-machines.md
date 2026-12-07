# 3. State Machines and Algorithms

Every engine in this section is deterministic: the same inputs and the same policy version always produce the same rows. Each engine runs inside the caller's transaction, takes the per-day advisory lock that `recompute_attendance_day` already takes (`pg_advisory_xact_lock(employee_id, work_date.toordinal())`), and never writes to a row that payroll has locked.

Table and column names refer to [02-schema-migrations.md](02-schema-migrations.md). File references are to the current repository.

## 3.0 Shared rules

| Rule | Detail |
|---|---|
| Business date | `Asia/Dhaka`, from `business_today()` and `_business_tz()` in `app/blueprints/attendance.py`. Never server local time |
| Policy lookup | `SELECT * FROM hr_policy_versions WHERE effective_from <= :work_date ORDER BY effective_from DESC LIMIT 1`. Cached per transaction. The row id is stored on every derived row |
| Expected working day | Not the shift's `weekly_holiday` (Friday), not in `holidays`, no approved leave, on or after `employees.start_date`, employee `status = 'active'` on that date |
| Idempotency | Each derived day stores `inputs_sha256`: SHA-256 of canonical JSON (sorted keys, no whitespace) over event refs and times, correction ids, leave id, holiday id, shift id, policy id. Equal hash means no write and no downstream fan-out |
| Locked rows | `attendance_days.locked_by_payroll = TRUE` is never rewritten. A changed input on a locked day produces an adjustment for the next open payroll run (3.2.5, 3.3.6) |
| Money | Python `Decimal`, each line quantized to `0.01` with `ROUND_HALF_UP`. Totals are sums of rounded lines so the payslip always adds up |
| Fan-out | After a day row changes, the same transaction calls, in order: late streak engine (3.2), overtime and off-day engine (3.4), red flag resolver (3.5). Each is a no-op when its own inputs did not change |

## 3.1 Attendance reconciliation

### 3.1.1 Inputs

`reconcile_day(cur, employee_id, work_date)` replaces the body of `recompute_attendance_day` and keeps its name, signature, advisory lock and `WHERE attendance_days.locked_by_payroll = FALSE` upsert guard, so every existing caller (ingest, `drain_attendance_recompute_queue`, `_materialize_day`, corrections approval) keeps working.

| Input | Source | Change from today |
|---|---|---|
| Shift and window | `_get_employee_shift`, `_shift_local_bounds`, `_punch_window_utc` | None. The default shift is seeded 10:00 to 19:00, Friday off |
| Door events | The existing `raw_punches` query in `recompute_attendance_day`, moved verbatim into `fetch_k40_events()` | None. Legacy badge fallback and mock filtering stay exactly as they are |
| Channel events | `attendance_raw_events` joined to `attendance_channel_identities` valid on the work date, minus retracted events. Same shape as `v_attendance_events` but filtered to the window | New |
| Corrections | Approved `punch_corrections` for the day, including the new `channel_conflict` type | `time_fix` handling unchanged |
| Day context | `holidays`, approved `leave_requests`, `employees.attendance_mode` (`device` = office, `remote`) | None |
| Policy | `reconcile`, `late` and `overtime` blocks of the effective policy version | New |
| Outages | `attendance_channel_outages` overlapping the scheduled start | New |

### 3.1.2 Algorithm (`reconcile.mode = primary_with_door_guard`)

```text
1  lock(employee_id, work_date)                           # existing advisory lock
2  P  = policy(work_date); S = shift(employee, work_date)
3  W  = punch_window_utc(...)                             # existing
4  day_off = on_leave | holiday | weekend | None         # existing precedence
5  door    = dedupe(fetch_k40_events(W), merge_minutes)  # existing merge rule
6  chan    = fetch_channel_events(W)                      # check_in, check_out, presence
7  primary = [e for e in chan if e.channel_role == 'primary']
8  apply time_fix and channel_conflict corrections exactly like today's time_fix branch
9  claimed_in  = min(check_in in primary)  else None
   claimed_out = max(check_out in primary) else None
   door_first  = door[0]  if door else None
   door_last   = door[-1] if door else None
10 first_in = correction_in
             or claimed_in
             or door_first
             or min(any fallback-channel check_in or presence)
11 office_day = employee.attendance_mode == 'device' and day_off is None
12 if office_day and claimed_in and door_first
      and door_first - claimed_in > P.reconcile.door_guard_minutes:
        flags += 'door_after_checkin'
        lateness_basis = door_first              # device evidence wins until HR decides
        state = 'conflict'
   else lateness_basis = first_in
13 last_out (worked time)   = correction_out or max(claimed_out, door_last, fallback check_out)
   last_out (overtime basis) = door_last if office_day and door_last else last_out
   if claimed_out and door_last and door_last > claimed_out: flags += 'checkout_before_last_door'
14 informational flags:
     claimed_in is None and door_first      -> 'missing_primary'
     |claimed_in - door_first| > skew_tol   -> 'multi_channel_skew'   (only when below door guard)
     primary event outside W was ignored    -> 'outside_window'
     identity row created after work_date   -> 'identity_unverified'
     primary channel outage overlaps start  -> 'channel_outage', state = 'pending_review'
15 state (unless already conflict or pending_review):
     any approved correction used           -> 'manual'
     office_day and only primary evidence
       and P.reconcile.require_corroboration_on_office_days -> 'uncorroborated'
     only self_reported channels            -> 'uncorroborated'
     otherwise                              -> 'verified'
16 status, late_minutes, half_day, missing_out: today's rules, with
     grace = P.late.grace_minutes, unless S.is_default is FALSE and the shift sets its own grace
17 post_shift_minutes = max(0, minutes(last_out_ot_basis - max(S.end, P.overtime.start_after_local)))
18 expected_working_day = day_off is None and employment active on work_date
19 off_day_kind = 'friday' for weekend, 'holiday' for holiday, else NULL
20 inputs_sha256 = sha256(canonical inputs); unchanged -> return stored row, no fan-out
21 upsert ... WHERE locked_by_payroll = FALSE
   (locked and hash differs -> insert post-lock adjustment marker, see 3.2.5)
22 fan-out: late streak, overtime and off-day, red flag resolver
```

`ot_minutes` keeps today's formula so existing reports do not move. Payroll v2 reads `overtime_candidates`, never `ot_minutes`.

### 3.1.3 Outcome table

All rows assume a working Sunday, shift 10:00 to 19:00, grace 15, door guard 20, office employee unless stated.

| # | Slack | K40 door | Result | State, flags |
|---|---|---|---|---|
| 1 | in 09:58, out 19:05 | 09:55, 19:07 | present, late 0 | verified |
| 2 | in 10:12 | 10:10 | present, inside grace | verified |
| 3 | in 10:25 | 10:27 | late 25 | verified |
| 4 | none | 10:05 | present | verified, `missing_primary` |
| 5 | in 09:59 | 10:45 | late 45, lateness from door | conflict, `door_after_checkin` |
| 6 | in 10:00 | none | present | verified, or `uncorroborated` if the policy requires corroboration |
| 7 | in 10:00 (remote employee) | none | present | verified |
| 8 | none | none, Slack outage 09:30 to 11:00 | absent | pending_review, `channel_outage`; red flag created as `held_outage` |
| 9 | out 22:00 only | last door 19:10 | worked to 22:00, overtime basis 19:10 | `checkout_before_last_door` not set; OT eligible minutes use 19:10 |
| 10 | in 09:50 on Friday | 09:52, 17:30 | weekend with 458 worked minutes | off-day award, 3.4 |

Row 5 is the only case where the channels disagree in a way that changes pay. HR resolves it through a `punch_corrections` row with `correction_type = 'channel_conflict'`, which already carries maker/checker dual control (`chk_punch_corr_dual`). The approved correction sets the authoritative in time and the day recomputes to `manual`.

### 3.1.4 Slack event intake

1. `POST /integrations/slack/events` verifies `X-Slack-Signature` v0 over the raw body with the existing helper in `app/blueprints/integrations.py`, rejects timestamps older than 300 s, answers `url_verification`, and returns 200 within Slack's 3 s budget.
2. Only `message` events in the configured `attendance_channels.config_json.channel_id` and the slash commands listed in `commands` are accepted. Edits, bot messages and thread replies are ignored. A deleted message inserts a `retract` event.
3. The text is matched against `keywords_in`, `keywords_out`, `/leave` and `/wfh`, case-insensitive, whole-token. Anything else is ignored and never stored.
4. `occurred_at_utc` is Slack's `event_ts` (`clock_source = 'provider'`). `external_event_id` is `event_id`, so a Slack retry hits `UNIQUE (channel_id, external_event_id)` and is dropped.
5. Events whose `team_id` differs from the channel's configured `team_id` are rejected. The subject is the Slack `user` id. The identity lookup prefers `external_tenant` equal to the event's `team_id` and falls back to `''`, which the 043 backfill copies from `slack_user_links.team_id` for links made before workspace pinning. If no active identity exists, the event is still stored. It resolves later if HR links the identity with `valid_from` on or before that date, and the day gets `identity_unverified`.
6. Insert, then enqueue `(employee_id, work_date)` into `attendance_recompute_queue` and reply in a thread through the outbox: "Checked in 09:58" or "Not recorded: link your Slack account". The handler never runs the reconciler inline.

Telegram (`/in`, `/out` through the existing bot link) and web check-in (session user, `allowed_cidrs` optional, `self_reported`) use the same adapter contract: `parse(request) -> list[RawEvent]`, `verify(request) -> bool`, `subject(request) -> (tenant, subject)`. A new channel is one adapter class plus one `attendance_channels` row.

## 3.2 Late streak engine

### 3.2.1 Definitions

| Term | Meaning |
|---|---|
| Counted day | An expected working day (3.0) whose `attendance_days.status` is not `on_leave` |
| Late day | A counted day with `late_minutes > 0` whose current `late_explanations` row is not `excused` |
| Excused day | A late day whose explanation is `excused`. It counts as on time and resets the counter |
| Pending day | A late day with a `pending` explanation. It counts as late until decided |
| Absent day | Status `absent`. Resets the counter when `late.absence_breaks_streak` is true (seed: true) |
| Leave day | Approved leave. Skipped entirely when `late.leave_breaks_streak` is false (seed: false) |

Fridays and holidays are never counted days, so they neither extend nor break a streak. A streak crosses month boundaries; the penalty belongs to the month of its trigger date.

### 3.2.2 Algorithm

```python
def desired_penalties(employee_id, scan_from, scan_to):
    counter, dates, out = 0, [], []
    for day in counted_days(employee_id, scan_from, scan_to):      # ordered, Fridays/holidays/leave removed
        P = policy(day.work_date)
        if P.late.penalty_mode != "deduct":
            counter, dates = 0, []
            continue
        if day.is_late:                                             # late and not excused
            counter += 1
            dates.append(day.work_date)
            if counter >= P.late.streak_length:
                out.append(Penalty(trigger=day.work_date, dates=tuple(dates),
                                   days=Decimal(P.late.penalty_days), policy_id=P.id))
                counter, dates = 0, []                             # reset after every penalty
        elif day.status == "absent" and not P.late.absence_breaks_streak:
            continue
        else:
            counter, dates = 0, []
    return out
```

`scan_from` is the later of `employees.start_date` and 400 days before today. Older history is frozen. At 25 staff this is about 7,500 day rows per full rescan, well under 50 ms.

### 3.2.3 Reconciling desired against stored

Run for one employee after any change to a day row, a late explanation decision or a policy version:

| Stored row | In desired set | Action |
|---|---|---|
| none | yes | Insert `accrued` |
| `accrued` | yes, same dates | Keep |
| `accrued` | no, or dates changed | `voided`, `status_reason = 'recomputed: <cause>'`, then insert the new one if desired |
| `locked` | yes, same dates | Keep |
| `locked` | no | `reversal_pending` with reason. The next payroll draft refunds it |
| `reversal_pending` | yes again | Stays pending. The draft shows both the refund and a new `accrued` row, and the warning list says why |

A new desired penalty whose trigger date sits in an already finalized month is inserted as `accrued` and deducted in the next open run, with the original dates in the line description. It never edits the locked run.

### 3.2.4 Worked example

Week runs Saturday to Thursday, Friday off, Monday the 10th is a public holiday.

| Date | Day | Late? | Counter | Event |
|---|---|---|---|---|
| 1 | Sat | late 22 | 1 | |
| 2 | Sun | late 31 | 2 | |
| 3 | Mon | on time | 0 | reset |
| 4 | Tue | late 18 | 1 | |
| 5 | Wed | late 40 | 2 | |
| 6 | Thu | late 16 | 3 | penalty P1 (4, 5, 6), reset |
| 7 | Fri | weekly holiday | | not counted |
| 8 | Sat | late 25 | 1 | |
| 9 | Sun | late 19 | 2 | |
| 10 | Mon | public holiday | | not counted |
| 11 | Tue | late 21 | 3 | penalty P2 (8, 9, 11), reset |

On the 20th, HR marks the explanation for the 9th as `excused`. The rescan gives 8 → 1, 9 → reset, 11 → 1, so P2 is no longer desired. If P2 is still `accrued` it is voided. If that month was already finalized it moves to `reversal_pending` and the next payslip carries a `late_penalty_reversal` line equal to the amount originally deducted.

### 3.2.5 Late explanation lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending: employee submits (any time, no deadline)
    pending --> withdrawn: employee withdraws
    pending --> excused: reviewer, not self
    pending --> unexcused: reviewer, note >= 5 chars
    excused --> superseded: re-review creates a new row
    unexcused --> superseded: employee submits new evidence, new row
    withdrawn --> [*]
    superseded --> [*]
```

- Reviewer: any user with `attendance.approve` whose data scope covers the employee. `trg_late_explanations_not_self` blocks self-review in the database.
- Every transition enqueues the late streak engine for the employee from `work_date`.
- One live explanation per day (`uq_le_current`). A re-review inserts a new row with `supersedes_id`, so the decision history is never overwritten.
- Late days on locked attendance rows can still be explained. The decision changes the penalty set through 3.2.3, never the locked day row.

## 3.3 Payroll formula and run lifecycle

### 3.3.1 Rates

For employee `e`, month `M` and the policy `P` effective on the last day of `M`:

| Symbol | Definition |
|---|---|
| `B` | Monthly base in BDT from `_employee_base_bdt` (active `pay_profiles` row, FX resolved through `resolve_fx_rate`), prorated exactly as `_working_dates` does today for joiners and leavers |
| `D` | Divisor: `fixed_30` → 30; `calendar_days` → days in `M`; `working_days` → expected working days in `M` for the default shift; `custom` → `salary.daily_rate_divisor_custom` |
| `daily` | `B / D` |
| `W` | Overtime wage base: `B` when `overtime.wage_base = 'gross_monthly'`, `B × salary.basic_percent / 100` when `'basic'` |
| `hourly` | `W / D / overtime.hourly_basis_hours` |

Items accrued on a day carry their own `policy_version_id`. Their multiplier and mode come from that row, not from `P`.

### 3.3.2 Lines

| Component | Kind | Amount |
|---|---|---|
| `base_salary` | earning | `B` |
| `absence_deduction` | deduction | `daily × absent_days`, where absent days are expected working days with status `absent`, excluding days whose red flag was unblocked with `absence_treatment` in (`converted_to_paid_leave`, `not_absent`) |
| `unpaid_leave_deduction` | deduction | `daily × approved unpaid leave days` |
| `late_penalty` | deduction | `daily × penalty_days`, one line per `accrued` penalty with trigger date on or before the month end |
| `late_penalty_reversal` | earning | The exact `amount_bdt` of the original `late_penalty` line, looked up by `source_ids` in the run that locked it |
| `overtime` | earning | `hourly × approved_minutes / 60 × multiplier`, one line per `approved` candidate dated in `M` |
| `off_day_premium` | earning | `daily × day_fraction × k`, with `k = pay_multiplier` for `additional` and `pay_multiplier - 1` for `total` |
| `off_day_lunch` | earning | `lunch_amount_bdt` of each verified award |
| `pay_item_addition` / `pay_item_deduction` | earning / deduction | Approved `pay_items` for the month, as today |

`net = Σ earnings - Σ deductions - Σ tax`. If `net < 0`, the draft is blocked with warning `negative_net` and CFO decides which deductions move to the next month. The engine never produces a negative payslip and never silently drops a line.

Every line row stores `quantity`, `unit`, `rate_bdt`, `multiplier`, the source table and ids, and a description in English and Bangla, so the payslip can show the arithmetic.

### 3.3.3 Worked example

Base 30,000 BDT, divisor `fixed_30`, wage base gross, 8 hour basis, OT multiplier 2.00, Friday mode `additional` at 2.00, lunch fixed at `L` BDT.

| Line | Arithmetic | BDT |
|---|---|---|
| Base salary | | 30,000.00 |
| Overtime, 90 approved minutes | 30,000 / 30 / 8 = 125.00 per hour; 1.5 × 125.00 × 2.00 | 375.00 |
| Friday full day | 1,000.00 × 1.00 × 2.00 | 2,000.00 |
| Friday lunch | | `L` |
| Late penalty, 1 day | 1,000.00 × 1.00 | -1,000.00 |
| Unnotified absence, unpaid | 1,000.00 × 1 | -1,000.00 |
| **Net** | | **30,375.00 + `L`** |

With `pay_mode = 'total'` the Friday line becomes 1,000.00 × 1.00 × (2.00 - 1) = 1,000.00. This is decision D7 in the README.

### 3.3.4 Run lifecycle

```mermaid
stateDiagram-v2
    [*] --> draft: autodraft job or manual create
    draft --> superseded: inputs changed, rebuilt
    draft --> verified: CFO + HR verifies
    draft --> voided
    verified --> superseded: inputs changed, rebuilt
    verified --> finalized: CEO approves, journal posted
    finalized --> paid: disbursement journal
    finalized --> voided: reversal journal
    paid --> voided: reversal journal
    superseded --> [*]
```

| Step | Who | Guard | Writes |
|---|---|---|---|
| Autodraft | Worker `run_payroll_autodraft` | Business date is on or after `payroll.autodraft_day` of `M+1` and no active run for `M` | `payroll_runs (origin='autodraft', status='draft')`, `payroll_run_lines`, `warnings_json`, `inputs_sha256` |
| Rebuild | Worker, every tick while `draft` or `verified` | Hash of all inputs differs | In one transaction: old run to `superseded`, new run with `supersedes_run_id`. A verified run must be verified again |
| Verify | `payroll.approve` holder, typically CFO + HR, MFA, `@require_recent_auth` | No blocking warning | `verified_by`, `verified_at` |
| Approve | Super Admin, MFA, recent auth | `approved_by <> verified_by` (`chk_payroll_verify_dual`, `chk_payroll_dual_v3`) | See 3.3.5 |
| Pay | Existing disbursement endpoint | Status `finalized` | Disbursement journal for every non-held payslip |

Blocking warnings: missing pay profile, any `attendance_days` in `M` with state `conflict` or `pending_review`, `held_outage` red flags in `M`, `negative_net`, null lunch amount when an award needs it. Non-blocking warnings: pending OT candidates, pending late explanations, pending off-day verification. Pending items are left out of this month and roll into the next draft. They are never auto-approved.

### 3.3.5 Finalization transaction

One database transaction, in this order:

1. Re-check `status = 'verified'` with `SELECT ... FOR UPDATE` and the inputs hash. A mismatch aborts with HTTP 409 and triggers a rebuild.
2. Lock attendance: `UPDATE attendance_days SET locked_by_payroll = TRUE, locked_payroll_run_id = :run` for every row in `M`.
3. Lock items: penalties, OT candidates and off-day awards used by the run move to `locked` with `payroll_run_id`. Penalties refunded by the run move from `reversal_pending` to `reversed` with `reversed_in_run_id`.
4. Insert one `payslips` row per employee from the lines (gross, deductions, net, `snapshot_json` with every line, `lines_sha256`, `payout_held` from `v_employee_salary_block`). Payslips are immutable after this insert.
5. Insert `payroll_payout_holds` for each held employee, `statutory_deadline` set to the 7th expected working day after the end of `M`, following s.123 as summarised in the README sources.
6. Post the accrual journal through the existing posting helper: salary expense debit, salaries payable credit, balanced per currency. Held net stays in salaries payable.
7. Set `journal_entry_id`, `approved_by`, `approved_at`, `status = 'finalized'`.
8. `log_audit(..., cur=cur)` and queue notifications through the outbox.

### 3.3.6 Post-lock changes

A locked month is never recomputed. Changes that land after finalization flow forward:

| Change | Effect |
|---|---|
| Late explanation excused for a locked day | Penalty to `reversal_pending`, refunded in the next run |
| Red flag unblocked as `not_absent` or `converted_to_paid_leave` for a locked day | A `pay_items` addition of `daily` from the locked run, created by the unblock action with `source_type = 'salary'` and a reference to the flag, approved through normal pay item dual control |
| Punch correction approved for a locked day | Rejected today by the locked-day guard. Unchanged |

## 3.4 Overtime and off-day work

### 3.4.1 Overtime candidates

```mermaid
stateDiagram-v2
    [*] --> below_threshold: eligible < min_minutes
    [*] --> pending: eligible >= min_minutes
    pending --> approved: approver, not self
    pending --> rejected: approver, note required
    pending --> superseded: day recomputed with different minutes
    approved --> superseded: day recomputed with different minutes
    below_threshold --> superseded: day recomputed
    approved --> locked: payroll finalized
```

Creation, inside the reconciler fan-out, on expected working days only:

```text
detected = post_shift_minutes measured from the claimed checkout
eligible = floor(post_shift_minutes on the overtime basis / rounding_minutes) * rounding_minutes
eligible = min(eligible, max_minutes_per_day)
status   = 'below_threshold' if eligible < min_minutes else 'pending'
```

- `overtime.start_after_local` (19:00) is the start of overtime, not the shift end plus grace. Working 19:00 to 19:40 with `min_minutes = 30` and `rounding_minutes = 15` gives eligible 30 and a pending candidate.
- Approval sets `approved_minutes <= eligible_minutes` (`chk_otc_cap`) and copies the policy multiplier into the row. The approver cannot type a multiplier.
- Approvers: users with `attendance.approve` whose scope covers the employee. PMs approve their team, CFO + HR approve anyone. The database blocks self-approval.
- `requires_approval` is fixed to `true` in v2.0 and not exposed in the Settings Hub, because `chk_otc_decided` requires a human decider for every paid candidate.
- A recompute that changes eligible minutes supersedes the live row and inserts a new one. An approved candidate whose minutes did not change stays approved.

### 3.4.2 Off-day work awards

On a Friday or holiday with any presence:

| Worked minutes | `day_fraction` |
|---|---|
| ≥ `off_day.full_day_min_minutes` (seed 360) | 1.00 |
| ≥ `off_day.half_day_min_minutes` (seed 180) | 0.50 |
| below | no award |

- Minutes beyond the default shift length (540) on an off day create an `overtime_candidates` row with `kind = 'off_day_excess'` when `off_day.excess_minutes_to_overtime` is true.
- Verification: `auto_verified` when a door punch or an `identity_verified` primary event exists; `pending` when the only evidence is self-reported. Pending awards need `hr_verified` by an `attendance.approve` holder who is not the employee.
- Lunch: `fixed` pays `lunch_amount_bdt` per award; `reimbursement` pays the receipt amount up to `lunch_reimbursement_cap_bdt` and requires a receipt link; `none` pays nothing. A null amount in the policy blocks the draft rather than paying zero.
- `holiday_treatment = 'same_as_friday'` applies the same rule to public holidays. Any other value is rejected by the settings validator in v2.0.

## 3.5 Red flag lifecycle

### 3.5.1 Detection

Worker step `run_unnotified_absence_scan`, once per working day after `absence.unnotified_cutoff_local` (12:00 Dhaka):

```text
for each active employee with expected_working_day(today):
    skip if any presence or check_in event exists today on any enabled channel
    skip if a leave_requests row covers today with notified_at <= cutoff and status approved,
         or status pending and absence.pending_leave_counts_as_notice
    skip if a holiday was declared for today, including after the fact
    candidates += employee
if primary channel has an open outage or health 'down', or
   len(candidates) / expected_staff * 100 >= absence.mass_absence_hold_percent:
    insert flags with status 'held_outage', alert HR to confirm or void
else:
    insert flags with status 'open', blocks_salary TRUE, detection_snapshot = evidence JSON
```

The partial unique index `uq_erf_absence_day` makes the scan idempotent: a second run on the same day inserts nothing.

### 3.5.2 States

```mermaid
stateDiagram-v2
    [*] --> open: scan, normal conditions
    [*] --> held_outage: scan during outage or mass absence
    held_outage --> open: HR confirms
    held_outage --> voided: HR voids (outage confirmed)
    open --> unblocked: CFO + HR or Super Admin, MFA, reason >= 20 chars
    open --> voided: wrong flag (holiday declared after the fact, duplicate)
    unblocked --> [*]
    voided --> [*]
```

`sz_red_flag_transition` enforces these edges and makes closed flags immutable.

### 3.5.3 Effects while open

| Effect | Mechanism |
|---|---|
| Notifications | On insert: the employee (in-app, Slack DM through the outbox, email), every user whose role holds `people.approve`, and every Super Admin. Daily reminder to the same people while open |
| Display hidden | When `v_employee_salary_block.salary_blocked` is true, the employee's own payslip previews, running salary figures and the compensation tab render "Salary on hold, contact HR". PMs see the same. CFO + HR and Super Admin see the figures with a red hold badge |
| Payout held | Finalization writes `payout_held = TRUE` and a `payroll_payout_holds` row. Disbursement skips held payslips |
| Accrual | Unchanged. Earned wages keep accruing; the absent day itself is deducted by the normal absence rule. Decision D4 |
| Late check-in | If the employee checks in after the cutoff, `late_checkin_detected_at` is set and HR is notified. The flag stays open; `auto_resolve_on_late_checkin` is false in the seed |
| Escalation | From 2 working days before `statutory_deadline`, a daily alert goes to every Super Admin naming each still-held payslip |

### 3.5.4 Unblock

- Permission `people.approve`, granted by default only to `cfo_acc_hr` and Super Admin. The Role Builder warns when anyone grants it to another role.
- `@require_recent_auth` and an MFA-enrolled session.
- Required fields: `unblock_category`, `absence_treatment`, `unblock_reason` of at least 20 characters. The database enforces all three and blocks self-unblock.
- `absence_treatment` effects:
  - `unpaid_absence`: the day stays absent and is deducted.
  - `converted_to_paid_leave`: inserts an approved paid `leave_requests` row with `notified_via = 'hr_manual'`, `entered_by`, `backdate_reason`, then recomputes the day to `on_leave`.
  - `not_absent`: requires a linked approved `punch_corrections` row for that day, which carries its own dual control, then recomputes the day.
- When the last open blocking flag closes, every `held` payout hold for the employee becomes `released` in the same transaction, and the disbursement step pays it with its own journal.
- `log_audit("red_flag_unblocked", "employee_red_flag", id, old_data, new_data, cur=cur)`.

## 3.6 RBAC evaluation

### 3.6.1 Decision procedure

```python
def decide(user, module_key, action, record=None) -> Decision:
    if not user or user.status != "active":                     return deny("inactive")
    # session_version is already checked by app/auth.py on every request
    if RBAC_ENGINE == "legacy":                                  return legacy_has_permission(...)
    role = roles[user.role_id]
    if role is None or role.archived_at:                         return deny("no active role")
    if role.requires_mfa and not user.totp_enabled:              return deny("mfa required")
    if role.is_superadmin:                                       return allow(scope="all")
    module = app_modules.get(module_key)
    if not module or not module.is_active:                       return deny("module")
    if action not in module.supported_actions:                   return deny("action")
    for needed in {action, "view"}:                              # every action also needs view
        o = override(user.id, module_key, needed)                # unexpired only
        if o and o.effect == "deny":                             return deny("override")
        g = o if (o and o.effect == "grant") else role_permission(role.id, module_key, needed)
        if not g:                                                return deny("not granted")
    scope = override_or_role_scope(user, module_key, action)
    if record is not None and not in_scope(user, module_key, scope, record):
        return deny("scope")
    return allow(scope=scope)
```

Deny by default. An override `deny` always wins over a role grant. Results are memoised on `flask.g` keyed by `(user.id, user.permissions_version, role.updated_at)`. Any change to a role's grants bumps `roles.updated_at`; any override change bumps the user's `permissions_version`.

### 3.6.2 Data scopes

| Scope | Production, time | People, attendance, payroll | CRM, outreach |
|---|---|---|---|
| `all` | Everything | Everything | Everything |
| `team` | Deliverables of projects where `projects.pm_id` is the user, plus deliverables assigned to the user's reports | The user's employee row and every employee whose `manager_employee_id` chain reaches it (depth cap 20) | Leads owned by the user or by users whose employees report to them |
| `own` | Deliverables where `assigned_editor_id` is the user's employee (today's `editor_scope_employee_id`) | The user's own employee row | Leads where `owner_id` is the user |

Each module registers one scope resolver returning a SQL fragment and parameters from a literal allow-list. Every fragment is listed in `docs/security/SQL_REVIEW.md`. Existing record checks in `app/entity_access.py` (`can_access_entity`) call `decide(..., record=...)` instead of reading `designation_code`.

### 3.6.3 Seeded matrix (view scope)

| Module | Super Admin | CFO + Acc + HR | Project Manager | Business Development | Social / Content | Editor |
|---|---|---|---|---|---|---|
| Overview | all | all | all | none | none | none |
| Goals | all | from legacy grants | all | all | all | none |
| Production, time | all | from legacy grants | all, time `team` | from legacy grants | time `own` | `own` |
| People | all | all | `team` | none | none | `own` |
| Attendance | all | all | from legacy grants | from legacy grants | `own` | `own` |
| Payroll | all | all | from legacy grants | from legacy grants | `own` | `own` |
| CRM, outreach, AI | all | from legacy grants | from legacy grants | all, outreach edit `own` | none | none |
| Settings, roles | all | payroll and attendance settings only | none | none | none | none |

"From legacy grants" means the `access_rules` row of the mapped designation is copied as-is by migration `041`, so nobody gains or loses access on cut-over day. A regression test snapshots the pre-migration `has_permission` answer for every (user, module, action) pair and compares it with `decide` after migration.

### 3.6.4 Role Builder guardrails

- Only Super Admin can create, edit, clone or archive roles, and every save needs recent auth.
- Nobody can edit their own role's grants or their own overrides (`chk_upo_not_self` covers overrides).
- `is_superadmin` can only be set or cleared by a Super Admin, and at least one active Super Admin must remain (deferred constraint triggers in `041`).
- Granting `people.approve`, `payroll.approve` or any `manage_settings` shows a confirmation that names the effect.
- Every change writes `audit_log` with the before and after grant sets.

### 3.6.5 Code migration

`designation_code` and `require_roles(` appear 108 times across 21 files in `app/`. Each call site becomes one of:

| Today | v2.0 |
|---|---|
| `designation_code == "owner"` | `role.is_superadmin` |
| `require_roles("owner", "accounts")` | `require_permission("<module>", "approve")` |
| `_PRIVILEGED_ROLES = ("owner", "pm", "accounts")` in `attendance.py` | `decide(user, "attendance", "approve").allowed` |
| `editor_scope_employee_id(user)` | `decide(user, "production", "view").scope == "own"` plus the scope resolver |
| `designation_code == "client"` branches | Deleted, see 3.7 |

`require_module` keeps its name and signature and calls `decide`, so no blueprint's decorators change. A CI grep test fails if `designation_code` appears anywhere in `app/` outside `app/rbac.py` (legacy engine) and profile display code.

## 3.7 Portal teardown

Done in Phase 1 in one PR, after migration `042` has run. Deletion of code, not of data.

| Location | Change |
|---|---|
| `app/blueprints/portal.py`, `templates/portal.html` | Delete. `/portal` and `/portal/*` return 410 Gone through a two-line stub for one release so old bookmarks get a clear page, then the stub goes too |
| `app/__init__.py:408`, `:426` | Remove the import and `register_blueprint(portal_bp)` |
| `app/__init__.py:279` | Drop `"/portal"` from the sensitive path tuple |
| `app/auth.py:578`, `:855` | Post-login redirect always goes to `/` |
| `app/blueprints/core.py:108-110`, `:363` | Remove the client redirect and the client search short-circuit |
| `app/blueprints/core.py:532-540` | Remove the client/portal matrix rule. The Role Builder replaces this endpoint |
| `app/rbac.py:16-27`, `:72` | Remove `ROLE_CLIENT`, `PORTAL_MODULE`, `_module_allowed_for_designation`; keep the legacy engine otherwise intact until v2.1 |
| `app/settings_engine.py:105-117`, `:226-228`, `:481-483` | Remove the `portal` module defaults and validators. Move `hide_editor_names_default` to `clients` |
| `app/blueprints/clients.py:117` | Read `get_setting("clients", "hide_editor_names_default", True)` |
| `app/blueprints/production.py:43-50`, `:364` | Remove client scoping branches. Keep the `'client'` author type inserts at `:477` and `:494`, which record transcribed client feedback |
| `app/blueprints/enterprise.py` (lines 74, 92, 130, 194, 238, 381-386, 824-889) | Remove client branches in chatter, invoices, credit notes and helpdesk. The staff filters `d.code <> 'client'` at 502, 803 and 850 stay until v2.1 because retired client users still exist |
| `app/blueprints/settings_api.py:87`, `:167` | Remove client guards |
| `app/blueprints/integrations.py:606` | Keep: it refuses to link chat accounts to client users |
| `app/crm_journey.py:29` | Remove the `portal_access` onboarding step |
| `app/mcp_server.py` | Remove any portal or client-user tool; the MCP server stays staff-only |
| `seed.py` | Stop seeding the client designation's access rules and demo client login |
| `tests/` (12 files reference the portal) | Delete `tests/test_stage4_portal_bi_e2e.py` portal cases; replace portal assertions elsewhere with a test that `/portal` returns 410 and that no active user has the client designation |

E-sign links (`esign_requests.token`) and invoice payment links are token-scoped public pages, not portal logins, and stay unchanged.

Exit check: `rg -n "portal" app templates` returns only the HubSpot `portal_id` adapter field in `app/adapters/__init__.py`, and the 410 stub during its one release.
