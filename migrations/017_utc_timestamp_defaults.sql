-- 017_utc_timestamp_defaults.sql
-- Fix TIMESTAMPTZ defaults that used naive (NOW() AT TIME ZONE 'UTC') which shifts
-- by PostgreSQL session TimeZone (e.g. +6h on Asia/Dhaka hosts).

DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT table_name, column_name, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND data_type = 'timestamp with time zone'
          AND column_default IS NOT NULL
          AND column_default ILIKE '%timezone%'
    LOOP
        IF rec.table_name = 'esign_requests' AND rec.column_name = 'expires_at' THEN
            EXECUTE format('ALTER TABLE %I ALTER COLUMN %I SET DEFAULT (NOW() + INTERVAL ''14 days'')', rec.table_name, rec.column_name);
        ELSIF rec.table_name = 'oauth_states' AND rec.column_name = 'expires_at' THEN
            EXECUTE format('ALTER TABLE %I ALTER COLUMN %I SET DEFAULT (NOW() + INTERVAL ''15 minutes'')', rec.table_name, rec.column_name);
        ELSE
            EXECUTE format('ALTER TABLE %I ALTER COLUMN %I SET DEFAULT NOW()', rec.table_name, rec.column_name);
        END IF;
    END LOOP;
END $$;
