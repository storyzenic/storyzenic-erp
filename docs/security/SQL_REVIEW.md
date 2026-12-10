# Dynamic SQL Review

Scope: every site in `app/` that ruff's bandit rule `S608` (string-built SQL) flags, plus the other places where the executed statement is assembled or chosen at run time.
Reproduce the list with:

```bash
ruff check --isolated --select S608 app          # 82 sites; --isolated bypasses the project-wide S608 ignore in pyproject.toml
```

`tests/test_remediation2_e.py::test_r_e_sql_review_table_matches_ruff_s608` compares the `file:line` locations in section A with that command and fails when they differ, so the table cannot drift silently.

## Result
**No unsafe SQL site was found.** All 82 flagged sites build the statement only from fixed literals, module-level constants, or fragments selected from fixed literals by program logic;
every user-influenced value is passed as a bound `%s` parameter. Nothing user-controlled is ever interpolated into the SQL text.

Round 2 (second audit) added or changed these sites relative to the 35 reviewed in round 1: the `_client_scope` fragment (`crm.py`), the consent clause and lead scope in sequence enrolment, `app/crm_journey.py` recipient selection (`CONSENT_OK_SQL`, creator visibility), the attendance register queries, and the `PAY_COST_*`/`DHAKA_TODAY_SQL` constants in `app/analytics_service.py`.
The former latent risk (two helpers interpolating a caller-supplied table alias) is closed: `open_ar_bdt_sql(alias)` and `lead_visibility_clause(user, alias)` pass the alias through `sql_identifier()` (`app/safe_input.py`), which raises `ValueError` for anything that is not a plain identifier.

Verification method: each site was read in the code as merged in this branch, the origin of every interpolated name was traced (literal, constant, or helper with literal or identifier-validated arguments), and the parameter
order was compared with the placeholders. Date and range inputs are additionally parsed (`date.fromisoformat`, whitelisted range keys, `int()` casts) before they are bound.

The project-wide `S608` ignore in `pyproject.toml` and the bandit annotations both rely on this document. Every bandit `B608` finding carries `# nosec B608  # <reason>` (the reason is a second comment; words after the test id make bandit log warnings), the committed `.bandit-baseline.json` is empty, and the CI command
`bandit -q -r app worker.py sync_agent scripts migrate.py seed.py wsgi.py gunicorn.conf.py -ll --baseline .bandit-baseline.json` exits 0. If you add or change a site, add it to the table below, annotate it, and re-run the commands above.

## A. Sites flagged by ruff `S608` (82)
Legend for "Dynamic part": what is interpolated into the SQL text. "Values" says how values reach the database.

| # | Location | Function | Dynamic part (source) | Values | Why it is safe |
| :-- | :--- | :--- | :--- | :--- | :--- |
| 1 | `app/analytics_service.py:33` | `cash_collected_bdt` (payments) | `pay_filter` | `since_date` bound via `%s` | Filter is the literal `"AND payment_date >= %s"` or `""` |
| 2 | `app/analytics_service.py:37` | `cash_collected_bdt` (refunds) | `cn_filter` | `since_date` bound | Literal `"AND je.entry_date >= %s"` or `""` |
| 3 | `app/analytics_service.py:51` | `open_ar_bdt_sql` | table alias `{alias}` (parameter) | none | Returns a SQL fragment; the alias goes through `sql_identifier()` (ValueError for non-identifiers) and every caller passes a literal (`"i"`, `"invoices"`). Constant SQL otherwise |
| 4 | `app/analytics_service.py:156` | `compute_bi_analytics` (MRR) | `fx_lateral.format(ccy="cv.currency")` | none | `fx_lateral` is a module-local string literal; `ccy` is a literal column name |
| 5 | `app/analytics_service.py:170` | `compute_bi_analytics` (revenue) | `inv_date_filter` | `since_date` bound via `%s` | Filter is either the literal `"AND i.issue_date >= %s"` or `""`, chosen from the whitelisted `date_range` (`7d`/`30d`/`90d`/`ytd`; anything else means no filter) |
| 6 | `app/analytics_service.py:174` | `compute_bi_analytics` (credit notes) | `inv_date_filter` | `since_date` bound | Same as #5 |
| 7 | `app/analytics_service.py:186` | `compute_bi_analytics` (bookings) | `fx_lateral.format(ccy="pr.currency")` | none | Same as #4 with a literal column |
| 8 | `app/analytics_service.py:199` | `compute_bi_analytics` (open AR) | `open_ar_bdt_sql("i")` | none | Literal alias, constant fragment |
| 9 | `app/analytics_service.py:208` | `compute_bi_analytics` (payouts) | `PAY_COST_SOURCES_SQL`, `pi_date_filter` (built from `PAY_COST_DATE_SQL`) | `since_dt` bound | Module-level string constants (`pi.source_type IN ('project', 'bonus')`, `COALESCE(pi.approved_at, pi.created_at)`); filter is the literal-derived fragment or `""` |
| 10 | `app/analytics_service.py:215` | `compute_bi_analytics` (production stats) | `deliv_filter` | `since_dt` bound | Literal `"AND d.created_at >= %s"` or `""` |
| 11 | `app/analytics_service.py:233` | `compute_bi_analytics` (attendance) | `att_filter` | `since_date` bound | Literal `"WHERE work_date >= %s"` or `""` |
| 12 | `app/analytics_service.py:252` | `compute_bi_analytics` (client profitability) | `inv_date_filter` (twice, second via `.replace("i.", "ci.")` on the literal), `PAY_COST_SOURCES_SQL`, `pi_date_filter`, `d3_filter`, `d4_filter` | `profit_params` = the matching bound values, in placeholder order | All fragments are literals, constants or `""`; `.replace` operates on a literal. Parameter order (inv, inv, pi, deliv, deliv) matches the placeholder order |
| 13 | `app/analytics_service.py:367` | `compute_bi_analytics` (AR aging) | `DHAKA_TODAY_SQL` (constant, four times), `open_ar_bdt_sql("invoices")` | none | Module-level constant `(NOW() AT TIME ZONE 'Asia/Dhaka')::date`; literal alias |
| 14 | `app/blueprints/accounting.py:423` | `accounting_home` (invoice totals) | `open_ar_i = open_ar_bdt_sql("i")` | none | Literal alias, constant fragment |
| 15 | `app/blueprints/accounting.py:460` | `accounting_home` (invoice list) | `open_ar_i` | `per_page`, offset bound (both clamped integers) | Same fragment as #14 |
| 16 | `app/blueprints/accounting.py:1457` | `api_account_ledger` (totals) | `where` | `params` list (account id from an `<int:...>` route, `date_from`/`date_to` parsed with `date.fromisoformat`) | `where` starts from a literal and appends only the literals `" AND je.entry_date >= %s"` / `" AND je.entry_date <= %s"`; each append adds the matching bound param |
| 17 | `app/blueprints/accounting.py:1465` | `api_account_ledger` (lines) | `where` | same `params` plus `limit`/`offset` (clamped integers) | Same as #16 |
| 18 | `app/blueprints/attendance.py:935` | `attendance_home` (devices) | `_DEVICE_PUBLIC_COLUMNS` | none | Module-level constant of column names and one expression (`comm_key <> 0 OR comm_key_encrypted <> ''`); never contains the key material |
| 19 | `app/blueprints/attendance.py:949` | `attendance_home` (register, count/list/overtime) | `base_where` (`FROM attendance_days ... WHERE ad.work_date BETWEEN %s AND %s` plus optional `scope_sql`) | range dates, `scope_params` (employee id or `-1`), `REGISTER_PAGE_SIZE`/offset | `base_where` is a literal; `scope_sql` is `""` or the literal `" AND ad.employee_id = %s"` chosen by `_is_attendance_manager`; dates come from `date.fromisoformat` via `_query_date`; page is a clamped integer. Three statements share this fragment (the bandit annotations sit on each) |
| 20 | `app/blueprints/attendance.py:1132` | `api_upsert_device` (GET) | `_DEVICE_PUBLIC_COLUMNS` | none | Same constant as #18 |
| 21 | `app/blueprints/attendance.py:1222` | `api_upsert_device` (update) | `', '.join(sets)` | `params` list in the same order | `sets` is built only from literals (`"name = %s"`, `"ip_address = %s"`, ..., `"comm_key = %s"`, `"comm_key_encrypted = %s"`, `"api_token_hash = %s"`); column names never come from the request; name/IP/port/token are validated before binding |
| 22 | `app/blueprints/crm.py:92` | `_client_scope` | `{client_alias}` | owner user id bound | Called only with literals (`"c"`, `"cl"`); returns `"TRUE"` for pipeline admins/approvers or the EXISTS fragment for BD users |
| 23 | `app/blueprints/crm.py:112` | `crm_home` (leads) | `lead_where` from `lead_visibility_clause(user, "l")` | `lead_params` (user id) + limit/offset | Returns the literal `"TRUE"` or `"(l.owner_id = %s OR l.owner_id IS NULL)"` with the identifier-validated alias; the user id is bound |
| 24 | `app/blueprints/crm.py:123` | `crm_home` (proposals) | `lead_where` | `lead_params` | Same as #22 |
| 25 | `app/blueprints/crm.py:142` | `crm_home` (commissions) | `comm_scope` | `comm_params` | One of two literals: `"TRUE"` or `"c.bd_user_id = %s"` (user id bound), chosen by `_is_pipeline_admin(user)` |
| 26 | `app/blueprints/crm.py:164` | `crm_home` (source summary) | `lead_where` | `lead_params` | Same as #22 |
| 27 | `app/blueprints/crm.py:191` | `crm_home` (onboarding checklists) | `client_where` from `_client_scope(user, "c")` | `client_params` | Same fragment as #21 with the literal alias `"c"` |
| 28 | `app/blueprints/crm.py:274` | `api_bulk_assign_leads` | `lead_where` from `_lead_scope("leads")` | `owner_id`, `lead_ids` (list cast to `int`, `= ANY(%s)`), `lead_params` | Literal alias `"leads"`; ids are digit-validated and bound as an array |
| 29 | `app/blueprints/crm.py:1127` | `api_lead_journey` (converted lead) | `TOUCHPOINT_PUBLIC_COLUMNS`, `client_touch` | `lead_id`, converted client id bound | Module-level constant column list (no tracking tokens or metadata); `client_touch` is one of two literals chosen by `_is_pipeline_admin` |
| 30 | `app/blueprints/crm.py:1139` | `api_lead_journey` (lead only) | `TOUCHPOINT_PUBLIC_COLUMNS` | `lead_id` bound | Same constant as #28 |
| 31 | `app/blueprints/crm.py:1402` | `api_enroll_sequence` | `lead_where` from `_lead_scope("leads")` (the consent clause is part of the literal) | `sequence_id`, lead id (digit-validated), `lead_params` | Literal alias; all values bound; the consent predicate (`consent_confirmed_at IS NOT NULL OR email_unverified = FALSE`) is literal SQL |
| 32 | `app/blueprints/crm.py:1455` | `api_toggle_onboarding_step` | `client_where` from `_client_scope(user, "cl")` | acting user id, item id, `client_params` | Literal alias `"cl"`; values bound |
| 33 | `app/blueprints/crm.py:1942` | `crm_meetings_page` | `where_sql` | optional `status_filter` bound via `%s` | `where_sql` is `""` or the literal `"WHERE m.status = %s"` chosen after validating `status_filter` against the allowlisted meeting status tuple |
| 34 | `app/blueprints/people.py:101` | `people_directory` | `final_where` (`scope_sql` + literal filter clauses) | bound scope/dept/search params | Built from `scope_sql` and literal predicates only; values bound via `%s` |
| 35 | `app/blueprints/people.py:334` | `api_update_employee` | `set_parts` (`{col} = %s`) | validated `updates` dict values + `employee_id` | Column names checked against explicit `allowed_keys` set; values bound |
| 36 | `app/blueprints/production.py:122` | `production_board` (count) | `where_clause` | `params` (`scope_emp`) | `""` or the literal `"WHERE d.assigned_editor_id = %s"` chosen by `editor_scope_employee_id` |
| 37 | `app/blueprints/production.py:130` | `production_board` (list) | `where_clause` | `params` + `per_page`/offset (clamped integers) | Same as #36 |
| 38 | `app/calendar_sync.py:676` | `_upsert_external_events` | `conflict` | row tuples via `executemany` | One of two literal `ON CONFLICT (...)` clauses selected by `feed_id is None` |
| 39 | `app/crm_journey.py:402` | `_recipient_base_query` (active clients) | `not_suppressed.format(col=...)`, `already.format(col=...)` | `campaign_id`, `CAMPAIGN_MAX_ATTEMPTS` bound when present | `not_suppressed` and `already` are literals (the latter or `""`); `col` is a literal column (`c.primary_email`). The caller-supplied `segment` is only compared (`if seg == ...`), never interpolated; non-admin creators get a constant `WHERE FALSE` query |
| 40 | `app/crm_journey.py:427` | `_recipient_base_query` (leads) | `where_extra` (literal chosen by `seg`), `CONSENT_OK_SQL` (module constant), `not_suppressed`/`already` with `col='l.contact_email'`, `vis_sql` from `lead_visibility_clause(creator, "l")` | creator id and `campaign_id` bound when present | Every `where_extra` branch is a literal and unknown segments fall into the default literal branch; `vis_sql` is `"TRUE"` or the visibility literal with the validated alias |
| 41 | `app/crm_journey.py:450` | `_select_campaign_recipients` | `base` (the statement returned by `_recipient_base_query`, #39/#40) | `params` returned with it, plus `LIMIT %s` (int) | `base` is built only from the fragments reviewed above; the outer `SELECT * FROM (...) q ORDER BY sort_id DESC` is a literal |
| 42 | `app/crm_journey.py:478` | `_count_campaign_recipients` | `base` and the literal `extra` filter | `params`, `campaign_id`, `skip_failed_since` bound | Same `base` as #41; `extra` is a literal `WHERE NOT EXISTS (...)` or `""` |
| 43 | `app/mcp_server.py:458` | `_run_mcp_tool` (`list_leads`) | `where` from `lead_visibility_clause(user, "l")` | `params` (user id), `limit`/`offset` from `bounded_int` | Literal alias; limits are clamped integers (<= 50) |
| 44 | `app/mcp_server.py:489` | `_run_mcp_tool` (`get_production_board`) | `where` joined from `"d.assigned_editor_id = %s"` and `"d.stage = %s"` | employee id, stage, limit, offset bound | Clauses are literals; `stage` is additionally checked against `STAGE_KEYS` and bound, not interpolated |
| 45 | `app/mcp_server.py:505` | `_run_mcp_tool` (`get_sla_risks`) | `editor_clause` | employee id bound, limit/offset clamped | `""` or the literal `"AND d.assigned_editor_id = %s"` |
| 46 | `app/permissions.py:294` | `scope_sql` (production team) | `{alias}` | `team_eids`, `uid` bound | Alias validated by `sql_identifier()`; ids bound via `%s` |
| 47 | `app/permissions.py:303` | `scope_sql` (time team) | `{alias}` | `team_eids`, `uid` bound | Alias validated by `sql_identifier()`; ids bound via `%s` |
| 48 | `app/blueprints/attendance.py:1020` | `attendance_home` (late explanations) | `sc_ad_sql` from `scope_sql(user, "attendance", "view", alias="le")` | scoped employee/team ids bound | Alias `"le"` literal; `scope_sql` emits only literal `TRUE`, `FALSE`, `le.employee_id = %s`, or `le.employee_id = ANY(%s)` |
| 49 | `app/blueprints/attendance.py:1032` | `attendance_home` (overtime queue) | `sc_oc_sql` from `scope_sql(user, "attendance", "view", alias="oc")` | scoped employee/team ids bound | Same as #48 with literal alias `"oc"` |
| 50 | `app/blueprints/attendance.py:1044` | `attendance_home` (off-day awards) | `sc_oa_sql` from `scope_sql(user, "attendance", "view", alias="oa")` | scoped employee/team ids bound | Same as #48 with literal alias `"oa"` |
| 51 | `app/blueprints/attendance.py:1885` | `api_v2_attendance_days` | `sc_sql` from `scope_sql(..., alias="ad")` | date range, scoped ids, limit bound | Alias `"ad"` literal; bounded integer limit |
| 52 | `app/blueprints/attendance.py:2214` | `api_v2_late_explanations` | `sc_sql` from `scope_sql(..., alias="le")` | scoped ids bound | Alias `"le"` literal; values bound |
| 53 | `app/blueprints/attendance.py:2305` | `api_v2_list_overtime` | `sc_sql` from `scope_sql(..., alias="oc")` | scoped ids bound | Alias `"oc"` literal; values bound |
| 54 | `app/blueprints/attendance.py:2391` | `api_v2_list_off_day_awards` | `sc_sql` from `scope_sql(..., alias="oa")` | scoped ids bound | Alias `"oa"` literal; values bound |
| 55 | `app/blueprints/work.py:62` | `time_sheet_page` | `pred` from `scope_sql(..., alias="te")` | scoped ids bound | Alias `"te"` literal; values bound |
| 56 | `app/work_service.py:499` | `query_work_items` | `pred_d` from `scope_sql(user, "production", "view", alias="d")` | scope ids bound | Alias `"d"` literal; `scope_sql` emits only literal predicates with bound ids |
| 57 | `app/crm_service.py:479` | `list_organizations` | `where_sql` from `scope_sql(..., alias="o")` + literal filters | search/lifecycle/limit bound | Alias `"o"` literal; values bound |
| 58 | `app/crm_service.py:1179` | `get_pipeline_board` | `pred` from `scope_sql(..., alias="l")` | `pipeline_id` & scope ids bound | Alias `"l"` literal; values bound |
| 59 | `app/outreach_engine.py:745` | `list_inbox_threads` | static `where` fragments joined with `' AND '` | `user_id` & `category` bound | Literal clauses only; values bound |
| 60 | `app/edit_framework.py:206` | `patch_entity` (lock row) | `{table}` | `entity_id` bound | `spec.table` is a literal in a module-level `EntitySpec` (`goals`, `goal_key_results`, `deliverables`, `clients`, `assignment_rules`) and passes `sql_identifier()`; never from the request |
| 61 | `app/edit_framework.py:245` | `patch_entity` (update) | `{table}`, `set_sql` (`col = %s` per changed column) | changed values + `entity_id` bound in column order | Columns are keys of the literal `EntitySpec.fields` allow-list (unknown request keys answer 400 before this point) and each passes `sql_identifier()`; values bound |
| 62 | `app/edit_framework.py:272` | `set_archived` (lock row) | `{table}` | `entity_id` bound | Same literal `EntitySpec.table` as above |
| 63 | `app/edit_framework.py:286` | `set_archived` (archive) | `{table}` | acting user id, `entity_id` bound | Same literal `EntitySpec.table`; constant SET list |
| 64 | `app/edit_framework.py:291` | `set_archived` (restore) | `{table}` | `entity_id` bound | Same literal `EntitySpec.table`; constant SET list |
| 65 | `app/lead_intake.py:397` | `process_website_submission` (repeat inquiry) | `', '.join(updates)` | org id / person id + lead id bound | `updates` holds only the literals `"organization_id = %s"` and `"primary_person_id = %s"`; values bound |
| 66 | `app/blueprints/production.py:1835` | `api_v3_board` | `pred_d` from `scope_sql(user, "production", "view", alias="d")` | scope ids bound | Alias `"d"` literal; `scope_sql` emits only literal predicates with bound ids |
| 67 | `app/blueprints/work.py:1045` | `api_v3_time_reports` | `pred` from `scope_sql(user, "time", "view", alias="te")` | scope ids + `from_d`, `to_d` bound | Alias `"te"` literal; `scope_sql` emits only literal predicates with bound ids |
| 68 | `app/scheduling_service.py:472` | `_handle_invitee_created` | `', '.join(updates)` | `org_id`, `person_id`, `host_user_id`, `deal["id"]` bound | `updates` contains only literal assignment strings (`"organization_id = %s"`, `"primary_person_id = %s"`, `"owner_id = %s"`); values bound |
| 69 | `app/ai_center.py:636` | `answer_readonly_qa` (pipeline summary) | `vis_sql` from `lead_visibility_clause(user, "l")` | `vis_params` (user id) bound | Alias `"l"` literal; `vis_sql` is a fixed literal (`"TRUE"` or `"(l.owner_id = %s OR l.owner_id IS NULL)"`) |
| 70 | `app/blueprints/bi.py:161` | `compute_overview_summary` (overdue AR) | `open_ar_bdt_sql('i')` | `today_d` bound | Literal alias `'i'`, constant fragment |
| 71 | `app/blueprints/bi.py:214` | `compute_overview_summary` (pipeline) | `vis_sql` from `lead_visibility_clause(user, "l")` | `month_start`, `vis_params` bound | Alias `"l"` literal; `vis_sql` is a fixed literal |
| 72 | `app/blueprints/bi.py:254` | `compute_overview_summary` (SLA health) | `scope_pred` | optional `ed_scope` bound | `scope_pred` is one of two static literals (`"assigned_editor_id = %s"` or `"TRUE"`) |
| 73 | `app/blueprints/bi.py:266` | `compute_overview_summary` (deliveries MTD) | `scope_pred` | `month_start`, `prev_month_start`, `month_start`, optional `ed_scope` bound | Same static literal `scope_pred` as #72 |
| 74 | `app/blueprints/bi.py:301` | `compute_overview_summary` (at-risk deliverables) | `scope_pred.replace('assigned_editor_id', 'd.assigned_editor_id')` | optional `ed_scope` bound | `.replace` operates only on the static literal predicate from #72 |
| 75 | `app/blueprints/crm.py:2224` | `crm_export_csv` (leads) | `lead_where` from `_lead_scope("l")` | `lead_params` bound | Alias `"l"` literal; `lead_where` is a fixed literal from `lead_visibility_clause` |
| 76 | `app/crm_service.py:1649` | `_collect_record_activity_stream` (notes) | `' OR '.join(clauses)` | `lead_ids`, `person_ids`, `org_id`, `client_ids` bound via `%s` | `clauses` contains only static literal entity predicates |
| 77 | `app/crm_service.py:1676` | `_collect_record_activity_stream` (scheduled activities) | `' OR '.join(sa_clauses)` | `lead_ids`, `person_ids`, `org_id`, `client_ids` bound via `%s` | `sa_clauses` contains only static literal entity predicates |
| 78 | `app/crm_service.py:1705` | `_collect_record_activity_stream` (emails) | `' OR '.join(e_clauses)` | `lead_ids`, `person_ids` bound via `%s` | `e_clauses` contains only static literal entity predicates |
| 79 | `app/crm_service.py:1736` | `_collect_record_activity_stream` (meetings) | `' OR '.join(m_clauses)` | `lead_ids`, `person_ids`, `org_id` bound via `%s` | `m_clauses` contains only static literal entity predicates |
| 80 | `app/crm_service.py:2263` | `list_contacts_v3` (people) | `where_extra` | `like` (`%q%`) and `lim` bound via `%s` | `where_extra` is `"TRUE"` or static literal `ILIKE %s` predicates joined by `' AND '` |
| 81 | `app/crm_service.py:2294` | `list_contacts_v3` (deals) | `vis_sql`, `where_extra` | `vis_params`, filter params (`like`, `stage`, `owner_id`, `lifecycle`), `lim` bound | `vis_sql` from `lead_visibility_clause`; `where_extra` from static literal filters only |
| 82 | `app/playbooks_v3.py:1754` | `generate_weekly_ceo_report` (finance) | `open_ar_bdt_sql('i')` | `today_d - 7d`, `today_d` bound | Literal alias `'i'`, constant fragment |
## B. Other dynamic or run-time-chosen statements (not flagged by `S608`)
These execute a variable or compose the statement another way, so the rule does not see them. All were read.

| Location | What varies | Verdict |
| :--- | :--- | :--- |
| `app/db.py` (`db_cursor`) | `SAVEPOINT {sp_name}` with `sp_name = f"sz_sp_{depth}"` | Safe: `depth` is an internal integer counter; savepoint names cannot be bound as parameters |
| `migrate.py` | executes the text of `migrations/*.sql` | Trusted, version-controlled files; the checksum of every applied file is recorded and verified (drift is an error, with one documented superseded digest for `025`). Not reachable from requests |
| `app/blueprints/core.py` (command-palette search, `cf_sql`) | fixed literal `AND ...` clause appended when the viewer is an editor | Safe: literal concatenation only; the search text (`like`), entity types and employee id are bound (`ILIKE %s`, `= ANY(%s)`) |
| `app/blueprints/core.py` (`_count_if`) | SQL passed as an argument | Safe: all callers pass literals |
| `app/calendar_sync.py` (`_reconcile_stale`) | appends the literal `" AND start_at >= %s AND start_at <= %s"` | Safe: literal fragment, params appended together |
| `app/crm_journey.py`, `app/audit.py`, `app/blueprints/accounting.py` | `sql` held in a local variable | Safe: each `sql` is a literal defined a few lines above with `%s` placeholders |
| `app/blueprints/accounting.py` (`_subscription_update_sql`) | `psycopg.sql` composition: `pg_sql.Identifier(col)` for each updated column | Safe: identifiers are quoted by psycopg and the keys come only from the validated field allow-list in `_parse_subscription_fields`; values bound |
| `worker.py` (`_purge`, retention jobs, outbox/automation statements) | `DELETE ... FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE {where_sql} LIMIT %s)` | Safe: `table` must be in the `PURGEABLE_TABLES` allow-list (checked before use), `where_sql` is a code literal, retention windows reach SQL only as integers bound into `make_interval(days => %s)` (`_retention_days` casts with `int()`); the two `nosec B608` sites are annotated |
| `app/rate_limit.py`, `app/throttle.py` | none | All statements are literals with bound values (`make_interval(secs => %s)`) |
| `app/blueprints/settings_api.py` | statement chosen from `_ENTITY_EXISTS_SQL` / `_EDITOR_SCOPED_SQL` by `entity_type` | Safe: dictionaries of literals; the key is validated by the route before lookup and ids are bound |
| `app/entity_access.py` (`can_access_entity`) | statement chosen from `_LEAD_SCOPE_SQL` / `_EDITOR_SCOPE_SQL` by `entity_type` | Safe: dictionaries of literals, unknown types match no entry; ids and the editor's employee id are bound |
| `scripts/reencrypt_vault.py` | `psycopg.sql.SQL(...).format(sql.Identifier(table), sql.Identifier(column))` | Safe: table/column names come from the module-level `TARGETS` tuple and are quoted as identifiers; values bound |
| `scripts/setup_dml_role.sql` | `format('... %I ... %L', :'app_role', :'app_pw')`, REVOKE list built from `pg_tables`/`pg_trigger` | Safe: identifiers and the password are quoted with `%I`/`%L`; values come from `APP_DB_USER`/`APP_DB_PASSWORD` set by the operator, and the script refuses superusers and the owner role; table names come from the catalog |
| `scripts/restore_test.sh` | `DROP/CREATE DATABASE $SCRATCH_DB` | Safe: `SCRATCH_DB` is the constant `storyzenic_restore_test` |
| `tests/conftest.py` | `DROP/CREATE DATABASE "<name>"`, column list | Test-only; the name is gated by `assert_safe_test_database` (must contain `test`, local host) |
| `seed.py`, `scripts/create_admin.py`, `sync_agent/` | none found | All statements use literals with `%s` placeholders (no f-strings in `execute`) |

## C. Reviewer checklist for new SQL
1. Values always use `%s` placeholders and a parameter tuple; never f-strings, `%` formatting, `.format` or `+` for values.
2. Identifiers (table, column, alias, sort key) come from a literal, a module constant or a `dict`/allow-list lookup, never from the request. Alias parameters go through `sql_identifier()` and are called with literals.
3. Optional filters: append literal fragments with their matching parameters in the same branch (`where += " AND x = %s"; params.append(x)`).
4. `LIMIT`/`OFFSET` are bound and clamped integers.
5. Never `DELETE`/`TRUNCATE` financial history: the runtime DB role cannot, and the triggers will refuse.
6. Add the site to section A, put `# nosec B608  # <reason>` on the line bandit reports (the last line of a multi-line string), and re-run `ruff check --isolated --select S608 app` and the bandit CI command so the counts stay in sync.
