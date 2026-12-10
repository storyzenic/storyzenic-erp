# 02. Competitor Research: Adopt, Adapt, Reject

v2 already covered ClickUp, HubSpot, Attio, Apollo, Instantly, Linear and Odoo at a high level (`docs/specs/v2/01-competitive-matrix.md`). This file goes deeper where the owner pointed (ClickUp board, tasks, subtasks, time) and adds the open-source set the owner named: Frappe/ERPNext, Dolibarr, IDURAR, Twenty, EspoCRM, Krayin. It also covers Calendly and Google Calendar because D9 depends on them.

Rules for reading:

- **Adopt** = copy the behaviour closely. **Adapt** = take the idea, change it for a 10 to 30 person video studio in Dhaka. **Reject** = do not build, with the reason.
- Facts marked *(verify)* came from third-party pages, not the vendor's own docs. Check them before building on them.
- We copy behaviour and workflow, never a product's name, logo, artwork or exact visual identity. Status colors follow the owner's own ClickUp workspace setup, which is the team's data.

## ClickUp (deep pass)

What it is: work management with hierarchy Workspace > Space > Folder > List > Task > Subtask. Subtasks are full tasks with their own assignee, due date, status, comments and attachments. Checklists are lighter checkbox lists inside a task; items can be nested, assigned and reordered, and checklist templates exist. Statuses are custom per Space, Folder or List. Board view groups by status; dragging a card changes its status. Custom task types let one list hold different kinds of work.

Time: global timer, manual entries by date range, billable flag, time tags, a Timesheets hub, and an optional "Time Tracking Rollup" that sums subtask time into the parent.

Workload view: rows per assignee, capacity per person from their working days (4 days × 8 h = 32 h), measured by tasks, points or time estimates. Per-day capacity is a paid feature.

API facts that shape the import (D1):

- Rate limit per token: 100 requests/minute on Free, Unlimited and Business; 1,000 on Business Plus; 10,000 on Enterprise. HTTP 429 on excess, with reset headers.
- Get Tasks excludes closed tasks and subtasks by default: pass `include_closed=true` and `subtasks=true`.
- Custom fields are not returned for subtasks when listed under a parent, so subtask custom fields need a call per subtask. *(verify, from a ClickUp feedback post)*
- `time_spent` is in milliseconds and appears only when a task has time entries.
- Comments come 25 at a time, newest first; page with `start` and `start_id`.
- Time in Status needs the "Total time in Status" ClickApp enabled by an admin; a bulk endpoint exists.
- Checklists appear in the Get Task response as a `checklists` array. *(verify field names)*

| Feature | Verdict | How |
|---|---|---|
| Custom statuses with colors, board grouped by status, drag to change | Adopt | 10 statuses from D2, colors as tokens, see [03](03-production-clickup-parity.md). |
| Closed statuses collapsed at board end | Adopt | COMPLETED and REJECTED collapsed by default, count shown. |
| Card: title, assignee avatar, due date, priority flag, status chip, tracked time, subtask count | Adopt | Exact field set from the owner's screenshot. |
| Task view: description, subtasks, checklists, custom fields, activity and comments in one panel | Adopt | Replace the 4-tab drawer with a two-pane task view. |
| Subtasks as full tasks | Adopt | Typed subtasks with assignee, due, estimate, time, points. |
| Nested subtasks of any depth | Reject | One level is enough for video work and keeps points simple. |
| Checklist templates | Adopt | Per work type; Rough Cut, Sound & Color, QC become a default checklist. |
| Custom task types | Adapt | `work_types` (long form, short form, demo video, thumbnail pack, internal) carry points, SLA, estimate, checklist template. |
| Views: List, Board, Calendar, Gantt, Table, Workload, Activity | Adopt (List, Board, Table, Calendar, Gantt, Workload, Activity) | Already have five; add Workload and Activity. |
| Channel, Doc, "Any website" views | Reject | Slack and the wiki cover these. |
| Global timer, manual entry, billable flag, rollup | Adopt | Plus auto start/stop from status (D3), which ClickUp does only through automations. |
| Timesheets hub | Adopt | Weekly grid per person; PM sees the team. |
| Workload with capacity per person and per day | Adopt | Free of charge here; includes leave and Friday. |
| Automations (trigger, condition, action) | Already built | Automation v2 has 20 triggers and 17 actions; add the triggers listed in [07](07-automation-chains.md). |
| Sprint points | Reject | Video work is measured in deliveries and hours, not sprints. |

## Linear

| Feature | Verdict | How |
|---|---|---|
| Command palette (Ctrl/Cmd+K) to jump, create and change any field | Adopt | One palette over all modules. |
| Keyboard shortcuts on the board (assign, set status, set priority) | Adopt | Single keys on a focused card: `A`, `S`, `P`, `D`. |
| Optimistic UI: the change shows before the server replies, rolls back on error | Adopt | For status drag, inline edits and timer. |
| Triage inbox for incoming work | Adapt | "New from client" column view and My Inbox already exist; route Calendly, website and client email into it. |
| Cycles | Reject | Not how a studio plans. |

## Attio and Twenty (modern CRM data model)

Twenty, per its docs: custom objects and custom fields (20+ types), relations between any objects, table, kanban and calendar views, AND/OR filters, multi-field sort, grouping, saved views, and workflows. AGPL v3 licence. Attio follows the same record-first idea.

| Feature | Verdict | How |
|---|---|---|
| Three standard objects: Companies, People, Deals, with relations | Adopt | Organizations, People, Deals. Leads become Deals in an early stage, not a fourth object. |
| Record page: header, fields column, activity timeline, related lists | Adopt | Already specced in v2 05; build it for Deal, Person, Organization, Client. |
| Inline edit on every field in table and record | Adopt | Generic editable-field component, see [06](06-ux-editability-mobile.md). |
| Saved views per user and shared | Already built | `saved_views` table exists; extend to CRM. |
| User-defined custom objects | Reject | Custom fields (migration 050) are enough; custom objects add risk to RBAC and audit. |
| Copying Twenty's code | Reject | AGPL v3 and a different stack (TypeScript). Behaviour only. |

## EspoCRM

Per its site: Entity Manager (no-code entities, fields, relations), drag-and-drop Layout Manager for list and detail views, workflows (trigger, condition, action, scheduled), BPMN processes (an extension), formula scripts, entity kanban for any entity with a status field, and a Stream feed of posts and updates.

| Feature | Verdict | How |
|---|---|---|
| Layout manager (choose which fields show on list, card and detail) | Adapt | Per-view column and card-field picker stored in `saved_views`; no free layout editor. |
| Stream (activity feed with comments on every record) | Adopt | One `activity` timeline per record: changes from `audit_log`, comments, emails, meetings, time. |
| Kanban on any entity with a status | Adopt | Board component reused for Deals, internal tasks, hiring. |
| BPMN designer | Reject | Too heavy for the team; Automation v2 rules cover it. |
| Formula scripting | Reject | Security and audit cost; use computed fields in code. |

## Krayin CRM

Laravel and Vue CRM: visual pipelines, activities (calls, meetings, notes), email inbox/outbox/drafts, web forms that create leads, workflow automation, attributes and email templates.

| Feature | Verdict | How |
|---|---|---|
| Web forms that create leads directly | Adopt | Website contact creates a Deal automatically, see [05](05-crm-growth-integrations.md). |
| Activity types: call, meeting, note, task, each with a due time | Adopt | Activities on Deal, Person, Organization; overdue activities feed My Inbox. |
| Pipeline with stage probability and expected value | Adopt | Already partly in leads; show weighted pipeline on the Overview. |

## Frappe, ERPNext and Frappe HR

Facts from Frappe docs:

- **Assignment Rule**: assigns documents automatically with a condition, round robin or load balancing, and can set the due date from a field.
- **Auto Repeat**: creates recurring documents (sales invoices, orders) on a schedule and can email them.
- **Document Naming Rule**: conditional name prefixes with priority, falling back to a naming series.
- **Workflow**: states with allowed roles and conditions per transition.
- **Energy Point System**: rules give points for an event on a document type (save, submit, cancel, custom), with a multiplier field, a condition, and "apply only once". Users can appreciate or criticise work with review points. Leaderboard. Points already given stay unchanged when a rule changes, because the log is append-only. In v16 it became a separate app.
- **Shift Type and auto attendance**: attendance from check-in logs, late-entry and early-exit grace periods. The late flag is a marker; it does not change status by itself.
- **Payroll**: Salary Structure (earnings and deductions), Salary Structure Assignment (one active per employee per period), Additional Salary for one-off or recurring amounts, incentives added to a payroll period.

| Feature | Verdict | How |
|---|---|---|
| Assignment rule with round robin and load balancing | Adopt | For website leads (BD round robin) and new deliverables (least-loaded editor with the skill). |
| Energy point rules, append-only point log, leaderboard | Adopt | The core of D5 to D8. Our version pays money through tiers, so it is stricter: provisional then confirmed, every reversal a new row. |
| Peer "appreciation" points | Reject for now | Points pay money here; peer points would be gamed. Keep kudos as a non-paying badge later. |
| Auto Repeat for invoices | Already built | Retainer drafts in the worker. |
| Naming series | Adapt | Per-client task codes like the team's ClickUp names: `HOLY-136`, shown as "Holy #136". |
| Late flag separate from status | Already built | Our policy engine keeps late as a flag and applies the streak penalty in payroll. |
| Additional Salary / incentive per period | Adopt | Points incentive is a `pay_items` row of kind `points_incentive` in the month's run. |

## Dolibarr

Modular ERP/CRM where each module (third parties, proposals, invoices, projects, agenda, HR, stock) can be switched on or off.

| Feature | Verdict | How |
|---|---|---|
| Module on/off per company | Already built | `app_modules` plus module settings. Use it to hide unused modules so the sidebar stays short. |
| Everything else | Reject | Older UI; nothing ahead of what v2 has. |

## IDURAR ERP CRM

Node, React and MongoDB app focused on invoices, quotes, payments and customers, with a simple clean UI. Licence wording differs between sources *(verify the repo's LICENSE)*.

| Feature | Verdict | How |
|---|---|---|
| Short forms and few fields per screen | Adapt | Create dialogs ask for 3 to 5 fields; the rest is edited inline later. |
| Data model and accounting | Reject | Ours is stronger (double entry, void, dual control). |

## Odoo

Odoo's CRM Gamification: challenges built from one or more goals with targets and a period, users assigned by rule, goals evaluated automatically on schedule, badges at the end of a challenge, badge sending limits.

| Feature | Verdict | How |
|---|---|---|
| Goal definitions computed from real data on a schedule | Already built | `app/goal_metrics.py` binds key results to metrics. |
| Challenges with periods and automatic evaluation | Adapt | The monthly points race is a challenge with tiers; the leaderboard shows it. |
| Badges | Later | Non-paying badges (first 100-point month, zero editor-fault month) after tiers work. |

## Apollo and Instantly (growth engine)

v2 already built the shape: YouTube discovery, enrichment, scoring, mailbox caps, warm-up awareness, approve-first AI drafts, reply categorisation. v3 work is UX, not engine:

| Feature | Verdict | How |
|---|---|---|
| One "Sequences" screen: steps, schedule, sending mailboxes, live stats per step | Adopt | Merge campaigns and sequences tabs into one page. |
| Unified reply inbox with categories (interested, not now, unsubscribe, out of office) | Already built | Surface it in My Inbox for BD. |
| Saved prospect searches that refresh | Adopt | Saved YouTube search with weekly refresh and quota guard. |
| Bulk data purchase | Reject | Cost and data-protection risk; discovery stays first-party. |

## Calendly

- Webhooks are created through the API (`POST /webhook_subscriptions`) with `organization` or `user` scope. Events include `invitee.created`, `invitee.canceled`, `invitee_no_show.created`, `routing_form_submission.created`.
- A paid plan (Standard or above) is needed for webhooks. *(verify on the account)*
- Signature header `Calendly-Webhook-Signature: t=<timestamp>,v1=<signature>`, an HMAC with the signing key set when the subscription is created.
- A reschedule fires both `invitee.canceled` and `invitee.created`.
- Payload carries invitee name, email, timezone, event URI, cancel and reschedule URLs, custom question answers and tracking (UTM) parameters. The exact keys should be pinned from Calendly's sample webhook data endpoint before coding.

Verdict: **Adopt** as the booking front end (D9). The ERP never shows its own booking page.

## Google Calendar

- Push notifications: one channel per watched resource via the `watch` method. Channels expire and are not renewed automatically; the app must create a new one before expiry. The first message is a `sync` message. Expiry is sent in the `X-Goog-Channel-Expiration` header.
- Incremental sync with sync tokens is the standard pattern for fetching only changes. *(verify on the Events: list reference during Phase 3)*

Verdict: **Adopt** two-way sync per user, with a renewal job.

## Consolidated adopt list, ordered by value to the north star

1. ClickUp-style board, card and task view on 10 statuses (ClickUp).
2. Typed work and typed subtasks with points, checklists from templates (ClickUp task types + Frappe energy rules).
3. Auto time tracking from status, timesheet grid, workload with real capacity (ClickUp).
4. Append-only points ledger, monthly tiers, leaderboard (Frappe energy points + Odoo challenges).
5. Booking and web form to Deal, meeting and task without a human (Calendly + Krayin web forms + Frappe assignment rule).
6. One CRM with three objects, record page, inline edit, activity stream (Twenty/Attio + EspoCRM stream).
7. Command palette and keyboard-first board (Linear).

## Sources

- ClickUp: [Intro to tasks](https://help.clickup.com/hc/en-us/articles/6309944875671), [Intro to subtasks](https://help.clickup.com/hc/en-us/articles/6309825777943-Use-subtasks), [Custom task types](https://clickup.com/features/custom-task-types), [Customize Board view](https://help.clickup.com/hc/en-us/articles/35342044832279-Customize-Board-view), [Statuses FAQ](https://help.clickup.com/hc/en-us/articles/6309465975063-Statuses-FAQ), [Track time on tasks](https://help.clickup.com/hc/en-us/articles/6304106812823-Track-time-on-tasks), [Timesheets Hub](https://help.clickup.com/hc/en-us/articles/21302696626967-Timesheets-Hub), [Time Tracking availability](https://help.clickup.com/hc/en-us/articles/29754533547415-Time-Tracking-feature-availability-and-limits), [Set capacity limits in Workload view](https://help.clickup.com/hc/en-us/articles/30799771936279-Set-capacity-limits-in-Workload-view), [Workload availability](https://help.clickup.com/hc/en-us/articles/30657456679703-Workload-view-feature-availability-and-limits)
- ClickUp API: [Rate limits](https://developer.clickup.com/docs/rate-limits), [Get Tasks](https://developer.clickup.com/reference/gettasks), [Get Task Comments](https://developer.clickup.com/reference/gettaskcomments), [Time in Status](https://developer.clickup.com/reference/gettaskstimeinstatus), [Bulk Time in Status](https://developer.clickup.com/reference/getbulktaskstimeinstatus), [Subtask custom fields feedback](https://feedback.clickup.com/feature-requests/p/return-subtask-metadata-in-task-api)
- Twenty: [Key features](https://docs.twenty.com/getting-started/key-features), [What is Twenty](https://docs.twenty.com/user-guide/getting-started/what-is-twenty), [heise on licence](https://heise.de/-10461613)
- EspoCRM: [Features](https://espocrm.com/features), [Entity Manager](https://blog.espocrm.com/features/entity-manager/), [Cloud](https://www.espocrm.com/cloud/)
- Krayin: [README](https://raw.githubusercontent.com/krayin/laravel-crm/HEAD/README.md), [Core features](https://krayincrm.com/knowledgebase/core-features-krayin-crm/), [User guide](https://krayincrm.com/a-complete-user-guide-of-krayin-crm/)
- Frappe: [Assignment Rule](https://docs.frappe.io/erpnext/assignment-rule.md), [Auto Repeat](https://docs.frappe.io/erpnext/user/manual/en/auto-repeat), [Document Naming](https://docs.frappe.io/erpnext/user/manual/en/document-naming), [Energy Point System](https://docs.frappe.io/erpnext/user/manual/en/energy-point-system), [EPS in v16](https://discuss.frappe.io/t/energy-point-system-not-visible-in-erpnext-v16/149424), [Shift Type](https://docs.frappe.io/hr/shift_type), [Salary Structure](https://docs.frappe.io/hr/salary-structure.md)
- Dolibarr: [What Dolibarr does](https://wiki.dolibarr.org/index.php/What_Dolibarr_Do)
- IDURAR: [GitHub](https://www.github.com/idurar/idurar-erp-crm)
- Odoo: [CRM Gamification](https://www.odoo.com/documentation/18.0/applications/sales/crm/optimize/gamification.html)
- Calendly: [Webhooks overview](https://calendly.com/help/webhooks-overview), [Webhook subscriptions guide](https://developer.calendly.com/receive-data-from-scheduled-events-in-real-time-with-webhook-subscriptions), [Webhook signatures](https://developer.calendly.com/api-docs/overview/webhooks/webhook-signatures), [Reschedule payloads](https://developer.calendly.com/see-how-webhook-payloads-change-when-invitees-reschedule-events), [Hookdeck guide](https://hookdeck.com/webhooks/platforms/guide-to-calendly-webhooks-features-and-best-practices)
- Google Calendar: [Push notifications](https://developers.google.com/workspace/calendar/api/guides/push), [Events: watch](https://developers.google.com/calendar/v3/reference/events/watch)
