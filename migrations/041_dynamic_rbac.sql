-- Generic guard: an employee may never decide their own record.
-- Usage: CREATE TRIGGER ... EXECUTE FUNCTION sz_forbid_self_decision('decided_by');
CREATE OR REPLACE FUNCTION sz_forbid_self_decision() RETURNS trigger AS $$
DECLARE
    decider INTEGER := NULLIF(to_jsonb(NEW) ->> TG_ARGV[0], '')::INTEGER;
BEGIN
    IF decider IS NOT NULL AND EXISTS (
        SELECT 1 FROM employees e WHERE e.id = NEW.employee_id AND e.user_id = decider
    ) THEN
        RAISE EXCEPTION '%: an employee cannot decide their own record', TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Generic guard for append-only tables (paired with REVOKE UPDATE in scripts/setup_dml_role.sql).
CREATE OR REPLACE FUNCTION sz_forbid_update() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; insert a correcting row instead', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

-- 041_dynamic_rbac.sql
-- DB-driven roles with 7 actions and a data scope. designations stay as HR job titles.

CREATE TABLE app_modules (
    module_key TEXT PRIMARY KEY CHECK (module_key ~ '^[a-z][a-z0-9_]{1,40}$'),
    title TEXT NOT NULL,
    nav_group TEXT NOT NULL,
    route_path TEXT NOT NULL CHECK (route_path ~ '^/[a-z0-9/_-]*$'),
    icon_key TEXT NOT NULL DEFAULT 'grid',
    sort_order INTEGER NOT NULL DEFAULT 100,
    supported_actions TEXT[] NOT NULL
        DEFAULT ARRAY['view','create','edit','delete','approve','export','manage_settings'],
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT chk_app_modules_actions CHECK (
        supported_actions <@ ARRAY['view','create','edit','delete','approve','export','manage_settings']
        AND 'view' = ANY (supported_actions)
    )
);

INSERT INTO app_modules (module_key, title, nav_group, route_path, icon_key, sort_order)
SELECT DISTINCT ON (module_key) module_key, module_title, module_group, route_path, icon_key, sort_order
FROM access_rules
WHERE module_key <> 'portal'
ORDER BY module_key, sort_order
ON CONFLICT (module_key) DO NOTHING;

INSERT INTO app_modules (module_key, title, nav_group, route_path, icon_key, sort_order) VALUES
    ('overview', 'Executive Overview', 'Home', '/overview', 'gauge', 1),
    ('goals', 'Goals & OKRs', 'Home', '/goals', 'target', 3),
    ('inbox', 'My Inbox', 'Home', '/inbox', 'inbox', 4),
    ('outreach', 'Outreach', 'Growth', '/outreach', 'send', 12),
    ('ai', 'AI Command Center', 'Growth', '/ai', 'sparkles', 15),
    ('people', 'People & Profiles', 'People', '/people', 'users', 72),
    ('time', 'Time Tracking', 'Production', '/time', 'timer', 45),
    ('settings', 'Settings Hub', 'System', '/settings', 'settings', 116)
ON CONFLICT (module_key) DO NOTHING;

-- The calendar module was seeded in group 'Core' (migration 022); the v2 sidebar names that group 'Home'.
UPDATE app_modules SET nav_group = 'Home' WHERE nav_group = 'Core';

CREATE TABLE roles (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE CHECK (code ~ '^[a-z][a-z0-9_]{1,40}$' AND code <> 'client'),
    name TEXT NOT NULL UNIQUE CHECK (length(btrim(name)) BETWEEN 2 AND 60),
    description TEXT NOT NULL DEFAULT '',
    is_superadmin BOOLEAN NOT NULL DEFAULT FALSE,
    is_system BOOLEAN NOT NULL DEFAULT FALSE,
    requires_mfa BOOLEAN NOT NULL DEFAULT FALSE,
    cloned_from_role_id INTEGER REFERENCES roles(id) ON DELETE SET NULL,
    legacy_designation_id INTEGER UNIQUE REFERENCES designations(id),
    archived_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_roles_superadmin_mfa CHECK (NOT is_superadmin OR requires_mfa)
);

CREATE TABLE role_permissions (
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    module_key TEXT NOT NULL REFERENCES app_modules(module_key),
    action TEXT NOT NULL CHECK (action IN ('view','create','edit','delete','approve','export','manage_settings')),
    data_scope TEXT NOT NULL DEFAULT 'all' CHECK (data_scope IN ('all','team','own')),
    granted_by INTEGER REFERENCES users(id),
    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (role_id, module_key, action)
);
CREATE INDEX idx_role_permissions_module ON role_permissions (module_key, action);

CREATE TABLE user_permission_overrides (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    module_key TEXT NOT NULL REFERENCES app_modules(module_key),
    action TEXT NOT NULL CHECK (action IN ('view','create','edit','delete','approve','export','manage_settings')),
    effect TEXT NOT NULL CHECK (effect IN ('grant','deny')),
    data_scope TEXT NOT NULL DEFAULT 'own' CHECK (data_scope IN ('all','team','own')),
    reason TEXT NOT NULL DEFAULT 'migrated from access_rules' CHECK (length(btrim(reason)) >= 10),
    expires_at TIMESTAMPTZ,
    granted_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, module_key, action),
    CONSTRAINT chk_upo_not_self CHECK (granted_by IS NULL OR granted_by <> user_id)
);

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS role_id INTEGER REFERENCES roles(id),
    ADD COLUMN IF NOT EXISTS permissions_version INTEGER NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS idx_users_role ON users (role_id) WHERE status = 'active';

-- Seed the six owner-defined roles, linked to the legacy designation they replace.
INSERT INTO roles (code, name, description, is_superadmin, is_system, requires_mfa, legacy_designation_id)
SELECT v.code, v.name, v.description, v.is_superadmin, v.is_system, v.requires_mfa, d.id
FROM (VALUES
    ('super_admin', 'Super Admin / CEO', 'Full access, final approver, role builder', TRUE, TRUE, TRUE, 'owner'),
    ('cfo_acc_hr', 'CFO + Acc + HR', 'Finance, payroll, HR policy, red-flag review', FALSE, TRUE, TRUE, 'accounts'),
    ('project_manager', 'Project Manager', 'Clients, production, capacity, attendance and overtime approvals', FALSE, TRUE, TRUE, 'pm'),
    ('business_development', 'Business Development', 'Organizations, leads, pipeline, outreach, proposals', FALSE, FALSE, FALSE, 'bd'),
    ('social_content_manager', 'Social Media / Content Manager', 'Website studio, social goals, wiki', FALSE, FALSE, FALSE, NULL),
    ('editor', 'Editor', 'Assigned work, own time, attendance and payslips', FALSE, FALSE, FALSE, 'editor')
) AS v(code, name, description, is_superadmin, is_system, requires_mfa, legacy_code)
LEFT JOIN designations d ON d.code = v.legacy_code
ON CONFLICT (code) DO NOTHING;

-- Backfill grants from the 4-flag matrix. Editors and BD keep row scope 'own' where the old code scoped them.
INSERT INTO role_permissions (role_id, module_key, action, data_scope)
SELECT r.id, ar.module_key, a.action,
       CASE WHEN r.code = 'editor' AND ar.module_key IN ('production', 'attendance', 'payroll', 'calendar')
            THEN 'own'
            WHEN r.code = 'business_development' AND ar.module_key = 'crm'
            THEN 'own'
            ELSE 'all' END
FROM access_rules ar
JOIN roles r ON r.legacy_designation_id = ar.designation_id
CROSS JOIN LATERAL (VALUES
    ('view', ar.can_view), ('create', ar.can_create), ('edit', ar.can_edit), ('approve', ar.can_approve)
) AS a(action, granted)
WHERE ar.designation_id IS NOT NULL
  AND a.granted
  AND ar.module_key <> 'portal'
  AND EXISTS (SELECT 1 FROM app_modules m WHERE m.module_key = ar.module_key)
ON CONFLICT DO NOTHING;

-- Super Admin: every supported action on every module (evaluation also short-circuits on is_superadmin).
INSERT INTO role_permissions (role_id, module_key, action)
SELECT r.id, m.module_key, a.action
FROM roles r
CROSS JOIN app_modules m
CROSS JOIN LATERAL unnest(m.supported_actions) AS a(action)
WHERE r.code = 'super_admin'
ON CONFLICT DO NOTHING;

-- New actions and modules for the other seeded roles.
INSERT INTO role_permissions (role_id, module_key, action, data_scope)
SELECT r.id, v.module_key, v.action, v.data_scope
FROM (VALUES
    ('cfo_acc_hr', 'overview', 'view', 'all'),
    ('cfo_acc_hr', 'people', 'view', 'all'), ('cfo_acc_hr', 'people', 'edit', 'all'),
    ('cfo_acc_hr', 'people', 'approve', 'all'), ('cfo_acc_hr', 'people', 'export', 'all'),
    ('cfo_acc_hr', 'payroll', 'export', 'all'), ('cfo_acc_hr', 'payroll', 'manage_settings', 'all'),
    ('cfo_acc_hr', 'attendance', 'approve', 'all'), ('cfo_acc_hr', 'attendance', 'manage_settings', 'all'),
    ('cfo_acc_hr', 'accounting', 'export', 'all'), ('cfo_acc_hr', 'inbox', 'view', 'own'),
    ('project_manager', 'overview', 'view', 'all'), ('project_manager', 'people', 'view', 'team'),
    ('project_manager', 'time', 'view', 'team'), ('project_manager', 'time', 'approve', 'team'),
    ('project_manager', 'goals', 'view', 'all'), ('project_manager', 'production', 'export', 'all'),
    ('project_manager', 'calendar', 'manage_settings', 'all'),
    ('project_manager', 'inbox', 'view', 'own'),
    ('business_development', 'outreach', 'view', 'all'), ('business_development', 'outreach', 'create', 'all'),
    ('business_development', 'outreach', 'edit', 'own'), ('business_development', 'ai', 'view', 'all'),
    ('business_development', 'ai', 'create', 'all'), ('business_development', 'goals', 'view', 'all'),
    ('business_development', 'crm', 'export', 'own'), ('business_development', 'inbox', 'view', 'own'),
    ('social_content_manager', 'calendar', 'view', 'all'), ('social_content_manager', 'calendar', 'create', 'own'),
    ('social_content_manager', 'website', 'view', 'all'), ('social_content_manager', 'website', 'edit', 'all'),
    ('social_content_manager', 'wiki', 'view', 'all'), ('social_content_manager', 'wiki', 'edit', 'all'),
    ('social_content_manager', 'goals', 'view', 'all'), ('social_content_manager', 'attendance', 'view', 'own'),
    ('social_content_manager', 'attendance', 'create', 'own'), ('social_content_manager', 'payroll', 'view', 'own'),
    ('social_content_manager', 'time', 'view', 'own'), ('social_content_manager', 'time', 'create', 'own'),
    ('social_content_manager', 'inbox', 'view', 'own'),
    ('editor', 'time', 'view', 'own'), ('editor', 'time', 'create', 'own'), ('editor', 'inbox', 'view', 'own'),
    ('editor', 'people', 'view', 'own')
) AS v(role_code, module_key, action, data_scope)
JOIN roles r ON r.code = v.role_code
ON CONFLICT DO NOTHING;

-- Per-user rows in access_rules become explicit overrides (true flag = grant, false flag = deny).
INSERT INTO user_permission_overrides (user_id, module_key, action, effect, data_scope)
SELECT ar.user_id, ar.module_key, a.action, CASE WHEN a.granted THEN 'grant' ELSE 'deny' END, 'all'
FROM access_rules ar
CROSS JOIN LATERAL (VALUES
    ('view', ar.can_view), ('create', ar.can_create), ('edit', ar.can_edit), ('approve', ar.can_approve)
) AS a(action, granted)
WHERE ar.user_id IS NOT NULL
  AND ar.module_key <> 'portal'
  AND EXISTS (SELECT 1 FROM app_modules m WHERE m.module_key = ar.module_key)
ON CONFLICT DO NOTHING;

UPDATE users u
SET role_id = r.id
FROM roles r
WHERE r.legacy_designation_id = u.designation_id AND u.role_id IS NULL;

-- Roles are never hard-deleted ("Delete" in the Role Builder archives). The trigger name matches
-- trg_%_no_delete, so setup_dml_role.sql also revokes DELETE on roles from APP_DB_USER.
CREATE OR REPLACE FUNCTION sz_forbid_role_delete() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Role % cannot be deleted; archive it instead', OLD.code;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_roles_no_delete BEFORE DELETE ON roles
FOR EACH ROW EXECUTE FUNCTION sz_forbid_role_delete();

-- At least one active Super Admin must survive any role, status or archive change.
CREATE OR REPLACE FUNCTION sz_keep_one_superadmin() RETURNS trigger AS $$
BEGIN
    IF TG_TABLE_NAME = 'users' THEN
        IF NOT EXISTS (SELECT 1 FROM roles r WHERE r.id = OLD.role_id AND r.is_superadmin) THEN
            RETURN NULL;
        END IF;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM users u JOIN roles r ON r.id = u.role_id
        WHERE u.status = 'active' AND r.is_superadmin AND r.archived_at IS NULL
    ) THEN
        RAISE EXCEPTION 'Change rejected: at least one active Super Admin must remain';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER trg_users_keep_superadmin
AFTER UPDATE OF role_id, status ON users
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (OLD.role_id IS NOT NULL AND OLD.status = 'active')
EXECUTE FUNCTION sz_keep_one_superadmin();

CREATE CONSTRAINT TRIGGER trg_roles_keep_superadmin
AFTER UPDATE OF is_superadmin, archived_at ON roles
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (OLD.is_superadmin AND OLD.archived_at IS NULL)
EXECUTE FUNCTION sz_keep_one_superadmin();

-- Plus the two shared helpers shown in section 2.0.
