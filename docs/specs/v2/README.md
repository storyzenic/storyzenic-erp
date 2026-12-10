# StoryZenic Digital ERP v2.0: Product Requirements and Technical Specification

Status: Draft for owner review · Author: engineering · Date: 2026-12-07 · Baseline: `main` at `55893bb` (290 files, migrations `001` to `040`, 19 registered blueprints)

This specification upgrades the existing Flask + PostgreSQL 16 ERP. It does not describe a rewrite. Every table, route and job below either extends something that already exists in this repository or is new and named explicitly. Nothing here is implemented yet.

## Document map

| # | File | Deliverable |
|---|------|-------------|
| 1 | [01-competitive-matrix.md](01-competitive-matrix.md) | ClickUp, HubSpot, Attio, Apollo, Instantly, Linear, Odoo: adopt, adapt, reject |
| 2 | [02-schema-migrations.md](02-schema-migrations.md) | PostgreSQL 16 DDL for migrations `041` to `050`, grants, immutability triggers |
| 3 | [03-state-machines.md](03-state-machines.md) | Attendance reconciliation, late streak, payroll formula, red flag lifecycle, RBAC evaluation, portal teardown |
| 4 | [04-backend-api.md](04-backend-api.md) | Blueprint and route map, worker jobs, Automation Engine v2, MCP tool expansion |
| 5 | [05-ui-design-system.md](05-ui-design-system.md) | Tokens, local fonts, navigation, page wireframes |
| 6 | [06-security-verification-roadmap.md](06-security-verification-roadmap.md) | Security invariants, regression plan, Phases 1 to 5 with acceptance tests |

## Executive summary

StoryZenic Digital already has the hard parts most agency tools lack: an append-only double-entry ledger, DB-enforced dual control, a hardened ZKTeco K40 pipeline, the SLA pause engine and timecode review. v2.0 adds four capabilities on top of that base without weakening any invariant:

1. **People operations that run themselves.** Slack becomes the primary attendance channel, K40 becomes a corroborating door signal, and a pluggable channel registry admits Telegram, web check-in or anything later. A deterministic reconciler turns raw events into `attendance_days`. Late streaks, overtime, Friday work, red flags and the monthly payroll draft are computed by the worker from effective-dated policy versions, so a rerun on the same inputs always produces the same numbers.
2. **ClickUp-grade work management for a video studio.** Subtasks, 3-pass QC checklists, dependencies with Friday-aware date cascading, five views over one query layer, saved views, templates, a live timer and time-in-status analytics.
3. **A sales engine that matches the agency's motion.** Organizations built around YouTube channels, deduplicated people, explainable lead scoring, a weighted pipeline with stage aging, an outreach engine with mailbox caps and DNS health, and an AI Command Center where nothing is sent without a human approval.
4. **One configuration surface and a calmer UI.** A Settings Hub for every formula and adapter, a DB-driven role builder, and a Linear/Attio-style shell with self-hosted fonts, and the existing `Ctrl/Cmd + K` palette in `static/js/brand.js` extended with actions.

## Decisions that deviate from the brief, and why

The brief is the owner's locked intent. The points below keep that intent but change the mechanism, because the brief's literal wording conflicts with code that already exists or with Bangladesh labour law. Each needs an explicit owner yes before Phase 1 starts.

| # | Brief says | Repository reality | Decision |
|---|------------|--------------------|----------|
| D1 | Replace hardcoded 6 roles with DB-driven `roles` + `role_permissions` | Permissions are already DB-driven (`designations` + `access_rules`, 4 flags). What is hardcoded is the `owner` bypass, the `editor` scope and the `client` portal rule in `app/rbac.py`, plus `designation_code` checks across blueprints | Add `roles` + `role_permissions` (7 actions + data scope) and `users.role_id`. Keep `designations` as HR job titles, which payslips and profiles need anyway. Replace the three hardcoded checks with role flags. Keep `access_rules` read-only until v2.1 for rollback |
| D2 | New `daily_attendance` table | `attendance_days` already holds the reconciled day, is locked by payroll (`locked_by_payroll`, `locked_payroll_run_id`) and feeds `attendance_recompute_queue` | Extend `attendance_days`. Creating a second daily table would fork payroll locking |
| D3 | All channels write `attendance_raw_events` | K40 ingest writes `raw_punches` with drift correction, per-device badge maps and replay guards built over three audit rounds | New channels write `attendance_raw_events`. K40 keeps `raw_punches`. The reconciler reads one normalized view, `v_attendance_events`, over both. Zero risk to the hardened K40 path |
| D4 | Salary block "blocks accrual count" | Bangladesh Labour Act 2006 s.125 and s.126 cap absence deductions at wages for the period of absence, and s.123 sets a payment deadline after the wage period | The block hides running figures and holds the payout. It never forfeits earned wages. Absence days are deducted by the normal rule. A hold that would cross the statutory deadline escalates to the CEO daily |
| D5 | 3 consecutive late days cost 1 day of salary | Late arrival is not one of the deduction categories in s.125 in the summaries we checked | Built as specified behind `hr.late_penalty_mode = deduct`, with `warning_only` as the alternative. Counsel sign-off is a Phase 2 exit gate |
| D6 | Overtime multiplier customizable from `1.0x` | s.108 sets overtime at twice the ordinary rate of basic wage plus dearness allowance for covered workers | Multiplier stays fully configurable. Values below `2.0` for employees with `bla_worker = TRUE` show a compliance warning and need an Owner on one side of the dual-control pair |
| D7 | "Friday 2X" | Monthly salary already pays Friday as weekly rest, so "2X" can mean 2 extra days or 1 extra day | `hr.friday_pay_mode`: `additional` pays `multiplier x daily_rate` on top (default, matches the owner's wording), `total` pays `(multiplier - 1) x daily_rate`. The payslip line states which |
| D8 | "Zero external CDNs" is an existing invariant | `templates/base.html` loads Inter and Space Grotesk from `fonts.googleapis.com`, and the CSP in `app/__init__.py` and `Caddyfile` allows `fonts.googleapis.com` and `fonts.gstatic.com` | Phase 1 self-hosts all fonts and removes both origins from CSP |
| D9 | Bangla PDF payslips | `app/pdf_engine.py` (fpdf2 2.9.0) registers Noto Sans Bengali as a fallback but never enables text shaping, so conjuncts render as broken glyph sequences | Enable `set_text_shaping(True)` with the `uharfbuzz` dependency, switch to Hind Siliguri, add a golden-image test |
| D10 | Encrypted NID | `employees.nid` is plaintext `TEXT`. Bank and wallet numbers are already encrypted through `encrypt_sensitive_field` | Migration `047` moves NID to `employee_identity_docs.number_encrypted` + `number_last4` and blanks the plaintext column |
| D11 | Payroll ready for "1-click verification" | `POST /payroll/api/runs` posts the journal the moment it creates a run (`status = 'finalized'`) | Add a pre-journal `draft` lifecycle with `verified_by` and `approved_by`. The journal posts only after approval |
| D12 | `deliverable_stage_history` | `deliverable_stages` already records every transition with `from_stage`, `to_stage`, `created_at` | Reuse it. Time-in-status is a window-function view, not a new table |

## Conventions used in every section

- **Money:** `NUMERIC(14,2)` with a sibling currency column constrained to `('USD','EUR','GBP','BDT')`. BDT is the base currency. FX rates are `NUMERIC(14,4)` or `NUMERIC(18,6)` as in existing tables, resolved through `resolve_fx_rate`.
- **Time:** every instant is `TIMESTAMPTZ DEFAULT NOW()`. Never `NOW() AT TIME ZONE 'UTC'`, which migration `017` had to repair. Business dates (`work_date`, `leave_date`, `holiday_date`) are `DATE` in `Asia/Dhaka` (UTC+6, no daylight saving). Conversion happens once, in `app/utils.py` helpers.
- **Append-only tables** get a `trg_<table>_no_delete` trigger calling the existing `forbid_financial_row_delete()`. `scripts/setup_dml_role.sql` discovers that trigger name and revokes `DELETE, TRUNCATE` from `APP_DB_USER` automatically. Tables that must also refuse `UPDATE` are added to that script's explicit `REVOKE UPDATE` list.
- **Dual control:** a `CHECK (a IS NULL OR b IS NULL OR a <> b)` on every maker/checker pair, plus an `approvals` row whose `entity_type` is registered in `APPROVAL_ENTITY_MODULE`.
- **Settings:** every new key is classified in `IMMEDIATE_MODULE_SETTINGS` or `FINANCIAL_MODULE_SETTINGS` in `app/settings_engine.py`. Anything that changes pay is financial and goes through the existing HTTP 202 approval path. Policy values used by payroll are snapshotted into immutable `hr_policy_versions` when approved.
- **SQL:** `psycopg` with `%s` parameters only. Identifiers come from literal allow-lists and every dynamic site is listed in `docs/security/SQL_REVIEW.md`.
- **Outbound HTTP:** `safe_http_request` only. **External links:** `is_valid_external_link` + `production.allowed_link_domains`.
- **Templates:** no inline `on*=` handlers, nonce on every inline script, `data-click` style actions through `static/js/csp-actions.js`.

## Glossary

| Term | Meaning |
|------|---------|
| Work date | The `Asia/Dhaka` calendar date a shift belongs to, decided by the existing punch window logic in `_punch_window_utc` |
| Expected working day | A work date that is not Friday, not in `holidays`, not covered by approved leave, and on or after `employees.start_date` |
| Channel | A registered attendance source: `slack`, `zk_k40`, `telegram`, `web`, `manual`, or a future adapter |
| Policy version | An immutable, effective-dated snapshot of every HR and payroll formula setting |
| Red flag | An `employee_red_flags` row. An open blocking flag puts the employee in salary hold |
| Daily rate | `monthly_base / divisor`, where the divisor mode is a policy setting |
| Maker / checker | The two distinct users a dual-control action requires |

## Out of scope (KVM2 guardrails)

No WebRTC calls, no binary video hosting, no Slack chat clone, no infinite whiteboards, no SPA rewrite, no Zapier, Make or n8n dependency. The only new binary upload is the employee avatar: WebP or JPEG, at most 512 KB, EXIF stripped, re-encoded server-side.

## Sources checked for this draft

- Bangladesh Labour Act 2006 overtime and deduction summaries: [Lawyers & Jurists, Chapter IX](https://www.lawyersnjurists.com/article/the-bangladesh-labour-act-2006-chapter-ix/), [Lawyers & Jurists, Chapter X](https://www.lawyersnjurists.com/article/the-bangladesh-labour-act-2006-chapter-x/), [The Daily Star on wage entitlements](https://www.thedailystar.net/law-our-rights/news/the-entitlements-the-workers-relating-wages-1890601), [TRW Law Firm on salary deductions](https://tahmidurrahman.com/salary-deduction-as-per-labour-law/). These are secondary sources: counsel must confirm against the official consolidated Act, including 2013 and 2026 amendments.
- ClickUp: [webhook signature](https://developer.clickup.com/docs/webhooksignature), [rate limits](https://developer.clickup.com/docs/rate-limits).
- Slack: [May 2025 rate limit change for non-Marketplace apps](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps). Internal custom apps are exempt, and the attendance design uses the Events API push model, so it does not depend on `conversations.history` at all.
