-- Migration 032: attendance / calendar / worker round-2 remediation (audit area C, R-C-*).
-- Idempotent and defensive: only adds columns/tables, never tightens an existing constraint on existing data.

-- R-C-03: the legacy global badge (employees.device_user_id) must not silently apply to every terminal.
-- Existing devices keep their current resolution through explicit per-device map rows, then lose the implicit fallback;
-- devices registered from now on through the API never use it. (The column default stays TRUE so rows inserted directly
-- by older tooling keep the old behaviour until they are mapped.)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'devices' AND column_name = 'legacy_badge_fallback'
    ) THEN
        ALTER TABLE devices ADD COLUMN legacy_badge_fallback BOOLEAN NOT NULL DEFAULT TRUE;
        INSERT INTO device_user_map (device_id, device_user_id, employee_id)
        SELECT d.id, e.device_user_id, e.id
        FROM devices d
        CROSS JOIN employees e
        WHERE COALESCE(e.device_user_id, '') <> ''
        ON CONFLICT (device_id, device_user_id) DO NOTHING;
        UPDATE devices SET legacy_badge_fallback = FALSE;
    END IF;
END $$;

-- R-C-05: recomputes that do not fit in one ingest request are deferred to the worker.
CREATE TABLE IF NOT EXISTS attendance_recompute_queue (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date DATE NOT NULL,
    queued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (employee_id, work_date)
);

-- R-C-20: purged automation runs leave their idempotency key behind so a still-overdue invoice never re-fires.
CREATE TABLE IF NOT EXISTS automation_run_tombstones (
    idempotency_key TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- R-C-26: per-feed visibility ('restricted' shows "Busy" to non-HR roles and is excluded from tokenised ICS feeds).
ALTER TABLE calendar_external_feeds ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'shared';
ALTER TABLE external_calendar_events ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'shared';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_calendar_feeds_visibility') THEN
        ALTER TABLE calendar_external_feeds
            ADD CONSTRAINT chk_calendar_feeds_visibility CHECK (visibility IN ('shared', 'restricted')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_external_events_visibility') THEN
        ALTER TABLE external_calendar_events
            ADD CONSTRAINT chk_external_events_visibility CHECK (visibility IN ('shared', 'restricted')) NOT VALID;
    END IF;
END $$;
ALTER TABLE calendar_external_feeds VALIDATE CONSTRAINT chk_calendar_feeds_visibility;
ALTER TABLE external_calendar_events VALIDATE CONSTRAINT chk_external_events_visibility;

-- R-C-27: feed tokens are bound to the issuing session generation and designation, and rotate with an overlap window.
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS issued_session_version INTEGER;
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS issued_designation_id INTEGER;
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS prev_token_hash TEXT;
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS prev_valid_until TIMESTAMPTZ;
UPDATE calendar_feed_tokens t
SET issued_session_version = u.session_version, issued_designation_id = u.designation_id
FROM users u
WHERE u.id = t.user_id AND t.issued_session_version IS NULL;
CREATE INDEX IF NOT EXISTS idx_calendar_feed_tokens_prev ON calendar_feed_tokens (prev_token_hash) WHERE prev_token_hash IS NOT NULL;

-- R-C-07 / R-C-35: OAuth refresh bookkeeping (transient failures never count toward auto-disable).
ALTER TABLE integration_connections ADD COLUMN IF NOT EXISTS refresh_transient_failures INTEGER NOT NULL DEFAULT 0;

-- R-C-22: per-provider backoff for live calendar pulls.
CREATE TABLE IF NOT EXISTS calendar_provider_sync_state (
    provider TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    next_sync_at TIMESTAMPTZ,
    last_status TEXT NOT NULL DEFAULT '',
    last_synced_at TIMESTAMPTZ
);
