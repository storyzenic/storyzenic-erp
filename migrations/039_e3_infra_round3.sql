-- 039_e3_infra_round3.sql
-- Round-3 area E: lock down the numbering and FX-correction functions (R3-E-02) and backfill the
-- audit_log / notification rows that the hardened text of migration 025 writes for superseded
-- duplicate approvals (R3-E-06). Databases that already applied the current 025 already have those
-- rows; this insert is keyed so it runs once. Idempotent. No new constraint.

-- ---------------------------------------------------------------------------
-- 1. Privileged functions: validate inputs, do not treat p_by as authorization (R3-E-02)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION sz_next_document_number(p_key TEXT) RETURNS BIGINT AS $$
DECLARE
    v BIGINT;
BEGIN
    IF p_key IS NULL OR p_key NOT IN ('invoice', 'journal_entry', 'credit_note', 'purchase_order', 'support_ticket') THEN
        RAISE EXCEPTION 'unexpected document counter key';
    END IF;
    INSERT INTO document_counters (counter_key, last_value) VALUES (p_key, 1)
    ON CONFLICT (counter_key) DO UPDATE SET last_value = document_counters.last_value + 1
    RETURNING last_value INTO v;
    RETURN v;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp;

CREATE OR REPLACE FUNCTION sz_fx_correct_rate(p_currency TEXT, p_date DATE, p_rate NUMERIC, p_by INTEGER) RETURNS fx_rates AS $$
DECLARE
    r fx_rates;
    v_by INTEGER;
BEGIN
    -- EXECUTE is the authorization. p_by is attribution only: a forged id is stored as NULL.
    IF p_currency IS NULL OR p_currency NOT IN ('USD', 'EUR', 'GBP') THEN
        RAISE EXCEPTION 'unexpected FX currency';
    END IF;
    IF p_date IS NULL THEN
        RAISE EXCEPTION 'FX effective date is required';
    END IF;
    IF p_rate IS NULL OR p_rate <= 0 OR p_rate > 1000000 THEN
        RAISE EXCEPTION 'FX rate must be positive and at most 1000000';
    END IF;
    v_by := NULL;
    IF p_by IS NOT NULL THEN
        SELECT id INTO v_by FROM users WHERE id = p_by;
    END IF;
    PERFORM set_config('sz.fx_correction', '1', true);
    UPDATE fx_rates
    SET previous_rate_to_bdt = rate_to_bdt, rate_to_bdt = p_rate, source = 'manual-corrected',
        corrected_by = v_by, corrected_at = (NOW() AT TIME ZONE 'UTC')
    WHERE currency = p_currency AND effective_date = p_date
    RETURNING * INTO r;
    PERFORM set_config('sz.fx_correction', '', true);
    RETURN r;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp;

REVOKE ALL ON FUNCTION sz_next_document_number(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION sz_fx_correct_rate(text, date, numeric, integer) FROM PUBLIC;
-- The migration role keeps EXECUTE if it is not a superuser (superusers bypass the revoke).
GRANT EXECUTE ON FUNCTION sz_next_document_number(text) TO CURRENT_USER;
GRANT EXECUTE ON FUNCTION sz_fx_correct_rate(text, date, numeric, integer) TO CURRENT_USER;

-- ---------------------------------------------------------------------------
-- 2. Backfill 025's audit and notification rows when the earlier file only rejected the duplicates
-- ---------------------------------------------------------------------------
INSERT INTO audit_log (actor_id, actor_email, action, entity_type, entity_id, old_data, new_data, source)
SELECT NULL, 'system', 'approval_superseded_by_migration', 'approval', a.id::text,
       jsonb_build_object('status', 'pending', 'entity_type', a.entity_type, 'entity_id', a.entity_id, 'action_type', a.action_type),
       jsonb_build_object('status', 'rejected', 'migration', '025', 'backfill', '039'),
       'migration'
FROM approvals a
WHERE a.status = 'rejected'
  AND a.decision_note = 'Superseded duplicate pending request (migration 025)'
  AND NOT EXISTS (
      SELECT 1 FROM audit_log al
      WHERE al.action = 'approval_superseded_by_migration'
        AND al.entity_type = 'approval'
        AND al.entity_id = a.id::text
  );

INSERT INTO notifications (user_id, title, body, link, severity)
SELECT a.creator_id,
       'Approval request superseded',
       'Your pending ' || a.action_type || ' request #' || a.id || ' was closed by a schema migration because a newer identical request exists.',
       '/admin',
       'warn'
FROM approvals a
WHERE a.status = 'rejected'
  AND a.decision_note = 'Superseded duplicate pending request (migration 025)'
  AND a.creator_id IS NOT NULL
  AND EXISTS (SELECT 1 FROM users u WHERE u.id = a.creator_id)
  AND NOT EXISTS (
      SELECT 1 FROM notifications n
      WHERE n.user_id = a.creator_id
        AND n.title = 'Approval request superseded'
        AND n.body LIKE ('%request #' || a.id::text || ' was closed%')
  );
