# SOP-14: CRM v3, Sequences, AI Queue, Executive Overview & Automation Chains (A-D)

> **Purpose:** Operate the unified Sales workspace (`CRM_UI=v3`), approve-first AI Queue & read-only Business Q&A, role-scoped Executive Overview & Weekly CEO Report, and Automation v2 playbooks (Chains A–D) with human checkpoints.

## 1. Feature Flag (`CRM_UI=v2|v3`)

- **`CRM_UI=v2` (default):** Preserves legacy v2 CRM, Outreach, AI Command Center, and Overview layouts and loads no v3 CRM assets.
- **`CRM_UI=v3`:** Enables the grouped **Sales** navigation (`Deals`, `People`, `Organizations`, `Meetings`, `Sequences`, `Replies`, `Proposals`, `Clients`, `Website`), Deals Board + Table toggle, 3-column Record View, consolidated Sequences + YouTube Prospecting, **AI Queue** + read-only Q&A, and role-scoped Executive Overview tiles + Weekly CEO Report.

## 2. Deals Board, Guardrails & 3-Column Record View (`/crm/pipeline`, `/crm/organizations/<id>`, `/crm/people/<id>`)

1. **Deals Board & Table:** Open **Sales -> Deals** (`/crm/pipeline`). Switch between **Board** (default) and **Table**.
   - **Red badge (`No next activity`):** Appears when a stage sets `requires_next_action=TRUE` and the deal has no `next_action`.
   - **Orange badge (`Aging Xd`):** Appears when `days_in_stage` exceeds the stage's `max_age_days`.
2. **Stage Move Guardrails:** Dragging or moving a deal to a stage with missing `required_fields` (`organization_id`, `estimated_budget`, `next_action`, `lost_reason`) opens the **Missing Fields** modal instead of failing silently. Moving to **Lost** requires a `lost_reason`.
3. **3-Column Record View:** Click any deal card or open an Organization / Person record:
   - **Left:** Inline editable attributes (`PATCH /crm/api/v3/records/<kind>/<id>`) + Email & YouTube creator intelligence.
   - **Middle:** Unified activity stream (`All`, `Calls`, `Emails`, `Meetings`, `Notes`, `Stage`, `AI`) + note composer.
   - **Right:** Organization **Client Health** (on-time delivery rate, revisions per video, avg days to pay when permitted, last contact, open deals, active retainers) + related records + header Quick Actions (**Log call**, **Copy booking link**, **Draft email**, **Create proposal**, **Add task**).
4. **Contact & Lead Database (`/crm`, `/crm/people`):** Use AND/OR query filters, **Saved Views**, **Columns** picker, **CSV Import Dedupe Preview** before committing, and **Export CSV** (gated on `crm.export`).

## 3. Sequences, Mailboxes & YouTube Prospecting (`/outreach`, `/outreach/inbox`)

- **Sequences:** Manage steps, delays, sending mailbox pools, daily caps, and per-step stats (`sent`, `opened`, `replied`, `bounced`).
- **Mailbox Health & DNS:** Monitor `sent_today / daily_cap`, pause unhealthy mailboxes, and inspect SPF/DKIM/DMARC/MX checks.
- **Saved YouTube Searches & Prospect Queue (Chain D):** Save channel searches (refreshed weekly within `crm.youtube_daily_quota_units`), review scored/deduped candidates in **BD Prospect Review Queue**, and **Approve & Enroll** or **Reject** (with reason).
- **Replies (`/outreach/inbox`):** Review inbound threads (`needs_reply` first), categorize replies (`interested` triggers discovery + booking-link draft for approval), and create review-queued reply drafts.

## 4. AI Queue & Read-Only Business Q&A (`/ai`)

- **Approve-First Queue:** All AI proposals (email drafts, lead enrichment scores, channel audits, follow-up/client digests) wait in **AI Queue** with **Approve**, **Edit**, and **Reject** controls. Nothing sends automatically unless an Owner explicitly enables auto-send for a client (`clients.auto_send_client_ids`).
- **Read-Only Business Q&A:** Ask natural-language questions (`POST /ai/api/v3/qa`). The Q&A tool is strictly read-only (no send, pay, or delete tools) and enforces RBAC (e.g. invoice figures are omitted without `accounting.view`).

## 5. Executive Overview & Weekly CEO Report (`/overview`)

- Top KPI tiles link directly to filtered modules and hide money tiles (`Cash in bank`, `Receivables overdue`, `Retainer MRR`, `Revenue MTD`) for viewers without `accounting.view`.
- Below tiles: **Production at risk**, **Goals**, **Needs you** (pending approvals, overdue deliverables, deals missing next step), **Points Leaderboard**, and the **Weekly CEO Report** card (auto-generated Mondays 10:00 `Asia/Dhaka` or on demand for `bi.view`).

## 6. Automation v2 Playbooks (Chains A–D)

Switchable via `automations.playbooks_enabled` in Settings (forbidden from ever approving, sending money, voiding financial records, or changing pay/bank details):
- **Chain A (Onboarding):** `proposal.signed` or `deal.won` (per `onboarding.start_on`) flags client, drafts contract (dual-control approval), creates project & working-day deliverables, assigns PM, drafts deposit invoice, builds onboarding checklist, and queues welcome draft in AI Queue.
- **Chain B (Task Follow-Up):** Suggests/assigns editor on `to_do`, sends 8h/16h stale task nudges, 4h review nudges, and 48h `client.feedback_overdue` follow-up draft in AI Queue.
- **Chain C (Billing & Payroll):** Adds `completed` deliverables + approved overage fees to the monthly draft invoice, queues 3/7/14-day overdue dunning drafts, drafts payment receipts, and prepares Engine v2 payroll draft on `POST /payroll/api/v3/attendance-close` (dual-control approval still required).
- **Chain D (Prospecting & Reporting):** Weekly YouTube search refresh -> BD queue -> capped sequences -> interested reply booking draft -> Monday 10:00 `Asia/Dhaka` CEO report.
