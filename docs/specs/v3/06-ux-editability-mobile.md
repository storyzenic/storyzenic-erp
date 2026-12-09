# 06. UX, Editability, Workload and Mobile

Covers the owner's asks: cleaner and easier UI, better font, everything editable with the proper role, a useful Team & Capacity page, usable time tracking, mobile now and native apps later (D4, D11).

## 6.1 Principles

1. **Create with 3 to 5 fields, edit the rest inline.** No long create forms.
2. **Everything editable with the right role.** If a field is shown, the people allowed to change it can click it and change it.
3. **Every list is a view.** Filters, columns, sort and grouping can be saved, per user or shared.
4. **Keyboard first, touch friendly.** Command palette and shortcuts on desktop, 44 px tap targets on phones.
5. **The page says what to do next.** Empty states explain the action; overdue and blocked items rise to the top.
6. **No template look.** No gradient hero cards, no emoji in headings, no decorative icons without meaning, one accent color, consistent spacing.

## 6.2 Navigation

Sidebar groups, each item hidden when the role lacks `view`:

| Group | Items |
|---|---|
| Home | Overview, My Inbox, Calendar, Goals, AI Queue |
| Work | Board, Time, Workload, Templates |
| Sales | Deals, People, Organizations, Meetings, Sequences, Replies, Proposals |
| Team | People, Attendance, Leave, Points |
| Money | Invoices, Payments, Expenses, Payroll, Accounting, Subscriptions |
| System | Settings, Integrations, Automations, Audit |

Also:

- **Ctrl/Cmd+K palette**: jump to any page or record, run actions ("new task", "start timer", "log call", "approve").
- **Global "+ New"**: task, deal, person, meeting, expense, leave request.
- **Pins**: each user pins up to 5 items to the top of the sidebar.
- **Breadcrumb and back** on record pages; the browser back button always works (state in the URL).

## 6.3 Visual system adjustments

The v2 dark shell with yellow accent stays (D4: dark default, light toggle).

- Type: Inter for UI (already loaded), tabular figures (`font-variant-numeric: tabular-nums`) for money, time and points. Base 14 px, tables 13 px, page titles 20 px weight 600. Fewer all-caps labels; sentence case. Hind Siliguri stays for Bangla text. JetBrains Mono only for codes and IDs.
- Spacing on a 4 px scale; cards radius 8 px, inputs 6 px.
- Status colors from [03](03-production-clickup-parity.md) section 3.1, each with dark and light values checked for 4.5:1 contrast.
- Density toggle: comfortable or compact, saved per user.
- Toasts with **Undo** for reversible actions (status change, reassign, archive).
- Skeleton loading instead of spinners on lists.
- Run the `unslop-anything` audit on every redesigned page before sign-off.

## 6.4 Everything-editable framework

One pattern everywhere, so the rule "if you can see it and your role allows, you can change it" is true by construction.

Client side:

- Markup: `data-edit="deliverable:123:title"` plus `data-edit-type` (`text`, `textarea`, `markdown`, `select`, `user`, `date`, `datetime`, `number`, `money`, `tags`).
- Click or Enter opens the editor in place; Enter saves, Esc cancels; optimistic update with rollback and a message on refusal.
- Wired through `static/js/csp-actions.js` delegation (no inline handlers, CSP rule 7).
- A field the user cannot edit renders as plain text, never as a disabled input.

Server side:

- One `PATCH` per entity, reading the body with `get_json_object()`.
- An allow-list per entity: field → validator, permission, sensitivity class. Unknown fields answer 400.
- Permission through `app.permissions.decide(user, module, "edit", record)` with the role's scope (`all`, `team`, `own`), not hard-coded owner checks.
- Audit with `cur=cur`, old and new value per field.
- Optimistic concurrency: the client sends the record's `updated_at`; a stale write answers 409 with the current values.

Sensitivity classes:

| Class | Behaviour | Examples |
|---|---|---|
| Normal | Saves directly, audited. | Titles, descriptions, tags, priority, assignee, contact details |
| Controlled | Saves with a required reason; shown in Activity. | Due date after `delivered`; work type after `in_progress`; time entries older than last week; goal targets |
| Approval | Creates a dual-control approval and answers 202. | Pay profile, bank details, incentive tiers and point tables, point adjustments, contract terms, financial settings |
| Immutable financial | No edit; void and reissue. | Invoices, payments, journals, payroll runs, expenses after approval |

Every editable field has "History" in its menu, read from `audit_log`.

Non-financial records get **Archive** with restore instead of delete. Financial history keeps the void-never-delete rule.

Field-level grants: the Role Builder gains optional per-field grants for sensitive fields (deal value, client billing contact, employee salary fields), defaulting to the module grant.

## 6.5 Goals page fixes

- Edit goal: title, description, owner, period, parent goal, status. Archive and restore.
- Edit key result: title, metric binding, start value, target, unit, direction, owner. Archive.
- "Copy to next period" for a goal and its key results.
- Rights via `decide(goals, edit)`: CEO scope `all`, managers `team`, everyone `own`. Replaces `_can_edit_goal` (owner or Super Admin only).
- Target changes are controlled edits: "Target changed from 50 to 60 by <name> on <date>" shows under the key result.
- Check-in button for every manual metric; computed metrics show their source and last refresh time.

## 6.6 Workload (replaces Team & Capacity)

**What the page is for**, stated at the top of the page: "Who can take the next video, who is overloaded this week, and how much new client work we can accept."

Layout:

- Rows: people in production-facing roles (role list editable in Settings), grouped by team.
- Columns: working days of the next 2 weeks; toggle to 8 weeks by week.
- Cell: load / capacity in hours, e.g. "6.5 / 8 h", colored: under 50% grey, 50 to 90% green, 90 to 110% amber, over 110% red.
- Right tray: unassigned open tasks by due date, each with a suggested person (the existing smart assignment as a hint, not an auto-assign).

Numbers:

- Capacity per person per weekday, default 8 productive hours inside the 10:00 to 19:00 office day, editable per person (part-timers, interns). Minus approved leave, public holidays, the Friday weekly holiday, and meeting hours from the calendar.
- Load = remaining estimate of open tasks and subtasks the person is assigned, spread evenly across working days from today (or start date) to the due date. Remaining estimate = estimate minus tracked time, floored at 25% of the estimate while the task is open.
- Side column: tracked vs estimate this week, points to the next tier.
- Bottom line: "Free capacity next 4 weeks: 46 h, about 3 long form videos", using the work type default estimates. Sales uses this before promising a new client a volume.

Actions:

- Click a cell: that person's tasks for that day.
- Drag a task from one row to another: reassign (stops the old assignee's timer, audited, notifies both).
- Drag a task bar to another day: change its start or due date (controlled edit if delivered).
- HR and PM edit capacity inline; PM reassigns.

Data: stop reading the `assignments` table for the heatmap (keep it for history). Load comes from tasks, subtasks, estimates and time entries.

## 6.7 Time page

Specified in [03](03-production-clickup-parity.md) section 3.7: My week grid, Team view, Reports, auto timer, edit as void plus replace.

## 6.8 Mobile now (D11)

Core flows that must work on a 375 px phone:

| Flow | Mobile pattern |
|---|---|
| My tasks today | List by status; tap status chip to change; timer button on each row |
| Board | One column at a time, swipe between statuses; long press to move |
| Task view | Full screen; subtasks and checklist tickable; comments |
| Time | Big start/stop; today's entries; quick manual entry |
| Approvals | Inbox with Approve / Reject and the key facts on the card |
| Attendance | Check in, check out, late explanation, leave request |
| Deals | Deal card, log call, move stage, next activity |
| Overview | Tiles stacked, tap to drill in |

Techniques:

- Breakpoints at 640 px and 1024 px. Tables collapse into cards below 640 px.
- Bottom navigation on phones: Home, Tasks, Inbox, Time, More.
- Tap targets at least 44 px; no hover-only actions.
- Installable web app: manifest and a service worker that caches only the static shell (CSS, JS, icons), never API data or pages with personal data.
- Test on a mid-range Android phone over 4G; target first contentful paint under 2.5 s.

## 6.9 Native app readiness (later Android and iOS)

So a native app can be built later without rewriting the backend:

1. Every mobile flow above has a JSON endpoint under `/api/v1/`, not only HTML forms.
2. Token auth for apps: short-lived access token plus refresh token, MFA supported, revocable per device. Check the existing OAuth consent flow (`templates/oauth_consent.html`) and reuse it where it fits.
3. One error shape: `{"error": {"code": "...", "message": "...", "fields": {...}}}`.
4. Cursor pagination on lists; `updated_since` for incremental sync.
5. Optimistic concurrency on edits (409 with current values).
6. Idempotency key header on every POST that creates something.
7. Device registration table and a push notification adapter (FCM and APNs), disabled by default like every adapter.
8. An OpenAPI document generated from the routes and checked in CI.

The choice of native stack (React Native, Flutter or Kotlin/Swift) waits until the API is stable.

## 6.10 Accessibility checks

Keyboard reachable everything, visible focus ring in both themes, contrast 4.5:1 for text, `prefers-reduced-motion` respected (already in `brand.css`), labels on every input, status never shown by color alone (chip text always present).
