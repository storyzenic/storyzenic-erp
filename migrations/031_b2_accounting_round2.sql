-- 031_b2_accounting_round2.sql
-- Round-2 remediation of area B (accounting / payroll / enterprise): approvals lifecycle, draft-invoice voiding,
-- privileged SQL functions for numbering and FX corrections, refund FX bookkeeping, TDS remittance register,
-- attendance-lock backfill, bootstrap FX cleanup and Dhaka business-date defaults.
-- Idempotent; safe on seeded databases and on production data (no constraint is added without a NOT VALID/superset form).

-- ---------------------------------------------------------------------------
-- 1. Approvals: cancelled/expired lifecycle and request fingerprints (R-B-04, R-B-36)
-- ---------------------------------------------------------------------------
ALTER TABLE approvals DROP CONSTRAINT IF EXISTS approvals_status_check;
ALTER TABLE approvals ADD CONSTRAINT approvals_status_check
    CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled', 'expired'));

ALTER TABLE approvals ADD COLUMN IF NOT EXISTS request_fingerprint TEXT;

UPDATE approvals SET status = 'expired', decision_note = 'Expired without a decision (migration 031)',
       decided_at = (NOW() AT TIME ZONE 'UTC'),
       payload_json = CASE WHEN jsonb_typeof(payload_json) = 'object'
                           THEN payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
                           ELSE payload_json END
WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < (NOW() AT TIME ZONE 'UTC');

DROP INDEX IF EXISTS uq_approvals_pending_entity_action;
CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending_entity_action_fp
    ON approvals (entity_type, entity_id, action_type, COALESCE(request_fingerprint, ''))
    WHERE status = 'pending' AND entity_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 2. Draft invoices can be voided: only issued (non-draft, non-voided) invoices need a journal entry (R-B-02)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION enforce_issued_invoice_has_je() RETURNS trigger AS $$
DECLARE
    cur_inv RECORD;
BEGIN
    SELECT invoice_number, status, journal_entry_id
    INTO cur_inv
    FROM invoices
    WHERE id = NEW.id;
    IF FOUND AND cur_inv.status NOT IN ('draft', 'voided') AND cur_inv.journal_entry_id IS NULL THEN
        RAISE EXCEPTION 'Issued invoice % (status=%) must have a posted journal_entry_id', cur_inv.invoice_number, cur_inv.status;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- 3. Privileged functions so the runtime role needs no UPDATE on document_counters / fx_rates (R-B-28)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION sz_next_document_number(p_key TEXT) RETURNS BIGINT AS $$
DECLARE
    v BIGINT;
BEGIN
    INSERT INTO document_counters (counter_key, last_value) VALUES (p_key, 1)
    ON CONFLICT (counter_key) DO UPDATE SET last_value = document_counters.last_value + 1
    RETURNING last_value INTO v;
    RETURN v;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp;

CREATE OR REPLACE FUNCTION sz_fx_correct_rate(p_currency TEXT, p_date DATE, p_rate NUMERIC, p_by INTEGER) RETURNS fx_rates AS $$
DECLARE
    r fx_rates;
BEGIN
    PERFORM set_config('sz.fx_correction', '1', true);
    UPDATE fx_rates
    SET previous_rate_to_bdt = rate_to_bdt, rate_to_bdt = p_rate, source = 'manual-corrected',
        corrected_by = p_by, corrected_at = (NOW() AT TIME ZONE 'UTC')
    WHERE currency = p_currency AND effective_date = p_date
    RETURNING * INTO r;
    PERFORM set_config('sz.fx_correction', '', true);
    RETURN r;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp;

-- ---------------------------------------------------------------------------
-- 4. Cash refunds booked at the actual BDT paid out (R-B-11)
-- ---------------------------------------------------------------------------
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS refund_actual_bdt NUMERIC(14,2);
ALTER TABLE credit_notes ADD COLUMN IF NOT EXISTS refund_fx_diff_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00;

-- ---------------------------------------------------------------------------
-- 5. TDS remittance register: unique challan/bank reference per remittance (R-B-15)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tds_remittances (
    id SERIAL PRIMARY KEY,
    reference TEXT NOT NULL,
    amount_bdt NUMERIC(14,2) NOT NULL CHECK (amount_bdt > 0),
    cash_account_code TEXT NOT NULL DEFAULT '1010',
    journal_entry_id INTEGER REFERENCES journal_entries(id),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tds_remittances_reference ON tds_remittances (lower(reference));
DROP TRIGGER IF EXISTS trg_tds_remittances_no_delete ON tds_remittances;
CREATE TRIGGER trg_tds_remittances_no_delete BEFORE DELETE ON tds_remittances
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
DROP TRIGGER IF EXISTS trg_tds_remittances_no_truncate ON tds_remittances;
CREATE TRIGGER trg_tds_remittances_no_truncate BEFORE TRUNCATE ON tds_remittances
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_financial_truncate();

-- ---------------------------------------------------------------------------
-- 6. Attendance days locked before migration 025 were never linked to their payroll run (R-B-09)
-- ---------------------------------------------------------------------------
UPDATE attendance_days ad
SET locked_payroll_run_id = pr.id
FROM payroll_runs pr
WHERE ad.locked_by_payroll = TRUE
  AND ad.locked_payroll_run_id IS NULL
  AND pr.status <> 'voided'
  AND pr.month_key ~ '^\d{4}-(0[1-9]|1[0-2])$'
  AND ad.work_date >= to_date(pr.month_key || '-01', 'YYYY-MM-DD')
  AND ad.work_date < (to_date(pr.month_key || '-01', 'YYYY-MM-DD') + INTERVAL '1 month')::date
  AND (SELECT COUNT(*) FROM payroll_runs p2 WHERE p2.month_key = pr.month_key AND p2.status <> 'voided') = 1;

-- ---------------------------------------------------------------------------
-- 7. Fabricated bootstrap FX rates must never stay in force next to operator rates (R-B-19)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fx_rate_review_flags (
    id SERIAL PRIMARY KEY,
    document_type TEXT NOT NULL,
    document_id INTEGER NOT NULL,
    currency TEXT NOT NULL,
    rate_to_bdt NUMERIC(14,4) NOT NULL,
    rate_date DATE NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (document_type, document_id)
);

INSERT INTO fx_rate_review_flags (document_type, document_id, currency, rate_to_bdt, rate_date, note)
SELECT 'invoice', i.id, i.currency, i.fx_rate_to_bdt, b.effective_date,
       'Invoice valued with a bootstrap (placeholder) FX rate; verify against the real rate'
FROM invoices i
JOIN fx_rates b ON b.currency = i.currency AND b.source = 'bootstrap' AND b.currency <> 'BDT'
WHERE i.fx_rate_to_bdt = b.rate_to_bdt
  AND i.issue_date >= b.effective_date
  AND i.currency <> 'BDT'
ON CONFLICT (document_type, document_id) DO NOTHING;

ALTER TABLE fx_rates DISABLE TRIGGER trg_fx_rates_immutable;
DELETE FROM fx_rates fr
WHERE fr.source = 'bootstrap'
  AND fr.currency <> 'BDT'
  AND EXISTS (
      SELECT 1 FROM fx_rates real_rate
      WHERE real_rate.currency = fr.currency AND real_rate.source <> 'bootstrap'
  );
ALTER TABLE fx_rates ENABLE TRIGGER trg_fx_rates_immutable;

-- ---------------------------------------------------------------------------
-- 8. Business dates are Asia/Dhaka, not the UTC session date (R-B-22)
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    col RECORD;
BEGIN
    FOR col IN
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
          AND c.data_type = 'date' AND c.column_default = 'CURRENT_DATE'
    LOOP
        EXECUTE format(
            'ALTER TABLE public.%I ALTER COLUMN %I SET DEFAULT ((NOW() AT TIME ZONE ''Asia/Dhaka'')::date)',
            col.table_name, col.column_name
        );
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 9. Trial balance / ledger scans can use an index-only path (R-B-35)
-- ---------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_journal_lines_account_amounts
    ON journal_lines (account_id) INCLUDE (journal_entry_id, debit_bdt, credit_bdt);

-- ---------------------------------------------------------------------------
-- 10. Optional ledger posting of hardware purchases and maintenance (R-B-37)
-- ---------------------------------------------------------------------------
ALTER TABLE hardware_assets ADD COLUMN IF NOT EXISTS journal_entry_id INTEGER REFERENCES journal_entries(id);
ALTER TABLE asset_maintenance ADD COLUMN IF NOT EXISTS journal_entry_id INTEGER REFERENCES journal_entries(id);
