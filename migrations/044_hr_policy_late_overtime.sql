-- 044_hr_policy_late_overtime.sql
-- Effective-dated, immutable policy snapshots and the three pay-affecting engines.

CREATE TABLE hr_policy_versions (
    id SERIAL PRIMARY KEY,
    effective_from DATE NOT NULL UNIQUE,
    policy_json JSONB NOT NULL CHECK (jsonb_typeof(policy_json) = 'object' AND (policy_json ->> 'schema') IS NOT NULL),
    policy_sha256 TEXT NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    approval_id INTEGER REFERENCES approvals(id),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_hrpv_dual CHECK (approved_by IS NULL OR created_by IS NULL OR created_by <> approved_by)
);

-- Version 1 mirrors today's settings. It is inserted before the locked-month guard below exists,
-- because production already has finalized payroll months after 2000-01-01. Null values must be set in the Settings Hub before
-- the engine that needs them can produce a pay line (it raises a configuration warning instead).
INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256)
SELECT DATE '2000-01-01', p, encode(sha256(convert_to(p::TEXT, 'UTF8')), 'hex')
FROM (SELECT '{
  "schema": 1,
  "office":   {"start": "10:00", "end": "19:00", "weekly_holiday": "Friday", "timezone": "Asia/Dhaka"},
  "late":     {"grace_minutes": 15, "streak_length": 3, "penalty_days": "1.00", "penalty_mode": "deduct",
               "leave_breaks_streak": false, "absence_breaks_streak": true},
  "absence":  {"unnotified_cutoff_local": "12:00", "pending_leave_counts_as_notice": true,
               "mass_absence_hold_percent": 40, "auto_resolve_on_late_checkin": false},
  "overtime": {"start_after_local": "19:00", "min_minutes": 30, "rounding_minutes": 15, "multiplier": "2.00",
               "hourly_basis_hours": "8.00", "wage_base": "gross_monthly", "requires_approval": true,
               "max_minutes_per_day": 240},
  "off_day":  {"pay_multiplier": "2.00", "pay_mode": "additional", "full_day_min_minutes": 360,
               "half_day_min_minutes": 180, "lunch_mode": "fixed", "lunch_amount_bdt": null,
               "lunch_reimbursement_cap_bdt": null, "excess_minutes_to_overtime": true,
               "holiday_treatment": "same_as_friday"},
  "salary":   {"daily_rate_divisor_mode": "fixed_30", "daily_rate_divisor_custom": null, "basic_percent": null},
  "reconcile":{"mode": "primary_with_door_guard", "door_guard_minutes": 20, "skew_tolerance_minutes": 10,
               "require_corroboration_on_office_days": false}
}'::JSONB AS p) s
ON CONFLICT (effective_from) DO NOTHING;

CREATE TRIGGER trg_hr_policy_versions_no_delete BEFORE DELETE ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_hr_policy_versions_no_update BEFORE UPDATE ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

-- A new version may not start in, or before, a month whose payroll is already finalized or paid.
CREATE OR REPLACE FUNCTION sz_policy_not_in_locked_month() RETURNS trigger AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM payroll_runs pr
        WHERE pr.month_key >= to_char(NEW.effective_from, 'YYYY-MM')
          AND pr.status IN ('finalized', 'paid')
    ) THEN
        RAISE EXCEPTION 'Policy effective % falls in or before a locked payroll month', NEW.effective_from;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_hr_policy_versions_unlocked BEFORE INSERT ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION sz_policy_not_in_locked_month();

ALTER TABLE attendance_days ADD CONSTRAINT fk_attendance_days_policy
    FOREIGN KEY (policy_version_id) REFERENCES hr_policy_versions(id) NOT VALID;
ALTER TABLE attendance_days VALIDATE CONSTRAINT fk_attendance_days_policy;

ALTER TABLE employees
    ADD COLUMN IF NOT EXISTS bla_worker BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE late_explanations (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    reason_code TEXT NOT NULL CHECK (reason_code IN
        ('traffic', 'transport', 'health', 'family', 'weather_or_hartal', 'client_call', 'device_or_channel_issue', 'other')),
    reason_text TEXT NOT NULL CHECK (length(btrim(reason_text)) BETWEEN 10 AND 2000),
    evidence_url TEXT NOT NULL DEFAULT '' CHECK (evidence_url = '' OR evidence_url ~* '^https://'),
    submitted_by INTEGER NOT NULL REFERENCES users(id),
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'excused', 'unexcused', 'withdrawn', 'superseded')),
    reviewed_by INTEGER REFERENCES users(id),
    reviewed_at TIMESTAMPTZ,
    review_note TEXT NOT NULL DEFAULT '',
    supersedes_id INTEGER REFERENCES late_explanations(id),
    CONSTRAINT chk_le_review CHECK (status NOT IN ('excused', 'unexcused') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)),
    CONSTRAINT chk_le_unexcused_note CHECK (status <> 'unexcused' OR length(btrim(review_note)) >= 5)
);
CREATE UNIQUE INDEX uq_le_current ON late_explanations (attendance_day_id) WHERE status IN ('pending', 'excused', 'unexcused');
CREATE INDEX idx_le_review_queue ON late_explanations (status, submitted_at) WHERE status = 'pending';
CREATE TRIGGER trg_late_explanations_no_delete BEFORE DELETE ON late_explanations
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_late_explanations_not_self BEFORE INSERT OR UPDATE ON late_explanations
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('reviewed_by');

CREATE TABLE late_streak_penalties (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    streak_dates DATE[] NOT NULL CHECK (cardinality(streak_dates) >= 2),
    trigger_date DATE NOT NULL,
    penalty_days NUMERIC(4,2) NOT NULL CHECK (penalty_days > 0),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'accrued'
        CHECK (status IN ('accrued', 'voided', 'locked', 'reversal_pending', 'reversed')),
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    reversed_in_run_id INTEGER REFERENCES payroll_runs(id),
    status_reason TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_lsp_trigger_is_last CHECK (trigger_date = streak_dates[cardinality(streak_dates)]),
    CONSTRAINT chk_lsp_locked_run CHECK (status NOT IN ('locked', 'reversal_pending', 'reversed') OR payroll_run_id IS NOT NULL),
    CONSTRAINT chk_lsp_reversed_run CHECK (status <> 'reversed' OR reversed_in_run_id IS NOT NULL),
    CONSTRAINT chk_lsp_void_reason CHECK (status NOT IN ('voided', 'reversal_pending') OR length(status_reason) > 0)
);
CREATE UNIQUE INDEX uq_lsp_live_trigger ON late_streak_penalties (employee_id, trigger_date)
    WHERE status IN ('accrued', 'locked', 'reversal_pending', 'reversed');
CREATE TRIGGER trg_late_streak_penalties_no_delete BEFORE DELETE ON late_streak_penalties
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE OR REPLACE FUNCTION sz_late_penalty_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'accrued' AND NEW.status IN ('voided', 'locked'))
        OR (OLD.status = 'locked' AND NEW.status = 'reversal_pending')
        OR (OLD.status = 'reversal_pending' AND NEW.status = 'reversed')
    ) THEN
        RAISE EXCEPTION 'Illegal late penalty transition % -> %', OLD.status, NEW.status;
    END IF;
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_late_streak_penalties_transition BEFORE UPDATE ON late_streak_penalties
    FOR EACH ROW EXECUTE FUNCTION sz_late_penalty_transition();

CREATE TABLE overtime_candidates (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'post_shift' CHECK (kind IN ('post_shift', 'off_day_excess')),
    detected_minutes INTEGER NOT NULL CHECK (detected_minutes >= 0),
    eligible_minutes INTEGER NOT NULL CHECK (eligible_minutes >= 0),
    approved_minutes INTEGER CHECK (approved_minutes >= 0),
    multiplier NUMERIC(4,2) CHECK (multiplier > 0 AND multiplier <= 5),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('below_threshold', 'pending', 'approved', 'rejected', 'superseded', 'locked')),
    linked_deliverable_id INTEGER REFERENCES deliverables(id),
    justification TEXT NOT NULL DEFAULT '' CHECK (length(justification) <= 1000),
    decided_by INTEGER REFERENCES users(id),
    decided_at TIMESTAMPTZ,
    decision_note TEXT NOT NULL DEFAULT '',
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_otc_decided CHECK (status NOT IN ('approved', 'rejected', 'locked') OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
    CONSTRAINT chk_otc_approved CHECK (status NOT IN ('approved', 'locked') OR (approved_minutes IS NOT NULL AND multiplier IS NOT NULL)),
    CONSTRAINT chk_otc_cap CHECK (approved_minutes IS NULL OR approved_minutes <= eligible_minutes),
    CONSTRAINT chk_otc_locked_run CHECK (status <> 'locked' OR payroll_run_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_otc_live ON overtime_candidates (attendance_day_id, kind)
    WHERE status IN ('below_threshold', 'pending', 'approved', 'locked');
CREATE INDEX idx_otc_queue ON overtime_candidates (status, work_date) WHERE status = 'pending';
CREATE TRIGGER trg_overtime_candidates_no_delete BEFORE DELETE ON overtime_candidates
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_overtime_candidates_not_self BEFORE INSERT OR UPDATE ON overtime_candidates
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('decided_by');

CREATE TABLE off_day_work_awards (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    off_day_kind TEXT NOT NULL CHECK (off_day_kind IN ('friday', 'holiday')),
    worked_minutes INTEGER NOT NULL CHECK (worked_minutes >= 0),
    day_fraction NUMERIC(3,2) NOT NULL CHECK (day_fraction IN (0.50, 1.00)),
    pay_multiplier NUMERIC(4,2) NOT NULL CHECK (pay_multiplier > 0 AND pay_multiplier <= 5),
    pay_mode TEXT NOT NULL CHECK (pay_mode IN ('additional', 'total')),
    lunch_mode TEXT NOT NULL CHECK (lunch_mode IN ('fixed', 'reimbursement', 'none')),
    lunch_amount_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00 CHECK (lunch_amount_bdt >= 0),
    lunch_receipt_url TEXT NOT NULL DEFAULT '' CHECK (lunch_receipt_url = '' OR lunch_receipt_url ~* '^https://'),
    verification TEXT NOT NULL CHECK (verification IN ('pending', 'auto_verified', 'hr_verified', 'rejected')),
    verified_by INTEGER REFERENCES users(id),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'accrued' CHECK (status IN ('accrued', 'voided', 'locked')),
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_odwa_hr_verified CHECK (verification <> 'hr_verified' OR verified_by IS NOT NULL),
    CONSTRAINT chk_odwa_reimbursement CHECK (lunch_mode <> 'reimbursement' OR lunch_amount_bdt = 0 OR lunch_receipt_url <> ''),
    CONSTRAINT chk_odwa_locked_run CHECK (status <> 'locked' OR payroll_run_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_odwa_live ON off_day_work_awards (attendance_day_id) WHERE status IN ('accrued', 'locked');
CREATE TRIGGER trg_off_day_work_awards_no_delete BEFORE DELETE ON off_day_work_awards
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_off_day_work_awards_not_self BEFORE INSERT OR UPDATE ON off_day_work_awards
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('verified_by');
