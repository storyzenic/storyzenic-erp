-- 036_b3_accounting_round3.sql
-- Round-3 remediation of area B: subscription term approval, expense source, FX/TDS approval
-- dedupe for null entity ids, and open-month attendance placeholders.
-- Idempotent. Existing rows stay payable / manual; new API inserts opt into the tighter rules.
-- The attendance status check is a superset of the previous list, so existing rows still validate.

-- ---------------------------------------------------------------------------
-- 1. Subscriptions created before this migration stay payable (R3-B-01).
--    The HTTP API inserts terms_approved = FALSE until a second person approves.
-- ---------------------------------------------------------------------------
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS terms_approved BOOLEAN;
UPDATE subscriptions SET terms_approved = TRUE WHERE terms_approved IS NULL;
ALTER TABLE subscriptions ALTER COLUMN terms_approved SET DEFAULT TRUE;
ALTER TABLE subscriptions ALTER COLUMN terms_approved SET NOT NULL;

-- ---------------------------------------------------------------------------
-- 2. Expense origin is server-set. Client category text can no longer opt a
--    row out of the rolling spend window (R3-B-02).
-- ---------------------------------------------------------------------------
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS source TEXT;
UPDATE expenses SET source = 'manual' WHERE source IS NULL OR btrim(source) = '';
ALTER TABLE expenses ALTER COLUMN source SET DEFAULT 'manual';
ALTER TABLE expenses ALTER COLUMN source SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_expenses_source') THEN
        ALTER TABLE expenses ADD CONSTRAINT chk_expenses_source
            CHECK (source IN ('manual', 'subscription_renewal')) NOT VALID;
    END IF;
END $$;
ALTER TABLE expenses VALIDATE CONSTRAINT chk_expenses_source;

-- ---------------------------------------------------------------------------
-- 3. Pending approvals with a null entity_id can still be deduped on a
--    caller-supplied fingerprint (FX rate date, TDS challan) (R3-B-04, R3-B-08).
-- ---------------------------------------------------------------------------
CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending_null_entity_fp
    ON approvals (entity_type, action_type, request_fingerprint)
    WHERE status = 'pending' AND entity_id IS NULL AND request_fingerprint IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 4. Open-month payroll can lock a placeholder day so a later punch cannot
--    appear as an unlocked absence (R3-B-09). Superset of the previous check.
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'attendance_days'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%remote_pending%'
    LOOP
        EXECUTE format('ALTER TABLE attendance_days DROP CONSTRAINT %I', cname);
    END LOOP;
    ALTER TABLE attendance_days
        ADD CONSTRAINT attendance_days_status_check
        CHECK (status IN (
            'present', 'late', 'half_day', 'absent', 'on_leave', 'holiday',
            'weekend', 'remote_pending', 'missing_out', 'payroll_hold'
        ));
END $$;
