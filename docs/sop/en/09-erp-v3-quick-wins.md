# SOP-09: ERP v3 Quick Wins (Grouped Nav, Command Palette, Inline Edits, Lead Intake & HR Rule Values)

> **Purpose:** Standardize daily use of ERP v3 Phase 0 Quick Wins (`QUICK_WINS_V3=on`): grouped navigation, `Ctrl/Cmd+K` search, inline record editing, automated website lead intake with approve-first AI reply drafts, and dual-control HR rule updates.

## 1. Grouped Sidebar & `+ New` Menu

- **Six Role-Scoped Groups:** The sidebar organizes pages into **Home**, **Work**, **Sales**, **Team**, **Money**, and **System**. Only pages your role may view appear, and collapsed group state is saved in your browser.
- **Global `+ New` Menu:** Click `+ New` in the topbar to jump straight to creating a deliverable, deal, contact person, client, calendar event, goal, expense, or leave request permitted by your role.
- **Feature Flag Safety:** When `QUICK_WINS_V3=off`, the ERP runs the v2 flat sidebar and v2 page controls without loading v3 scripts or styles.

## 2. `Ctrl+K` / `Cmd+K` Command Palette

- Press `Ctrl+K` or `Cmd+K` from any ERP page to open the search dialog (`/api/v3/palette/search`).
- Type 2 or more characters to search across **Records** (deliverables, clients, goals, team members, CRM deals, and contacts), **Pages**, and **Actions** (`New task`, `Start timer`, `Log call`, `Review approvals`, `Check in`, `Request leave`).
- Every record returned respects your module `view` permission and row-level access scope (`can_access_entity`). Use `Up`, `Down`, `Enter`, and `Esc` to navigate by keyboard.

## 3. Inline Edits (`SZEdit`) across Goals, Clients & Production

- **Plain Text When Read-Only:** Fields your role cannot edit appear as plain text rather than disabled inputs.
- **Optimistic Concurrency (`409` Guard):** Edits submit only changed fields alongside `updated_at`. If another user saved a newer change first, the form stops with a conflict notice and refreshes the latest values.
- **Goals & Key Results (`/goals`):**
  - Edit goal title, description, owner, period, parent goal, status, category, and visibility under `decide(goals, edit)` (`own`, `team`, or `all` scope).
  - Archive or restore goals and key results, toggle archived items with `include_archived=1`, or copy a goal and its live key results to the next period.
  - Key result target changes are controlled edits: enter a reason of at least 5 characters, and inspect the audit trail under target-change history.
- **Clients (`/clients`):**
  - Edit contact details and status with `clients.edit`. Billing currency and payment terms require `accounting.edit` and stay plain text for roles without it.
- **Deliverables (`/production`):**
  - Edit title, brief, type, estimate, and priority in the deliverable drawer. Planning fields (`sla_hours`, `project_id`, `assigned_editor_id`, `due_at`) require `team` scope.
  - Changing `due_at` or `sla_hours` after delivery is a controlled edit requiring a reason of 5+ characters. Financial fees and stage changes stay outside the inline edit allow-list.

## 4. Website Lead Intake, Approve-First AI Draft & Slack Hook (`/website`, `/crm`, `/ai`)

1. When a visitor submits the website contact form, `app/lead_intake.py` runs deterministic spam/quality checks (honeypot, links in name, more than 3 links in brief, empty brief text). Failed checks move the submission to `needs_review` with no deal; BD can still use **Convert to lead** manually after review.
2. Valid submissions dedupe the contact in `crm_people` by email, match or create the organization (skipping free mail domains in `crm.free_mail_domains` unless a company name was entered), reuse an open deal or create a new `website` deal, assign an owner via the active CRM assignment rule (round robin or load balance, skipping users on approved leave today), and create a `Reply to <name>` task due within `crm.first_response_hours` working hours on the `Asia/Dhaka` office day.
3. After the deal commits, an `outreach_draft` job is queued in `/ai` using `_untrusted()`-wrapped lead fields (falling back to a deterministic template when the AI gateway is disabled, with zero external HTTP calls). Drafts wait in `/ai` as `fallback_done` or `awaiting_review` and are never auto-sent without human approval.
4. The Slack adapter hook (`NotificationAdapter.send_slack`) runs as a clean `disabled` no-op unless Slack is configured. Both AI and Slack steps are error-tolerant so external issues never block lead creation.
5. Configure the active assignment pool and strategy (`round_robin` or `load_balance`) in `/settings` via `GET`/`PATCH /crm/api/assignment-rules`.

## 5. HR Rule Values (`/settings`)

- Submit **Late grace (minutes)** (`15` to `20`) and **Friday lunch (BDT)** (`0` or higher) from the HR Rule Values form (`POST /settings/api/hr/rule-values`).
- Every submission files a new effective-dated `hr_policy_version` through dual-control approval and returns HTTP `202` for all callers, including the Owner. Values take effect only after a second authorized approver confirms the pending request.
