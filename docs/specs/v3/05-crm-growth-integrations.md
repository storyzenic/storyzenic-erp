# 05. CRM, Growth and Scheduling Integrations

Covers D9 (Calendly stays, ERP syncs), the owner's ask to integrate Calendly, Google Calendar and the main site's contact and "get a call", and the CRM, outreach, AI center and overview feedback.

## 5.1 Lead intake with no human copy-paste

### Website contact form

Today: `POST /api/public/v1/website/contact` saves a `website_submissions` row and pings the BD role. A person converts it by hand.

v3 flow, run by a worker job right after the insert:

1. Spam and quality check (existing honeypot and rate limits stay). A failed check leaves the submission as "Needs review" with no deal.
2. Dedupe by email against `crm_people`; attach if found, else create the person.
3. Organization: from the form's company field, else the email domain unless it is a free mail domain (gmail.com, yahoo.com, outlook.com and a settings list).
4. Deal (the `leads` table, shown as "Deal"): reuse an open deal for that person, else create one at stage `new` with source `website` and the attribution JSON (UTM keys already captured).
5. Owner: assignment rule, round robin among active BD users, skipping anyone on leave, with load balancing by open deals. Rule editable in Settings (modelled on Frappe Assignment Rule).
6. First-response timer: task "Reply to <name>" due within `crm.first_response_hours` working hours (default 2). An AI reply draft waits in the queue (approve-first).
7. Notify the owner in the app and on Slack (adapter, off by default).

The manual "Convert to lead" button stays for submissions that failed the check.

### "Get a call" on the main site

- The button opens the Calendly scheduling page (popup or new tab) with `name`, `email` and `utm_*` passed as Calendly prefill and tracking parameters.
- After a contact form submit, the thank-you state offers "Book a call now" with the same prefill.
- The ERP never hosts its own booking page (D9).

### Calendly webhook

Endpoint: `POST /api/v1/webhooks/calendly` under the CSRF-exempt `/api/v1/webhooks/` prefix, authenticated by signature.

Verification:

1. Read `Calendly-Webhook-Signature: t=<unix>,v1=<hex>`.
2. Compute HMAC-SHA256 with the subscription's signing key over `<t>.<raw body>`; compare in constant time.
3. Reject if the timestamp is more than 3 minutes off.
4. Idempotency: store a receipt keyed by event type plus invitee URI; a repeat returns 200 without side effects.

Confirm the exact signing string and payload keys against Calendly's signature doc and its sample webhook data endpoint before coding; tests use recorded fixtures only (CLAUDE.md rule 5).

Events:

| Event | ERP effect |
|---|---|
| `invitee.created` | Find or create person and organization (as 5.1 steps 2 and 3). Find or create deal; move a `new` deal to `discovery`. Create a **meeting** (start, end, event type, join URL, invitee URI, cancel and reschedule URLs, answers to booking questions, UTM). Put it on the Master Calendar for the host. Owner = the Calendly host mapped to a user by email, else round robin. Create task "Prep: call with <name>" due 2 hours before, with an AI brief (approve-first) built from the booking answers and, if a channel URL was given, YouTube stats. Reminder 15 minutes before. 30 minutes after the end, task "Log call outcome" with a short form: outcome, next step, value, next date. |
| `invitee.canceled` with reschedule | Link the old meeting to the new one; move tasks to the new time. |
| `invitee.canceled` | Mark canceled. Task "Follow up on cancellation" with a draft email (approve-first). |
| `invitee_no_show.created` | Mark no-show. Follow-up task and draft. Count no-shows on the deal. |
| `routing_form_submission.created` | Create person and deal even without a booking. |

Setup in Settings > Integrations > Calendly: owner pastes a personal access token or completes OAuth; the token is stored encrypted with the other integration secrets. A "Connect" button creates the webhook subscription with callback `APP_BASE_URL + /api/v1/webhooks/calendly`, scope `organization`, and a generated signing key. Requires a paid Calendly plan (verify, Q6).

### Google Calendar, two-way

- Per-user OAuth with the events scope. Works with Workspace or personal Gmail.
- Pull: incremental sync with a stored sync token (encrypted). If Google rejects the token, run a full window resync.
- Push from Google: `events.watch` channel per user calendar, callback `/api/v1/webhooks/google-calendar`, verified by the channel token. A daily worker renews channels expiring within 48 hours (Google never renews them).
- Push to Google: ERP meetings and studio events go to the owner's calendar (extends the existing `push_studio_event_to_provider`).
- Privacy: other people's personal events show to colleagues as "Busy" only.
- Dedupe with Calendly: Calendly also writes the booking into the host's Google calendar. Match on the Calendly event URI in the description, or on start time plus invitee email, and link to the same meeting instead of creating a second one.
- Workload ([06](06-ux-editability-mobile.md)) subtracts meeting hours from a person's free capacity.

## 5.2 One CRM

v2 already has the right tables: `organizations`, `crm_people`, `organization_people`, `leads` with `organization_id`, `primary_person_id`, `pipeline_id`, and `crm_pipeline_stages` with probability, `max_age_days`, `requires_next_action` and required fields (migration 050). The problem is the surface: four entry points and a 1,137-line page with seven jobs.

New navigation group **Sales**:

| Page | Replaces |
|---|---|
| Deals (board default, table toggle) | `/crm` tabs "Leads & Scoring" and "Pipeline Board", and `/crm/pipeline` |
| People | `/crm/people` |
| Organizations | `/crm/organizations`; a client is an organization with an active contract |
| Meetings | new, from Calendly and Google |
| Sequences | `/outreach` plus the "Email Marketing & Sequences" tab |
| Replies | `/outreach/inbox` |
| Proposals | "Proposals & E-Sign" tab, also on the deal record |

Moved out: "Client Onboarding" becomes chain A in [07](07-automation-chains.md); "BD Commissions" moves to Payroll; "Lead Sources & Rules" moves to Settings.

Database names stay (`leads` remains the table) to avoid churn; the UI says "Deal".

### Deal board

- Columns from `crm_pipeline_stages`, editable in Settings with probability.
- Card: organization, deal name, value, owner avatar, next activity date (red if none, because `requires_next_action` is set), days in stage (orange past `max_age_days`).
- Moving to a stage with `required_fields` opens a small form for the missing ones instead of refusing.
- Won opens chain A (project setup). Lost asks for `lost_reason`.

### Record page (deal, person, organization, client)

Three columns as specced in v2 05: fields on the left with inline edit; activity stream in the middle (emails, meetings, calls, notes, tasks, stage changes, proposals); related records on the right (people, organization, proposals, invoices, projects, deliverables). Quick actions in the header: Log call, Copy booking link, Draft email (AI, approve-first), Create proposal, Add task.

### Contact and lead database

Table with saved views, AND/OR filters, column picker, CSV import with dedupe preview, CSV export gated by `crm.export`.

### Organization management

Organization record adds a client health block: on-time delivery rate, revisions per video, days to pay, last contact, open deals, active retainers.

### Email intelligence

Per person and organization: last contact, email history, reply category (interested, not now, objection, unsubscribe, out of office) from the existing categoriser, suggested next action. For YouTube creators, channel stats from `YouTubeDataAdapter` within the daily quota.

### Delivery tracking for clients (no portal)

The client portal is removed, so clients hear from us by email or Slack: on `delivered` a message with the review link; on `completed` the final link; a weekly digest per active client. All drafts approve-first at launch; the owner can switch a client to auto-send.

## 5.3 Outreach

- One Sequences page: steps, delays, sending mailboxes, daily caps, per-step stats (sent, opened if tracked, replied, bounced).
- Mailbox health on the same page: DNS check (existing endpoint), pause state, daily cap use.
- Saved prospect searches (YouTube discovery) that refresh weekly within quota.
- Replies feed My Inbox for the deal owner.

## 5.4 AI Command Center

- Rename the page **AI Queue**. Top: everything AI has proposed and waits for a human: email drafts, lead scores, task suggestions, client digests. Each with Approve, Edit, Reject.
- A question box answers from read-only business data ("Which clients are late on payment?", "Who is closest to Tier 4?"). No tool in it can send, pay or delete.
- Approve-first stays the rule; nothing leaves the building without a human click unless the owner switched that action to auto for that client.

## 5.5 Executive Overview

Tiles across the top, each a link to a filtered list:

- Cash in bank, receivables overdue, retainer MRR, revenue this month vs goal.
- Weighted pipeline, deals won this month, meetings today.
- Deliveries this month vs last month, on-time rate, editor-fault revision rate.
- Team utilisation this week (tracked vs capacity), attendance today (present, late, absent, on leave).
- Points race top 3 and the user's own position.
- Approvals waiting for the viewer.

Below: Production at risk, Goals, and a short "Needs you" list (approvals, overdue tasks, deals with no next step). Each tile respects the viewer's role; money tiles hide without `accounting.view`.
