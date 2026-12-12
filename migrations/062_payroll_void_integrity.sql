-- 062_payroll_void_integrity.sql
-- Audit remediation (H1, N1): voiding a payroll run must release its late-streak penalties and cancel its payout holds.
--   * sz_late_penalty_transition: three extra transitions, only inside a payroll void (sz.payroll_void = '1').
--   * payroll_payout_holds: new terminal status 'voided', so a hold of a voided run can be neither released nor paid.
-- The backfill repairs rows left behind by voids executed before this migration. Idempotent.

CREATE OR REPLACE FUNCTION sz_late_penalty_transition() RETURNS trigger AS $$
DECLARE
    allow_void BOOLEAN := COALESCE(current_setting('sz.payroll_void', true), '') = '1';
BEGIN
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'accrued' AND NEW.status IN ('voided', 'locked'))
        OR (OLD.status = 'locked' AND NEW.status = 'reversal_pending')
        OR (OLD.status = 'reversal_pending' AND NEW.status = 'reversed')
        OR (allow_void AND (
            (OLD.status = 'locked' AND NEW.status = 'accrued')
            OR (OLD.status = 'reversed' AND NEW.status = 'reversal_pending')
            OR (OLD.status = 'reversal_pending' AND NEW.status = 'voided')
        ))
    ) THEN
        RAISE EXCEPTION 'Illegal late penalty transition % -> %', OLD.status, NEW.status;
    END IF;
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

ALTER TABLE payroll_payout_holds DROP CONSTRAINT IF EXISTS payroll_payout_holds_status_check;
ALTER TABLE payroll_payout_holds ADD CONSTRAINT payroll_payout_holds_status_check
    CHECK (status IN ('held', 'released', 'paid', 'voided'));
ALTER TABLE payroll_payout_holds DROP CONSTRAINT IF EXISTS chk_pph_release;
ALTER TABLE payroll_payout_holds ADD CONSTRAINT chk_pph_release
    CHECK (status IN ('held', 'voided') OR (released_by IS NOT NULL AND released_at IS NOT NULL));

-- Backfill, transaction-scoped flag (migrate.py runs each file in one transaction).
SELECT set_config('sz.payroll_void', '1', true);

-- A refund posted by a run that was later voided is owed again.
UPDATE late_streak_penalties p SET status = 'reversal_pending', reversed_in_run_id = NULL
FROM payroll_runs r WHERE r.id = p.reversed_in_run_id AND r.status = 'voided' AND p.status = 'reversed';
-- A deduction taken only by a voided run was never taken: charge it again, or drop it when it was already excused.
UPDATE late_streak_penalties p SET status = 'accrued', payroll_run_id = NULL
FROM payroll_runs r WHERE r.id = p.payroll_run_id AND r.status = 'voided' AND p.status = 'locked';
UPDATE late_streak_penalties p SET status = 'voided'
FROM payroll_runs r WHERE r.id = p.payroll_run_id AND r.status = 'voided' AND p.status = 'reversal_pending';
UPDATE payroll_payout_holds h SET status = 'voided'
FROM payroll_runs r WHERE r.id = h.payroll_run_id AND r.status = 'voided' AND h.status IN ('held', 'released');

SELECT set_config('sz.payroll_void', '', true);
