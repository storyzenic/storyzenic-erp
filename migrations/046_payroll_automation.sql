-- 046_payroll_automation.sql
-- Pre-journal draft lifecycle: draft -> verified (CFO) -> finalized (CEO approval posts the journal) -> paid.
-- A recompute never edits a draft: it supersedes it with a new one, so payroll_run_lines stay append-only.

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS payroll_runs_status_check;
ALTER TABLE payroll_runs ADD CONSTRAINT payroll_runs_status_check
    CHECK (status IN ('draft', 'superseded', 'verified', 'finalized', 'paid', 'voided'));

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_run_has_journal;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_run_has_journal
    CHECK (status IN ('draft', 'superseded', 'verified', 'voided') OR journal_entry_id IS NOT NULL OR total_bdt = 0) NOT VALID;
ALTER TABLE payroll_runs VALIDATE CONSTRAINT chk_payroll_run_has_journal;

ALTER TABLE payroll_runs
    ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'manual',
    ADD COLUMN IF NOT EXISTS policy_version_id INTEGER REFERENCES hr_policy_versions(id),
    ADD COLUMN IF NOT EXISTS supersedes_run_id INTEGER REFERENCES payroll_runs(id),
    ADD COLUMN IF NOT EXISTS computed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS inputs_sha256 TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS gross_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS held_net_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS verified_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_runs_origin;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_runs_origin CHECK (origin IN ('manual', 'autodraft'));
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_verify_dual;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_verify_dual
    CHECK (verified_by IS NULL OR approved_by IS NULL OR verified_by <> approved_by);

-- 028's chk_payroll_dual_v2 requires created_by IS NOT NULL once approved. Worker-built drafts have no human
-- creator, so v3 keeps the v2 rule for manual runs and makes the verifier the maker for autodraft runs.
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_dual;
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_dual_v2;
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_dual_v3;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_dual_v3 CHECK (
    approved_by IS NULL
    OR (origin = 'manual' AND created_by IS NOT NULL AND created_by <> approved_by)
    OR (origin = 'autodraft' AND verified_by IS NOT NULL AND verified_by <> approved_by)
) NOT VALID;
ALTER TABLE payroll_runs VALIDATE CONSTRAINT chk_payroll_dual_v3;
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_verified_fields;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_verified_fields
    CHECK (status <> 'verified' OR (verified_by IS NOT NULL AND verified_at IS NOT NULL));
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_v2_signoff;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_v2_signoff
    CHECK (origin <> 'autodraft' OR status IN ('draft', 'superseded', 'verified', 'voided')
           OR (verified_by IS NOT NULL AND approved_by IS NOT NULL));
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_held_nonneg;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_held_nonneg CHECK (held_net_bdt >= 0 AND gross_bdt >= 0);

DROP INDEX IF EXISTS uq_payroll_runs_month_active;
CREATE UNIQUE INDEX uq_payroll_runs_month_active ON payroll_runs (month_key) WHERE status NOT IN ('voided', 'superseded');

CREATE OR REPLACE FUNCTION sz_payroll_run_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'draft' AND NEW.status IN ('superseded', 'verified', 'voided'))
        OR (OLD.status = 'verified' AND NEW.status IN ('superseded', 'finalized'))
        OR (OLD.status = 'finalized' AND NEW.status IN ('paid', 'voided'))
        OR (OLD.status = 'paid' AND NEW.status = 'voided')
    ) THEN
        RAISE EXCEPTION 'Illegal payroll run transition % -> %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_payroll_runs_transition ON payroll_runs;
CREATE TRIGGER trg_payroll_runs_transition BEFORE UPDATE OF status ON payroll_runs
    FOR EACH ROW EXECUTE FUNCTION sz_payroll_run_transition();

CREATE TABLE payroll_run_lines (
    id BIGSERIAL PRIMARY KEY,
    payroll_run_id INTEGER NOT NULL REFERENCES payroll_runs(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    seq SMALLINT NOT NULL CHECK (seq > 0),
    component TEXT NOT NULL CHECK (component IN (
        'base_salary', 'absence_deduction', 'unpaid_leave_deduction', 'late_penalty', 'late_penalty_reversal',
        'overtime', 'off_day_premium', 'off_day_lunch', 'pay_item_addition', 'pay_item_deduction',
        'tax', 'advance_recovery')),
    kind TEXT NOT NULL CHECK (kind IN ('earning', 'deduction', 'tax')),
    quantity NUMERIC(10,4) NOT NULL DEFAULT 1,
    unit TEXT NOT NULL DEFAULT 'month' CHECK (unit IN ('month', 'day', 'minute', 'hour', 'item')),
    rate_bdt NUMERIC(14,4) NOT NULL DEFAULT 0,
    multiplier NUMERIC(6,4) NOT NULL DEFAULT 1,
    amount_bdt NUMERIC(14,2) NOT NULL CHECK (amount_bdt >= 0),
    description_en TEXT NOT NULL,
    description_bn TEXT NOT NULL DEFAULT '',
    source_table TEXT NOT NULL DEFAULT '' CHECK (source_table IN ('', 'pay_profiles', 'attendance_days', 'leave_requests',
        'late_streak_penalties', 'overtime_candidates', 'off_day_work_awards', 'pay_items')),
    source_ids BIGINT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (payroll_run_id, employee_id, seq),
    CONSTRAINT chk_prl_kind CHECK (
        (component IN ('base_salary', 'late_penalty_reversal', 'overtime', 'off_day_premium', 'off_day_lunch', 'pay_item_addition') AND kind = 'earning')
        OR (component IN ('absence_deduction', 'unpaid_leave_deduction', 'late_penalty', 'pay_item_deduction', 'advance_recovery') AND kind = 'deduction')
        OR (component = 'tax' AND kind = 'tax'))
);
CREATE INDEX idx_prl_run_emp ON payroll_run_lines (payroll_run_id, employee_id);
CREATE TRIGGER trg_payroll_run_lines_no_delete BEFORE DELETE ON payroll_run_lines
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_payroll_run_lines_no_update BEFORE UPDATE ON payroll_run_lines
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

ALTER TABLE payslips
    ADD COLUMN IF NOT EXISTS payout_held BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS lines_sha256 TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS document_language TEXT NOT NULL DEFAULT 'bilingual';
ALTER TABLE payslips DROP CONSTRAINT IF EXISTS chk_payslips_language;
ALTER TABLE payslips ADD CONSTRAINT chk_payslips_language
    CHECK (document_language IN ('en', 'bn', 'bilingual')) NOT VALID;
ALTER TABLE payslips VALIDATE CONSTRAINT chk_payslips_language;

CREATE TABLE payroll_payout_holds (
    id SERIAL PRIMARY KEY,
    payroll_run_id INTEGER NOT NULL REFERENCES payroll_runs(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    red_flag_ids INTEGER[] NOT NULL DEFAULT '{}',
    held_net_bdt NUMERIC(14,2) NOT NULL CHECK (held_net_bdt >= 0),
    statutory_deadline DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'released', 'paid')),
    released_by INTEGER REFERENCES users(id),
    released_at TIMESTAMPTZ,
    release_note TEXT NOT NULL DEFAULT '',
    disbursement_journal_entry_id INTEGER REFERENCES journal_entries(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (payroll_run_id, employee_id),
    CONSTRAINT chk_pph_release CHECK (status = 'held' OR (released_by IS NOT NULL AND released_at IS NOT NULL)),
    CONSTRAINT chk_pph_paid_journal CHECK (status <> 'paid' OR disbursement_journal_entry_id IS NOT NULL)
);
CREATE INDEX idx_pph_open ON payroll_payout_holds (statutory_deadline) WHERE status = 'held';
CREATE TRIGGER trg_payroll_payout_holds_no_delete BEFORE DELETE ON payroll_payout_holds
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
