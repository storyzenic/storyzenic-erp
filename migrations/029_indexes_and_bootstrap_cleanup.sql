-- 029_indexes_and_bootstrap_cleanup.sql
-- Audit E-05 (invented bootstrap FX rates), E-34 (unindexed FKs added after 014), E-35 (duplicate/ineffective
-- indexes), E-36 (notification_reads id type).

-- 1. Remove the invented USD/EUR/GBP placeholder rates inserted by migration 022. They are only removed for
-- currencies that have no operator-entered rate; the app then fails closed until a real rate is recorded (E-05).
-- 025 made fx_rates history immutable (no DELETE); this one-off removal of never-valid placeholders pauses that trigger.
ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable;
DELETE FROM fx_rates fr
WHERE fr.source = 'bootstrap'
  AND fr.currency <> 'BDT'
  AND NOT EXISTS (
      SELECT 1 FROM fx_rates real_rate
      WHERE real_rate.currency = fr.currency
        AND real_rate.source <> 'bootstrap'
  );
ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable;

-- 2. Index every foreign-key column that is still unindexed (014's one-shot loop ran before 015/020/023) (E-34).
-- Partial indexes are not accepted as FK support because they cannot serve every referential lookup. Names carry a hash
-- suffix because 63-character truncation made sibling FK constraints of one table collide (014's naming).
DO $$
DECLARE
    fk RECORD;
    idx_name TEXT;
BEGIN
    FOR fk IN
        SELECT
            c.conrelid::regclass::text AS table_name,
            c.conname AS constraint_name,
            string_agg(quote_ident(a.attname), ', ' ORDER BY u.ord) AS cols,
            c.conrelid,
            c.conkey
        FROM pg_constraint c
        JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS u(attnum, ord) ON TRUE
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = u.attnum
        WHERE c.contype = 'f'
          AND c.connamespace = 'public'::regnamespace
        GROUP BY c.oid, c.conrelid, c.conname, c.conkey
    LOOP
        IF NOT EXISTS (
            SELECT 1
            FROM pg_index i
            WHERE i.indrelid = fk.conrelid
              AND i.indpred IS NULL
              AND (i.indkey::smallint[])[0:array_length(fk.conkey, 1) - 1] = fk.conkey
        ) THEN
            idx_name := left('idx_fk_' || replace(fk.table_name, '.', '_'), 40) || '_' || substr(md5(fk.constraint_name), 1, 12);
            EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON %s (%s)', idx_name, fk.table_name, fk.cols);
        END IF;
    END LOOP;
END $$;

-- 3. Duplicate indexes (identical definition under another name) and the pay-run index 014 meant to create (E-35).
DROP INDEX IF EXISTS idx_journal_lines_account_entry;
DROP INDEX IF EXISTS idx_deliverables_stage_sla;
CREATE INDEX IF NOT EXISTS idx_pay_items_emp_status_run ON pay_items (employee_id, status, payroll_run_id);

-- 4. notification_reads.notification_id must match notifications.id (BIGINT) (E-36).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'notification_reads'
          AND column_name = 'notification_id' AND data_type = 'integer'
    ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'notifications'
          AND column_name = 'id' AND data_type = 'bigint'
    ) THEN
        ALTER TABLE notification_reads ALTER COLUMN notification_id TYPE BIGINT;
    END IF;
END $$;

-- 5. Retention support (E-38): worker purges these tables by age/status; keep the deletes index-driven.
CREATE INDEX IF NOT EXISTS idx_api_idempotency_keys_created ON api_idempotency_keys (created_at);
CREATE INDEX IF NOT EXISTS idx_webhook_idempotency_events_created ON webhook_idempotency_events (created_at);
CREATE INDEX IF NOT EXISTS idx_oauth_states_expires ON oauth_states (expires_at);
CREATE INDEX IF NOT EXISTS idx_integration_events_status_created ON integration_events (status, created_at);
CREATE INDEX IF NOT EXISTS idx_automation_runs_status_created ON automation_runs (status, created_at);
