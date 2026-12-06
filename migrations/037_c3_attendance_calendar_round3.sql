-- Migration 037: attendance / calendar round-3 remediation (audit area C, R3-C-*).
-- Idempotent. Adds columns and an index; does not tighten an existing constraint on live rows.
-- CREATE INDEX is not CONCURRENTLY because the migration runner applies each file inside a transaction.

-- R3-C-08: deferred recomputes are retried with backoff instead of being deleted on the first failure.
ALTER TABLE attendance_recompute_queue ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE attendance_recompute_queue ADD COLUMN IF NOT EXISTS last_error TEXT NOT NULL DEFAULT '';

-- R3-C-07: punches older than the previous sync store drift 0 and record that the drift was unknown.
ALTER TABLE raw_punches ADD COLUMN IF NOT EXISTS drift_unknown BOOLEAN NOT NULL DEFAULT FALSE;

-- R3-C-18: recompute filters raw_punches by punch_time_utc without a leading device_user_id predicate.
CREATE INDEX IF NOT EXISTS idx_raw_punches_punch_time_utc ON raw_punches (punch_time_utc);
