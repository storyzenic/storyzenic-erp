-- 045_red_flags.sql
-- Unnotified absence red flags. Salary block is derived from open flags, never stored as a mutable boolean.

CREATE TABLE employee_red_flags (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    flag_type TEXT NOT NULL CHECK (flag_type IN ('unnotified_absence', 'manual_hr', 'policy_breach')),
    work_date DATE,
    blocks_salary BOOLEAN NOT NULL DEFAULT TRUE,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('held_outage', 'open', 'unblocked', 'voided')),
    detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    detection_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    policy_version_id INTEGER REFERENCES hr_policy_versions(id),
    created_by INTEGER REFERENCES users(id),
    employee_acknowledged_at TIMESTAMPTZ,
    employee_response TEXT NOT NULL DEFAULT '' CHECK (length(employee_response) <= 2000),
    late_checkin_detected_at TIMESTAMPTZ,
    unblocked_by INTEGER REFERENCES users(id),
    unblocked_at TIMESTAMPTZ,
    unblock_reason TEXT NOT NULL DEFAULT '',
    unblock_category TEXT CHECK (unblock_category IN
        ('valid_reason_documented', 'system_or_channel_error', 'emergency_closure', 'disciplinary_completed', 'other')),
    absence_treatment TEXT CHECK (absence_treatment IN ('unpaid_absence', 'converted_to_paid_leave', 'not_absent')),
    voided_by INTEGER REFERENCES users(id),
    voided_reason TEXT NOT NULL DEFAULT '',
    CONSTRAINT chk_erf_unblock CHECK (status <> 'unblocked' OR (
        unblocked_by IS NOT NULL AND unblocked_at IS NOT NULL AND length(btrim(unblock_reason)) >= 20
        AND unblock_category IS NOT NULL AND absence_treatment IS NOT NULL)),
    CONSTRAINT chk_erf_void CHECK (status <> 'voided' OR (voided_by IS NOT NULL AND length(btrim(voided_reason)) >= 10)),
    CONSTRAINT chk_erf_absence_date CHECK (flag_type <> 'unnotified_absence' OR work_date IS NOT NULL),
    CONSTRAINT chk_erf_manual_actor CHECK (flag_type = 'unnotified_absence' OR created_by IS NOT NULL)
);
CREATE UNIQUE INDEX uq_erf_absence_day ON employee_red_flags (employee_id, work_date)
    WHERE flag_type = 'unnotified_absence' AND status <> 'voided';
CREATE INDEX idx_erf_open_blocking ON employee_red_flags (employee_id) WHERE status = 'open' AND blocks_salary;

CREATE TRIGGER trg_employee_red_flags_no_delete BEFORE DELETE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_employee_red_flags_not_self_unblock BEFORE INSERT OR UPDATE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('unblocked_by');

CREATE OR REPLACE FUNCTION sz_red_flag_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status IN ('unblocked', 'voided') THEN
        RAISE EXCEPTION 'Closed red flag % is immutable', OLD.id;
    END IF;
    IF OLD.status <> NEW.status AND NOT (
        (OLD.status = 'held_outage' AND NEW.status IN ('open', 'voided'))
        OR (OLD.status = 'open' AND NEW.status IN ('unblocked', 'voided'))
    ) THEN
        RAISE EXCEPTION 'Illegal red flag transition % -> %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_employee_red_flags_transition BEFORE UPDATE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION sz_red_flag_transition();

CREATE VIEW v_employee_salary_block AS
SELECT
    e.id AS employee_id,
    EXISTS (
        SELECT 1 FROM employee_red_flags f
        WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary
    ) AS salary_blocked,
    (SELECT MIN(f.detected_at) FROM employee_red_flags f
     WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary) AS blocked_since,
    (SELECT COUNT(*) FROM employee_red_flags f
     WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary) AS open_blocking_flags
FROM employees e;

-- Leave notice provenance: a request created before the cutoff, by any channel, is a notice.
ALTER TABLE leave_requests
    ADD COLUMN IF NOT EXISTS notified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS notified_via TEXT NOT NULL DEFAULT 'web',
    ADD COLUMN IF NOT EXISTS source_event_id BIGINT REFERENCES attendance_raw_events(id),
    ADD COLUMN IF NOT EXISTS entered_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS backdate_reason TEXT NOT NULL DEFAULT '';
UPDATE leave_requests SET notified_at = created_at WHERE notified_at IS NULL;
ALTER TABLE leave_requests ALTER COLUMN notified_at SET DEFAULT NOW();
ALTER TABLE leave_requests ALTER COLUMN notified_at SET NOT NULL;
ALTER TABLE leave_requests ADD CONSTRAINT chk_leave_notified_via
    CHECK (notified_via IN ('web', 'slack', 'telegram', 'hr_manual')) NOT VALID;
ALTER TABLE leave_requests ADD CONSTRAINT chk_leave_backdate
    CHECK (notified_at >= created_at - INTERVAL '1 minute' OR (notified_via = 'hr_manual' AND length(btrim(backdate_reason)) >= 10)) NOT VALID;
ALTER TABLE leave_requests VALIDATE CONSTRAINT chk_leave_notified_via;
ALTER TABLE leave_requests VALIDATE CONSTRAINT chk_leave_backdate;

-- Emergency closures (hartal, flooding, nationwide internet shutdown) declared after the fact.
ALTER TABLE holidays
    ADD COLUMN IF NOT EXISTS declared_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS declared_reason TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS declared_after_fact BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE holidays ADD CONSTRAINT chk_holidays_after_fact
    CHECK (NOT declared_after_fact OR (declared_by IS NOT NULL AND length(btrim(declared_reason)) >= 10)) NOT VALID;
ALTER TABLE holidays VALIDATE CONSTRAINT chk_holidays_after_fact;
