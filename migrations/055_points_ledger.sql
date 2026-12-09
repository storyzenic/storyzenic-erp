-- 055_points_ledger.sql
-- ERP v3 Phase 2: Revision causes & fault_scope, immutable points ledger (point_awards, point_award_events),
-- once-per-task point disputes (point_disputes), and effective-dated incentive schemes & tiers.
-- Guarded by GAMIFICATION_ENGINE=off|shadow|on (default off) at runtime; additive and idempotent here.

-- 1. Revisions: cause, cause_set_by, cause_set_at, fault_scope ------------------------------------------------------
ALTER TABLE revisions
    ADD COLUMN IF NOT EXISTS cause TEXT,
    ADD COLUMN IF NOT EXISTS cause_set_by INTEGER,
    ADD COLUMN IF NOT EXISTS cause_set_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS fault_scope JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE revisions DROP CONSTRAINT IF EXISTS chk_revisions_cause;
ALTER TABLE revisions ADD CONSTRAINT chk_revisions_cause
    CHECK (cause IS NULL OR cause IN ('editor_error', 'client_change', 'scope_change', 'technical', 'other')) NOT VALID;
ALTER TABLE revisions VALIDATE CONSTRAINT chk_revisions_cause;

ALTER TABLE revisions DROP CONSTRAINT IF EXISTS fk_revisions_cause_set_by;
ALTER TABLE revisions ADD CONSTRAINT fk_revisions_cause_set_by
    FOREIGN KEY (cause_set_by) REFERENCES users(id) NOT VALID;
ALTER TABLE revisions VALIDATE CONSTRAINT fk_revisions_cause_set_by;

CREATE INDEX IF NOT EXISTS idx_revisions_deliv_cause ON revisions (deliverable_id, cause) WHERE cause IS NOT NULL;

-- 2. Point awards ledger ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS point_awards (
    id BIGSERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE RESTRICT,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('deliverable', 'subtask', 'adjustment')),
    source_id BIGINT NOT NULL,
    deliverable_id INTEGER REFERENCES deliverables(id) ON DELETE RESTRICT,
    work_type_key TEXT,
    points NUMERIC(6,2) NOT NULL,
    state TEXT NOT NULL DEFAULT 'provisional'
        CHECK (state IN ('provisional', 'confirmed', 'forfeited', 'reversed')),
    delivered_at TIMESTAMPTZ,
    confirmed_at TIMESTAMPTZ,
    counted_in_run_id INTEGER REFERENCES payroll_runs(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    CONSTRAINT chk_point_awards_points CHECK (
        (source_kind = 'adjustment' AND points <> 0)
        OR (source_kind <> 'adjustment' AND points >= 0)
    )
);

-- R2: One award per deliverable/subtask per person per source (redelivery never awards again).
CREATE UNIQUE INDEX IF NOT EXISTS uq_point_awards_source_emp
    ON point_awards (source_kind, source_id, employee_id)
    WHERE source_kind <> 'adjustment';

CREATE INDEX IF NOT EXISTS idx_point_awards_emp_state
    ON point_awards (employee_id, state, confirmed_at);
CREATE INDEX IF NOT EXISTS idx_point_awards_deliv
    ON point_awards (deliverable_id)
    WHERE deliverable_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_point_awards_run
    ON point_awards (counted_in_run_id)
    WHERE counted_in_run_id IS NOT NULL;

-- 3. Append-only point award events ----------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS point_award_events (
    id BIGSERIAL PRIMARY KEY,
    point_award_id BIGINT NOT NULL REFERENCES point_awards(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'awarded_provisional', 'confirmed', 'forfeited', 'dispute_contested',
        'dispute_upheld', 'dispute_reinstated', 'reversed', 'payroll_counted',
        'payroll_released', 'adjustment_created'
    )),
    from_state TEXT CHECK (from_state IS NULL OR from_state IN ('provisional', 'confirmed', 'forfeited', 'reversed')),
    to_state TEXT NOT NULL CHECK (to_state IN ('provisional', 'confirmed', 'forfeited', 'reversed')),
    actor_user_id INTEGER REFERENCES users(id),
    revision_id INTEGER REFERENCES revisions(id),
    revision_cause TEXT CHECK (revision_cause IS NULL OR revision_cause IN (
        'editor_error', 'client_change', 'scope_change', 'technical', 'other'
    )),
    reason TEXT NOT NULL DEFAULT '',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

CREATE INDEX IF NOT EXISTS idx_pae_award_created
    ON point_award_events (point_award_id, created_at, id);

-- 4. Point disputes (one contest per employee per task) --------------------------------------------------------------
CREATE TABLE IF NOT EXISTS point_disputes (
    id BIGSERIAL PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id) ON DELETE RESTRICT,
    revision_id INTEGER REFERENCES revisions(id) ON DELETE RESTRICT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE RESTRICT,
    contested_by INTEGER NOT NULL REFERENCES users(id),
    note TEXT NOT NULL CHECK (length(btrim(note)) BETWEEN 5 AND 2000),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'reinstated', 'upheld')),
    decided_by INTEGER REFERENCES users(id),
    decided_at TIMESTAMPTZ,
    decision_note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (deliverable_id, employee_id),
    CONSTRAINT chk_point_disputes_dual CHECK (decided_by IS NULL OR contested_by <> decided_by)
);

CREATE INDEX IF NOT EXISTS idx_point_disputes_status
    ON point_disputes (status, created_at DESC);

-- 5. Immutability & state-machine triggers ---------------------------------------------------------------------------
DROP TRIGGER IF EXISTS trg_point_awards_no_delete ON point_awards;
CREATE TRIGGER trg_point_awards_no_delete BEFORE DELETE ON point_awards
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

DROP TRIGGER IF EXISTS trg_point_award_events_no_delete ON point_award_events;
CREATE TRIGGER trg_point_award_events_no_delete BEFORE DELETE ON point_award_events
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

DROP TRIGGER IF EXISTS trg_point_award_events_no_update ON point_award_events;
CREATE TRIGGER trg_point_award_events_no_update BEFORE UPDATE ON point_award_events
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

DROP TRIGGER IF EXISTS trg_point_disputes_no_delete ON point_disputes;
CREATE TRIGGER trg_point_disputes_no_delete BEFORE DELETE ON point_disputes
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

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
    THEN
        RAISE EXCEPTION 'point_awards immutable columns (points, employee_id, source_kind, source_id) cannot be modified';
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

DROP TRIGGER IF EXISTS trg_point_awards_guard ON point_awards;
CREATE TRIGGER trg_point_awards_guard BEFORE UPDATE ON point_awards
    FOR EACH ROW EXECUTE FUNCTION sz_point_awards_guard();

-- 6. Incentive schemes & tiers ---------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS incentive_schemes (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 120),
    employee_id INTEGER REFERENCES employees(id) ON DELETE RESTRICT,
    effective_from DATE NOT NULL DEFAULT DATE '2000-01-01',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_incentive_schemes_scope_eff
    ON incentive_schemes (COALESCE(employee_id, 0), effective_from);

CREATE TABLE IF NOT EXISTS incentive_tiers (
    id SERIAL PRIMARY KEY,
    scheme_id INTEGER NOT NULL REFERENCES incentive_schemes(id) ON DELETE CASCADE,
    tier_number INTEGER NOT NULL CHECK (tier_number >= 1),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    min_points NUMERIC(6,2) NOT NULL CHECK (min_points > 0),
    amount_bdt NUMERIC(14,2) NOT NULL CHECK (amount_bdt >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (scheme_id, min_points),
    UNIQUE (scheme_id, tier_number)
);

-- Seed default scheme (Tier 3 intentionally omitted per owner sheet; Tier 3 is Sakib's custom tier).
DO $$
DECLARE
    def_scheme_id INTEGER;
    sakib_emp_id INTEGER;
    sakib_scheme_id INTEGER;
BEGIN
    SELECT id INTO def_scheme_id
    FROM incentive_schemes
    WHERE employee_id IS NULL AND effective_from = DATE '2000-01-01'
    LIMIT 1;

    IF def_scheme_id IS NULL THEN
        INSERT INTO incentive_schemes (name, employee_id, effective_from, is_active)
        VALUES ('Default Incentive Scheme', NULL, DATE '2000-01-01', TRUE)
        RETURNING id INTO def_scheme_id;
    END IF;

    INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt)
    VALUES
        (def_scheme_id, 1, 'Tier 1', 40.00, 2000.00),
        (def_scheme_id, 2, 'Tier 2', 50.00, 4000.00),
        (def_scheme_id, 4, 'Tier 4', 60.00, 7000.00),
        (def_scheme_id, 5, 'Tier 5', 80.00, 10000.00),
        (def_scheme_id, 6, 'Tier 6', 100.00, 13000.00)
    ON CONFLICT (scheme_id, min_points) DO NOTHING;

    -- Seed Sakib's custom scheme only if an employee matching Sakib exists.
    SELECT id INTO sakib_emp_id
    FROM employees
    WHERE LOWER(full_name) LIKE '%sakib%'
       OR LOWER(employee_code) LIKE '%sakib%'
    ORDER BY id ASC
    LIMIT 1;

    IF sakib_emp_id IS NOT NULL THEN
        SELECT id INTO sakib_scheme_id
        FROM incentive_schemes
        WHERE employee_id = sakib_emp_id AND effective_from = DATE '2000-01-01'
        LIMIT 1;

        IF sakib_scheme_id IS NULL THEN
            INSERT INTO incentive_schemes (name, employee_id, effective_from, is_active)
            VALUES ('Sakib Custom Scheme', sakib_emp_id, DATE '2000-01-01', TRUE)
            RETURNING id INTO sakib_scheme_id;
        END IF;

        INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt)
        VALUES
            (sakib_scheme_id, 3, 'Tier 3', 200.00, 5000.00),
            (sakib_scheme_id, 4, 'Tier 4', 250.00, 10000.00)
        ON CONFLICT (scheme_id, min_points) DO NOTHING;
    END IF;
END $$;
