# 01. Gap Audit: What v2 Built vs What the Owner Needs

Method: every "Exists today" line below was checked in the code on 2026-12-09 (file and line given). The "Owner said" lines come from the owner's 2026-12-08 message and the seven screenshots (ClickUp board, incentive sheet, `/goals`, `/production`, `/capacity`, `/time`, `/crm`). Severity: **S1** blocks the north star or was called out by name, **S2** hurts daily use, **S3** polish.

## Summary

v2 shipped a lot of engine: dynamic RBAC, the HR policy engine, payroll v2, Automation v2, ClickUp two-way sync, CRM objects, outreach caps, approve-first AI. The gaps are mostly at the surface the team touches every day:

1. The board still runs on seven post-production stages, not the ten ClickUp statuses the team actually works with.
2. Many records cannot be edited after they are created, and the edit rights ignore the Role Builder.
3. Time tracking, Team & Capacity and the Executive Overview show data, but nobody can act on it.
4. Bookings and website leads still need a human to copy them into the CRM.
5. Gamification does not exist.

## Module by module

### Navigation and shell

- Exists today: sidebar built from `app_modules` (migration 041, line 49) in groups Home, Production, Growth, People, System. Screenshot shows Command Center, Home (Executive Overview, Goals & OKRs, My Inbox, Master Calendar), Production (Production Board, Team & Capacity, Time Tracking), Growth (CRM & Pipeline, Outreach), Settings Hub. Fonts are Inter, JetBrains Mono and Hind Siliguri (`static/css/brand.css`).
- Owner said: cleaner, minimal UI with a better font; easy to navigate.
- Gap (S2): CRM is reachable from four places (see CRM below). Accounting, payroll, attendance and people do not appear in the sidebar shown in the screenshot, so money and HR pages are hard to find. No command palette, no global search, no "create anything" button.

### Production board (`/production`)

- Exists today: seven stages hard-coded in `app/blueprints/production.py:21` (`footage_received`, `rough_cut`, `sound_color`, `internal_qc`, `client_review`, `revisions`, `final_delivery`) and enforced by a DB `CHECK` in `migrations/003_production_and_finance.sql:26`. Editor transitions at `production.py:32`. Transition logic handles WIP limits (`production.wip_limits`), the 3-pass QC gate (`app/work_service.py:367`), SLA pause while in `client_review`, the revision counter on `client_review → revisions`, revision overage approval, and the editor pay item on `final_delivery` (`production.py:292`). Views: Board, List, Table, Gantt, Calendar, plus Reviews, SLA and Deliverable Templates tabs. Cards carry P1 to P4, ON TRACK/AT RISK, R0/2, and buttons "→ Rough Cut", Details, Review (n), "+ Hrs". Drawer tabs: Overview, QC, Subtasks, Activity (`templates/production.html:301`).
- Owner said: "production board ta clickup er board er moto hobe ekdom, color theke functionality, shob."
- Gap (S1): no TO DO, AWAITING ASSETS, IN PROGRESS, IN REVIEW, IN REVISION, DELIVERED, CLIENT'S FEEDBACK, COMPLETED, REJECTED, ON-HOLD. No status colors. Cards show stage buttons instead of a clean ClickUp card (assignee avatar, due date, priority flag, tracked time, subtask count). There is no closed/collapsed column for the 310 completed tasks. Stages that are really sub-steps (Rough Cut, Sound & Color, QC) take whole columns. Full design in [03](03-production-clickup-parity.md).

### Deliverable editing

- Exists today: production routes are create, transition, approve-overage, links, log-hours and review comments only. No `PATCH` for a deliverable. The bulk endpoint `/work/api/bulk` (`app/blueprints/work.py:303`) can set assignee, priority, due date, shift by working days, and "add tag". The tag is appended into the free-text `notes` column (`work.py:348`), so tags are not queryable.
- Owner said: "shobkisu edit kora jabe" with proper role.
- Gap (S1): title, brief, work type, estimate, SLA hours, project and client cannot be edited after creation. Tags need a real table.

### Work type and points input

- Exists today: `deliverables.deliverable_type` is free text with default `'YouTube Video'` (migration 003, line 25). It is the only value in both seeders.
- Gap (S1 for gamification): points need long form, short form and demo video as a controlled list with a point value. See [04](04-people-payroll-gamification.md).

### Subtasks and checklists

- Exists today: `deliverable_subtasks` (`migrations/048_work_management.sql:85`) with status `todo/in_progress/done/cancelled`, assignee and due date. Internal tasks (`048:13`) have priority, estimate and board rank. Checklists exist for the QC rounds (`/work/api/checklists/<deliv_id>`), with templates.
- Owner said: "clickup er task, subtask shoho onek kisu still 100% implement hoynai."
- Gap (S1): subtasks have no type, no estimate, no time tracking, no points, no own comments, no nesting. Checklists are tied to QC only, not to free checklist templates per work type. Subtask count is not on the card.

### Time tracking (`/time`)

- Exists today: `time_entries` (`048:197`) with sources `timer`, `manual`, `legacy_log_hours`; one running timer per employee (unique index, `048:219`); 16-hour span cap; void with a reason. The page (`templates/time.html`) has Start/Stop Timer, a manual entry form, and a recent entries table with a Void button. `run_time_entry_guard` closes runaway timers.
- Owner said: "ekhon ja ase nothing interesting", must be usable, everything editable.
- Gap (S1): no automatic start/stop from status changes. No weekly timesheet grid, no per-task totals, no estimate vs actual, no edit (only void), no team view for the PM, no billable report per client, no idle or forgotten-timer nudges.

### Team & Capacity (`/capacity`)

- Exists today: `capacity.py:23` builds a 4-week heatmap from the `assignments` table (`migration 003:84`), which only the "Smart Editor Assignment" button writes. People list is limited to designations `editor` and `pm`. Capacity is one number per person (`employees.weekly_capacity_hours`, default 40).
- Owner said: "etar kaj ki ami clear na, eta ki kaje lagbe? try to make it useful."
- Gap (S1): the data source is almost always empty, so the page looks meaningless. It ignores task estimates, time tracked, approved leave, holidays and the Friday off day. Other roles (designer, content, BD) are invisible. Nothing can be dragged or reassigned from it. Redesign as **Workload** in [06](06-ux-editability-mobile.md).

### Goals & OKRs (`/goals`)

- Exists today: routes for create goal, `PATCH` goal, add key result, KR check-in (`app/blueprints/goals.py:50 to 243`). `PATCH` accepts only title, status and owner (`goals.py:154`). `_can_edit_goal` allows only the owner or Super Admin (`goals.py:44`). In the template, "+ New Goal" shows for `goals.create` (`templates/goals.html:19`), "+ Key Result" only for owner or Super Admin (`goals.html:67`), and "Check-in" only for metrics `manual` and `social.followers_delta` (`goals.html:58`). There is no Edit or Archive button for a goal or a KR.
- Owner said: with proper role, add new goals and edit existing ones ("+ New Goal" circled).
- Gap (S1): edit exists only as an API, without UI. Rights ignore the Role Builder (`app/permissions.py`, actions `view, create, edit, delete, approve, export, manage_settings`, scopes `all, team, own`). KRs cannot be edited, re-bound to a metric, re-targeted or archived. No "copy to next quarter".

### Executive Overview (`/overview`)

- Exists today: three panels: Active Goals, Production at risk, Approvals waiting (`templates/overview.html`).
- Gap (S2): no cash, receivables, pipeline value, this month's deliveries, team utilisation, attendance today, points race, or upcoming client meetings. Nothing is clickable into a filtered list.

### CRM

- Exists today: `/crm` (`templates/crm.html`, 1,137 lines) with tabs Leads & Scoring, Pipeline Board, Email Marketing & Sequences, Proposals & E-Sign, Client Onboarding, BD Commissions, Lead Sources & Rules. v2 added `/crm/organizations`, `/crm/people`, `/crm/pipeline` and dedupe. Leads have 7 stages (`app/blueprints/crm.py:46`) and a `PATCH`.
- Owner said: CRM must be practically usable, easy to navigate, everything editable; better executive overview, lead management, sales kanban, contact/lead database, organization management, outreach, email intelligence.
- Gap (S1): two pipeline boards (the `/crm` tab and `/crm/pipeline`). Leads live apart from People and Organizations, so one client can be three records. The `/crm` page mixes seven jobs. No meetings on the record page. Clients cannot be edited at all: `app/blueprints/clients.py` has create, contracts and style memory routes, no edit.

### Website contact and "Get a call"

- Exists today: `POST /api/public/v1/website/contact` (`app/blueprints/website.py:990`) with honeypot, IP and global rate limits, saves to `website_submissions` and notifies the BD role. A human converts it with `/website/api/submissions/<id>/convert-lead` (`website.py:846`).
- Gap (S1): manual conversion. No auto-assign, no first-response timer, no dedupe against existing people.

### Calendar, Calendly, Google Calendar

- Exists today: `app/calendar_sync.py` pulls Google Calendar, Outlook and ClickUp, reads ICS feeds, and pushes one studio event to a provider. Calendly is registered as an OAuth provider (`app/adapters/__init__.py:73`) and as an ICS-style source. Inbound webhooks exist for review, Slack, Telegram, ClickUp and generic `/api/v1/webhooks/in/<slug>` (`app/blueprints/integrations.py`), but none for Calendly.
- Owner said: integrate Calendly, Google Calendar, and the main site's contact/"get a call" so client appointments work.
- Gap (S1): a booking does not create a lead, a meeting or a task. Google sync is pull on a timer, without push channels, and meetings are not linked to CRM records. Design in [05](05-crm-growth-integrations.md).

### ClickUp sync

- Exists today: `app/clickup_sync.py` maps ClickUp status names to local stages through `status_map_json` per binding (line 36), receives `/api/v1/webhooks/clickup/<binding_id>`, and reconciles on a schedule.
- Gap (S1 for D1): it syncs live deliverables only. There is no bulk importer for the full history (closed tasks, subtasks, comments, time entries, custom fields) and no retirement plan. See [03](03-production-clickup-parity.md).

### People and profile

- Exists today: profile tabs Overview, Skills, Attendance, Compensation, Documents, Goals (`templates/people_profile.html:38`), photo upload, identity documents with reveal, payout methods, emergency contacts, departments, red flags with confirm, respond, unblock and void.
- Gap (S1): no points, rank, tier progress or delivery history on the profile.

### Attendance and payroll

- Exists today: the HR policy JSON (`migrations/044_hr_policy_late_overtime.sql`) already encodes office 10:00 to 19:00, Friday holiday, grace 15 minutes, 3-late streak = 1 day penalty, unnotified cutoff 12:00, overtime after 19:00 at 2x with approval, off-day pay 2x with a lunch mode. Engines run behind flags `ATTENDANCE_ENGINE=legacy|shadow|v2` and `PAYROLL_ENGINE=legacy|v2`. `pay_items.source_type` allows `salary, project, bonus, deduction` (`migrations/004_payroll_assets_adapters.sql:21`).
- Gap (S2): the owner's rules are encoded but not yet live by default. `off_day.lunch_amount_bdt` is `null`, so Friday lunch pays nothing until set. No incentive line from points.

### Mobile

- Exists today: only 6 templates contain an `@media` rule; `brand.css` has breakpoints at 900 px and 768 px. Most pages are wide tables.
- Gap (S2): the board, time, approvals and attendance flows are not usable on a phone.

## Editability inventory

"Edit" below means a normal user with the right role can change it from the UI after creation.

| Record | Edit today | Needed | Rule |
|---|---|---|---|
| Goal | API only, title/status/owner, owner or Super Admin | Full edit, archive, copy to next period | `goals.edit` with scope |
| Key result | No | Title, target, metric binding, owner, archive | `goals.edit`; target change logged |
| Deliverable | Bulk only: assignee, priority, due, tag-in-notes | All non-financial fields inline | `production.edit` with scope |
| Subtask | Yes (`PATCH /work/api/subtasks`) | Plus type, estimate, points override | Points override needs `people.approve` |
| Internal task | Yes | Keep | |
| Time entry | Void only | Edit start/end/note with reason | Past locked weeks need approval |
| Client | No | Name, contacts, billing info, status | Billing fields: `accounting.edit`; bank details stay dual-control |
| Lead, person, organization | Yes | Inline everywhere, plus merge | |
| Calendar event | Yes | Keep; external events read-only except notes | |
| Employee profile | Yes (`PATCH /people/api/<id>`) | Keep; pay profile stays dual-control | |
| Settings | Yes, with 202 for financial keys | Keep | |
| Invoice, payment, payroll, journal | Void and reissue | Keep (void never delete) | Unchanged |

## What not to break

These v2 behaviours must survive the redesign. Each needs a regression test before the change lands:

- SLA pause while waiting on the client, and due date extension by the paused time.
- Revision counter increments only on a client-requested revision, never on internal QC.
- Revision overage flag and PM approval before the card moves on.
- 3-pass QC gate with override reason.
- WIP limit with a note to exceed.
- Editor pay item on final delivery for per-project pay profiles, with the payout budget ceiling.
- Dual-control approvals and the DB `CHECK`s on creator and approver.
- No video uploads; links only through `is_valid_external_link` and `production.allowed_link_domains`.
