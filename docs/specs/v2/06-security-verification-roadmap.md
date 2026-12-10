# 6. Security, Verification and Delivery Roadmap

## 6.1 Invariants

Each invariant names the layer that enforces it and the test that proves it. "DB" means a constraint, trigger or grant that holds even if application code is wrong.

| # | Invariant | Enforcement | Proof |
|---|---|---|---|
| I-1 | The runtime role `APP_DB_USER` is DML-only. It cannot run DDL, cannot `DELETE` or `TRUNCATE` any table with a `trg_<table>_no_delete` trigger, and cannot `UPDATE` the tables in the explicit `REVOKE UPDATE` list | DB grants from `scripts/setup_dml_role.sql`, extended in 2.11 | `tests/test_v2_dml_role.py`, plus the existing `dml-role-suite` CI job running the whole suite as that role |
| I-2 | The ledger and the audit log are append-only. Corrections are reversals, never edits | DB triggers from migrations `014`, `025`, `028` (unchanged); `payroll_run_lines`, `goal_checkins`, `attendance_raw_events`, `hr_policy_versions` added with `sz_forbid_update` | Existing ledger tests; new per-table UPDATE and DELETE probes |
| I-3 | Every financial action needs two different people | DB `CHECK` on each maker/checker pair (`chk_payroll_dual_v3`, `chk_payroll_verify_dual`, `chk_hrpv_dual`, `chk_epm_dual`, existing pairs); `approvals` rows for FINANCIAL settings | One test per pair: same user on both sides fails at the DB, not only at the route |
| I-4 | Payroll is deterministic and locked months never change | Immutable `hr_policy_versions`, `inputs_sha256`, `locked_by_payroll` guard on the upsert, single-transaction finalization (3.3.5), immutable `payslips` | Build the same month twice and compare `lines_sha256`; fault injection at each finalization step leaves no partial state |
| I-5 | Nobody decides their own people record | DB triggers `sz_forbid_self_decision` on late explanations, overtime, off-day awards, red flags; `chk_upo_not_self` on overrides; Role Builder refuses self-edits | One DB-level test per table, one route-level test per endpoint |
| I-6 | A salary hold never forfeits earned wages | Hold is derived (`v_employee_salary_block`) and only affects display and payout; absence deduction uses the normal rule; `payroll_payout_holds.statutory_deadline` escalation | Test: an employee with an open flag gets the same `net_bdt` as without it, with `payout_held = TRUE` |
| I-7 | Privileged roles require MFA, and sensitive actions require recent authentication | `roles.requires_mfa` checked in `decide`; `chk_roles_superadmin_mfa`; `@require_recent_auth` on every route marked R in section 4 | Route walker test (6.3) asserts R routes carry the decorator |
| I-8 | Secrets and identity numbers are encrypted at rest | `crypto_vault` / `encrypt_sensitive_field` for channel secrets, webhook secrets, mailbox credentials, ClickUp secrets, NID, payout numbers, emergency phone numbers | Schema scan test: every column named `*_encrypted` contains only vault ciphertext in fixtures; plaintext `employees.nid` is empty after migration |
| I-9 | Every inbound webhook is authenticated over the raw body with a constant-time compare, replay-protected and idempotent | Slack v0 signature plus 300 s timestamp window; ClickUp `X-Signature` plus history-item dedupe; generic inbound `v1` signature plus timestamp plus `X-SZ-Event-Id`; existing K40 pulse signature and replay guard | Per-provider tests: bad signature, stale timestamp, replayed id, oversize body, wrong content type |
| I-10 | Outbound HTTP goes only through `safe_http_request`; IMAP and SMTP hosts pass the same private-address check | Code review rule plus a CI grep test for `requests.`, `urllib.request`, `http.client` outside the helper | Grep test; SSRF tests with private, link-local and DNS-rebinding targets |
| I-11 | No message leaves the system without a human approving its exact content | `chk_od_send_needs_approval`, `approved_content_sha256`, reapproval trigger, sender recomputes the hash before sending | Edit-after-approve test; AI job approval does not send |
| I-12 | Media stays links-only. The avatar is the only binary upload and is always re-encoded | Upload pipeline in 4.2.2; `employee_avatars` CHECKs | Fuzzed and malformed images, polyglot files, EXIF GPS removed, size limits |
| I-13 | Pages load nothing from third-party origins | CSP in `app/__init__.py` and `Caddyfile` (5.2) | Playwright origin check |
| I-14 | Access is denied by default, at least one Super Admin always exists, and nobody grants themselves access | `decide` default deny; deferred constraint triggers from `041`; Role Builder guardrails | Isolation matrix (6.3) |

`01-competitive-matrix.md` refers to I-1 to I-6 as the controls SaaS competitors do not enforce in the database.

## 6.2 Threat review of new surfaces

| Surface | Threat | Control |
|---|---|---|
| Slack attendance | Colleague posts "in" for an absent employee from their own account | Identity is the Slack user id, not the display name; only linked subjects count |
| Slack attendance | Employee posts "in" from home, arrives later | Door guard (3.1.2 step 12): door time wins and the day goes to `conflict` |
| Slack attendance | Message edited or backdated | `event_ts` from Slack is the clock; edits are ignored; deletes become `retract` events |
| Slack attendance | Forged events | Signing secret v0 over the raw body, timestamp window |
| Web check-in | Check-in from home on an office day | Channel is `self_reported` and `fallback` by default; optional `allowed_cidrs` for the office IP |
| K40 | Buddy punching | Unchanged from today; corroboration with Slack makes it visible as skew |
| Payroll | HR or CFO inflates a line | Lines come only from source rows; no free-text amounts in the engine; manual adjustments are `pay_items` under existing dual control; simulation diff in approvals |
| Payroll | Rebuild after verification slips a change past the checker | Any rebuild supersedes the verified run; finalize re-checks the hash under `FOR UPDATE` |
| Role Builder | Privilege escalation | Super Admin only, no self-edit, recent auth, audit diff, at least one Super Admin |
| People data | IDOR on profiles, payslips, time entries | Scope resolvers plus `can_access_entity`; out-of-scope ids return 404 |
| Automations, MCP, AI | PII leaks into Slack, prompts or third parties | Payload allow-lists with a deny-list test (4.3.2); MCP tools exclude salary and identity data; AI inputs built from listed fields only |
| AI | Prompt injection through lead notes or email replies | Inputs wrapped as untrusted data, output must match a JSON schema, the model has no tools, every output passes human review, approval never sends |
| Avatar | Image parser exploit, decompression bomb | Magic-byte sniff, pixel cap, decode in a separate process with timeout, re-encode, discard original |
| Exports | CSV formula injection | Cells starting with `=`, `+`, `-`, `@`, tab or carriage return are prefixed with `'`; every export writes `audit_log` with row count |
| Outreach | Domain reputation damage, spam complaints | Per-mailbox caps and ramp, send windows, DNS checks block enabling, unsubscribe header and global suppression, auto-pause on bounces |
| ClickUp | Forged webhook, sync loop | HMAC with 400 on failure, dedupe, echo suppression by hash, stage changes through the guarded service |
| Red flags | Mass false flags during an outage | `held_outage` status, mass-absence threshold, after-the-fact holiday declaration voids |

## 6.3 RBAC isolation tests

1. **Route walker.** `require_module` attaches `(module, action)` to the view function as `fn._sz_permission`. `tests/test_v2_route_permissions.py` walks `app.url_map` and fails if any rule outside a reviewed public allow-list (login, static, webhooks, e-sign token pages, unsubscribe, health) lacks the attribute. The same test asserts every route documented as R in section 4 carries `@require_recent_auth`.
2. **Role matrix.** For each of the six seeded roles and each annotated route, a parametrized test logs in as a seeded user of that role and calls the route with a fixture id. The expected outcome comes from `decide()` evaluated against the seeded grants: 2xx or 422 when allowed, 403 when the module or action is missing, 404 when the record is out of scope.
3. **Cut-over parity.** Before migration `041`, a fixture snapshots `has_permission(user, module, action)` for every seeded user, module and the four legacy actions. After `041`, `decide()` must return the same answer for every tuple. Any difference fails, so the migration cannot silently widen or narrow access.
4. **Scope.** Two editors, two PMs with separate teams. Each fetches the other's payslip, attendance month, time entries, late explanations and deliverables by id and gets 404. A PM sees team members' attendance but not their compensation tab.
5. **Overrides.** A `deny` override beats a role grant; an expired `grant` override stops working at `expires_at`.
6. **Super Admin guard.** Demoting, deactivating or archiving the last Super Admin fails at commit (deferred trigger), even in one transaction that promotes nobody else.
7. **Client remnants.** No route returns 2xx for a retired client user, `/portal` returns 410, and reactivating a client user fails in the database.

## 6.4 Data protection

| Data | At rest | In transit or display | Retention |
|---|---|---|---|
| NID, passport, TIN numbers | Vault ciphertext + last 4 | Reveal endpoint, `people.approve`, recent auth, audited per reveal | Kept while employed plus the period counsel sets |
| Payout account numbers | Vault ciphertext + last 4 | Never returned by any list endpoint; payslip shows last 4 | Superseded rows kept for audit |
| Salary figures | Plain numeric (needed for ledger arithmetic) | Scope-checked, hidden under salary hold for non-finance roles, never in automation or MCP payloads | Ledger retention, unchanged |
| Slack and email message bodies | Attendance: only matched keyword text, max 500 chars. Email: body capped at 50 KB | Inbox views scoped to owner and outreach roles | 2.11 rules |
| Avatars | Re-encoded WebP on the app volume | Logged-in users only, `private` cache | Removed files deleted by the retention job after 30 days |
| Payslip PDFs | Generated on request, not stored | `Cache-Control: no-store` | n/a |

Key rotation uses the existing vault rotation path. A rotation test re-encrypts every `*_encrypted` column added in v2.0 and decrypts it back.

## 6.5 Regression plan

| Area | What must stay green | How |
|---|---|---|
| Existing suite | Every current test in `tests/`, in both the `test-and-security` and `dml-role-suite` CI jobs | No test is deleted except the portal cases listed in 3.7; those are replaced by 410 and teardown tests |
| Bootstrap | The CI bootstrap assertion (`designations == 6`, `access_rules >= 100`, `accounts >= 16`, `users == 0`) | Still true after `042`: the fresh bootstrap seeds 6 designations x 19 modules, so 108 rules remain once the 6 portal rows go. Extend it with `roles == 6` and `app_modules == 26` (18 legacy modules plus 8 new) |
| Migrations | `041` to `050` apply on an empty database and on a fixture database, twice, and `migrate.py --check` passes | New fixture `tests/fixtures/v1_snapshot.sql`: finalized and paid payroll months, client users with portal settings, per-user `access_rules` overrides, leads in all 7 stages, contacts with duplicate emails, employees with bank and wallet ciphertext, Slack and Telegram links |
| K40 | Push, pulse, live sync and mock paths produce identical `attendance_days` before and after the reconciler change for K40-only employees | Golden comparison over the existing attendance fixtures |
| Legacy payroll | A month built by the legacy path and by the v2 engine with a policy matching legacy behaviour differ only in expected, listed lines | Parallel-run test in Phase 3 |
| Dependencies | `Pillow` and `uharfbuzz` added to `requirements.txt`, then `requirements.lock` and `requirements-dev.lock` regenerated with hashes; `pip-audit` and `trivy` stay clean | Existing CI steps |
| Performance | `reconcile_day` for 25 employees × 31 days under 5 s; payroll draft build under 10 s; palette search p95 under 150 ms | Timed tests marked `perf`, run in CI with a 3× tolerance |

**E2E.** A new CI job `e2e` starts the compose stack with seeded data and runs Playwright for Python through `pytest-playwright` from `tests/e2e/` (hash-locked dev dependencies, so no Node toolchain is added). Each phase adds its flows. The job also runs axe-core and the third-party origin check from 5.2.

## 6.6 Delivery phases

Every phase ships behind flags, lands as reviewed PRs on a branch, and reaches production only through the operator. Pushing to `main`, production deploys and running migrations on the VPS are operator actions with explicit approval. At each phase gate `PROGRESS.md` and `DECISIONS.md` are updated (per `AGENTS.md`), new environment variables go into `.env.example`, and the pre-migration backup from `docs/OPERATIONS_MANUAL_STEPS.md` is taken before the migrate service runs.

Flags: `RBAC_ENGINE` (`legacy` | `dynamic`), `ATTENDANCE_ENGINE` (`legacy` | `shadow` | `v2`), `PAYROLL_ENGINE` (`legacy` | `v2`), and Settings Hub toggles for Automation v2, ClickUp sync, outreach sending and the AI Command Center. New env var: `AVATAR_STORAGE_DIR` (default `/data/avatars`).

Effort figures are engineering estimates for one full-stack engineer familiar with this codebase, including tests, and exclude counsel and owner review time.

### Phase 1: Access, portal teardown, profiles, design foundation (about 3 weeks)

Scope: migrations `041`, `042`, `047`; `decide()` and the Role Builder; portal removal (3.7); People directory and profiles with avatars; NID and emergency contact migration; self-hosted fonts and CSP; tokens, shell, sidebar from `app_modules`; palette extension.

| Exit criterion | Test |
|---|---|
| Permission parity before and after `041` | `test_v2_rbac_parity.py` |
| Route walker and role matrix pass | `test_v2_route_permissions.py`, `test_v2_role_matrix.py` |
| Last Super Admin cannot be removed | `test_v2_superadmin_guard.py` |
| `/portal` returns 410; no active client user; reactivation fails | `test_v2_portal_teardown.py` |
| Avatar pipeline rejects bad input and strips metadata | `test_v2_avatar_upload.py` with JPEG GPS fixture, polyglot, 20 MP bomb, 700 KB file |
| `employees.nid` empty, identity docs decrypt to the original | `test_v2_identity_migration.py` |
| No third-party origins; zero serious axe findings on the shell, People and Role Builder | E2E `test_e2e_shell.py`, `test_e2e_people.py`, `test_e2e_roles.py` |
| `RBAC_ENGINE=dynamic` in production for 7 days with no 403 regressions in logs | Operator check, recorded in `PROGRESS.md` |

Rollback: set `RBAC_ENGINE=legacy`. `access_rules` is untouched.

### Phase 2: Attendance channels and HR engines (about 4 weeks)

Scope: migrations `043`, `044`, `045`; Slack events adapter, web and Telegram adapters, identity linking; the reconciler; late streak engine and explanations; overtime candidates; off-day awards; red flag scan, notifications and unblock; Attendance Exceptions UI; HR policy settings with simulation.

Rollout: `ATTENDANCE_ENGINE=shadow` for two full working weeks. The v2 reconciler computes every day without writing and a report compares it with the legacy row. HR reviews every mismatch. Then `v2`.

| Exit criterion | Test |
|---|---|
| Every row of the outcome table 3.1.3 | `test_v2_reconcile_scenarios.py`, parametrized |
| The worked example 3.2.4, including the retroactive excuse | `test_v2_late_streak.py` |
| Cross-month streak; Friday and holiday skipping; leave skip; absence reset | same file |
| Slack signature, timestamp, retry dedupe, retract | `test_v2_slack_events.py` |
| Red flag scan idempotent; outage and mass-absence produce `held_outage`; unblock requires MFA, reason and category; self-unblock fails in DB | `test_v2_red_flags.py` |
| OT thresholds, rounding, cap, supersede on recompute, self-approval fails in DB | `test_v2_overtime.py` |
| Shadow mismatch report reviewed and signed by HR | Recorded in `PROGRESS.md` |
| Counsel sign-off for D4, D5, D6 recorded | `DECISIONS.md` entry with date and name |
| E2E: Slack check-in to My Work state; employee explains a late day; HR excuses; streak updates | `test_e2e_attendance.py` |

Rollback: `ATTENDANCE_ENGINE=legacy`. New tables stay; legacy recompute ignores them.

### Phase 3: Payroll automation and Bangla payslips (about 3 weeks)

Scope: migration `046`; payroll engine, autodraft and rebuild, verify, approve and finalize, payout holds and escalation, disbursement changes, bilingual PDF.

Rollout: one full month computed by both engines. CFO reconciles every difference before `PAYROLL_ENGINE=v2`.

| Exit criterion | Test |
|---|---|
| Worked example 3.3.3, both Friday modes | `test_v2_payroll_formula.py` |
| Same inputs give the same `lines_sha256`; any input change supersedes a verified run | `test_v2_payroll_determinism.py` |
| Finalization is atomic under fault injection at each of the 8 steps | `test_v2_payroll_finalize.py` |
| `verified_by = approved_by` fails in DB; autodraft without verifier cannot finalize | same file |
| Held employee's net equals the unheld net; disbursement skips them; release pays them with its own journal | `test_v2_payout_holds.py` |
| Statutory deadline is the 7th working day after month end, skipping Fridays and holidays | `test_v2_statutory_deadline.py` |
| Bangla PDF golden image | `test_v2_payslip_pdf.py` |
| Parallel run reconciled and signed by CFO | `PROGRESS.md` |
| E2E: autodraft appears, CFO verifies, CEO approves with MFA, employee downloads payslip in Bangla | `test_e2e_payroll.py` |

Rollback: `PAYROLL_ENGINE=legacy` before the first v2 finalization. After a v2 month is finalized, rollback means voiding through the existing reversal path, never deleting.

### Phase 4: Work management, goals, Automation v2, ClickUp (about 4 weeks)

Scope: migration `048`, `049`, goals UI on `047` tables; five views and saved views; subtasks, checklists and QC gate; dependencies with cascade; templates; timer and time entries; time-in-status; nested wiki; Executive Overview; automation v2 editor and engine; inbound webhooks; ClickUp two-way sync.

| Exit criterion | Test |
|---|---|
| Dependency cycles rejected in DB, including across kinds | `test_v2_dependencies.py` |
| Cascade skips Fridays and holidays; final-delivery items never move | `test_v2_cascade.py` |
| QC gate blocks and override records the reason | `test_v2_qc_gate.py` |
| One running timer per employee under concurrent starts | `test_v2_timer.py` |
| Every stored v1 rule matches identically under the v2 evaluator | `test_v2_automation_compat.py` over all rules in the fixture |
| Chain depth cap, rate cap, permission re-check at run time, payload deny-list | `test_v2_automation_engine.py` |
| Inbound webhook: signature, timestamp, replay, size, schema | `test_v2_inbound_webhook.py` |
| ClickUp: bad signature returns 400; echo suppressed; conflict policies; refused stage marks conflict | `test_v2_clickup_sync.py` with recorded payloads |
| Goal roll-up math for increase, decrease, maintain | `test_v2_goals.py` |
| E2E: board drag with keyboard; Gantt reschedule with preview; timer from palette | `test_e2e_work.py` |

Rollback: v2 rules disabled in Settings; ClickUp bindings disabled; views fall back to the legacy board.

### Phase 5: CRM, outreach, AI Command Center (about 4 weeks)

Scope: migration `050`; organizations and people with dedupe; pipeline with stage rules and history; scoring; mailboxes, DNS checks, sender, IMAP sync, unified inbox; AI jobs with review queue, budget and fallback.

| Exit criterion | Test |
|---|---|
| Backfill: one organization per client; every lead's stage satisfies the new FK; duplicate contact emails merge to one person | `test_v2_crm_backfill.py` on the v1 fixture |
| Dedupe by domain, channel id and URL normalisation | `test_v2_dedupe.py` |
| Score is reproducible and its breakdown sums to the score | `test_v2_scoring.py` |
| Two concurrent senders never exceed a mailbox cap | `test_v2_outreach_caps.py` |
| Editing an approved draft resets approval; sender refuses a hash mismatch | `test_v2_outreach_approval.py` |
| Reply, bounce and unsubscribe stop rules | `test_v2_sequence_stops.py` |
| No provider key gives `fallback_done` with template output; budget cap stops new jobs | `test_v2_ai_fallback.py` |
| Injection fixture (lead notes with instructions) leaves output schema-valid and sends nothing | `test_v2_ai_injection.py` |
| E2E: create organization with dedupe prompt; move deal with required field form; approve AI draft into outreach review; approve and see it queued | `test_e2e_crm.py`, `test_e2e_outreach.py` |

Rollback: outreach sending and AI Center toggled off in Settings. CRM tables stay; legacy lead pages keep working because `leads` keeps every column it had.

## 6.7 Open questions for the owner

These need an answer before the phase that uses them starts. Each has a default the spec already assumes.

| Question | Default in this spec | Needed by |
|---|---|---|
| Grace period: 15 or 20 minutes? | 15 | Phase 2 |
| Friday lunch: fixed amount, reimbursement with cap, or none? Amount? | Fixed, amount required before the first draft | Phase 3 |
| Daily rate divisor | `fixed_30` | Phase 3 |
| Overtime wage base: gross or basic, and basic percent | Gross | Phase 3 |
| Unnotified absence cutoff time | 12:00 | Phase 2 |
| Does an excused late day reset the streak or count as neutral? | Resets (counts as on time) | Phase 2 |
| Who approves overtime for staff without a PM | CFO + HR | Phase 2 |
| Are Slack check-ins required on office days in addition to the door? | No (`require_corroboration_on_office_days = false`) | Phase 2 |
