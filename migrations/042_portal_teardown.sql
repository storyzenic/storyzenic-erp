-- 042_portal_teardown.sql
-- Client portal retired. Rows are kept for audit history; only logins and grants are removed.

WITH deactivated AS (
    UPDATE users u
    SET status = 'inactive', session_version = u.session_version + 1, updated_at = NOW()
    FROM designations d
    WHERE d.id = u.designation_id AND d.code = 'client' AND u.status <> 'inactive'
    RETURNING u.id
)
INSERT INTO audit_log (actor_email, action, entity_type, entity_id, new_data, source)
SELECT 'migration:042', 'client_portal_users_deactivated', 'user', '',
       jsonb_build_object('user_ids', COALESCE(jsonb_agg(id), '[]'::jsonb)), 'migration'
FROM deactivated;

-- Keep the one portal setting that still matters, under its new owner module.
INSERT INTO module_settings (module_key, setting_key, value_json, description)
SELECT 'clients', 'hide_editor_names_default', value_json, description
FROM module_settings
WHERE module_key = 'portal' AND setting_key = 'hide_editor_names_default'
ON CONFLICT (module_key, setting_key) DO NOTHING;

DELETE FROM module_settings WHERE module_key = 'portal';
DELETE FROM access_rules WHERE module_key = 'portal';

ALTER TABLE designations ADD COLUMN IF NOT EXISTS retired_at TIMESTAMPTZ;
UPDATE designations SET retired_at = NOW() WHERE code = 'client' AND retired_at IS NULL;

CREATE OR REPLACE FUNCTION forbid_client_user_activation() RETURNS trigger AS $$
BEGIN
    IF NEW.status = 'active' AND EXISTS (
        SELECT 1 FROM designations d WHERE d.id = NEW.designation_id AND d.code = 'client'
    ) THEN
        RAISE EXCEPTION 'Client portal accounts were retired in v2.0 (migration 042)';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_users_no_client_login
BEFORE INSERT OR UPDATE OF status, designation_id ON users
FOR EACH ROW EXECUTE FUNCTION forbid_client_user_activation();

ALTER TABLE users ADD CONSTRAINT chk_users_no_active_client_link
    CHECK (client_id IS NULL OR status <> 'active') NOT VALID;
DO $$
BEGIN
    ALTER TABLE users VALIDATE CONSTRAINT chk_users_no_active_client_link;
EXCEPTION WHEN check_violation THEN
    RAISE WARNING 'chk_users_no_active_client_link left NOT VALID: an active staff user still carries client_id';
END $$;
