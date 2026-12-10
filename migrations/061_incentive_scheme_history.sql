-- 061_incentive_scheme_history.sql
-- ERP v3 audit remediation (ADR-051, M5): incentive schemes and tiers are pay history. Re-approving a scheme for the
-- same scope and effective date now supersedes the old scheme (is_active = FALSE, superseded_at, superseded_by_id)
-- and inserts a new one instead of deleting its tiers. Tiers become immutable, and both tables refuse DELETE and
-- TRUNCATE, so scripts/setup_dml_role.sql (which derives its target list from trg_<table>_no_delete) also revokes
-- DELETE/TRUNCATE from the runtime role on its next run.
-- Additive & idempotent. 055_points_ledger.sql is not edited (checksums stay intact).

ALTER TABLE incentive_schemes
    ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS superseded_by_id INTEGER;

ALTER TABLE incentive_schemes DROP CONSTRAINT IF EXISTS fk_incentive_schemes_superseded_by;
ALTER TABLE incentive_schemes ADD CONSTRAINT fk_incentive_schemes_superseded_by
    FOREIGN KEY (superseded_by_id) REFERENCES incentive_schemes(id) ON DELETE RESTRICT NOT VALID;
ALTER TABLE incentive_schemes VALIDATE CONSTRAINT fk_incentive_schemes_superseded_by;

ALTER TABLE incentive_schemes DROP CONSTRAINT IF EXISTS chk_incentive_schemes_superseded_inactive;
ALTER TABLE incentive_schemes ADD CONSTRAINT chk_incentive_schemes_superseded_inactive
    CHECK (superseded_at IS NULL OR is_active = FALSE) NOT VALID;
ALTER TABLE incentive_schemes VALIDATE CONSTRAINT chk_incentive_schemes_superseded_inactive;

-- One live scheme per scope and effective date; superseded rows are kept as history.
DROP INDEX IF EXISTS uq_incentive_schemes_scope_eff;
CREATE UNIQUE INDEX IF NOT EXISTS uq_incentive_schemes_scope_eff_live
    ON incentive_schemes (COALESCE(employee_id, 0), effective_from)
    WHERE superseded_at IS NULL;

-- Once superseded, a scheme row is frozen.
CREATE OR REPLACE FUNCTION sz_incentive_schemes_guard() RETURNS trigger AS $$
BEGIN
    IF OLD.superseded_at IS NOT NULL THEN
        -- The only change allowed on history: linking the successor once, right after superseding.
        IF OLD.superseded_by_id IS NULL AND NEW.superseded_by_id IS NOT NULL
           AND (NEW.name, NEW.employee_id, NEW.effective_from, NEW.is_active, NEW.superseded_at, NEW.updated_at)
               IS NOT DISTINCT FROM (OLD.name, OLD.employee_id, OLD.effective_from, OLD.is_active, OLD.superseded_at, OLD.updated_at) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'incentive_schemes row % is superseded history and cannot change', OLD.id;
    END IF;
    IF NEW.employee_id IS DISTINCT FROM OLD.employee_id OR NEW.effective_from IS DISTINCT FROM OLD.effective_from THEN
        RAISE EXCEPTION 'incentive_schemes scope and effective_from are immutable; supersede the scheme instead';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_incentive_schemes_guard ON incentive_schemes;
CREATE TRIGGER trg_incentive_schemes_guard BEFORE UPDATE ON incentive_schemes
    FOR EACH ROW EXECUTE FUNCTION sz_incentive_schemes_guard();

DROP TRIGGER IF EXISTS trg_incentive_schemes_no_delete ON incentive_schemes;
CREATE TRIGGER trg_incentive_schemes_no_delete BEFORE DELETE ON incentive_schemes
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
DROP TRIGGER IF EXISTS trg_incentive_schemes_no_truncate ON incentive_schemes;
CREATE TRIGGER trg_incentive_schemes_no_truncate BEFORE TRUNCATE ON incentive_schemes
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_financial_truncate();

DROP TRIGGER IF EXISTS trg_incentive_tiers_no_delete ON incentive_tiers;
CREATE TRIGGER trg_incentive_tiers_no_delete BEFORE DELETE ON incentive_tiers
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
DROP TRIGGER IF EXISTS trg_incentive_tiers_no_truncate ON incentive_tiers;
CREATE TRIGGER trg_incentive_tiers_no_truncate BEFORE TRUNCATE ON incentive_tiers
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_financial_truncate();
DROP TRIGGER IF EXISTS trg_incentive_tiers_no_update ON incentive_tiers;
CREATE TRIGGER trg_incentive_tiers_no_update BEFORE UPDATE ON incentive_tiers
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();
