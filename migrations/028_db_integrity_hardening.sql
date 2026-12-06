-- 028_db_integrity_hardening.sql
-- Audit E-06, E-07, E-08, E-36, E-37: DB-level "void, never delete", dual-control without NULL bypass,
-- money/FX/currency CHECKs and closed-period line guard.
-- Every constraint is added NOT VALID first (enforced for new/changed rows) and VALIDATEd only when the
-- existing data already satisfies it, so this migration can never fail on production data.

CREATE OR REPLACE FUNCTION pg_temp.sz_add_check(p_table TEXT, p_name TEXT, p_expr TEXT)
RETURNS VOID AS $fn$
BEGIN
    IF to_regclass(format('public.%I', p_table)) IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = p_name AND conrelid = to_regclass(format('public.%I', p_table))
    ) THEN
        RETURN;
    END IF;
    BEGIN
        EXECUTE format('ALTER TABLE public.%I ADD CONSTRAINT %I CHECK (%s) NOT VALID', p_table, p_name, p_expr);
    EXCEPTION WHEN undefined_column OR undefined_object THEN
        RAISE NOTICE 'skip constraint % on %: column missing', p_name, p_table;
        RETURN;
    END;
    BEGIN
        EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', p_table, p_name);
    EXCEPTION WHEN check_violation THEN
        RAISE WARNING 'constraint % on % left NOT VALID: existing rows violate it; clean data then VALIDATE CONSTRAINT', p_name, p_table;
    END;
END;
$fn$ LANGUAGE plpgsql;

-- 1. Void, never delete: block DELETE and TRUNCATE on financial / payroll / approval history (E-06)
CREATE OR REPLACE FUNCTION forbid_financial_row_delete()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Financial/Payroll history table % does not allow DELETE; void the record instead', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION forbid_financial_truncate()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Financial/Payroll history table % cannot be truncated', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'invoices', 'invoice_lines', 'payments', 'credit_notes', 'pay_items', 'payroll_runs',
        'expenses', 'purchase_orders', 'approvals', 'pay_profiles', 'contract_versions', 'commissions'
    ] LOOP
        IF to_regclass(format('public.%I', t)) IS NOT NULL THEN
            EXECUTE format('DROP TRIGGER IF EXISTS trg_%s_no_delete ON public.%I', t, t);
            EXECUTE format(
                'CREATE TRIGGER trg_%s_no_delete BEFORE DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete()',
                t, t
            );
        END IF;
    END LOOP;

    FOREACH t IN ARRAY ARRAY[
        'journal_entries', 'journal_lines', 'payslips', 'invoices', 'invoice_lines', 'payments', 'credit_notes',
        'pay_items', 'payroll_runs', 'expenses', 'purchase_orders', 'approvals', 'pay_profiles',
        'contract_versions', 'commissions', 'schema_migrations'
    ] LOOP
        IF to_regclass(format('public.%I', t)) IS NOT NULL THEN
            EXECUTE format('DROP TRIGGER IF EXISTS trg_%s_no_truncate ON public.%I', t, t);
            EXECUTE format(
                'CREATE TRIGGER trg_%s_no_truncate BEFORE TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION forbid_financial_truncate()',
                t, t
            );
        END IF;
    END LOOP;
END $$;

-- 2. Freeze monetary identity of issued invoices and posted payments (E-06)
CREATE OR REPLACE FUNCTION forbid_issued_invoice_money_change()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.status <> 'draft' AND (
        NEW.total_amount IS DISTINCT FROM OLD.total_amount
        OR NEW.subtotal IS DISTINCT FROM OLD.subtotal
        OR NEW.currency IS DISTINCT FROM OLD.currency
        OR NEW.client_id IS DISTINCT FROM OLD.client_id
        OR NEW.invoice_number IS DISTINCT FROM OLD.invoice_number
        OR NEW.fx_rate_to_bdt IS DISTINCT FROM OLD.fx_rate_to_bdt
        OR NEW.total_bdt_invoice_date IS DISTINCT FROM OLD.total_bdt_invoice_date
    ) THEN
        RAISE EXCEPTION 'Issued invoice % is immutable (money fields locked once status <> draft); void and re-issue instead', OLD.invoice_number;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_invoices_issued_immutable ON invoices;
CREATE TRIGGER trg_invoices_issued_immutable
    BEFORE UPDATE ON invoices
    FOR EACH ROW EXECUTE FUNCTION forbid_issued_invoice_money_change();

CREATE OR REPLACE FUNCTION forbid_posted_payment_money_change()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.status = 'posted' AND (
        NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
        OR NEW.currency_received IS DISTINCT FROM OLD.currency_received
        OR NEW.amount_received_fx IS DISTINCT FROM OLD.amount_received_fx
        OR NEW.actual_bdt_received IS DISTINCT FROM OLD.actual_bdt_received
        OR NEW.gateway_fee_bdt IS DISTINCT FROM OLD.gateway_fee_bdt
        OR NEW.fx_gain_loss_bdt IS DISTINCT FROM OLD.fx_gain_loss_bdt
    ) THEN
        RAISE EXCEPTION 'Posted payment % is immutable (money fields locked); void it instead', OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_payments_posted_immutable ON payments;
CREATE TRIGGER trg_payments_posted_immutable
    BEFORE UPDATE ON payments
    FOR EACH ROW EXECUTE FUNCTION forbid_posted_payment_money_change();

-- 3. Salary / commission / contract history must not vanish with their parent row (E-06)
DO $$
DECLARE
    rec RECORD;
BEGIN
    FOR rec IN
        SELECT c.conname, c.conrelid::regclass AS tbl, pg_get_constraintdef(c.oid) AS defn
        FROM pg_constraint c
        WHERE c.contype = 'f'
          AND c.connamespace = 'public'::regnamespace
          AND c.conrelid::regclass::text IN ('pay_profiles', 'commission_rules', 'contract_versions', 'commissions', 'credit_notes')
          AND pg_get_constraintdef(c.oid) LIKE '%ON DELETE CASCADE%'
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', rec.tbl, rec.conname);
        EXECUTE format(
            'ALTER TABLE %s ADD CONSTRAINT %I %s',
            rec.tbl, rec.conname, replace(rec.defn, 'ON DELETE CASCADE', 'ON DELETE RESTRICT')
        );
    END LOOP;
END $$;

-- 4. Journal lines cannot be appended to an entry that falls inside a closed fiscal period (E-37)
CREATE OR REPLACE FUNCTION forbid_closed_period_journal_line_insert() RETURNS trigger AS $$
DECLARE
    closed_key TEXT;
    je_date DATE;
BEGIN
    SELECT entry_date INTO je_date FROM journal_entries WHERE id = NEW.journal_entry_id;
    IF je_date IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT period_key INTO closed_key
    FROM accounting_periods
    WHERE status = 'closed' AND je_date BETWEEN start_date AND end_date
    LIMIT 1;
    IF closed_key IS NOT NULL THEN
        RAISE EXCEPTION 'Fiscal period % is closed; cannot add journal lines to an entry dated %', closed_key, je_date;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_journal_lines_closed_period ON journal_lines;
CREATE TRIGGER trg_journal_lines_closed_period
    BEFORE INSERT ON journal_lines
    FOR EACH ROW EXECUTE FUNCTION forbid_closed_period_journal_line_insert();

-- 5. Dual control that a NULL creator cannot bypass (E-07)
CREATE OR REPLACE FUNCTION pg_temp.sz_replace_check(p_table TEXT, p_old TEXT, p_new TEXT, p_expr TEXT)
RETURNS VOID AS $fn$
BEGIN
    PERFORM pg_temp.sz_add_check(p_table, p_new, p_expr);
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = p_new AND conrelid = to_regclass(format('public.%I', p_table))
    ) THEN
        EXECUTE format('ALTER TABLE public.%I DROP CONSTRAINT IF EXISTS %I', p_table, p_old);
    END IF;
END;
$fn$ LANGUAGE plpgsql;

SELECT pg_temp.sz_replace_check('pay_profiles', 'chk_pay_profile_dual', 'chk_pay_profile_dual_v2',
    'approved_by IS NULL OR (created_by IS NOT NULL AND created_by <> approved_by)');
SELECT pg_temp.sz_replace_check('payroll_runs', 'chk_payroll_dual', 'chk_payroll_dual_v2',
    'approved_by IS NULL OR (created_by IS NOT NULL AND created_by <> approved_by)');
-- pay_items keeps the original chk_pay_item_dual (NULL creator allowed): system-created and orphaned items must stay
-- approvable (B-44); the approve endpoint already rejects creator == approver.
SELECT pg_temp.sz_add_check('expenses', 'chk_expenses_dual_control',
    'approver_id IS NULL OR (creator_id IS NOT NULL AND creator_id <> approver_id)');
SELECT pg_temp.sz_add_check('purchase_orders', 'chk_purchase_orders_dual_control',
    'approved_by IS NULL OR (created_by IS NOT NULL AND created_by <> approved_by)');

-- 6. Money, FX-rate and currency CHECKs (E-08). Invoice FX, payment amounts and expense amounts are already covered
-- (stricter) by 025's chk_invoices_fx_positive, chk_payments_amounts and chk_expenses_amount_positive.
SELECT pg_temp.sz_add_check('journal_lines', 'chk_journal_lines_currency', $$currency IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('journal_lines', 'chk_journal_lines_fx_rate', 'fx_rate > 0');
SELECT pg_temp.sz_add_check('invoices', 'chk_invoices_amounts_nonneg', 'subtotal >= 0 AND total_amount >= 0');
SELECT pg_temp.sz_add_check('invoices', 'chk_invoices_due_after_issue', 'due_date >= issue_date');
SELECT pg_temp.sz_add_check('payments', 'chk_payments_currency', $$currency_received IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('expenses', 'chk_expenses_fx_rate', 'fx_rate_to_bdt > 0');
SELECT pg_temp.sz_add_check('pay_profiles', 'chk_pay_profiles_currency', $$currency IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('packages', 'chk_packages_currency', $$currency IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('commissions', 'chk_commissions_currency', $$currency IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('pay_items', 'chk_pay_items_fx_rate', 'fx_rate_to_bdt > 0');
SELECT pg_temp.sz_add_check('credit_notes', 'chk_credit_notes_currency', $$currency IN ('USD', 'EUR', 'GBP', 'BDT')$$);
SELECT pg_temp.sz_add_check('credit_notes', 'chk_credit_notes_fx_rate', 'fx_rate_to_bdt > 0');
SELECT pg_temp.sz_add_check('purchase_orders', 'chk_purchase_orders_fx_rate', 'fx_rate_to_bdt > 0');
SELECT pg_temp.sz_add_check('payroll_runs', 'chk_payroll_runs_month_key', $$month_key ~ '^[0-9]{4}-[0-9]{2}$'$$);
SELECT pg_temp.sz_add_check('payslips', 'chk_payslips_month_key', $$month_key ~ '^[0-9]{4}-[0-9]{2}$'$$);

-- 7. CHECK constraints added NOT VALID by earlier migrations (022, 025, 027, ...) were never validated (E-36).
-- Validate each one that the existing data already satisfies; leave the rest NOT VALID with a warning.
DO $$
DECLARE
    c RECORD;
BEGIN
    FOR c IN
        SELECT conrelid::regclass::text AS table_name, conname
        FROM pg_constraint
        WHERE contype = 'c' AND NOT convalidated AND connamespace = 'public'::regnamespace
    LOOP
        BEGIN
            EXECUTE format('ALTER TABLE %s VALIDATE CONSTRAINT %I', c.table_name, c.conname);
        EXCEPTION WHEN check_violation THEN
            RAISE WARNING 'constraint % on % left NOT VALID: existing rows violate it', c.conname, c.table_name;
        END;
    END LOOP;
END $$;
