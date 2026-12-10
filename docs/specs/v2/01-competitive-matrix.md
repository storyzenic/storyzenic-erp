# 1. Competitive Reverse-Engineering Matrix

Method: each product was decomposed into the primitives that make it work (data model, state transitions, interaction pattern), not its screens. Each primitive gets one verdict:

- **Adopt:** copy the mechanism as-is.
- **Adapt:** keep the mechanism, change it for a video agency on one KVM2 VPS.
- **Reject:** does not pay for itself here, or breaks a guardrail.

Effort is relative engineering size on this codebase: S (under 3 days), M (1 to 2 weeks), L (3+ weeks).

## 1.1 ClickUp (work management core)

| ClickUp primitive | How it works there | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|---|
| Hierarchy: Workspace > Space > Folder > List > Task > Subtask > Checklist | Every level is a container with inherited statuses and fields | Adapt | Fixed, shallower tree that matches the business: `clients` > `projects` > (`deliverables` or `internal_tasks` or `milestones`) > `deliverable_subtasks` > `deliverable_checklist_items`. No user-defined containers: the video pipeline is the product | M |
| Custom statuses per list | Free-form status sets | Adapt | Deliverable stages stay the canonical 7 in `production.deliverable_stages` (SLA pause and revision logic depend on them). `internal_tasks` get a short fixed set: `todo`, `in_progress`, `blocked`, `done`, `cancelled` | S |
| Views: List, Board, Table, Gantt, Calendar, Workload | One query, many renderers, per-view filters and grouping | Adopt | `/production?view=<type>` renders every view from one query layer, `GET /work/api/items` in `app/work_service.py`, with an allow-listed filter grammar. Workload already exists as `/capacity` | L |
| Saved views (private, shared, default) | Persisted filter + sort + group + column config | Adopt | `saved_views` table, `config_json` validated against a JSON schema before save | S |
| Board WIP limits | Column turns red past limit | Adopt | `production.wip_limits` setting (stage to integer). Drag into a full column asks for a reason, which is logged to `deliverable_stages.note` | S |
| Bulk action toolbar | Multi-select then reassign, move, tag, date-shift | Adopt | List and Table views. One POST per bulk action, one transaction, one `audit_log` row per affected record, max 200 ids | S |
| Dependencies: waiting on, blocking, auto-reschedule | Moving a blocker shifts dependents | Adapt | `task_dependencies` with finish-to-start + lag in working days. Cascade skips Fridays and `holidays` and is previewed before it is applied. Cycle check in a DB trigger | M |
| Task templates and list templates with date remapping | Relative dates re-anchored at apply time | Adopt | `work_templates` + `work_template_items` with `offset_working_days`. Apply anchors to a start date and walks the Dhaka business calendar | M |
| Checklists with assignees | Inline checklists | Adapt | 3-pass QC: pass 1 editor self-check, pass 2 senior or QC reviewer, pass 3 PM sign-off. `internal_qc` to `client_review` is blocked until every required item in all three passes is checked, unless the PM records an override reason | M |
| Time tracking: global timer, manual entries, billable flag | One running timer per user | Adopt | Floating timer in `base.html`, `time_entries` with a partial unique index guaranteeing one running timer per employee. Feeds Sold-vs-Consumed in `/bi` | M |
| Time in Status ClickApp | Duration per status per task | Adopt | View over the existing `deliverable_stages` using `LEAD()`. Client-review time shown separately because it is SLA-paused | S |
| Automations: trigger, conditions, actions | Recipe builder, multiple actions per automation | Adopt | Automation Engine v2: AND/OR condition tree (depth 3), up to 6 chained actions, per-step run log. Extends `app/automation_engine.py` instead of replacing it | M |
| Webhook trigger and outbound webhook | HTTP in and out | Adopt | Inbound endpoints with per-endpoint HMAC secret and replay window. Outbound stays on `safe_http_request` | S |
| Goals with targets (number, currency, true/false, task) | Targets roll up from tasks or manual entry | Adapt | Goals/OKRs module whose key results bind to a Python metric registry (MRR, deals won, videos delivered, SLA on-time %). Never SQL stored in the DB | M |
| Docs and wikis, nested pages | Rich docs with relations | Adapt | Keep Markdown `wiki_pages` (sanitized with `bleach`), add `parent_id` (depth 5) and links to `deliverable_type` and clients. No block editor | S |
| Custom fields | Typed fields on any task | Adopt | Already exists (`custom_field_definitions`). Migration 050 adds `organization`, `person`, `internal_task`, `employee` entity types and the `user` and `record_ref` field types | S |
| Forms (intake) | Public form creates tasks | Adapt | No public client intake (portal is being removed). An internal brief intake form for PMs, prefilled from `client_style_memory` | S |
| ClickUp API v2 + webhooks | Per-token limits: 100 req/min on Free, Unlimited and Business plans | Adopt (as integration) | 2-way list sync extends `app/calendar_sync.py`. Budget 60 req/min to stay under the lowest tier. Webhook `X-Signature` is HMAC-SHA256 over the raw body with no timestamp, so idempotency uses `webhook_idempotency_events` | M |
| ClickUp MCP server | Agent access to tasks | Adopt (pattern) | Already have `/api/v1/mcp`. v2 adds work, attendance-read and CRM tools, all RBAC-scoped per token | S |
| Whiteboards, Clips, SyncUps, Chat | Canvas, screen recording, video calls, team chat | Reject | Breaks KVM2 guardrails, and Slack plus Frame.io already cover these | n/a |
| Sprints and story points | Engineering cadence | Reject | Video work is SLA-driven, not sprint-driven. Weekly capacity in `/capacity` covers planning | n/a |

## 1.2 HubSpot (CRM process discipline)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| Deal pipelines with stage probability and weighted forecast | Adopt | `crm_pipelines` + `crm_pipeline_stages` (`probability_pct`, `max_age_days`, `requires_next_action`). Forecast = sum of `estimated_budget x probability` converted to BDT and USD | M |
| Required properties on stage entry | Adopt | Stage config lists required fields. Entering `proposal` needs a linked organization and budget. Entering `won` needs a signed proposal or deposit invoice | S |
| Company, contact, deal associations | Adapt | `organizations` (anchored on YouTube channel or domain), `crm_people`, and `leads` reused as the deal record. Many-to-many people to organizations through `organization_people` | M |
| Duplicate management | Adopt | Deterministic keys: lowercase email, registrable domain, YouTube channel ID. Collisions queue in `crm_dedupe_candidates` for a human merge. No fuzzy auto-merge | M |
| Lead scoring | Adapt | Rule table with points and a per-lead score ledger, so every score explains itself ("+15 subscriber tier 100k-1M"). No black-box ML | S |
| Activity timeline | Adopt (exists) | `lead_touchpoints` + `chatter_messages` already provide it. v2 adds email thread events | S |
| Sequences, meetings links, sales workspace | Adapt | Sequences exist (`email_sequences`). Meetings stay on Calendly through the existing calendar integration | n/a |
| Marketing hub, landing pages, ads | Reject | Website Studio already covers the public site. Paid ads are out of scope | n/a |

## 1.3 Attio (data model flexibility and feel)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| Objects, attributes, relationship attributes | Adapt | Fixed core objects plus typed custom fields. Relationship custom fields (`field_type = 'record_ref'`) point to organizations, people or leads | M |
| Lists as saved, filtered collections with their own columns | Adopt | Same `saved_views` table as production, `module = 'crm'` | S |
| Record page: header, attributes rail, timeline | Adopt | Organization and person pages use a 3-column layout ([section 5.6.7](05-ui-design-system.md#567-sales-pipeline)) | M |
| Auto-enrichment on create | Adapt | Enrichment goes into the AI Command Center review queue and needs approval before it writes to the record | M |
| Keyboard-first, quiet UI | Adopt | Design system in section 5 and the command palette | M |

## 1.4 Apollo (prospect data and enrichment)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| Bought B2B contact database | Reject | Data protection risk, and creators are found through YouTube, not firmographic databases | n/a |
| Enrichment from public signals | Adapt | Channel audit from the public YouTube Data API (subscribers, upload cadence, average length, niche) through `safe_http_request`, quota-capped. Evidence URLs stored next to every claim | M |
| Intent data, buying signals | Reject | No reliable source for creators | n/a |
| Built-in dialer | Reject | Outreach is email and DM | n/a |

## 1.5 Instantly (cold email operations)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| Mailbox rotation with per-mailbox daily caps | Adopt | `outreach_mailboxes.daily_cap` with a hard counter. The sender picks the mailbox with the most remaining capacity inside its send window | M |
| Stop on reply, stop on bounce | Adopt | Inbound sync classifies replies and pauses the enrollment within one worker tick | S |
| Unified inbox (Unibox) | Adapt | `/outreach/inbox`: synced thread metadata plus a sanitized text body, linked to leads. Not a full mail client | M |
| Reply categorization | Adapt | Rules first (OOO headers, unsubscribe keywords, bounce DSNs), AI second, human override last. Categories: interested, objection, ooo, unsubscribe, bounce, other | S |
| DNS health (SPF, DKIM, DMARC) | Adopt | Daily DNS TXT lookups per sending domain, stored in `outreach_dns_checks`, shown as pass, warn or fail | S |
| Shared warmup network | Reject | Pools mailboxes with strangers, against most providers' terms. Manual ramp schedule instead (`daily_cap` grows 5 per day to the ceiling) | n/a |
| Inbox placement testing | Reject | Needs seed-inbox networks. Bounce and reply rates are the proxy | n/a |

## 1.6 Linear (speed and focus)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| `Cmd/Ctrl + K` command palette | Adopt | Extends the existing `GET /api/command/search`. Adds navigation commands and actions (start timer, new lead, check in) | S |
| Keyboard shortcuts with discoverable hints | Adopt | `g p` production, `g c` CRM, `c` create, `t` timer, `?` help | S |
| Triage inbox | Adapt | "My Inbox": approvals waiting on me, late explanations to review, red flags, AI drafts to approve, mentions | M |
| Cycles | Reject | Same reason as ClickUp sprints | n/a |
| Issue SLAs with breach countdown | Adopt (exists) | The deliverable SLA engine is already stronger: it pauses during client review | n/a |
| Minimal visual language | Adopt | Section 5 | M |

## 1.7 Odoo (HR and payroll architecture)

| Primitive | Verdict | StoryZenic implementation | Effort |
|---|---|---|---|
| Work entries between attendance and payroll | Adopt | The reconciled `attendance_days` row plus approved overtime, Friday awards and late penalties are the work entries. Payroll reads only those, never raw events | M |
| Salary structure with ordered rules | Adapt | A fixed, ordered Python pipeline of named components (section 3.3). Rules are parameters in policy versions, not user-editable code. Odoo lets admins write Python in rules: rejected for security | M |
| Attendance kiosk and overtime validation | Adapt | Web check-in channel with IP allow-list. Overtime candidates need PM or HR approval | S |
| Leave allocation and accrual | Adapt | Existing `leave_requests` keeps one row per day and v2.0 leaves it unchanged. Annual allocations and accrual per leave type are deferred to v2.1 | n/a |
| Employee profile with skills, contracts, documents | Adopt | Section 2 migration `047` and section 5 profile wireframe | M |
| Chatter on every record | Adopt (exists) | `chatter_messages` | n/a |
| Approval apps | Adopt (exists) | `approvals` with DB-enforced dual control | n/a |

## 1.8 Where StoryZenic is already ahead (do not regress)

| Capability | Why it is ahead | Guard |
|---|---|---|
| SLA pause during `client_review` | ClickUp and Linear SLAs keep counting while the client sits on a review | Regression test on `sla_paused_at` and `sla_paused_seconds` in every Phase gate |
| Timecode-pinned comments converting into revision rounds with overage flags | Generic PM tools have no concept of contracted revisions | Keep `review_comments` to `revisions` conversion untouched |
| DB-enforced dual control and append-only ledger | SaaS tools enforce this in application code at best | Section 6 invariants I-1 to I-6 |
| Links-only media | Keeps the VPS small and avoids custody of client footage | Upload endpoints return `400` for anything except the avatar route |

## 1.9 Build order by value

| Rank | Capability | Why first |
|---|---|---|
| 1 | Dynamic RBAC + portal teardown | Every later module needs the new permission model |
| 2 | Multi-channel attendance + policy versions | Payroll correctness depends on it |
| 3 | Late, overtime, Friday, red flag engines + payroll autodraft | The owner's largest monthly time sink |
| 4 | Work management views, timer, QC checklists | Daily use by the whole production team |
| 5 | CRM organizations, pipeline, outreach, AI Command Center | Revenue growth, but runs on top of a working ops base |
