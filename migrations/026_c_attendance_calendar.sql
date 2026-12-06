-- Migration 026: Attendance / device hardening, per-device badge mapping, calendar sync hardening (audit area C)

-- Devices: incremental pull watermark, encrypted comm key, token-hash uniqueness
ALTER TABLE devices ADD COLUMN IF NOT EXISTS last_punch_utc TIMESTAMPTZ;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS last_pull_at TIMESTAMPTZ;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS comm_key_encrypted TEXT NOT NULL DEFAULT '';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM devices GROUP BY api_token_hash HAVING COUNT(*) > 1) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS uq_devices_api_token_hash ON devices (api_token_hash);
    ELSE
        RAISE NOTICE 'uq_devices_api_token_hash skipped: duplicate api_token_hash values exist; rotate duplicate device tokens then re-run';
    END IF;
END $$;

-- Raw punches: dedupe key is the uncorrected device timestamp; drift-corrected time is stored separately
ALTER TABLE raw_punches ADD COLUMN IF NOT EXISTS corrected_time_utc TIMESTAMPTZ;
ALTER TABLE raw_punches ADD COLUMN IF NOT EXISTS drift_seconds_applied INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_raw_punches_device_user_time ON raw_punches (device_id, device_user_id, punch_time_utc DESC);
CREATE INDEX IF NOT EXISTS idx_raw_punches_ingested_at ON raw_punches (ingested_at);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM raw_punches WHERE device_id IS NULL) THEN
        ALTER TABLE raw_punches ALTER COLUMN device_id SET NOT NULL;
    ELSE
        RAISE NOTICE 'raw_punches.device_id NOT NULL skipped: legacy rows without device_id exist';
    END IF;
END $$;

-- Per-device badge -> employee mapping (badge IDs are independent namespaces per terminal)
CREATE TABLE IF NOT EXISTS device_user_map (
    id SERIAL PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    device_user_id TEXT NOT NULL,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (device_id, device_user_id)
);
CREATE INDEX IF NOT EXISTS idx_device_user_map_employee ON device_user_map (employee_id);

-- Only one pending correction per employee/day
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM punch_corrections WHERE status = 'pending' GROUP BY employee_id, work_date HAVING COUNT(*) > 1
    ) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS uq_punch_corr_pending ON punch_corrections (employee_id, work_date) WHERE status = 'pending';
    ELSE
        RAISE NOTICE 'uq_punch_corr_pending skipped: duplicate pending corrections exist';
    END IF;
END $$;

-- Calendar feeds: encrypted URL, failure/backoff tracking
ALTER TABLE calendar_external_feeds ADD COLUMN IF NOT EXISTS feed_url_encrypted TEXT NOT NULL DEFAULT '';
ALTER TABLE calendar_external_feeds ADD COLUMN IF NOT EXISTS consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE calendar_external_feeds ADD COLUMN IF NOT EXISTS next_sync_at TIMESTAMPTZ;

-- External events: uniqueness per feed, last_seen for stale reconciliation
ALTER TABLE external_calendar_events ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

DO $$
DECLARE
    cname TEXT;
BEGIN
    FOR cname IN
        SELECT c.conname
        FROM pg_constraint c
        WHERE c.conrelid = 'external_calendar_events'::regclass
          AND c.contype = 'u'
          AND (
              SELECT array_agg(a.attname::text ORDER BY a.attname::text)
              FROM unnest(c.conkey) k JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k
          ) = ARRAY['external_uid', 'provider']
    LOOP
        EXECUTE format('ALTER TABLE external_calendar_events DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_ext_cal_events_feed_uid
    ON external_calendar_events (feed_id, provider, external_uid) WHERE feed_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ext_cal_events_provider_uid
    ON external_calendar_events (provider, external_uid) WHERE feed_id IS NULL;

-- Tokenised ICS feed: expiry, usage tracking, non-secret prefix
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;
ALTER TABLE calendar_feed_tokens ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ;
UPDATE calendar_feed_tokens SET expires_at = NOW() + INTERVAL '90 days' WHERE expires_at IS NULL;
UPDATE calendar_feed_tokens SET token_prefix = 'szcal_' WHERE token_prefix <> 'szcal_';

-- OAuth refresh backoff
ALTER TABLE integration_connections ADD COLUMN IF NOT EXISTS refresh_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE integration_connections ADD COLUMN IF NOT EXISTS next_refresh_at TIMESTAMPTZ;
