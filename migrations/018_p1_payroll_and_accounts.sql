-- 018_p1_payroll_and_accounts.sql
-- Batch 4 (P1-4): Align pay_items accrual lifecycle & deduction recovery GL account

-- 1. Allow 'accrued' status on pay_items (items join payroll run as 'accrued' and become 'paid' only upon disbursement)
DO $$
DECLARE
    con RECORD;
BEGIN
    FOR con IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'pay_items'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE pay_items DROP CONSTRAINT %I', con.conname);
    END LOOP;
    ALTER TABLE pay_items
        ADD CONSTRAINT pay_items_status_check
        CHECK (status IN ('pending', 'approved', 'accrued', 'paid', 'voided'));
END $$;

-- 2. Ensure GL account 1300 exists for employee deduction / staff advance recovery
INSERT INTO accounts (code, name, account_type, is_system)
VALUES ('1300', 'Staff Advances & Deductions Recoverable', 'ASSET', TRUE)
ON CONFLICT (code) DO NOTHING;
