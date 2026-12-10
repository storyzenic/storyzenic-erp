-- 059_points_engine_mode.sql
-- ERP v3 Phase 2 remediation (ADR-051): tag every point award with the GAMIFICATION_ENGINE mode that created it and
-- the mode that confirmed it. Payroll pays only awards created AND confirmed while the engine was 'on'; awards from
-- 'shadow' (or legacy rows written before this migration, NULL) are dry-run only and never pay out.
-- Additive & idempotent. Zero runtime DDL; constraints use NOT VALID -> VALIDATE CONSTRAINT.

ALTER TABLE point_awards
    ADD COLUMN IF NOT EXISTS created_engine_mode TEXT,
    ADD COLUMN IF NOT EXISTS confirmed_engine_mode TEXT;

ALTER TABLE point_awards DROP CONSTRAINT IF EXISTS chk_point_awards_created_engine_mode;
ALTER TABLE point_awards ADD CONSTRAINT chk_point_awards_created_engine_mode
    CHECK (created_engine_mode IS NULL OR created_engine_mode IN ('off', 'shadow', 'on')) NOT VALID;
ALTER TABLE point_awards VALIDATE CONSTRAINT chk_point_awards_created_engine_mode;

ALTER TABLE point_awards DROP CONSTRAINT IF EXISTS chk_point_awards_confirmed_engine_mode;
ALTER TABLE point_awards ADD CONSTRAINT chk_point_awards_confirmed_engine_mode
    CHECK (confirmed_engine_mode IS NULL OR confirmed_engine_mode IN ('off', 'shadow', 'on')) NOT VALID;
ALTER TABLE point_awards VALIDATE CONSTRAINT chk_point_awards_confirmed_engine_mode;

-- Payroll looks up payable, confirmed, uncounted awards per employee and month.
CREATE INDEX IF NOT EXISTS idx_point_awards_payable_month
    ON point_awards (employee_id, confirmed_at)
    WHERE state = 'confirmed' AND counted_in_run_id IS NULL
      AND created_engine_mode = 'on' AND confirmed_engine_mode = 'on';

-- Guard: same rules as 055, plus created_engine_mode is immutable and confirmed_engine_mode may only be written by
-- the transition into 'confirmed' (so a shadow confirmation can never be relabelled as a payable one).
CREATE OR REPLACE FUNCTION sz_point_awards_guard() RETURNS trigger AS $$
DECLARE
    allow_dispute BOOLEAN := COALESCE(current_setting('sz.point_dispute_reinstate', true), '') = '1';
    allow_void BOOLEAN := COALESCE(current_setting('sz.payroll_void', true), '') = '1';
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.employee_id IS DISTINCT FROM OLD.employee_id
       OR NEW.source_kind IS DISTINCT FROM OLD.source_kind
       OR NEW.source_id IS DISTINCT FROM OLD.source_id
       OR NEW.points IS DISTINCT FROM OLD.points
       OR NEW.deliverable_id IS DISTINCT FROM OLD.deliverable_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NEW.created_engine_mode IS DISTINCT FROM OLD.created_engine_mode
    THEN
        RAISE EXCEPTION 'point_awards immutable columns (points, employee_id, source_kind, source_id, created_engine_mode) cannot be modified';
    END IF;

    IF NEW.confirmed_engine_mode IS DISTINCT FROM OLD.confirmed_engine_mode
       AND NOT (NEW.state = 'confirmed' AND OLD.state IS DISTINCT FROM 'confirmed')
    THEN
        RAISE EXCEPTION 'point_awards.confirmed_engine_mode can only be set by the transition into confirmed';
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF OLD.state = 'provisional' AND NEW.state IN ('confirmed', 'forfeited') THEN
            NULL;
        ELSIF OLD.state = 'forfeited' AND NEW.state IN ('confirmed', 'provisional') THEN
            IF NOT allow_dispute THEN
                RAISE EXCEPTION 'point_awards transition % -> % requires dispute reinstatement', OLD.state, NEW.state;
            END IF;
        ELSIF OLD.state = 'confirmed' AND NEW.state = 'reversed' THEN
            IF NOT (allow_void OR (OLD.counted_in_run_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM payroll_runs pr WHERE pr.id = OLD.counted_in_run_id AND pr.status = 'voided'
            ))) THEN
                RAISE EXCEPTION 'point_awards transition confirmed -> reversed requires payroll void';
            END IF;
        ELSE
            RAISE EXCEPTION 'Illegal point_awards state transition % -> %', OLD.state, NEW.state;
        END IF;
    END IF;

    IF NEW.counted_in_run_id IS DISTINCT FROM OLD.counted_in_run_id THEN
        IF OLD.counted_in_run_id IS NULL AND NEW.counted_in_run_id IS NOT NULL THEN
            IF NEW.state <> 'confirmed' THEN
                RAISE EXCEPTION 'Only confirmed point_awards can be counted in a payroll run';
            END IF;
        ELSIF OLD.counted_in_run_id IS NOT NULL AND NEW.counted_in_run_id IS NULL THEN
            IF NOT (allow_void OR EXISTS (
                SELECT 1 FROM payroll_runs pr WHERE pr.id = OLD.counted_in_run_id AND pr.status = 'voided'
            )) THEN
                RAISE EXCEPTION 'counted_in_run_id can only be cleared when the payroll run is voided';
            END IF;
        ELSE
            RAISE EXCEPTION 'counted_in_run_id cannot be reassigned without voiding the prior run';
        END IF;
    END IF;

    NEW.updated_at := (NOW() AT TIME ZONE 'UTC');
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
