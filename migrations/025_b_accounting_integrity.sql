-- 025_b_accounting_integrity.sql
-- Remediation area B (accounting / payroll / enterprise): integrity constraints, immutability guards,
-- gapless document counters, payroll run reversal, credit-note VAT + dual control, idempotency hardening.
-- Idempotent and defensive: tightening constraints are added NOT VALID and validated only when existing data is clean.

CREATE EXTENSION IF NOT EXISTS btree_gist;

-- ---------------------------------------------------------------------------
-- 1. Gapless transactional document counters (B-28)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS document_counters (
    counter_key TEXT PRIMARY KEY,
    last_value BIGINT NOT NULL DEFAULT 0
);

INSERT INTO document_counters (counter_key, last_value)
SELECT 'invoice', CASE WHEN is_called THEN last_value ELSE 0 END FROM invoice_number_seq
ON CONFLICT (counter_key) DO NOTHING;

INSERT INTO document_counters (counter_key, last_value) VALUES ('journal_entry', 0), ('credit_note', 0), ('purchase_order', 0)
ON CONFLICT (counter_key) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 2. Helper: add a CHECK as NOT VALID, then validate only if existing rows comply
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION pg_temp.sz_add_check(p_table TEXT, p_name TEXT, p_expr TEXT) RETURNS VOID AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = p_name AND conrelid = p_table::regclass) THEN
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I CHECK (%s) NOT VALID', p_table, p_name, p_expr);
    END IF;
    BEGIN
        EXECUTE format('ALTER TABLE %s VALIDATE CONSTRAINT %I', p_table, p_name);
    EXCEPTION WHEN check_violation THEN
        RAISE NOTICE 'Constraint % on % left NOT VALID: existing rows violate it', p_name, p_table;
    END;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- 3. Money CHECK constraints (B-30)
-- ---------------------------------------------------------------------------
SELECT pg_temp.sz_add_check('invoices', 'chk_invoices_amounts_nonneg', 'total_amount >= 0 AND subtotal >= 0 AND total_bdt_invoice_date >= 0');
SELECT pg_temp.sz_add_check('invoices', 'chk_invoices_fx_positive', 'fx_rate_to_bdt > 0');
SELECT pg_temp.sz_add_check('invoices', 'chk_invoices_vat_percent_range', 'vat_percent >= 0 AND vat_percent <= 100');
SELECT pg_temp.sz_add_check('payments', 'chk_payments_amounts', 'amount_received_fx > 0 AND actual_bdt_received > 0 AND gateway_fee_bdt >= 0');
SELECT pg_temp.sz_add_check('expenses', 'chk_expenses_amount_positive', 'amount > 0 AND amount_bdt > 0');
SELECT pg_temp.sz_add_check('pay_items', 'chk_pay_items_amount_positive', 'amount > 0 AND amount_bdt > 0');
SELECT pg_temp.sz_add_check('pay_profiles', 'chk_pay_profiles_amounts', 'base_amount >= 0 AND per_project_rate >= 0');
SELECT pg_temp.sz_add_check('pay_profiles', 'chk_pay_profiles_currency', $c$currency IN ('USD', 'EUR', 'GBP', 'BDT')$c$);
SELECT pg_temp.sz_add_check('hardware_assets', 'chk_hardware_cost_nonneg', 'purchase_cost_bdt >= 0');
SELECT pg_temp.sz_add_check('asset_maintenance', 'chk_asset_maintenance_cost_nonneg', 'cost_bdt >= 0');
SELECT pg_temp.sz_add_check('contract_versions', 'chk_contract_versions_fee_nonneg', 'monthly_fee >= 0');
SELECT pg_temp.sz_add_check('purchase_orders', 'chk_po_dual_control', 'created_by IS NULL OR approved_by IS NULL OR created_by <> approved_by');

-- ---------------------------------------------------------------------------
-- 4. pay_profiles may be rejected (B-20)
-- ---------------------------------------------------------------------------
ALTER TABLE pay_profiles DROP CONSTRAINT IF EXISTS pay_profiles_status_check;
ALTER TABLE pay_profiles ADD CONSTRAINT pay_profiles_status_check
    CHECK (status IN ('pending', 'active', 'superseded', 'rejected'));

-- ---------------------------------------------------------------------------
-- 5. commissions may be cancelled when an invoice is voided (B-02)
-- ---------------------------------------------------------------------------
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_status_check;
ALTER TABLE commissions ADD CONSTRAINT commissions_status_check
    CHECK (status IN ('pending', 'earned', 'paid', 'cancelled'));

-- ---------------------------------------------------------------------------
-- 6. Payroll run void / reversal and half-built-run guard (B-01, B-16)
-- ---------------------------------------------------------------------------
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS payroll_runs_status_check;
ALTER TABLE payroll_runs ADD CONSTRAINT payroll_runs_status_check
    CHECK (status IN ('draft', 'finalized', 'paid', 'voided'));
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS voided_by INTEGER REFERENCES users(id);
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ;
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS void_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS disbursement_journal_entry_id INTEGER REFERENCES journal_entries(id);
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS disbursed_by INTEGER REFERENCES users(id);
ALTER TABLE payroll_runs ADD COLUMN IF NOT EXISTS disbursed_at TIMESTAMPTZ;

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS payroll_runs_month_key_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_payroll_runs_month_active ON payroll_runs (month_key) WHERE status <> 'voided';

SELECT pg_temp.sz_add_check('payroll_runs', 'chk_payroll_run_has_journal', $c$status IN ('draft', 'voided') OR journal_entry_id IS NOT NULL OR total_bdt = 0$c$);

-- ---------------------------------------------------------------------------
-- 7. Journal integrity: single reversal per entry (B-02), per-currency balance (B-08), closed-period race (B-32)
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'uq_journal_entries_reversed_entry') THEN
        IF EXISTS (
            SELECT 1 FROM journal_entries WHERE reversed_entry_id IS NOT NULL
            GROUP BY reversed_entry_id HAVING COUNT(*) > 1
        ) THEN
            RAISE NOTICE 'uq_journal_entries_reversed_entry skipped: duplicate reversals already exist';
        ELSE
            CREATE UNIQUE INDEX uq_journal_entries_reversed_entry ON journal_entries (reversed_entry_id) WHERE reversed_entry_id IS NOT NULL;
        END IF;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION check_journal_entry_balanced()
RETURNS TRIGGER AS $$
DECLARE
    je_id INTEGER;
    dr_sum NUMERIC(14,2);
    cr_sum NUMERIC(14,2);
    line_cnt INTEGER;
    ccy_cnt INTEGER;
    fx_net NUMERIC(18,4);
BEGIN
    je_id := COALESCE(NEW.journal_entry_id, OLD.journal_entry_id);
    IF je_id IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT COALESCE(SUM(debit_bdt), 0), COALESCE(SUM(credit_bdt), 0), COUNT(*), COUNT(DISTINCT currency),
           COALESCE(SUM(CASE WHEN debit_bdt > 0 THEN amount_fx ELSE -amount_fx END), 0)
    INTO dr_sum, cr_sum, line_cnt, ccy_cnt, fx_net
    FROM journal_lines
    WHERE journal_entry_id = je_id;
    IF line_cnt > 0 AND dr_sum <> cr_sum THEN
        RAISE EXCEPTION 'Journal entry % is unbalanced at commit: debit_bdt=% credit_bdt=%', je_id, dr_sum, cr_sum;
    END IF;
    IF line_cnt > 0 AND ccy_cnt = 1 AND ABS(fx_net) > 0.02 THEN
        RAISE EXCEPTION 'Journal entry % is unbalanced in transaction currency: net amount_fx=%', je_id, fx_net;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION forbid_closed_period_journal_insert() RETURNS trigger AS $$
DECLARE
    closed_key TEXT;
BEGIN
    PERFORM 1 FROM accounting_periods
    WHERE NEW.entry_date BETWEEN start_date AND end_date
    FOR SHARE;
    SELECT period_key INTO closed_key
    FROM accounting_periods
    WHERE status = 'closed'
      AND NEW.entry_date BETWEEN start_date AND end_date
    LIMIT 1;
    IF closed_key IS NOT NULL THEN
        RAISE EXCEPTION 'Fiscal period % is closed; cannot post journal entry for date %', closed_key, NEW.entry_date;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION forbid_closed_period_journal_line_insert() RETURNS trigger AS $$
DECLARE
    closed_key TEXT;
    je_date DATE;
BEGIN
    SELECT entry_date INTO je_date FROM journal_entries WHERE id = NEW.journal_entry_id;
    SELECT period_key INTO closed_key
    FROM accounting_periods
    WHERE status = 'closed' AND je_date BETWEEN start_date AND end_date
    LIMIT 1;
    IF closed_key IS NOT NULL THEN
        RAISE EXCEPTION 'Fiscal period % is closed; cannot add journal lines for date %', closed_key, je_date;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_journal_lines_closed_period ON journal_lines;
CREATE TRIGGER trg_journal_lines_closed_period
    BEFORE INSERT ON journal_lines
    FOR EACH ROW
    EXECUTE FUNCTION forbid_closed_period_journal_line_insert();

CREATE OR REPLACE FUNCTION forbid_history_truncate() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Financial history table % is immutable and cannot be truncated', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_journal_lines_no_truncate ON journal_lines;
CREATE TRIGGER trg_journal_lines_no_truncate BEFORE TRUNCATE ON journal_lines
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_history_truncate();
DROP TRIGGER IF EXISTS trg_journal_entries_no_truncate ON journal_entries;
CREATE TRIGGER trg_journal_entries_no_truncate BEFORE TRUNCATE ON journal_entries
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_history_truncate();
DROP TRIGGER IF EXISTS trg_payslips_no_truncate ON payslips;
CREATE TRIGGER trg_payslips_no_truncate BEFORE TRUNCATE ON payslips
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_history_truncate();

-- ---------------------------------------------------------------------------
-- 8. Fiscal periods: no overlap, reopen audit columns, valid date order (B-14)
-- ---------------------------------------------------------------------------
ALTER TABLE accounting_periods ADD COLUMN IF NOT EXISTS reopen_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE accounting_periods ADD COLUMN IF NOT EXISTS reopened_by INTEGER REFERENCES users(id);
ALTER TABLE accounting_periods ADD COLUMN IF NOT EXISTS reopened_at TIMESTAMPTZ;

DO $$
BEGIN
    BEGIN
        ALTER TABLE accounting_periods VALIDATE CONSTRAINT chk_accounting_periods_date_order;
    EXCEPTION WHEN check_violation THEN
        RAISE NOTICE 'chk_accounting_periods_date_order left NOT VALID';
    END;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'excl_accounting_periods_no_overlap') THEN
        IF EXISTS (SELECT 1 FROM accounting_periods WHERE start_date > end_date) THEN
            RAISE NOTICE 'excl_accounting_periods_no_overlap skipped: accounting_periods rows with start_date > end_date exist';
        ELSE
            BEGIN
                ALTER TABLE accounting_periods
                    ADD CONSTRAINT excl_accounting_periods_no_overlap
                    EXCLUDE USING gist (daterange(start_date, end_date, '[]') WITH &&);
            EXCEPTION WHEN exclusion_violation OR data_exception THEN
                RAISE NOTICE 'excl_accounting_periods_no_overlap skipped: overlapping or invalid periods already exist';
            END;
        END IF;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 9. FX rates are append-only (B-03)
-- ---------------------------------------------------------------------------
ALTER TABLE fx_rates ADD COLUMN IF NOT EXISTS previous_rate_to_bdt NUMERIC(14,4);
ALTER TABLE fx_rates ADD COLUMN IF NOT EXISTS corrected_by INTEGER REFERENCES users(id);
ALTER TABLE fx_rates ADD COLUMN IF NOT EXISTS corrected_at TIMESTAMPTZ;

CREATE OR REPLACE FUNCTION forbid_fx_rate_mutation() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE'
       AND COALESCE(current_setting('sz.fx_correction', true), '') = '1'
       AND NEW.currency = OLD.currency AND NEW.effective_date = OLD.effective_date THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'fx_rates history is immutable; insert a new dated rate instead';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_fx_rates_immutable ON fx_rates;
CREATE TRIGGER trg_fx_rates_immutable
    BEFORE UPDATE OR DELETE ON fx_rates
    FOR EACH ROW EXECUTE FUNCTION forbid_fx_rate_mutation();

-- ---------------------------------------------------------------------------
-- 10. Credit notes: VAT split, dual control, refund reference (B-04, B-12)
-- ---------------------------------------------------------------------------
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS vat_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00;
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS vat_fx NUMERIC(14,2) NOT NULL DEFAULT 0.00;
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS approved_by INTEGER REFERENCES users(id);
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS refund_reference TEXT NOT NULL DEFAULT '';
SELECT pg_temp.sz_add_check('credit_notes', 'chk_credit_notes_dual_control', 'approved_by IS NULL OR created_by IS NULL OR created_by <> approved_by');
SELECT pg_temp.sz_add_check('credit_notes', 'chk_credit_notes_vat_nonneg', 'vat_bdt >= 0 AND vat_fx >= 0');

-- ---------------------------------------------------------------------------
-- 11. Invoice quantity precision (B-10)
-- ---------------------------------------------------------------------------
ALTER TABLE invoice_lines ALTER COLUMN qty TYPE NUMERIC(12,4);

-- ---------------------------------------------------------------------------
-- 12. Payments: unique posted reference per invoice (B-07), reconciliation audit (B-34)
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'uq_payments_invoice_reference_posted') THEN
        IF EXISTS (
            SELECT 1 FROM payments WHERE reference_code <> '' AND status = 'posted'
            GROUP BY invoice_id, reference_code HAVING COUNT(*) > 1
        ) THEN
            RAISE NOTICE 'uq_payments_invoice_reference_posted skipped: duplicate references already exist';
        ELSE
            CREATE UNIQUE INDEX uq_payments_invoice_reference_posted
                ON payments (invoice_id, reference_code) WHERE reference_code <> '' AND status = 'posted';
        END IF;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 13. Idempotency keys: request hash + retention index (B-07)
-- ---------------------------------------------------------------------------
ALTER TABLE api_idempotency_keys ADD COLUMN IF NOT EXISTS request_hash TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_api_idempotency_created ON api_idempotency_keys (created_at);

-- ---------------------------------------------------------------------------
-- 14. Sub-ledger immutability: no DELETE, no money edits after posting (B-31)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION forbid_subledger_delete() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Financial record in % cannot be deleted; void it instead', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION forbid_posted_money_edit() RETURNS trigger AS $$
BEGIN
    IF TG_TABLE_NAME = 'invoices' THEN
        IF OLD.journal_entry_id IS NOT NULL AND (
            NEW.client_id IS DISTINCT FROM OLD.client_id OR NEW.currency IS DISTINCT FROM OLD.currency OR
            NEW.subtotal IS DISTINCT FROM OLD.subtotal OR NEW.total_amount IS DISTINCT FROM OLD.total_amount OR
            NEW.fx_rate_to_bdt IS DISTINCT FROM OLD.fx_rate_to_bdt OR
            NEW.total_bdt_invoice_date IS DISTINCT FROM OLD.total_bdt_invoice_date OR
            NEW.vat_bdt IS DISTINCT FROM OLD.vat_bdt OR NEW.vat_mode IS DISTINCT FROM OLD.vat_mode OR
            NEW.vat_percent IS DISTINCT FROM OLD.vat_percent OR NEW.issue_date IS DISTINCT FROM OLD.issue_date OR
            NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id
        ) THEN
            RAISE EXCEPTION 'Posted invoice % money fields are immutable; void and re-issue instead', OLD.invoice_number;
        END IF;
    ELSIF TG_TABLE_NAME = 'payments' THEN
        IF NEW.invoice_id IS DISTINCT FROM OLD.invoice_id OR NEW.amount_received_fx IS DISTINCT FROM OLD.amount_received_fx OR
           NEW.actual_bdt_received IS DISTINCT FROM OLD.actual_bdt_received OR
           NEW.gateway_fee_bdt IS DISTINCT FROM OLD.gateway_fee_bdt OR
           NEW.fx_gain_loss_bdt IS DISTINCT FROM OLD.fx_gain_loss_bdt OR
           NEW.currency_received IS DISTINCT FROM OLD.currency_received OR NEW.channel IS DISTINCT FROM OLD.channel OR
           NEW.payment_date IS DISTINCT FROM OLD.payment_date OR NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id OR
           NEW.reference_code IS DISTINCT FROM OLD.reference_code THEN
            RAISE EXCEPTION 'Posted payment % money fields are immutable', OLD.id;
        END IF;
    ELSIF TG_TABLE_NAME = 'credit_notes' THEN
        IF NEW.invoice_id IS DISTINCT FROM OLD.invoice_id OR NEW.amount_fx IS DISTINCT FROM OLD.amount_fx OR
           NEW.amount_bdt IS DISTINCT FROM OLD.amount_bdt OR NEW.vat_bdt IS DISTINCT FROM OLD.vat_bdt OR
           NEW.fx_rate_to_bdt IS DISTINCT FROM OLD.fx_rate_to_bdt OR NEW.refund_channel IS DISTINCT FROM OLD.refund_channel OR
           NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id THEN
            RAISE EXCEPTION 'Credit note % is immutable', OLD.credit_note_number;
        END IF;
    ELSIF TG_TABLE_NAME = 'expenses' THEN
        IF OLD.journal_entry_id IS NOT NULL AND (
            NEW.amount IS DISTINCT FROM OLD.amount OR NEW.amount_bdt IS DISTINCT FROM OLD.amount_bdt OR
            NEW.currency IS DISTINCT FROM OLD.currency OR NEW.fx_rate_to_bdt IS DISTINCT FROM OLD.fx_rate_to_bdt OR
            NEW.journal_entry_id IS DISTINCT FROM OLD.journal_entry_id
        ) THEN
            RAISE EXCEPTION 'Posted expense % money fields are immutable', OLD.id;
        END IF;
    ELSIF TG_TABLE_NAME = 'purchase_orders' THEN
        IF OLD.status IN ('billed', 'paid') AND (
            NEW.amount IS DISTINCT FROM OLD.amount OR NEW.amount_bdt IS DISTINCT FROM OLD.amount_bdt OR
            NEW.currency IS DISTINCT FROM OLD.currency OR NEW.fx_rate_to_bdt IS DISTINCT FROM OLD.fx_rate_to_bdt OR
            NEW.vendor_id IS DISTINCT FROM OLD.vendor_id
        ) THEN
            RAISE EXCEPTION 'Billed purchase order % money fields are immutable', OLD.po_number;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['invoices', 'payments', 'credit_notes', 'expenses', 'purchase_orders'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_%s_no_delete ON %I', t, t);
        EXECUTE format('CREATE TRIGGER trg_%s_no_delete BEFORE DELETE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_subledger_delete()', t, t);
        EXECUTE format('DROP TRIGGER IF EXISTS trg_%s_money_immutable ON %I', t, t);
        EXECUTE format('CREATE TRIGGER trg_%s_money_immutable BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION forbid_posted_money_edit()', t, t);
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 14b. Expense / vendor bill workflow columns (B-13, B-22)
-- ---------------------------------------------------------------------------
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS paid_by INTEGER REFERENCES users(id);
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS payment_account_id INTEGER REFERENCES accounts(id);

ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS ait_tds_journal_entry_id INTEGER REFERENCES journal_entries(id);
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS payment_journal_entry_id INTEGER REFERENCES journal_entries(id);
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_by INTEGER REFERENCES users(id);
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS void_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS voided_by INTEGER REFERENCES users(id);

-- ---------------------------------------------------------------------------
-- 15. Capacity: a single active assignment per deliverable (B-41)
-- ---------------------------------------------------------------------------
UPDATE assignments a SET status = 'reassigned'
WHERE a.status = 'active'
  AND EXISTS (
      SELECT 1 FROM assignments b
      WHERE b.deliverable_id = a.deliverable_id AND b.status = 'active' AND b.id > a.id
  );
CREATE UNIQUE INDEX IF NOT EXISTS uq_assignments_one_active_per_deliverable ON assignments (deliverable_id) WHERE status = 'active';

-- ---------------------------------------------------------------------------
-- 16. Approvals: one pending request per entity/action (B-43)
-- ---------------------------------------------------------------------------
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS applied_by INTEGER REFERENCES users(id);
WITH superseded AS (
    UPDATE approvals a SET status = 'rejected', decision_note = 'Superseded duplicate pending request (migration 025)',
           decided_at = (NOW() AT TIME ZONE 'UTC')
    WHERE a.status = 'pending' AND a.entity_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM approvals b
          WHERE b.status = 'pending' AND b.entity_type = a.entity_type AND b.entity_id = a.entity_id
            AND b.action_type = a.action_type AND b.id > a.id
      )
    RETURNING a.id, a.entity_type, a.entity_id, a.action_type, a.creator_id
), audited AS (
    INSERT INTO audit_log (actor_id, actor_email, action, entity_type, entity_id, old_data, new_data, source)
    SELECT NULL, 'system', 'approval_superseded_by_migration', 'approval', s.id::text,
           jsonb_build_object('status', 'pending', 'entity_type', s.entity_type, 'entity_id', s.entity_id, 'action_type', s.action_type),
           jsonb_build_object('status', 'rejected', 'migration', '025'), 'migration'
    FROM superseded s
    RETURNING 1
)
INSERT INTO notifications (user_id, title, body, link, severity)
SELECT s.creator_id, 'Approval request superseded',
       'Your pending ' || s.action_type || ' request #' || s.id || ' was closed by a schema migration because a newer identical request exists.',
       '/admin', 'warn'
FROM superseded s;
CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending_entity_action
    ON approvals (entity_type, entity_id, action_type) WHERE status = 'pending' AND entity_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 17. Attendance: payroll lock bookkeeping (B-24), shift swap end date (B-42), contract credit trail (B-21)
-- ---------------------------------------------------------------------------
ALTER TABLE attendance_days ADD COLUMN IF NOT EXISTS locked_payroll_run_id INTEGER REFERENCES payroll_runs(id);
ALTER TABLE shift_swap_requests ADD COLUMN IF NOT EXISTS swap_end_date DATE;
ALTER TABLE shift_assignments ADD COLUMN IF NOT EXISTS effective_to DATE;
