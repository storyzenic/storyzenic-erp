-- 020_p2_db_invariants_and_seq.sql
-- Batch 6 (M2, M7, M8, M11): DB-level GL invariants, sequential invoice sequence, VAT account, per-user notification reads

-- 1. Immutability trigger on posted journal_entries headers (M2)
DROP TRIGGER IF EXISTS trg_journal_entries_immutable ON journal_entries;
CREATE TRIGGER trg_journal_entries_immutable
    BEFORE UPDATE OR DELETE ON journal_entries
    FOR EACH ROW EXECUTE FUNCTION prevent_financial_history_mutation();

-- 2. Deferred DB-level double-entry invariant trigger: SUM(debit_bdt) = SUM(credit_bdt) (M2)
CREATE OR REPLACE FUNCTION check_journal_entry_balanced()
RETURNS TRIGGER AS $$
DECLARE
    je_id INTEGER;
    dr_sum NUMERIC(14,2);
    cr_sum NUMERIC(14,2);
    line_cnt INTEGER;
BEGIN
    je_id := COALESCE(NEW.journal_entry_id, OLD.journal_entry_id);
    IF je_id IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT COALESCE(SUM(debit_bdt), 0), COALESCE(SUM(credit_bdt), 0), COUNT(*)
    INTO dr_sum, cr_sum, line_cnt
    FROM journal_lines
    WHERE journal_entry_id = je_id;
    IF line_cnt > 0 AND dr_sum <> cr_sum THEN
        RAISE EXCEPTION 'Journal entry % is unbalanced at commit: debit_bdt=% credit_bdt=%', je_id, dr_sum, cr_sum;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_journal_lines_balanced ON journal_lines;
CREATE CONSTRAINT TRIGGER trg_journal_lines_balanced
    AFTER INSERT OR UPDATE OR DELETE ON journal_lines
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_journal_entry_balanced();

-- 3. Sequential audit-grade invoice numbering (M7)
CREATE SEQUENCE IF NOT EXISTS invoice_number_seq START 1;

-- 4. Ensure 2210 VAT Payable liability account exists (M8)
INSERT INTO accounts (code, name, account_type, is_system)
VALUES ('2210', 'VAT Payable', 'LIABILITY', TRUE)
ON CONFLICT (code) DO NOTHING;

-- 5. Per-user read state for role-targeted notifications (M11)
CREATE TABLE IF NOT EXISTS notification_reads (
    notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    read_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (notification_id, user_id)
);
