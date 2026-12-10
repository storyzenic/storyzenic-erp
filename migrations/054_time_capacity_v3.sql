-- 054_time_capacity_v3.sql
-- ERP v3 Phase 1: time_entries auto/subtask/edit-replacement columns, timesheet_weeks,
-- employee_capacity (seeded from employees.weekly_capacity_hours, Friday = 0), and capacity_overrides.

-- 1. Widen time_entries --------------------------------------------------------------------------------------------
DO $$
DECLARE
    cname TEXT;
    already_has_auto BOOLEAN := FALSE;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'time_entries'::regclass
          AND contype = 'c'
          AND conname = 'time_entries_source_check'
          AND pg_get_constraintdef(oid) LIKE '%''auto''%'
    ) INTO already_has_auto;

    IF NOT already_has_auto THEN
        FOR cname IN
            SELECT conname FROM pg_constraint
            WHERE conrelid = 'time_entries'::regclass
              AND contype = 'c'
              AND pg_get_constraintdef(oid) LIKE '%source%'
              AND pg_get_constraintdef(oid) LIKE '%legacy_log_hours%'
        LOOP
            EXECUTE format('ALTER TABLE time_entries DROP CONSTRAINT %I', cname);
        END LOOP;

        ALTER TABLE time_entries ADD CONSTRAINT time_entries_source_check
            CHECK (source IN ('timer', 'manual', 'auto', 'legacy_log_hours')) NOT VALID;
        ALTER TABLE time_entries VALIDATE CONSTRAINT time_entries_source_check;
    END IF;
END $$;

ALTER TABLE time_entries
    ADD COLUMN IF NOT EXISTS subtask_id INTEGER,
    ADD COLUMN IF NOT EXISTS replaces_entry_id BIGINT,
    ADD COLUMN IF NOT EXISTS auto_stopped BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE time_entries DROP CONSTRAINT IF EXISTS fk_te_subtask;
ALTER TABLE time_entries ADD CONSTRAINT fk_te_subtask
    FOREIGN KEY (subtask_id) REFERENCES deliverable_subtasks(id) NOT VALID;
ALTER TABLE time_entries VALIDATE CONSTRAINT fk_te_subtask;

ALTER TABLE time_entries DROP CONSTRAINT IF EXISTS chk_te_subtask_deliverable;
ALTER TABLE time_entries ADD CONSTRAINT chk_te_subtask_deliverable
    CHECK (subtask_id IS NULL OR deliverable_id IS NOT NULL) NOT VALID;
ALTER TABLE time_entries VALIDATE CONSTRAINT chk_te_subtask_deliverable;

ALTER TABLE time_entries DROP CONSTRAINT IF EXISTS fk_te_replaces_entry;
ALTER TABLE time_entries ADD CONSTRAINT fk_te_replaces_entry
    FOREIGN KEY (replaces_entry_id) REFERENCES time_entries(id) NOT VALID;
ALTER TABLE time_entries VALIDATE CONSTRAINT fk_te_replaces_entry;

ALTER TABLE time_entries DROP CONSTRAINT IF EXISTS chk_te_not_replaces_self;
ALTER TABLE time_entries ADD CONSTRAINT chk_te_not_replaces_self
    CHECK (replaces_entry_id IS NULL OR replaces_entry_id <> id) NOT VALID;
ALTER TABLE time_entries VALIDATE CONSTRAINT chk_te_not_replaces_self;

CREATE INDEX IF NOT EXISTS idx_time_entries_subtask
    ON time_entries (subtask_id) WHERE subtask_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_time_entries_replaces
    ON time_entries (replaces_entry_id) WHERE replaces_entry_id IS NOT NULL;

-- 2. Timesheet weeks (reopen/void, never delete) -------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS timesheet_weeks (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    week_start DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'submitted', 'approved', 'reopened')),
    submitted_at TIMESTAMPTZ,
    approved_by INTEGER REFERENCES users(id),
    approved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (employee_id, week_start)
);

CREATE INDEX IF NOT EXISTS idx_timesheet_weeks_status ON timesheet_weeks (status, week_start);

DROP TRIGGER IF EXISTS trg_timesheet_weeks_no_delete ON timesheet_weeks;
CREATE TRIGGER trg_timesheet_weeks_no_delete BEFORE DELETE ON timesheet_weeks
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

-- 3. Employee capacity & daily overrides (weekday: Python 0=Mon..4=Fri..6=Sun; Friday = 0) -------------------------
CREATE TABLE IF NOT EXISTS employee_capacity (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    weekday SMALLINT NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    minutes INTEGER NOT NULL CHECK (minutes BETWEEN 0 AND 1440),
    effective_from DATE NOT NULL DEFAULT DATE '2000-01-01',
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (employee_id, weekday, effective_from)
);

CREATE INDEX IF NOT EXISTS idx_employee_capacity_lookup
    ON employee_capacity (employee_id, effective_from DESC, weekday);

-- Seed baseline capacity from employees.weekly_capacity_hours spread across the 6 working days (Friday = 4 -> 0).
INSERT INTO employee_capacity (employee_id, weekday, minutes, effective_from)
SELECT e.id,
       w.weekday,
       CASE
           WHEN w.weekday = 4 THEN 0
           ELSE LEAST(1440, GREATEST(0, ROUND((COALESCE(e.weekly_capacity_hours, 40.00) * 60.0) / 6.0)::INTEGER))
       END,
       DATE '2000-01-01'
FROM employees e
CROSS JOIN (VALUES (0), (1), (2), (3), (4), (5), (6)) AS w(weekday)
ON CONFLICT (employee_id, weekday, effective_from) DO NOTHING;

CREATE TABLE IF NOT EXISTS capacity_overrides (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    on_date DATE NOT NULL,
    minutes INTEGER NOT NULL CHECK (minutes BETWEEN 0 AND 1440),
    reason TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 500),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (employee_id, on_date)
);

CREATE INDEX IF NOT EXISTS idx_capacity_overrides_date ON capacity_overrides (on_date, employee_id);
