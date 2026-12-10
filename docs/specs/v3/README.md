# StoryZenic Digital ERP v3: Research Hub and Refinement Plan

Date: 2026-12-09. Branch: `docs/erp-v3-research`. Baseline: the v2 build on `feat/erp-v2-implementation` (phases 1 to 5, migrations 041 to 050, commits 416388f to e0035bd).

This folder is research only. No application code changes here. Each implementation phase runs in its own chat, starting from the file named for it below.

## North star

**100% of StoryZenic operations run on the system.** People decide, approve and create. The ERP does the routine work: it opens projects, assigns tasks, tracks time, chases clients, counts points, drafts invoices and runs payroll.

Every proposal in this folder is judged against that line. If a feature does not remove a manual step, a spreadsheet or a ClickUp tab, it waits.

## Banglish summary (owner er jonno)

- Production board ClickUp er moto hobe: same 10 ta status, same color, card e assignee, date, priority, time, subtask count. Rough Cut, Sound & Color, QC card er bhitore subtask/checklist hobe.
- ERP ClickUp ke replace korbe. Ekbar import, 2 to 4 week dui dik e sync, tarpor ClickUp bondho.
- Time tracking auto hobe (In Progress e timer on, In Review e off), manual fix kora jabe, weekly timesheet thakbe.
- Team & Capacity er notun naam "Workload": ke free, ke overloaded, leave/Friday baad diye, real task estimate theke. Drag kore reassign.
- Gamification: delivered + editor er bhul e revision na hole points. Long form 4, short form 2, demo 1. Subtask er alada point table. Masher total point theke highest tier er taka payroll e jabe. Leaderboard shobai dekhbe, taka shudhu nijer ar management er.
- Calendly booking hole ERP te lead, meeting, prep task auto toiri hobe. Google Calendar dui dik e sync. Website er contact form direct lead hobe.
- Proper role thakle shob kichu edit kora jabe (goals, KR, deliverable, client, time). Financial record er belay edit mane void + notun, ba approval.
- Mobile e core kaj (task status, timer, approval, attendance, lead update) cholbe. Future Android/iOS app er jonno API ready rakha hobe.

## Owner decisions this report rests on

Collected on 2026-12-08 and 2026-12-09. Implementation sessions must not reopen these.

| # | Topic | Decision |
|---|---|---|
| D1 | ClickUp | ERP replaces ClickUp: one-time import of tasks, subtasks and history, 2 to 4 weeks parallel two-way sync, then ClickUp retired. |
| D2 | Board | Use ClickUp's 10 statuses with the same colors. Rough Cut, Sound & Color and QC become subtasks or checklist items inside the card. |
| D3 | Time tracking | Auto plus manual fix. Timer starts at In Progress and stops at In Review. Manual start, stop and edit. Feeds capacity, profitability and overtime proof. |
| D4 | Theme | Dark default, light toggle. |
| D5 | Incentive tiers | Monthly point total; only the highest tier reached pays. 40 → 2,000, 50 → 4,000, 60 → 7,000, 80 → 10,000, 100 → 13,000 BDT. Per-employee custom thresholds (Sakib: 200 → 5,000, 250 → 10,000). |
| D6 | Revision rule | Editor fault means 0 points. Client change of mind keeps the points. The PM records the revision cause. |
| D7 | Point split | Main assignee gets the video points. A separate admin-set point table covers subtask types (thumbnail, script, color and so on). |
| D8 | Leaderboard | Everyone sees points, rank and distance to next tier. Money amounts are visible only to the employee and management. |
| D9 | Booking | Calendly stays. Its webhook creates the lead, meeting and follow-up task in the ERP. |
| D10 | Automation priorities | All four: client onboarding to project setup; task assign, deadline, follow-up; invoice, payment, payroll; lead finding, outreach, reporting. |
| D11 | Mobile | Core work on mobile web now. Native Android and iOS apps later, so the API must be ready for them. |
| D12 | Report format | Markdown in the repo, this folder. |

Standing rules from earlier sessions, still in force:

- Office 10:00 to 19:00 Asia/Dhaka, Friday weekly holiday, overtime after 19:00.
- Late grace 15 to 20 minutes on working days, set by accounts or admin. Late explanations have no time limit.
- Three consecutive lates cost one day of salary.
- Unnotified leave raises a red flag. Salary tracking, display and count stay blocked until HR unblocks.
- Friday work pays 2x plus lunch.
- Attendance is multi-channel. Slack group in/out is primary. The K40 device mainly unlocks the door and is not accurate. More channels can be added.
- Client Portal is removed.
- Payslips are English only (ADR-036).
- Roles: Super Admin/CEO, CFO + Accounts + HR, Project Manager, Business Development, Social Media/Content Manager, Editor. All roles customizable; roles can be created and deleted.
- CEO (and anyone the role allows) sets goals, including sales goals.

## File map

| File | What it answers | Use it in |
|---|---|---|
| [01-gap-audit.md](01-gap-audit.md) | What v2 actually built, checked in code, against the owner's feedback and screenshots. | Every session, first read. |
| [02-competitor-research.md](02-competitor-research.md) | ClickUp, Linear, Attio, Twenty, EspoCRM, Krayin, Frappe/ERPNext, Dolibarr, IDURAR, Odoo, Apollo, Instantly, Calendly, Google Calendar: adopt, adapt, reject. | Design sessions. |
| [03-production-clickup-parity.md](03-production-clickup-parity.md) | Status model, colors, card, task drawer, subtasks, checklists, views, auto time tracking, ClickUp import and retirement. | Phase 1 and Phase 4. |
| [04-people-payroll-gamification.md](04-people-payroll-gamification.md) | Points, revision cause, incentive tiers, leaderboard, payroll line, attendance cutover. | Phase 2. |
| [05-crm-growth-integrations.md](05-crm-growth-integrations.md) | Calendly, Google Calendar, website contact and "Get a call", unified CRM, outreach, AI center, overview. | Phase 3 and Phase 5. |
| [06-ux-editability-mobile.md](06-ux-editability-mobile.md) | Navigation, design system tweaks, "everything editable" framework, Workload redesign, time tracking page, mobile and native app readiness. | Phase 0 and every UI session. |
| [07-automation-chains.md](07-automation-chains.md) | The four automation chains end to end, plus an automation coverage map. | Phase 5. |
| [08-schema-roadmap-tests.md](08-schema-roadmap-tests.md) | Migrations 051 onward, settings keys, phased roadmap, tests and acceptance criteria. | Every implementation session. |

## Open questions with the default I picked

Each has a safe default so work can start. The owner can override any of them in the implementation chat.

| # | Question | Default used in this report |
|---|---|---|
| Q1 | Which month do points count in? | The month of the PM's "Delivered" mark. Points still provisional at payroll cutoff move to the next month's run. |
| Q2 | When do provisional points become final? | At "Completed" (client approved), or 7 days after "Delivered" with no client feedback, whichever comes first. |
| Q3 | Who may set the revision cause? | PM of the project, or anyone with `production.approve`. The editor cannot set it on their own work. |
| Q4 | Who decides a cause dispute? | The editor can contest once; a user with `people.approve` decides. Logged in audit. |
| Q5 | Are points tied to a client's payment? | No. Points depend on delivery quality, not collections. |
| Q6 | Calendly plan | Webhook subscriptions need a paid Calendly plan (Standard or above per third-party sources). Confirm on the account before Phase 3. |
| Q7 | Google account type | Per-user OAuth, works for Google Workspace and personal Gmail. |
| Q8 | ClickUp plan | Assume 100 API requests per minute per token (Free, Unlimited, Business). The import is paced for that. |
| Q9 | Main site | The site posts to the existing `/api/public/v1/website/contact` endpoint. The "Get a call" button opens Calendly with name, email and UTM prefilled. |

## How to start an implementation chat

Paste this, then name the phase:

```text
Repo: storyzenic-erp. Read CLAUDE.md, docs/specs/v3/README.md, 01-gap-audit.md,
08-schema-roadmap-tests.md and the file for this phase. Owner decisions D1 to D12
are final. Implement Phase <N> only, behind its feature flag, with migrations,
tests and docs as listed in 08. Do not push or merge without approval.
```
