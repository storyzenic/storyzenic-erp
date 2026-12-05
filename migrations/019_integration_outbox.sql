-- 019_integration_outbox.sql
-- Batch 5 (P1-13): Integration delivery outbox retry/backoff/dead-letter tracking & simulated statuses

ALTER TABLE integration_events
    ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ;

DO $$
DECLARE
    con RECORD;
BEGIN
    FOR con IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'integration_events'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE integration_events DROP CONSTRAINT %I', con.conname);
    END LOOP;
    ALTER TABLE integration_events
        ADD CONSTRAINT integration_events_status_check
        CHECK (status IN ('queued', 'sent', 'failed', 'disabled', 'simulated', 'dead_letter'));
END $$;

CREATE INDEX IF NOT EXISTS idx_integration_events_outbox
    ON integration_events (status, next_retry_at)
    WHERE status = 'queued';
