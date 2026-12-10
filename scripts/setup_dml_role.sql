-- Least-privilege runtime DML role for production PostgreSQL.
--
-- Run with psql as the schema owner / bootstrap superuser AFTER `python migrate.py`, on every deploy
-- (idempotent; the production compose `db-roles` service does exactly that):
--
--   APP_DB_USER=storyzenic_app APP_DB_PASSWORD=... psql "$MIGRATE_DATABASE_URL" -v ON_ERROR_STOP=1 \
--        -f scripts/setup_dml_role.sql
--
-- The runtime `app` and `worker` containers then connect as this role (no DDL, no trigger
-- disable, no COPY ... PROGRAM, no DELETE on financial history, read-only schema_migrations).
-- Keep the password out of shell history: pass it through the environment, never inline.

\set ON_ERROR_STOP on

\getenv env_app_role APP_DB_USER
\getenv env_app_pw APP_DB_PASSWORD
\if :{?app_role}
\elif :{?env_app_role}
  \set app_role :env_app_role
\else
  \set app_role storyzenic_app
\endif
\if :{?app_pw}
\elif :{?env_app_pw}
  \set app_pw :env_app_pw
\else
  DO $$ BEGIN RAISE EXCEPTION 'provide the role password via APP_DB_PASSWORD or -v app_pw=...'; END $$;
\endif

-- Never rewrite the owner/bootstrap role or any existing superuser into the runtime role.
SELECT (:'app_role' = current_user
        OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role' AND rolsuper)) AS unsafe_role \gset
\if :unsafe_role
  DO $$ BEGIN RAISE EXCEPTION 'app role must not be the connecting/owner role or a superuser'; END $$;
\endif

SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD %L', :'app_role', :'app_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role')
\gexec

SELECT format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD %L', :'app_role', :'app_pw')
\gexec

SELECT format('REVOKE CREATE ON SCHEMA public FROM PUBLIC') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_role') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'app_role') \gexec
-- Generic DML grants also cover tables added later without their own GRANT line (for example 051 `assignment_rules`,
-- whose `last_assigned_user_id` the worker and the website intake update, Phase 1 052-054 tables `work_statuses`,
-- `status_transition_rules`, `tags`, `deliverable_tags`, `internal_task_tags`, `work_types`, `subtask_types`,
-- `timesheet_weeks`, `employee_capacity`, `capacity_overrides`, Phase 2 055 tables `point_awards`,
-- `point_award_events`, `point_disputes`, `incentive_schemes`, `incentive_tiers`, Phase 3 056 tables `meetings`,
-- `webhook_receipts` [pruned after 90 days by worker; non-financial], `calendar_watch_channels`, Phase 4 057
-- tables `clickup_import_runs`, `clickup_import_issues`, and Phase 6 058 tables `user_preferences`, `api_devices`,
-- `api_refresh_tokens`, `api_idempotency_keys`). Tables guarded by `trg_%_no_delete` (including
-- `trg_%_no_delete` (including `time_entries` from 048, `timesheet_weeks` from 054, and `point_awards` /
-- `point_award_events` / `point_disputes` from 055, `incentive_schemes` / `incentive_tiers` from 061) have
-- DELETE/TRUNCATE revoked below.
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', :'app_role') \gexec
SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'app_role') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I', :'app_role') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I', :'app_role') \gexec

-- "Void, never delete": financial / audit history is append-or-update only for the runtime role.
-- The target list is derived from the catalog (every table guarded by a `trg_<table>_no_delete` trigger, so a new
-- guarded table cannot drift out of this script) plus an explicit list for tables guarded only by privileges.
SELECT format('REVOKE DELETE, TRUNCATE ON %s FROM %I', string_agg(format('%I.%I', t.schemaname, t.tablename), ', '), :'app_role')
FROM pg_tables t
WHERE t.schemaname = 'public'
  AND (
      t.tablename IN (
          'audit_log', 'journal_entries', 'journal_lines', 'payslips', 'accounting_periods', 'accounts', 'commission_rules',
          'fx_rates', 'document_counters', 'fx_rate_review_flags', 'tds_remittances', 'proposal_conversions'
      )
      OR EXISTS (
          SELECT 1 FROM pg_trigger g
          WHERE g.tgrelid = format('%I.%I', t.schemaname, t.tablename)::regclass
            AND NOT g.tgisinternal
            AND g.tgname LIKE 'trg\_%\_no\_delete'
      )
  )
HAVING count(*) > 0
\gexec

-- Numbering and FX corrections go through SECURITY DEFINER functions (sz_next_document_number / sz_fx_correct_rate,
-- owned by the migration role), so the runtime role can neither reset a counter nor rewrite a historical FX rate.
-- The app reads an existing rate with a plain SELECT plus pg_advisory_xact_lock: FOR UPDATE needs UPDATE.
SELECT format('REVOKE UPDATE ON %s FROM %I', string_agg(format('%I.%I', schemaname, tablename), ', '), :'app_role')
FROM pg_tables
WHERE schemaname = 'public' AND tablename IN (
    'fx_rates', 'document_counters', 'attendance_raw_events', 'hr_policy_versions',
    'payroll_run_lines', 'goal_checkins', 'lead_score_snapshots', 'lead_stage_history',
    'point_award_events'
)
HAVING count(*) > 0
\gexec

-- EXECUTE is granted to PUBLIC by default. Only the runtime role may call these functions (the migration role is
-- the owner/superuser and bypasses the revoke). A later role does not inherit them.
SELECT format('REVOKE ALL ON FUNCTION sz_next_document_number(text) FROM PUBLIC')
WHERE to_regprocedure('public.sz_next_document_number(text)') IS NOT NULL
\gexec
SELECT format('REVOKE ALL ON FUNCTION sz_fx_correct_rate(text, date, numeric, integer) FROM PUBLIC')
WHERE to_regprocedure('public.sz_fx_correct_rate(text, date, numeric, integer)') IS NOT NULL
\gexec
SELECT format(
    'GRANT EXECUTE ON FUNCTION sz_next_document_number(text), sz_fx_correct_rate(text, date, numeric, integer) TO %I',
    :'app_role'
)
WHERE to_regprocedure('public.sz_next_document_number(text)') IS NOT NULL
  AND to_regprocedure('public.sz_fx_correct_rate(text, date, numeric, integer)') IS NOT NULL
\gexec

-- Migration bookkeeping is owned by the migrate service only.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON schema_migrations FROM %I', :'app_role')
WHERE to_regclass('public.schema_migrations') IS NOT NULL
\gexec
