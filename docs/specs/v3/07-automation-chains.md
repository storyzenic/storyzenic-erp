# 07. Automation Chains

Covers D10: all four chains. Each chain is a **playbook**: a set of Automation v2 rules shipped as code-defined defaults, switchable in Settings, idempotent, and logged step by step in the automation run log. Humans appear only at the checkpoints marked **Human step**.

## 7.1 New triggers and actions for Automation v2

Existing triggers include `deliverable.stage_changed`, `invoice.overdue`, `invoice.paid`, `lead.created`, `attendance.late` (`app/automation_engine.py:35`). Add:

| Trigger | Fired by |
|---|---|
| `deliverable.status_changed` | v3 status model (keeps `stage_changed` during the flag period) |
| `deal.won`, `deal.lost` | Deal board |
| `proposal.signed` | E-sign completion |
| `meeting.booked`, `meeting.canceled`, `meeting.no_show`, `meeting.ended` | Calendly and Google sync |
| `payment.received` | Payment record created |
| `task.stale` | Worker: no status change and no time logged for N working hours |
| `client.feedback_overdue` | Worker: `delivered` with no client response for N hours |
| `timer.forgotten` | Worker: timer running past 19:00 or after check-out |
| `points.tier_reached` | Points engine |
| `month.attendance_closed` | Payroll calendar |

| Action | Notes |
|---|---|
| `project.create_from_template` | Wraps `instantiate_work_template` |
| `task.suggest_assignee` / `task.assign` | Uses Workload numbers and skills |
| `meeting.create_prep_task` | Prep and log-outcome tasks |
| `email.draft` | Always lands in AI Queue unless the client is switched to auto |
| `invoice.draft_line` | Adds a line to the month's draft invoice |
| `payroll.prepare_run` | Engine v2 draft, never approves |
| `report.weekly_ceo` | Builds and delivers the weekly report |

Forbidden as automatic actions, as today: approving anything, sending money, voiding financial records, changing pay or bank details.

## 7.2 Chain A: client onboarding to project setup

Trigger: `proposal.signed`, or `deal.won` plus deposit paid (setting `onboarding.start_on`: `signature` or `deposit`).

1. Organization flagged as client; `clients` row created or linked through `clients.organization_id`.
2. Contract version drafted from the proposal terms. **Human step:** Commercial terms keep their dual-control approval.
3. Project created from the package's work template: deliverables for the first month's quota, each with work type, estimate and due date counted in working days (Friday and holidays skipped).
4. PM assigned by rule (fewest active projects), editable.
5. Deposit or first retainer invoice drafted. **Human step:** Sent after approval while the client is on approve-first.
6. Onboarding checklist on the project: style memory form, brand assets link, channel access, footage delivery method, preferred channel (email or Slack).
7. Welcome email with the kickoff booking link drafted. **Human step:** Approve in AI Queue.
8. Optional adapters (off by default): Slack channel, Drive folder link.
9. Deliverables start in `awaiting_assets`; when a footage link arrives (email reply parser, Slack, or the inbound webhook form) they move to `to_do` and the SLA starts.

Done when: project, deliverables, PM, draft invoice and welcome draft all exist.
Metric: signature to first task in `to_do`, target under 1 working day.

## 7.3 Chain B: task assignment, deadlines, follow-up

Trigger: task enters `to_do`.

1. Suggest an assignee: has the skill tag, lowest load for the due window, not on leave. If `production.auto_assign` is on and only one person fits, assign; else the PM gets a one-tap suggestion in My Inbox.
2. Due date from the work type SLA counted from `footage_received_at`.
3. SLA reminders at 80% and 100% (existing worker).
4. 10:00 daily digest per person: today's tasks, overdue items, unsubmitted time.
5. `task.stale`: `in_progress` with no status change and no time for 8 working hours → nudge the assignee; 16 hours → nudge the PM.
6. `in_review` waiting over 4 working hours → nudge the reviewer.
7. `client.feedback_overdue`: `delivered` for 48 hours with no response → follow-up email draft; **Human step:** approve it. At 7 days points auto-confirm (rule R8 in [04](04-people-payroll-gamification.md)) and the PM is asked to mark Completed.
8. **Human step:** on a client reply with changes, the PM gets "Move to Client's Feedback?" with the revision cause picker.

Metric: on-time rate, median time in each status.

## 7.4 Chain C: invoice, payment, payroll

Invoicing:

1. Retainer drafts monthly (existing worker).
2. Per-deliverable billing: on `completed`, `invoice.draft_line` adds the deliverable to the client's draft invoice for the month. Approved revision overage fees join the same invoice.
3. **Human step:** Send. Clients can be switched to auto-send by the owner.
4. `invoice.overdue` → reminder drafts at 3, 7 and 14 days.
5. `payment.received` → payment record, journal entry, FX settlement rules (existing), receipt email draft.

Payroll, monthly:

1. `month.attendance_closed` on the policy's close day.
2. Open red flags listed; blocked employees held (owner rule).
3. `payroll.prepare_run` with engine v2: base pay, approved overtime, Friday 2x and lunch, late streak penalties, leave deductions, per-project editor pay items, points incentive, approved expense reimbursements.
4. Review screen: each employee's change against last month, with reasons.
5. **Human step:** Dual approval (existing CHECKs).
6. Payslips (English PDF), journal posting, bank payout CSV for upload by a human. The system never moves money.

Metric: working days from month end to payroll approved; days sales outstanding.

## 7.5 Chain D: lead finding, outreach, reporting

1. Saved YouTube searches refresh weekly within the daily quota (`crm.youtube_daily_quota_units`).
2. Candidates scored by the existing scoring rules, deduped against People and Organizations.
3. **Human step:** Top N go to the BD review queue: approve to enrol, reject with reason (feeds the scoring).
4. Enrolled people enter a sequence under mailbox caps and warm-up limits.
5. Replies categorised; "interested" creates or moves a deal to `discovery` and drafts a reply with the booking link. **Human step:** approve the reply.
6. The booking arrives through the Calendly webhook ([05](05-crm-growth-integrations.md)), which starts the meeting tasks.
7. `report.weekly_ceo`, Monday 10:00: pipeline movement, meetings, won and lost, outreach stats, deliveries and on-time rate, cash and receivables, points race. In the app, and by email once the email adapter is on.

Guardrails: daily caps, unsubscribe honoured everywhere, consent rules, first-touch emails approve-first until the owner changes it.
Metric: meetings booked per week, reply rate, cost per meeting.

## 7.6 Automation coverage map

| Operation | Today | After v3 | Human role |
|---|---|---|---|
| Website enquiry to CRM | Manual convert | Automatic deal, owner, task | Reply (AI draft) |
| Call booking | Calendly only | Deal, meeting, prep and outcome tasks | Take the call |
| Proposal to project | Manual | Chain A | Approve terms and welcome |
| Task assignment | PM by hand | Suggested or automatic | PM confirms |
| Deadlines | Default SLA | Work type SLA, working days | None |
| Status follow-ups | Manual chasing | Stale and feedback nudges | Act on nudge |
| Time logging | Manual start/stop | Auto from status, auto-stop at check-out | Fix edge cases |
| Points and incentive | Spreadsheet | Automatic ledger and payroll line | PM sets revision cause |
| Invoices | Retainers automatic, others manual | Lines added on completion | Approve send |
| Dunning | Manual | Reminder drafts | Approve send |
| Payroll | Engine v2 behind flag | Monthly draft with all inputs | Dual approval |
| Attendance | Multi-channel, legacy engine | Engine v2 live | Explain lates, HR unblocks |
| Prospecting | Partly automatic | Weekly refresh and queue | Approve enrolment |
| CEO reporting | Overview page | Weekly report pushed | Read |
| ClickUp | Daily tool | Retired | None |
