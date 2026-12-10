# 2. Database Schema and Migration Plan (`041` to `050`)

All DDL targets PostgreSQL 16 and follows the conventions in [README.md](README.md#conventions-used-in-every-section). Each file runs inside one transaction under `migrate.py` (advisory lock, SHA-256 checksum, `lock_timeout`). Every migration is additive or uses `NOT VALID` then `VALIDATE`, so none can fail on production data that already satisfies the old constraints.

**Validation run, 2026-12-07, PostgreSQL 16.13.** Repository migrations 001 to 040, then the blocks below as 041 to 050, each in one transaction:

- On the empty 040 schema: all apply, leaving 6 roles, 26 `app_modules`, 108 `access_rules` and no unvalidated constraint.
- On a legacy fixture with edge cases the 040 schema allows: all apply after three fixes, now in the text. Those cases were a 220-character client name, a blank client name, a 250-character contact name, a department name over 60 characters, duplicate contact emails across clients, pinned and unpinned Slack links, and every legacy lead stage and payroll status.
- 38 trigger and constraint probes pass, covering the payroll lifecycle and dual control, self-decision guards, the Super Admin guard, portal lock-out, wiki and dependency cycles, and outreach re-approval.
- After `scripts/setup_dml_role.sql` with the 2.11 edit, 29 probes run as `APP_DB_USER` pass: no `DELETE` on the 15 guarded tables, no `UPDATE` on the append-only list, no DDL, no trigger disable.

## 2.0 Migration overview

| File | Purpose | Depends on | Rollback posture |
|---|---|---|---|
| `041_dynamic_rbac.sql` | `app_modules`, `roles`, `role_permissions`, `user_permission_overrides`, `users.role_id`, Super Admin guard | 001, 022 | `access_rules` untouched and still readable; app flag `RBAC_ENGINE=legacy` restores old evaluation |
| `042_portal_teardown.sql` | Deactivate client logins, remove portal grants and settings, block reactivation | 041 | Data kept, only status changes. Reversible by a later migration if ever needed |
| `043_attendance_channels.sql` | Channel registry, identities, `attendance_raw_events`, `v_attendance_events`, `attendance_days` extensions, outage log | 002, 014, 026 | New tables only. `attendance_days` columns are nullable or defaulted |
| `044_hr_policy_late_overtime.sql` | `hr_policy_versions`, late explanations, late streak penalties, overtime candidates, off-day work awards | 043 | New tables only |
| `045_red_flags.sql` | `employee_red_flags`, derived salary-block view, leave notification provenance, emergency closures | 043, 044 | New tables only |
| `046_payroll_automation.sql` | Pre-journal draft lifecycle, `payroll_run_lines`, payout holds, new pay components | 004, 025, 044, 045 | Status set widened, never narrowed |
| `047_profiles_okrs.sql` | Departments, avatars, skills, identity docs, emergency contacts, payout methods, goals and key results | 041 | Legacy employee columns kept until v2.1 |
| `048_work_management.sql` | Milestones, internal tasks, subtasks, 3-pass QC, dependencies, time entries, saved views, templates, nested wiki | 003, 005, 041 | New tables only |
| `049_automation_v2_integrations.sql` | Automation v2 columns and steps, inbound webhooks, external object links, ClickUp list bindings | 005, 012 | v1 rules keep running unchanged |
| `050_crm_ai_outreach.sql` | Organizations, people, pipelines, stage history, scoring, dedupe, AI jobs, mailboxes, threads, drafts | 002, 023, 027 | `leads.stage` CHECK swapped for an FK whose seed rows contain every legacy stage key |

### Shared helpers (defined in `041`, reused later)

```sql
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
```

Delete protection reuses `forbid_financial_row_delete()` from migration `028`. The trigger must be named `trg_<table>_no_delete` so `scripts/setup_dml_role.sql` revokes `DELETE, TRUNCATE` from `APP_DB_USER` without a manual list edit.

## 2.1 `041_dynamic_rbac.sql`

```sql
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

-- Backfill grants from the 4-flag matrix. Editors keep row scope 'own' where the old code scoped them.
INSERT INTO role_permissions (role_id, module_key, action, data_scope)
SELECT r.id, ar.module_key, a.action,
       CASE WHEN r.code = 'editor' AND ar.module_key IN ('production', 'attendance', 'payroll', 'calendar')
            THEN 'own' ELSE 'all' END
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
```

Notes:

- `access_rules` is left untouched. The app reads it only when `RBAC_ENGINE=legacy`. Migration `051` in v2.1 drops it after one clean payroll cycle on the new engine.
- `users.designation_id` stays `NOT NULL`. It is the job title shown on profiles and payslips.
- Client-designation users keep `role_id = NULL`; migration `042` deactivates them.

## 2.2 `042_portal_teardown.sql`

```sql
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
```

`review_comments.author_type = 'client'` stays valid: PMs still transcribe client feedback received by email or Frame.io, with `author_name` set to the client contact. Revoking open sessions is handled by the `session_version` bump, which `app/auth.py` already checks on every request.

## 2.3 `043_attendance_channels.sql`

```sql
-- 043_attendance_channels.sql
-- Pluggable attendance channels. K40 keeps raw_punches; every other channel writes attendance_raw_events.

CREATE TABLE attendance_channels (
    id SERIAL PRIMARY KEY,
    channel_key TEXT NOT NULL UNIQUE CHECK (channel_key ~ '^[a-z][a-z0-9_]{1,30}$'),
    adapter_key TEXT NOT NULL CHECK (adapter_key IN ('slack', 'zk_k40', 'telegram', 'web', 'manual')),
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('primary', 'corroborating', 'fallback', 'disabled')),
    priority SMALLINT NOT NULL CHECK (priority BETWEEN 1 AND 99),
    trust_level TEXT NOT NULL CHECK (trust_level IN ('identity_verified', 'device_verified', 'self_reported', 'manual_approved')),
    can_check_in BOOLEAN NOT NULL DEFAULT TRUE,
    can_check_out BOOLEAN NOT NULL DEFAULT TRUE,
    counts_as_presence BOOLEAN NOT NULL DEFAULT TRUE,
    config_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(config_json) = 'object'),
    secret_encrypted TEXT NOT NULL DEFAULT '',
    health_status TEXT NOT NULL DEFAULT 'unknown' CHECK (health_status IN ('unknown', 'healthy', 'degraded', 'down')),
    last_event_at TIMESTAMPTZ,
    last_health_at TIMESTAMPTZ,
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_attendance_channels_disabled CHECK (role <> 'disabled' OR NOT is_enabled)
);
CREATE UNIQUE INDEX uq_attendance_channels_one_primary ON attendance_channels ((TRUE)) WHERE role = 'primary' AND is_enabled;
CREATE UNIQUE INDEX uq_attendance_channels_priority ON attendance_channels (priority) WHERE is_enabled;

INSERT INTO attendance_channels
    (channel_key, adapter_key, display_name, role, priority, trust_level, config_json, is_enabled)
VALUES
    ('slack', 'slack', 'Slack attendance channel', 'primary', 10, 'identity_verified',
     '{"channel_id": "", "team_id": "", "commands": ["/in", "/out", "/leave", "/wfh"],
       "keywords_in": ["in", "checkin", "check in"], "keywords_out": ["out", "checkout", "check out"]}', FALSE),
    ('zk_k40', 'zk_k40', 'ZKTeco K40 door', 'corroborating', 20, 'device_verified', '{}', TRUE),
    ('web', 'web', 'Web check-in', 'fallback', 30, 'self_reported', '{"allowed_cidrs": []}', FALSE),
    ('telegram', 'telegram', 'Telegram bot', 'disabled', 40, 'identity_verified', '{}', FALSE),
    ('manual', 'manual', 'HR manual entry', 'fallback', 90, 'manual_approved', '{}', TRUE)
ON CONFLICT (channel_key) DO NOTHING;

CREATE TABLE attendance_channel_identities (
    id SERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    external_subject TEXT NOT NULL CHECK (length(external_subject) BETWEEN 1 AND 128),
    external_tenant TEXT NOT NULL DEFAULT '',
    valid_from DATE NOT NULL,
    valid_to DATE,
    verification_method TEXT NOT NULL DEFAULT 'admin_link'
        CHECK (verification_method IN ('admin_link', 'oauth_self_link', 'otp_dm')),
    verified_by INTEGER REFERENCES users(id),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at TIMESTAMPTZ,
    CONSTRAINT chk_aci_range CHECK (valid_to IS NULL OR valid_to >= valid_from)
);
CREATE UNIQUE INDEX uq_aci_subject_active ON attendance_channel_identities (channel_id, external_tenant, external_subject) WHERE is_active;
CREATE UNIQUE INDEX uq_aci_employee_channel_active ON attendance_channel_identities (channel_id, employee_id) WHERE is_active;

-- Backfill: verified Slack and Telegram links already exist (slack_user_links from 014, telegram_user_links from 006).
-- slack_user_links.team_id (migration 027) is '' for links made before workspace pinning. The tenant copies it, and
-- '' keeps meaning "the workspace configured on the channel", the same rule integrations.py applies today.
INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, external_tenant, valid_from)
SELECT c.id, e.id, s.slack_user_id, s.team_id, e.start_date
FROM slack_user_links s
JOIN employees e ON e.user_id = s.user_id
JOIN attendance_channels c ON c.channel_key = 'slack'
WHERE s.is_active
ON CONFLICT DO NOTHING;

INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, valid_from)
SELECT c.id, e.id, t.telegram_user_id, e.start_date
FROM telegram_user_links t
JOIN employees e ON e.user_id = t.user_id
JOIN attendance_channels c ON c.channel_key = 'telegram'
WHERE t.is_active
ON CONFLICT DO NOTHING;

-- Append-only event store for every non-K40 channel. Identity resolution happens at read time,
-- so linking a Slack account after the fact never requires rewriting events.
CREATE TABLE attendance_raw_events (
    id BIGSERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    external_event_id TEXT NOT NULL CHECK (length(external_event_id) BETWEEN 1 AND 200),
    external_subject TEXT NOT NULL CHECK (length(external_subject) BETWEEN 1 AND 128),
    external_tenant TEXT NOT NULL DEFAULT '',
    event_kind TEXT NOT NULL CHECK (event_kind IN ('check_in', 'check_out', 'presence', 'leave_notice', 'wfh_notice', 'retract')),
    occurred_at_utc TIMESTAMPTZ NOT NULL,
    received_at_utc TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    clock_source TEXT NOT NULL CHECK (clock_source IN ('provider', 'device', 'server')),
    raw_text TEXT NOT NULL DEFAULT '' CHECK (length(raw_text) <= 500),
    payload_sha256 TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    source_ip INET,
    retracts_event_id BIGINT REFERENCES attendance_raw_events(id),
    entered_by INTEGER REFERENCES users(id),
    UNIQUE (channel_id, external_event_id),
    CONSTRAINT chk_are_retract CHECK ((event_kind = 'retract') = (retracts_event_id IS NOT NULL)),
    CONSTRAINT chk_are_no_future CHECK (occurred_at_utc <= received_at_utc + INTERVAL '5 minutes'),
    CONSTRAINT chk_are_manual_actor CHECK (clock_source <> 'server' OR entered_by IS NOT NULL OR external_event_id NOT LIKE 'manual:%')
);
CREATE INDEX idx_are_subject_time ON attendance_raw_events (channel_id, external_tenant, external_subject, occurred_at_utc);
CREATE INDEX idx_are_received ON attendance_raw_events (received_at_utc);

CREATE TRIGGER trg_attendance_raw_events_no_delete BEFORE DELETE ON attendance_raw_events
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_attendance_raw_events_no_update BEFORE UPDATE ON attendance_raw_events
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

-- Read model for analytics and audits. The reconciler uses adapter fetchers instead
-- (see 03-state-machines.md 3.1) so K40 legacy badge fallback and mock filtering stay exactly as today.
CREATE VIEW v_attendance_events AS
SELECT
    'are:' || e.id::TEXT AS event_ref,
    c.channel_key,
    c.role AS channel_role,
    c.priority AS channel_priority,
    i.employee_id,
    e.event_kind,
    e.occurred_at_utc,
    e.clock_source
FROM attendance_raw_events e
JOIN attendance_channels c ON c.id = e.channel_id
JOIN attendance_channel_identities i
  ON i.channel_id = e.channel_id
 AND i.external_tenant = e.external_tenant
 AND i.external_subject = e.external_subject
 AND (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE >= i.valid_from
 AND (i.valid_to IS NULL OR (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE <= i.valid_to)
WHERE e.event_kind <> 'retract'
  AND NOT EXISTS (SELECT 1 FROM attendance_raw_events r WHERE r.retracts_event_id = e.id)
UNION ALL
SELECT
    'rp:' || rp.id::TEXT,
    c.channel_key,
    c.role,
    c.priority,
    m.employee_id,
    'presence',
    COALESCE(rp.corrected_time_utc, rp.punch_time_utc),
    'device'
FROM raw_punches rp
JOIN device_user_map m ON m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id
JOIN attendance_channels c ON c.channel_key = 'zk_k40'
WHERE rp.source <> 'mock';

CREATE TABLE attendance_channel_outages (
    id SERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    detected_by TEXT NOT NULL CHECK (detected_by IN ('health_probe', 'event_gap', 'hr_declared')),
    note TEXT NOT NULL DEFAULT '',
    declared_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_aco_range CHECK (ended_at IS NULL OR ended_at > started_at)
);
CREATE INDEX idx_aco_open ON attendance_channel_outages (channel_id, started_at) WHERE ended_at IS NULL;

ALTER TABLE attendance_days
    ADD COLUMN IF NOT EXISTS expected_working_day BOOLEAN,
    ADD COLUMN IF NOT EXISTS in_channel_key TEXT,
    ADD COLUMN IF NOT EXISTS out_channel_key TEXT,
    ADD COLUMN IF NOT EXISTS verification_state TEXT NOT NULL DEFAULT 'legacy',
    ADD COLUMN IF NOT EXISTS conflict_flags TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS post_shift_minutes INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS off_day_kind TEXT,
    ADD COLUMN IF NOT EXISTS policy_version_id INTEGER,
    ADD COLUMN IF NOT EXISTS reconciled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS inputs_sha256 TEXT NOT NULL DEFAULT '';

ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_verification_state CHECK (verification_state IN
    ('legacy', 'verified', 'uncorroborated', 'conflict', 'manual', 'pending_review')) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_conflict_flags CHECK (conflict_flags <@ ARRAY[
    'missing_primary', 'uncorroborated', 'door_after_checkin', 'checkout_before_last_door',
    'multi_channel_skew', 'outside_window', 'identity_unverified', 'channel_outage'
]::TEXT[]) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_off_day_kind
    CHECK (off_day_kind IS NULL OR off_day_kind IN ('friday', 'holiday')) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_post_shift CHECK (post_shift_minutes >= 0) NOT VALID;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_verification_state;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_conflict_flags;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_off_day_kind;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_post_shift;

-- HR conflict resolution reuses the existing dual-controlled punch_corrections workflow.
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'punch_corrections'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%correction_type%'
    LOOP
        EXECUTE format('ALTER TABLE punch_corrections DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE punch_corrections ADD CONSTRAINT punch_corrections_correction_type_check
    CHECK (correction_type IN ('missing_punch', 'remote_checkin', 'time_fix', 'channel_conflict'));
```

## 2.4 `044_hr_policy_late_overtime.sql`

```sql
-- 044_hr_policy_late_overtime.sql
-- Effective-dated, immutable policy snapshots and the three pay-affecting engines.

CREATE TABLE hr_policy_versions (
    id SERIAL PRIMARY KEY,
    effective_from DATE NOT NULL UNIQUE,
    policy_json JSONB NOT NULL CHECK (jsonb_typeof(policy_json) = 'object' AND (policy_json ->> 'schema') IS NOT NULL),
    policy_sha256 TEXT NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    approval_id INTEGER REFERENCES approvals(id),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_hrpv_dual CHECK (approved_by IS NULL OR created_by IS NULL OR created_by <> approved_by)
);

-- Version 1 mirrors today's settings. It is inserted before the locked-month guard below exists,
-- because production already has finalized payroll months after 2000-01-01. Null values must be set in the Settings Hub before
-- the engine that needs them can produce a pay line (it raises a configuration warning instead).
INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256)
SELECT DATE '2000-01-01', p, encode(sha256(convert_to(p::TEXT, 'UTF8')), 'hex')
FROM (SELECT '{
  "schema": 1,
  "office":   {"start": "10:00", "end": "19:00", "weekly_holiday": "Friday", "timezone": "Asia/Dhaka"},
  "late":     {"grace_minutes": 15, "streak_length": 3, "penalty_days": "1.00", "penalty_mode": "deduct",
               "leave_breaks_streak": false, "absence_breaks_streak": true},
  "absence":  {"unnotified_cutoff_local": "12:00", "pending_leave_counts_as_notice": true,
               "mass_absence_hold_percent": 40, "auto_resolve_on_late_checkin": false},
  "overtime": {"start_after_local": "19:00", "min_minutes": 30, "rounding_minutes": 15, "multiplier": "2.00",
               "hourly_basis_hours": "8.00", "wage_base": "gross_monthly", "requires_approval": true,
               "max_minutes_per_day": 240},
  "off_day":  {"pay_multiplier": "2.00", "pay_mode": "additional", "full_day_min_minutes": 360,
               "half_day_min_minutes": 180, "lunch_mode": "fixed", "lunch_amount_bdt": null,
               "lunch_reimbursement_cap_bdt": null, "excess_minutes_to_overtime": true,
               "holiday_treatment": "same_as_friday"},
  "salary":   {"daily_rate_divisor_mode": "fixed_30", "daily_rate_divisor_custom": null, "basic_percent": null},
  "reconcile":{"mode": "primary_with_door_guard", "door_guard_minutes": 20, "skew_tolerance_minutes": 10,
               "require_corroboration_on_office_days": false}
}'::JSONB AS p) s
ON CONFLICT (effective_from) DO NOTHING;

CREATE TRIGGER trg_hr_policy_versions_no_delete BEFORE DELETE ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_hr_policy_versions_no_update BEFORE UPDATE ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

-- A new version may not start in, or before, a month whose payroll is already finalized or paid.
CREATE OR REPLACE FUNCTION sz_policy_not_in_locked_month() RETURNS trigger AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM payroll_runs pr
        WHERE pr.month_key >= to_char(NEW.effective_from, 'YYYY-MM')
          AND pr.status IN ('finalized', 'paid')
    ) THEN
        RAISE EXCEPTION 'Policy effective % falls in or before a locked payroll month', NEW.effective_from;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_hr_policy_versions_unlocked BEFORE INSERT ON hr_policy_versions
    FOR EACH ROW EXECUTE FUNCTION sz_policy_not_in_locked_month();

ALTER TABLE attendance_days ADD CONSTRAINT fk_attendance_days_policy
    FOREIGN KEY (policy_version_id) REFERENCES hr_policy_versions(id) NOT VALID;
ALTER TABLE attendance_days VALIDATE CONSTRAINT fk_attendance_days_policy;

ALTER TABLE employees
    ADD COLUMN IF NOT EXISTS bla_worker BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE late_explanations (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    reason_code TEXT NOT NULL CHECK (reason_code IN
        ('traffic', 'transport', 'health', 'family', 'weather_or_hartal', 'client_call', 'device_or_channel_issue', 'other')),
    reason_text TEXT NOT NULL CHECK (length(btrim(reason_text)) BETWEEN 10 AND 2000),
    evidence_url TEXT NOT NULL DEFAULT '' CHECK (evidence_url = '' OR evidence_url ~* '^https://'),
    submitted_by INTEGER NOT NULL REFERENCES users(id),
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'excused', 'unexcused', 'withdrawn', 'superseded')),
    reviewed_by INTEGER REFERENCES users(id),
    reviewed_at TIMESTAMPTZ,
    review_note TEXT NOT NULL DEFAULT '',
    supersedes_id INTEGER REFERENCES late_explanations(id),
    CONSTRAINT chk_le_review CHECK (status NOT IN ('excused', 'unexcused') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)),
    CONSTRAINT chk_le_unexcused_note CHECK (status <> 'unexcused' OR length(btrim(review_note)) >= 5)
);
CREATE UNIQUE INDEX uq_le_current ON late_explanations (attendance_day_id) WHERE status IN ('pending', 'excused', 'unexcused');
CREATE INDEX idx_le_review_queue ON late_explanations (status, submitted_at) WHERE status = 'pending';
CREATE TRIGGER trg_late_explanations_no_delete BEFORE DELETE ON late_explanations
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_late_explanations_not_self BEFORE INSERT OR UPDATE ON late_explanations
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('reviewed_by');

CREATE TABLE late_streak_penalties (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    streak_dates DATE[] NOT NULL CHECK (cardinality(streak_dates) >= 2),
    trigger_date DATE NOT NULL,
    penalty_days NUMERIC(4,2) NOT NULL CHECK (penalty_days > 0),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'accrued'
        CHECK (status IN ('accrued', 'voided', 'locked', 'reversal_pending', 'reversed')),
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    reversed_in_run_id INTEGER REFERENCES payroll_runs(id),
    status_reason TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_lsp_trigger_is_last CHECK (trigger_date = streak_dates[cardinality(streak_dates)]),
    CONSTRAINT chk_lsp_locked_run CHECK (status NOT IN ('locked', 'reversal_pending', 'reversed') OR payroll_run_id IS NOT NULL),
    CONSTRAINT chk_lsp_reversed_run CHECK (status <> 'reversed' OR reversed_in_run_id IS NOT NULL),
    CONSTRAINT chk_lsp_void_reason CHECK (status NOT IN ('voided', 'reversal_pending') OR length(status_reason) > 0)
);
CREATE UNIQUE INDEX uq_lsp_live_trigger ON late_streak_penalties (employee_id, trigger_date)
    WHERE status IN ('accrued', 'locked', 'reversal_pending', 'reversed');
CREATE TRIGGER trg_late_streak_penalties_no_delete BEFORE DELETE ON late_streak_penalties
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE OR REPLACE FUNCTION sz_late_penalty_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'accrued' AND NEW.status IN ('voided', 'locked'))
        OR (OLD.status = 'locked' AND NEW.status = 'reversal_pending')
        OR (OLD.status = 'reversal_pending' AND NEW.status = 'reversed')
    ) THEN
        RAISE EXCEPTION 'Illegal late penalty transition % -> %', OLD.status, NEW.status;
    END IF;
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_late_streak_penalties_transition BEFORE UPDATE ON late_streak_penalties
    FOR EACH ROW EXECUTE FUNCTION sz_late_penalty_transition();

CREATE TABLE overtime_candidates (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'post_shift' CHECK (kind IN ('post_shift', 'off_day_excess')),
    detected_minutes INTEGER NOT NULL CHECK (detected_minutes >= 0),
    eligible_minutes INTEGER NOT NULL CHECK (eligible_minutes >= 0),
    approved_minutes INTEGER CHECK (approved_minutes >= 0),
    multiplier NUMERIC(4,2) CHECK (multiplier > 0 AND multiplier <= 5),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('below_threshold', 'pending', 'approved', 'rejected', 'superseded', 'locked')),
    linked_deliverable_id INTEGER REFERENCES deliverables(id),
    justification TEXT NOT NULL DEFAULT '' CHECK (length(justification) <= 1000),
    decided_by INTEGER REFERENCES users(id),
    decided_at TIMESTAMPTZ,
    decision_note TEXT NOT NULL DEFAULT '',
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_otc_decided CHECK (status NOT IN ('approved', 'rejected', 'locked') OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
    CONSTRAINT chk_otc_approved CHECK (status NOT IN ('approved', 'locked') OR (approved_minutes IS NOT NULL AND multiplier IS NOT NULL)),
    CONSTRAINT chk_otc_cap CHECK (approved_minutes IS NULL OR approved_minutes <= eligible_minutes),
    CONSTRAINT chk_otc_locked_run CHECK (status <> 'locked' OR payroll_run_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_otc_live ON overtime_candidates (attendance_day_id, kind)
    WHERE status IN ('below_threshold', 'pending', 'approved', 'locked');
CREATE INDEX idx_otc_queue ON overtime_candidates (status, work_date) WHERE status = 'pending';
CREATE TRIGGER trg_overtime_candidates_no_delete BEFORE DELETE ON overtime_candidates
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_overtime_candidates_not_self BEFORE INSERT OR UPDATE ON overtime_candidates
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('decided_by');

CREATE TABLE off_day_work_awards (
    id SERIAL PRIMARY KEY,
    attendance_day_id BIGINT NOT NULL REFERENCES attendance_days(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    work_date DATE NOT NULL,
    off_day_kind TEXT NOT NULL CHECK (off_day_kind IN ('friday', 'holiday')),
    worked_minutes INTEGER NOT NULL CHECK (worked_minutes >= 0),
    day_fraction NUMERIC(3,2) NOT NULL CHECK (day_fraction IN (0.50, 1.00)),
    pay_multiplier NUMERIC(4,2) NOT NULL CHECK (pay_multiplier > 0 AND pay_multiplier <= 5),
    pay_mode TEXT NOT NULL CHECK (pay_mode IN ('additional', 'total')),
    lunch_mode TEXT NOT NULL CHECK (lunch_mode IN ('fixed', 'reimbursement', 'none')),
    lunch_amount_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00 CHECK (lunch_amount_bdt >= 0),
    lunch_receipt_url TEXT NOT NULL DEFAULT '' CHECK (lunch_receipt_url = '' OR lunch_receipt_url ~* '^https://'),
    verification TEXT NOT NULL CHECK (verification IN ('pending', 'auto_verified', 'hr_verified', 'rejected')),
    verified_by INTEGER REFERENCES users(id),
    policy_version_id INTEGER NOT NULL REFERENCES hr_policy_versions(id),
    status TEXT NOT NULL DEFAULT 'accrued' CHECK (status IN ('accrued', 'voided', 'locked')),
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_odwa_hr_verified CHECK (verification <> 'hr_verified' OR verified_by IS NOT NULL),
    CONSTRAINT chk_odwa_reimbursement CHECK (lunch_mode <> 'reimbursement' OR lunch_amount_bdt = 0 OR lunch_receipt_url <> ''),
    CONSTRAINT chk_odwa_locked_run CHECK (status <> 'locked' OR payroll_run_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_odwa_live ON off_day_work_awards (attendance_day_id) WHERE status IN ('accrued', 'locked');
CREATE TRIGGER trg_off_day_work_awards_no_delete BEFORE DELETE ON off_day_work_awards
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_off_day_work_awards_not_self BEFORE INSERT OR UPDATE ON off_day_work_awards
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('verified_by');
```

Settings registration (code, same PR): a new `hr` module in `MODULE_DEFAULTS`. Every `hr.*` key is in `FINANCIAL_MODULE_SETTINGS`. `hr.overtime.multiplier` below `2.00` and `hr.late.penalty_mode` are also in `OWNER_ONLY_MODULE_SETTINGS`, so an Owner must sit on one side of the pair. Applying an approved change inserts a `hr_policy_versions` row with the chosen `effective_from`.

## 2.5 `045_red_flags.sql`

```sql
-- 045_red_flags.sql
-- Unnotified absence red flags. Salary block is derived from open flags, never stored as a mutable boolean.

CREATE TABLE employee_red_flags (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    flag_type TEXT NOT NULL CHECK (flag_type IN ('unnotified_absence', 'manual_hr', 'policy_breach')),
    work_date DATE,
    blocks_salary BOOLEAN NOT NULL DEFAULT TRUE,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('held_outage', 'open', 'unblocked', 'voided')),
    detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    detection_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    policy_version_id INTEGER REFERENCES hr_policy_versions(id),
    created_by INTEGER REFERENCES users(id),
    employee_acknowledged_at TIMESTAMPTZ,
    employee_response TEXT NOT NULL DEFAULT '' CHECK (length(employee_response) <= 2000),
    late_checkin_detected_at TIMESTAMPTZ,
    unblocked_by INTEGER REFERENCES users(id),
    unblocked_at TIMESTAMPTZ,
    unblock_reason TEXT NOT NULL DEFAULT '',
    unblock_category TEXT CHECK (unblock_category IN
        ('valid_reason_documented', 'system_or_channel_error', 'emergency_closure', 'disciplinary_completed', 'other')),
    absence_treatment TEXT CHECK (absence_treatment IN ('unpaid_absence', 'converted_to_paid_leave', 'not_absent')),
    voided_by INTEGER REFERENCES users(id),
    voided_reason TEXT NOT NULL DEFAULT '',
    CONSTRAINT chk_erf_unblock CHECK (status <> 'unblocked' OR (
        unblocked_by IS NOT NULL AND unblocked_at IS NOT NULL AND length(btrim(unblock_reason)) >= 20
        AND unblock_category IS NOT NULL AND absence_treatment IS NOT NULL)),
    CONSTRAINT chk_erf_void CHECK (status <> 'voided' OR (voided_by IS NOT NULL AND length(btrim(voided_reason)) >= 10)),
    CONSTRAINT chk_erf_absence_date CHECK (flag_type <> 'unnotified_absence' OR work_date IS NOT NULL),
    CONSTRAINT chk_erf_manual_actor CHECK (flag_type = 'unnotified_absence' OR created_by IS NOT NULL)
);
CREATE UNIQUE INDEX uq_erf_absence_day ON employee_red_flags (employee_id, work_date)
    WHERE flag_type = 'unnotified_absence' AND status <> 'voided';
CREATE INDEX idx_erf_open_blocking ON employee_red_flags (employee_id) WHERE status = 'open' AND blocks_salary;

CREATE TRIGGER trg_employee_red_flags_no_delete BEFORE DELETE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_employee_red_flags_not_self_unblock BEFORE INSERT OR UPDATE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_self_decision('unblocked_by');

CREATE OR REPLACE FUNCTION sz_red_flag_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status IN ('unblocked', 'voided') THEN
        RAISE EXCEPTION 'Closed red flag % is immutable', OLD.id;
    END IF;
    IF OLD.status <> NEW.status AND NOT (
        (OLD.status = 'held_outage' AND NEW.status IN ('open', 'voided'))
        OR (OLD.status = 'open' AND NEW.status IN ('unblocked', 'voided'))
    ) THEN
        RAISE EXCEPTION 'Illegal red flag transition % -> %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_employee_red_flags_transition BEFORE UPDATE ON employee_red_flags
    FOR EACH ROW EXECUTE FUNCTION sz_red_flag_transition();

CREATE VIEW v_employee_salary_block AS
SELECT
    e.id AS employee_id,
    EXISTS (
        SELECT 1 FROM employee_red_flags f
        WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary
    ) AS salary_blocked,
    (SELECT MIN(f.detected_at) FROM employee_red_flags f
     WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary) AS blocked_since,
    (SELECT COUNT(*) FROM employee_red_flags f
     WHERE f.employee_id = e.id AND f.status = 'open' AND f.blocks_salary) AS open_blocking_flags
FROM employees e;

-- Leave notice provenance: a request created before the cutoff, by any channel, is a notice.
ALTER TABLE leave_requests
    ADD COLUMN IF NOT EXISTS notified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS notified_via TEXT NOT NULL DEFAULT 'web',
    ADD COLUMN IF NOT EXISTS source_event_id BIGINT REFERENCES attendance_raw_events(id),
    ADD COLUMN IF NOT EXISTS entered_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS backdate_reason TEXT NOT NULL DEFAULT '';
UPDATE leave_requests SET notified_at = created_at WHERE notified_at IS NULL;
ALTER TABLE leave_requests ALTER COLUMN notified_at SET DEFAULT NOW();
ALTER TABLE leave_requests ALTER COLUMN notified_at SET NOT NULL;
ALTER TABLE leave_requests ADD CONSTRAINT chk_leave_notified_via
    CHECK (notified_via IN ('web', 'slack', 'telegram', 'hr_manual')) NOT VALID;
ALTER TABLE leave_requests ADD CONSTRAINT chk_leave_backdate
    CHECK (notified_at >= created_at - INTERVAL '1 minute' OR (notified_via = 'hr_manual' AND length(btrim(backdate_reason)) >= 10)) NOT VALID;
ALTER TABLE leave_requests VALIDATE CONSTRAINT chk_leave_notified_via;
ALTER TABLE leave_requests VALIDATE CONSTRAINT chk_leave_backdate;

-- Emergency closures (hartal, flooding, nationwide internet shutdown) declared after the fact.
ALTER TABLE holidays
    ADD COLUMN IF NOT EXISTS declared_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS declared_reason TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS declared_after_fact BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE holidays ADD CONSTRAINT chk_holidays_after_fact
    CHECK (NOT declared_after_fact OR (declared_by IS NOT NULL AND length(btrim(declared_reason)) >= 10)) NOT VALID;
ALTER TABLE holidays VALIDATE CONSTRAINT chk_holidays_after_fact;
```

## 2.6 `046_payroll_automation.sql`

```sql
-- 046_payroll_automation.sql
-- Pre-journal draft lifecycle: draft -> verified (CFO) -> finalized (CEO approval posts the journal) -> paid.
-- A recompute never edits a draft: it supersedes it with a new one, so payroll_run_lines stay append-only.

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS payroll_runs_status_check;
ALTER TABLE payroll_runs ADD CONSTRAINT payroll_runs_status_check
    CHECK (status IN ('draft', 'superseded', 'verified', 'finalized', 'paid', 'voided'));

ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_run_has_journal;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_run_has_journal
    CHECK (status IN ('draft', 'superseded', 'verified', 'voided') OR journal_entry_id IS NOT NULL OR total_bdt = 0) NOT VALID;
ALTER TABLE payroll_runs VALIDATE CONSTRAINT chk_payroll_run_has_journal;

ALTER TABLE payroll_runs
    ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'manual',
    ADD COLUMN IF NOT EXISTS policy_version_id INTEGER REFERENCES hr_policy_versions(id),
    ADD COLUMN IF NOT EXISTS supersedes_run_id INTEGER REFERENCES payroll_runs(id),
    ADD COLUMN IF NOT EXISTS computed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS inputs_sha256 TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS gross_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS held_net_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS verified_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;

ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_runs_origin CHECK (origin IN ('manual', 'autodraft'));
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_verify_dual
    CHECK (verified_by IS NULL OR approved_by IS NULL OR verified_by <> approved_by);

-- 028's chk_payroll_dual_v2 requires created_by IS NOT NULL once approved. Worker-built drafts have no human
-- creator, so v3 keeps the v2 rule for manual runs and makes the verifier the maker for autodraft runs.
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_dual;
ALTER TABLE payroll_runs DROP CONSTRAINT IF EXISTS chk_payroll_dual_v2;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_dual_v3 CHECK (
    approved_by IS NULL
    OR (origin = 'manual' AND created_by IS NOT NULL AND created_by <> approved_by)
    OR (origin = 'autodraft' AND verified_by IS NOT NULL AND verified_by <> approved_by)
) NOT VALID;
ALTER TABLE payroll_runs VALIDATE CONSTRAINT chk_payroll_dual_v3;
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_verified_fields
    CHECK (status <> 'verified' OR (verified_by IS NOT NULL AND verified_at IS NOT NULL));
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_v2_signoff
    CHECK (origin <> 'autodraft' OR status IN ('draft', 'superseded', 'verified', 'voided')
           OR (verified_by IS NOT NULL AND approved_by IS NOT NULL));
ALTER TABLE payroll_runs ADD CONSTRAINT chk_payroll_held_nonneg CHECK (held_net_bdt >= 0 AND gross_bdt >= 0);

DROP INDEX IF EXISTS uq_payroll_runs_month_active;
CREATE UNIQUE INDEX uq_payroll_runs_month_active ON payroll_runs (month_key) WHERE status NOT IN ('voided', 'superseded');

CREATE OR REPLACE FUNCTION sz_payroll_run_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.status = NEW.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'draft' AND NEW.status IN ('superseded', 'verified', 'voided'))
        OR (OLD.status = 'verified' AND NEW.status IN ('superseded', 'finalized'))
        OR (OLD.status = 'finalized' AND NEW.status IN ('paid', 'voided'))
        OR (OLD.status = 'paid' AND NEW.status = 'voided')
    ) THEN
        RAISE EXCEPTION 'Illegal payroll run transition % -> %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_payroll_runs_transition BEFORE UPDATE OF status ON payroll_runs
    FOR EACH ROW EXECUTE FUNCTION sz_payroll_run_transition();

CREATE TABLE payroll_run_lines (
    id BIGSERIAL PRIMARY KEY,
    payroll_run_id INTEGER NOT NULL REFERENCES payroll_runs(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    seq SMALLINT NOT NULL CHECK (seq > 0),
    component TEXT NOT NULL CHECK (component IN (
        'base_salary', 'absence_deduction', 'unpaid_leave_deduction', 'late_penalty', 'late_penalty_reversal',
        'overtime', 'off_day_premium', 'off_day_lunch', 'pay_item_addition', 'pay_item_deduction',
        'tax', 'advance_recovery')),
    kind TEXT NOT NULL CHECK (kind IN ('earning', 'deduction', 'tax')),
    quantity NUMERIC(10,4) NOT NULL DEFAULT 1,
    unit TEXT NOT NULL DEFAULT 'month' CHECK (unit IN ('month', 'day', 'minute', 'hour', 'item')),
    rate_bdt NUMERIC(14,4) NOT NULL DEFAULT 0,
    multiplier NUMERIC(6,4) NOT NULL DEFAULT 1,
    amount_bdt NUMERIC(14,2) NOT NULL CHECK (amount_bdt >= 0),
    description_en TEXT NOT NULL,
    description_bn TEXT NOT NULL DEFAULT '',
    source_table TEXT NOT NULL DEFAULT '' CHECK (source_table IN ('', 'pay_profiles', 'attendance_days', 'leave_requests',
        'late_streak_penalties', 'overtime_candidates', 'off_day_work_awards', 'pay_items')),
    source_ids BIGINT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (payroll_run_id, employee_id, seq),
    CONSTRAINT chk_prl_kind CHECK (
        (component IN ('base_salary', 'late_penalty_reversal', 'overtime', 'off_day_premium', 'off_day_lunch', 'pay_item_addition') AND kind = 'earning')
        OR (component IN ('absence_deduction', 'unpaid_leave_deduction', 'late_penalty', 'pay_item_deduction', 'advance_recovery') AND kind = 'deduction')
        OR (component = 'tax' AND kind = 'tax'))
);
CREATE INDEX idx_prl_run_emp ON payroll_run_lines (payroll_run_id, employee_id);
CREATE TRIGGER trg_payroll_run_lines_no_delete BEFORE DELETE ON payroll_run_lines
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_payroll_run_lines_no_update BEFORE UPDATE ON payroll_run_lines
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

ALTER TABLE payslips
    ADD COLUMN IF NOT EXISTS payout_held BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS lines_sha256 TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS document_language TEXT NOT NULL DEFAULT 'bilingual';
ALTER TABLE payslips ADD CONSTRAINT chk_payslips_language
    CHECK (document_language IN ('en', 'bn', 'bilingual')) NOT VALID;
ALTER TABLE payslips VALIDATE CONSTRAINT chk_payslips_language;

CREATE TABLE payroll_payout_holds (
    id SERIAL PRIMARY KEY,
    payroll_run_id INTEGER NOT NULL REFERENCES payroll_runs(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    red_flag_ids INTEGER[] NOT NULL DEFAULT '{}',
    held_net_bdt NUMERIC(14,2) NOT NULL CHECK (held_net_bdt >= 0),
    statutory_deadline DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'released', 'paid')),
    released_by INTEGER REFERENCES users(id),
    released_at TIMESTAMPTZ,
    release_note TEXT NOT NULL DEFAULT '',
    disbursement_journal_entry_id INTEGER REFERENCES journal_entries(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (payroll_run_id, employee_id),
    CONSTRAINT chk_pph_release CHECK (status = 'held' OR (released_by IS NOT NULL AND released_at IS NOT NULL)),
    CONSTRAINT chk_pph_paid_journal CHECK (status <> 'paid' OR disbursement_journal_entry_id IS NOT NULL)
);
CREATE INDEX idx_pph_open ON payroll_payout_holds (statutory_deadline) WHERE status = 'held';
CREATE TRIGGER trg_payroll_payout_holds_no_delete BEFORE DELETE ON payroll_payout_holds
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
```

Legacy compatibility: existing rows keep `origin = 'manual'` and their current status, and every existing row already satisfied `chk_payroll_dual_v2`, so `VALIDATE` on v3 succeeds. Today `api_create_payroll_run` inserts the run directly as `'finalized'` (`app/blueprints/payroll.py:742`) and `api_approve_payroll_run` moves it to `'paid'` (`:1003`). In the same release the insert changes to `'draft'`, and finalization moves to the approve step, so no code path produces a finalized run without the new sign-off. A regression test asserts that no `INSERT INTO payroll_runs` in `app/` uses a status other than `'draft'`.

`payslips` rows are written once, at finalization, because `trg_payslips_immutable` (migration `014`) blocks every later `UPDATE`. That is why `payout_held` is fixed at insert time and every later release is recorded in `payroll_payout_holds`, never on the payslip.

## 2.7 `047_profiles_okrs.sql`

```sql
-- 047_profiles_okrs.sql

CREATE TABLE departments (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE CHECK (length(btrim(name)) BETWEEN 2 AND 60),
    head_employee_id INTEGER REFERENCES employees(id),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- employees.department has no length limit today. Names are cut to 60 characters in both the insert and the
-- join below, so every employee still maps; HR renames a cut department in Settings afterwards.
INSERT INTO departments (name)
SELECT DISTINCT left(btrim(department), 60) FROM employees WHERE length(btrim(department)) >= 2
ON CONFLICT (name) DO NOTHING;

CREATE TABLE employee_avatars (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    mime_type TEXT NOT NULL CHECK (mime_type IN ('image/webp', 'image/jpeg')),
    byte_size INTEGER NOT NULL CHECK (byte_size BETWEEN 1 AND 524288),
    width_px SMALLINT NOT NULL CHECK (width_px BETWEEN 64 AND 1024),
    height_px SMALLINT NOT NULL,
    uploaded_by INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'replaced', 'removed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (employee_id, sha256),
    CONSTRAINT chk_avatar_square CHECK (height_px = width_px)
);
CREATE UNIQUE INDEX uq_employee_avatar_active ON employee_avatars (employee_id) WHERE status = 'active';

ALTER TABLE employees
    ADD COLUMN IF NOT EXISTS department_id INTEGER REFERENCES departments(id),
    ADD COLUMN IF NOT EXISTS job_designation_id INTEGER REFERENCES designations(id),
    ADD COLUMN IF NOT EXISTS manager_employee_id INTEGER REFERENCES employees(id),
    ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS bio TEXT NOT NULL DEFAULT '' CHECK (length(bio) <= 1000),
    ADD COLUMN IF NOT EXISTS avatar_id INTEGER REFERENCES employee_avatars(id),
    ADD COLUMN IF NOT EXISTS workstation_label TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS preferred_language TEXT NOT NULL DEFAULT 'en' CHECK (preferred_language IN ('en', 'bn'));
ALTER TABLE employees ADD CONSTRAINT chk_employees_not_own_manager
    CHECK (manager_employee_id IS NULL OR manager_employee_id <> id);
UPDATE employees e SET department_id = d.id
FROM departments d WHERE d.name = left(btrim(e.department), 60) AND e.department_id IS NULL;
UPDATE employees e SET job_designation_id = u.designation_id
FROM users u WHERE u.id = e.user_id AND e.job_designation_id IS NULL;

CREATE OR REPLACE FUNCTION sz_employee_manager_guard() RETURNS trigger AS $$
BEGIN
    IF NEW.manager_employee_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        WITH RECURSIVE chain(id, depth) AS (
            SELECT NEW.manager_employee_id, 1
            UNION ALL
            SELECT e.manager_employee_id, c.depth + 1
            FROM employees e JOIN chain c ON e.id = c.id
            WHERE e.manager_employee_id IS NOT NULL AND c.depth < 20
        )
        SELECT 1 FROM chain WHERE id = NEW.id
    ) THEN
        RAISE EXCEPTION 'Manager chain would loop back to employee %', NEW.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_employees_manager_guard BEFORE INSERT OR UPDATE OF manager_employee_id ON employees
    FOR EACH ROW EXECUTE FUNCTION sz_employee_manager_guard();

CREATE TABLE skills (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL CHECK (category IN ('software', 'craft', 'language', 'domain')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);
INSERT INTO skills (name, category) VALUES
    ('Adobe Premiere Pro', 'software'), ('Adobe After Effects', 'software'), ('DaVinci Resolve', 'software'),
    ('Final Cut Pro', 'software'), ('Blender', 'software'), ('Adobe Photoshop', 'software'), ('Figma', 'software'),
    ('Retention editing', 'craft'), ('Color grading', 'craft'), ('Sound design', 'craft'),
    ('Motion graphics', 'craft'), ('Thumbnail design', 'craft'), ('Scriptwriting', 'craft'),
    ('Bangla', 'language'), ('English', 'language')
ON CONFLICT (name) DO NOTHING;
INSERT INTO skills (name, category)
SELECT DISTINCT btrim(t), 'craft' FROM employees, unnest(skill_tags) AS t WHERE length(btrim(t)) >= 2
ON CONFLICT (name) DO NOTHING;

CREATE TABLE employee_skills (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    skill_id INTEGER NOT NULL REFERENCES skills(id),
    level SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 5),
    endorsed_by INTEGER REFERENCES users(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (employee_id, skill_id)
);
INSERT INTO employee_skills (employee_id, skill_id, level)
SELECT DISTINCT e.id, s.id, 3
FROM employees e, unnest(e.skill_tags) AS t JOIN skills s ON s.name = btrim(t)
ON CONFLICT DO NOTHING;

CREATE TABLE employee_identity_docs (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    doc_type TEXT NOT NULL CHECK (doc_type IN ('nid', 'passport', 'birth_certificate', 'tin', 'driving_license', 'contract', 'other')),
    number_encrypted TEXT NOT NULL DEFAULT '',
    number_last4 TEXT NOT NULL DEFAULT '' CHECK (number_last4 ~ '^[0-9A-Za-z]{0,4}$'),
    issued_on DATE,
    expires_on DATE,
    document_link TEXT NOT NULL DEFAULT '' CHECK (document_link = '' OR document_link ~* '^https://'),
    verified_by INTEGER REFERENCES users(id),
    verified_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_eid_dates CHECK (expires_on IS NULL OR issued_on IS NULL OR expires_on > issued_on)
);
CREATE UNIQUE INDEX uq_eid_active_type ON employee_identity_docs (employee_id, doc_type)
    WHERE status = 'active' AND doc_type <> 'other';
CREATE TRIGGER trg_employee_identity_docs_no_delete BEFORE DELETE ON employee_identity_docs
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
-- employees.nid and employees.emergency_contact are plaintext today. Encryption needs the app key, so the
-- one-off worker step migrate_legacy_identity() (same pattern as migrate_legacy_secrets) copies NID into
-- employee_identity_docs and the free-text emergency contact into employee_emergency_contacts
-- (full_name = the legacy text, relationship = 'unspecified', phone parsed when it matches ^\+?[0-9 -]{8,}$),
-- encrypts, verifies the round trip, then blanks both legacy columns in the same transaction.

CREATE TABLE employee_emergency_contacts (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    relationship TEXT NOT NULL,
    phone_encrypted TEXT NOT NULL,
    phone_last4 TEXT NOT NULL DEFAULT '',
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_eec_primary ON employee_emergency_contacts (employee_id) WHERE is_primary;

CREATE TABLE employee_payout_methods (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    method TEXT NOT NULL CHECK (method IN ('bank', 'bkash', 'nagad', 'rocket', 'cash')),
    account_name TEXT NOT NULL DEFAULT '',
    provider_name TEXT NOT NULL DEFAULT '',
    account_number_encrypted TEXT NOT NULL DEFAULT '',
    account_last4 TEXT NOT NULL DEFAULT '',
    routing_number_encrypted TEXT NOT NULL DEFAULT '',
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'superseded', 'rejected')),
    approval_id INTEGER REFERENCES approvals(id),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_epm_dual CHECK (approved_by IS NULL OR created_by IS NULL OR created_by <> approved_by),
    CONSTRAINT chk_epm_account CHECK (method = 'cash' OR account_number_encrypted <> '' OR status IN ('rejected', 'superseded'))
);
CREATE UNIQUE INDEX uq_epm_primary_active ON employee_payout_methods (employee_id) WHERE is_primary AND status = 'active';
CREATE TRIGGER trg_employee_payout_methods_no_delete BEFORE DELETE ON employee_payout_methods
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

-- Backfill: the legacy columns already hold ciphertext from encrypt_sensitive_field. Bank is primary when present.
INSERT INTO employee_payout_methods
    (employee_id, method, account_name, provider_name, account_number_encrypted, routing_number_encrypted, is_primary, status)
SELECT e.id, 'bank', e.bank_account_name, e.bank_name, e.bank_account_number, e.bank_routing_number, TRUE, 'active'
FROM employees e
WHERE e.bank_account_number <> '';
INSERT INTO employee_payout_methods (employee_id, method, account_number_encrypted, is_primary, status)
SELECT e.id, lower(e.wallet_provider), e.wallet_number, e.bank_account_number = '', 'active'
FROM employees e
WHERE e.wallet_number <> '' AND lower(e.wallet_provider) IN ('bkash', 'nagad', 'rocket');
-- account_last4 is filled by the worker step migrate_payout_last4(), which can decrypt.

CREATE TABLE goal_periods (
    id SERIAL PRIMARY KEY,
    label TEXT NOT NULL UNIQUE,
    starts_on DATE NOT NULL,
    ends_on DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('planned', 'active', 'closed')),
    CONSTRAINT chk_goal_period_range CHECK (ends_on >= starts_on)
);

CREATE TABLE goals (
    id SERIAL PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES goal_periods(id),
    parent_goal_id INTEGER REFERENCES goals(id),
    category TEXT NOT NULL CHECK (category IN ('sales', 'operations', 'department', 'people')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 3 AND 200),
    owner_user_id INTEGER REFERENCES users(id),
    department_id INTEGER REFERENCES departments(id),
    visibility TEXT NOT NULL DEFAULT 'company' CHECK (visibility IN ('company', 'department', 'private')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft', 'active', 'achieved', 'missed', 'archived')),
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_goals_not_own_parent CHECK (parent_goal_id IS NULL OR parent_goal_id <> id)
);

CREATE TABLE goal_key_results (
    id SERIAL PRIMARY KEY,
    goal_id INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    metric_key TEXT NOT NULL CHECK (metric_key ~ '^[a-z][a-z0-9_.]{2,60}$'),
    metric_params JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metric_params) = 'object'),
    unit TEXT NOT NULL CHECK (unit IN ('count', 'percent', 'bdt', 'usd', 'hours', 'minutes')),
    direction TEXT NOT NULL DEFAULT 'increase' CHECK (direction IN ('increase', 'decrease', 'maintain')),
    baseline_value NUMERIC(16,4) NOT NULL DEFAULT 0,
    target_value NUMERIC(16,4) NOT NULL,
    current_value NUMERIC(16,4),
    current_computed_at TIMESTAMPTZ,
    weight NUMERIC(5,2) NOT NULL DEFAULT 1 CHECK (weight > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_gkr_target CHECK (direction = 'maintain' OR target_value <> baseline_value)
);

CREATE TABLE goal_checkins (
    id BIGSERIAL PRIMARY KEY,
    key_result_id INTEGER NOT NULL REFERENCES goal_key_results(id),
    value NUMERIC(16,4) NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('auto', 'manual')),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 2000),
    confidence SMALLINT CHECK (confidence BETWEEN 1 AND 10),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_gc_manual_actor CHECK (source = 'auto' OR created_by IS NOT NULL)
);
CREATE INDEX idx_goal_checkins_kr ON goal_checkins (key_result_id, created_at DESC);
CREATE TRIGGER trg_goal_checkins_no_delete BEFORE DELETE ON goal_checkins
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_goal_checkins_no_update BEFORE UPDATE ON goal_checkins
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();
```

`metric_key` is a key into a Python registry (`app/goal_metrics.py`), never SQL text. The registry ships with `sales.mrr_usd`, `sales.deals_won`, `sales.pipeline_value_usd`, `sales.outreach_reply_rate`, `ops.videos_delivered`, `ops.sla_on_time_pct`, `ops.revision_rounds_avg`, `ops.sold_vs_consumed_hours`, `social.followers_delta` (manual feed until a social API adapter exists) and `manual`.

## 2.8 `048_work_management.sql`

```sql
-- 048_work_management.sql

CREATE TABLE milestones (
    id SERIAL PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 200),
    due_on DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'met', 'missed', 'cancelled')),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE internal_tasks (
    id SERIAL PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 300),
    description_md TEXT NOT NULL DEFAULT '' CHECK (length(description_md) <= 20000),
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'blocked', 'done', 'cancelled')),
    priority SMALLINT NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 4),
    assignee_employee_id INTEGER REFERENCES employees(id),
    start_on DATE,
    due_on DATE,
    estimate_minutes INTEGER CHECK (estimate_minutes >= 0),
    is_billable BOOLEAN NOT NULL DEFAULT FALSE,
    board_rank NUMERIC(20,10),
    created_by INTEGER REFERENCES users(id),
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_it_dates CHECK (due_on IS NULL OR start_on IS NULL OR due_on >= start_on),
    CONSTRAINT chk_it_done CHECK ((status = 'done') = (completed_at IS NOT NULL))
);
CREATE INDEX idx_internal_tasks_assignee ON internal_tasks (assignee_employee_id, status);

CREATE TABLE checklist_templates (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    deliverable_type TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE checklist_template_items (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE,
    pass_no SMALLINT NOT NULL CHECK (pass_no BETWEEN 1 AND 3),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 2 AND 200),
    is_required BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    UNIQUE (template_id, pass_no, label)
);

WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('YouTube long-form 3-pass QC', 'YouTube Video')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT t.id, v.pass_no, v.label, v.sort_order
FROM t, (VALUES
    (1, 'Export plays end to end with no black or flash frames', 10),
    (1, 'Audio loudness and peaks match the client delivery spec', 20),
    (1, 'Captions and on-screen text spell-checked', 30),
    (1, 'Brand kit applied: fonts, colours, lower thirds, end screen', 40),
    (2, 'Hook and pacing reviewed against the retention brief', 10),
    (2, 'Colour consistent across scenes and cameras', 20),
    (2, 'Music and stock licences recorded in the asset links', 30),
    (3, 'Client style memory rules checked', 10),
    (3, 'Export settings match the delivery spec', 20),
    (3, 'Review link permissions and expiry set correctly', 30)
) AS v(pass_no, label, sort_order);

ALTER TABLE deliverables
    ADD COLUMN IF NOT EXISTS priority SMALLINT NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS start_on DATE,
    ADD COLUMN IF NOT EXISTS milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS board_rank NUMERIC(20,10),
    ADD COLUMN IF NOT EXISTS checklist_template_id INTEGER REFERENCES checklist_templates(id);
ALTER TABLE deliverables ADD CONSTRAINT chk_deliverables_priority CHECK (priority BETWEEN 1 AND 4) NOT VALID;
ALTER TABLE deliverables VALIDATE CONSTRAINT chk_deliverables_priority;

CREATE TABLE deliverable_subtasks (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER REFERENCES deliverables(id) ON DELETE CASCADE,
    internal_task_id INTEGER REFERENCES internal_tasks(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 300),
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'done', 'cancelled')),
    assignee_employee_id INTEGER REFERENCES employees(id),
    due_on DATE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    CONSTRAINT chk_subtask_one_parent CHECK (num_nonnulls(deliverable_id, internal_task_id) = 1)
);
CREATE INDEX idx_subtasks_deliverable ON deliverable_subtasks (deliverable_id) WHERE deliverable_id IS NOT NULL;
CREATE INDEX idx_subtasks_task ON deliverable_subtasks (internal_task_id) WHERE internal_task_id IS NOT NULL;

CREATE TABLE deliverable_checklist_items (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id) ON DELETE CASCADE,
    template_item_id INTEGER REFERENCES checklist_template_items(id) ON DELETE SET NULL,
    pass_no SMALLINT NOT NULL CHECK (pass_no BETWEEN 1 AND 3),
    label TEXT NOT NULL,
    is_required BOOLEAN NOT NULL DEFAULT TRUE,
    revision_round INTEGER NOT NULL DEFAULT 0 CHECK (revision_round >= 0),
    checked_by INTEGER REFERENCES users(id),
    checked_at TIMESTAMPTZ,
    sort_order INTEGER NOT NULL DEFAULT 100,
    CONSTRAINT chk_dci_checked CHECK ((checked_by IS NULL) = (checked_at IS NULL))
);
CREATE UNIQUE INDEX uq_dci_item_round ON deliverable_checklist_items (deliverable_id, template_item_id, revision_round)
    WHERE template_item_id IS NOT NULL;

CREATE TABLE deliverable_qc_overrides (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id),
    revision_round INTEGER NOT NULL DEFAULT 0,
    unchecked_item_ids INTEGER[] NOT NULL,
    reason TEXT NOT NULL CHECK (length(btrim(reason)) >= 15),
    overridden_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TRIGGER trg_deliverable_qc_overrides_no_delete BEFORE DELETE ON deliverable_qc_overrides
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE OR REPLACE FUNCTION sz_work_ref_exists(p_kind TEXT, p_id INTEGER) RETURNS BOOLEAN AS $$
    SELECT CASE p_kind
        WHEN 'deliverable' THEN EXISTS (SELECT 1 FROM deliverables WHERE id = p_id)
        WHEN 'internal_task' THEN EXISTS (SELECT 1 FROM internal_tasks WHERE id = p_id)
        WHEN 'milestone' THEN EXISTS (SELECT 1 FROM milestones WHERE id = p_id)
        ELSE FALSE
    END;
$$ LANGUAGE sql STABLE;

CREATE TABLE task_dependencies (
    id SERIAL PRIMARY KEY,
    blocker_kind TEXT NOT NULL CHECK (blocker_kind IN ('deliverable', 'internal_task', 'milestone')),
    blocker_id INTEGER NOT NULL,
    blocked_kind TEXT NOT NULL CHECK (blocked_kind IN ('deliverable', 'internal_task', 'milestone')),
    blocked_id INTEGER NOT NULL,
    lag_working_days SMALLINT NOT NULL DEFAULT 0 CHECK (lag_working_days BETWEEN 0 AND 60),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (blocker_kind, blocker_id, blocked_kind, blocked_id),
    CONSTRAINT chk_dep_not_self CHECK (NOT (blocker_kind = blocked_kind AND blocker_id = blocked_id))
);
CREATE INDEX idx_dep_blocked ON task_dependencies (blocked_kind, blocked_id);

CREATE OR REPLACE FUNCTION sz_task_dependency_guard() RETURNS trigger AS $$
DECLARE
    creates_cycle BOOLEAN;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('task_dependencies'));
    IF NOT sz_work_ref_exists(NEW.blocker_kind, NEW.blocker_id)
       OR NOT sz_work_ref_exists(NEW.blocked_kind, NEW.blocked_id) THEN
        RAISE EXCEPTION 'Dependency references a missing work item';
    END IF;
    WITH RECURSIVE downstream(kind, ref_id, depth) AS (
        SELECT NEW.blocked_kind, NEW.blocked_id, 0
        UNION
        SELECT d.blocked_kind, d.blocked_id, w.depth + 1
        FROM task_dependencies d
        JOIN downstream w ON d.blocker_kind = w.kind AND d.blocker_id = w.ref_id
        WHERE w.depth < 200
    )
    SELECT EXISTS (SELECT 1 FROM downstream WHERE kind = NEW.blocker_kind AND ref_id = NEW.blocker_id)
    INTO creates_cycle;
    IF creates_cycle THEN
        RAISE EXCEPTION 'Dependency % % -> % % would create a cycle',
            NEW.blocker_kind, NEW.blocker_id, NEW.blocked_kind, NEW.blocked_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_task_dependencies_guard BEFORE INSERT OR UPDATE ON task_dependencies
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_guard();

CREATE OR REPLACE FUNCTION sz_task_dependency_cleanup() RETURNS trigger AS $$
BEGIN
    DELETE FROM task_dependencies
    WHERE (blocker_kind = TG_ARGV[0] AND blocker_id = OLD.id)
       OR (blocked_kind = TG_ARGV[0] AND blocked_id = OLD.id);
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_deliverables_dep_cleanup AFTER DELETE ON deliverables
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('deliverable');
CREATE TRIGGER trg_internal_tasks_dep_cleanup AFTER DELETE ON internal_tasks
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('internal_task');
CREATE TRIGGER trg_milestones_dep_cleanup AFTER DELETE ON milestones
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('milestone');

CREATE TABLE time_entries (
    id BIGSERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    deliverable_id INTEGER REFERENCES deliverables(id),
    internal_task_id INTEGER REFERENCES internal_tasks(id),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    duration_seconds INTEGER GENERATED ALWAYS AS (
        CASE WHEN ended_at IS NULL THEN NULL ELSE EXTRACT(EPOCH FROM (ended_at - started_at))::INTEGER END
    ) STORED,
    source TEXT NOT NULL DEFAULT 'timer' CHECK (source IN ('timer', 'manual', 'legacy_log_hours')),
    is_billable BOOLEAN NOT NULL DEFAULT TRUE,
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
    voided_reason TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_te_one_target CHECK (num_nonnulls(deliverable_id, internal_task_id) <= 1),
    CONSTRAINT chk_te_order CHECK (ended_at IS NULL OR ended_at > started_at),
    CONSTRAINT chk_te_max_span CHECK (ended_at IS NULL OR ended_at - started_at <= INTERVAL '16 hours'),
    CONSTRAINT chk_te_void_reason CHECK (status <> 'voided' OR length(btrim(voided_reason)) >= 5)
);
CREATE UNIQUE INDEX uq_time_entries_one_running ON time_entries (employee_id) WHERE ended_at IS NULL AND status = 'active';
CREATE INDEX idx_time_entries_deliverable ON time_entries (deliverable_id) WHERE status = 'active';
CREATE INDEX idx_time_entries_employee_day ON time_entries (employee_id, started_at);
CREATE TRIGGER trg_time_entries_no_delete BEFORE DELETE ON time_entries
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE VIEW v_deliverable_time_in_status AS
SELECT
    ds.deliverable_id,
    ds.to_stage AS stage,
    ds.created_at AS entered_at,
    LEAD(ds.created_at) OVER w AS left_at,
    EXTRACT(EPOCH FROM (COALESCE(LEAD(ds.created_at) OVER w, NOW()) - ds.created_at))::BIGINT AS seconds_in_stage,
    (LEAD(ds.created_at) OVER w IS NULL) AS is_current
FROM deliverable_stages ds
WINDOW w AS (PARTITION BY ds.deliverable_id ORDER BY ds.created_at, ds.id);

CREATE TABLE saved_views (
    id SERIAL PRIMARY KEY,
    module_key TEXT NOT NULL REFERENCES app_modules(module_key),
    view_type TEXT NOT NULL CHECK (view_type IN ('board', 'list', 'table', 'gantt', 'calendar')),
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 80),
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'role', 'everyone')),
    shared_role_id INTEGER REFERENCES roles(id),
    config_json JSONB NOT NULL CHECK (jsonb_typeof(config_json) = 'object' AND octet_length(config_json::TEXT) <= 16384),
    config_schema_version SMALLINT NOT NULL DEFAULT 1,
    is_default_for_owner BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_sv_role CHECK ((visibility = 'role') = (shared_role_id IS NOT NULL))
);
CREATE UNIQUE INDEX uq_saved_views_default ON saved_views (owner_user_id, module_key, view_type) WHERE is_default_for_owner;

CREATE TABLE work_templates (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    project_type TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE work_template_items (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES work_templates(id) ON DELETE CASCADE,
    item_key TEXT NOT NULL CHECK (item_key ~ '^[a-z0-9_]{1,40}$'),
    item_kind TEXT NOT NULL CHECK (item_kind IN ('deliverable', 'internal_task', 'milestone', 'subtask')),
    parent_item_key TEXT,
    title TEXT NOT NULL,
    deliverable_type TEXT NOT NULL DEFAULT '',
    offset_working_days SMALLINT NOT NULL DEFAULT 0 CHECK (offset_working_days BETWEEN 0 AND 365),
    duration_working_days SMALLINT NOT NULL DEFAULT 1 CHECK (duration_working_days BETWEEN 0 AND 120),
    depends_on_item_keys TEXT[] NOT NULL DEFAULT '{}',
    checklist_template_id INTEGER REFERENCES checklist_templates(id),
    estimated_hours NUMERIC(6,2) NOT NULL DEFAULT 0 CHECK (estimated_hours >= 0),
    sort_order INTEGER NOT NULL DEFAULT 100,
    UNIQUE (template_id, item_key),
    CONSTRAINT chk_wti_subtask_parent CHECK ((item_kind = 'subtask') = (parent_item_key IS NOT NULL))
);

ALTER TABLE wiki_pages
    ADD COLUMN IF NOT EXISTS parent_id INTEGER REFERENCES wiki_pages(id),
    ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 100,
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE wiki_pages ADD CONSTRAINT chk_wiki_not_own_parent CHECK (parent_id IS NULL OR parent_id <> id);

CREATE OR REPLACE FUNCTION sz_wiki_tree_guard() RETURNS trigger AS $$
DECLARE
    loop_hits INTEGER;
    ancestor_count INTEGER;
BEGIN
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    WITH RECURSIVE up(id, parent_id, depth) AS (
        SELECT id, parent_id, 1 FROM wiki_pages WHERE id = NEW.parent_id
        UNION ALL
        SELECT w.id, w.parent_id, up.depth + 1
        FROM wiki_pages w JOIN up ON w.id = up.parent_id
        WHERE up.depth < 10
    )
    SELECT COUNT(*) FILTER (WHERE up.id = NEW.id), COALESCE(MAX(up.depth), 0)
    INTO loop_hits, ancestor_count
    FROM up;
    IF loop_hits > 0 THEN
        RAISE EXCEPTION 'Wiki page % cannot be its own ancestor', NEW.id;
    END IF;
    IF ancestor_count > 4 THEN
        RAISE EXCEPTION 'Wiki nesting is limited to 5 levels';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_wiki_pages_tree_guard BEFORE INSERT OR UPDATE OF parent_id ON wiki_pages
    FOR EACH ROW EXECUTE FUNCTION sz_wiki_tree_guard();

CREATE TABLE wiki_page_links (
    id SERIAL PRIMARY KEY,
    page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    deliverable_type TEXT,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    stage_key TEXT,
    CONSTRAINT chk_wpl_target CHECK (num_nonnulls(deliverable_type, client_id, stage_key) >= 1)
);
CREATE INDEX idx_wpl_type ON wiki_page_links (deliverable_type) WHERE deliverable_type IS NOT NULL;
CREATE INDEX idx_wpl_client ON wiki_page_links (client_id) WHERE client_id IS NOT NULL;
```

Moving a page with children: the API also checks `ancestor_count(new parent) + subtree_height(page) <= 5` before the update, because the trigger only sees the moved row.

## 2.9 `049_automation_v2_integrations.sql`

```sql
-- 049_automation_v2_integrations.sql
-- v1 rules (single action) keep working. v2 rules carry a condition tree and up to 6 chained actions.

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'automation_rules'::regclass AND contype = 'c'
          AND (pg_get_constraintdef(oid) LIKE '%trigger_event%' OR pg_get_constraintdef(oid) LIKE '%action_type%')
    LOOP
        EXECUTE format('ALTER TABLE automation_rules DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

ALTER TABLE automation_rules
    ADD COLUMN IF NOT EXISTS engine_version SMALLINT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS trigger_config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS actions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS max_runs_per_hour INTEGER NOT NULL DEFAULT 120,
    ADD COLUMN IF NOT EXISTS last_fired_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS updated_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE automation_rules ALTER COLUMN action_type DROP NOT NULL;

ALTER TABLE automation_rules
    ADD CONSTRAINT chk_ar_engine_version CHECK (engine_version IN (1, 2)),
    ADD CONSTRAINT chk_ar_trigger_event CHECK (trigger_event ~ '^[a-z_]+\.[a-z_]+$'),
    ADD CONSTRAINT chk_ar_v1_action CHECK (engine_version = 2 OR action_type IN
        ('notify_slack', 'notify_discord', 'notify_telegram', 'send_email', 'create_activity', 'webhook_post')),
    ADD CONSTRAINT chk_ar_v2_actions CHECK (engine_version = 1 OR (
        jsonb_typeof(actions_json) = 'array' AND jsonb_array_length(actions_json) BETWEEN 1 AND 6)),
    ADD CONSTRAINT chk_ar_rate CHECK (max_runs_per_hour BETWEEN 1 AND 3600);

ALTER TABLE automation_runs
    ADD COLUMN IF NOT EXISTS current_step SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS chain_depth SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE automation_runs ADD CONSTRAINT chk_automation_runs_chain_depth CHECK (chain_depth BETWEEN 0 AND 3);

CREATE TABLE automation_run_steps (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES automation_runs(id) ON DELETE CASCADE,
    step_no SMALLINT NOT NULL CHECK (step_no BETWEEN 1 AND 6),
    action_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'skipped', 'failed', 'dead_letter')),
    attempt INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    output_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_error TEXT NOT NULL DEFAULT '' CHECK (length(last_error) <= 1000),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    UNIQUE (run_id, step_no)
);

CREATE TABLE inbound_webhook_endpoints (
    id SERIAL PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9-]{16,64}$'),
    label TEXT NOT NULL,
    secret_encrypted TEXT NOT NULL,
    replay_window_seconds INTEGER NOT NULL DEFAULT 300 CHECK (replay_window_seconds BETWEEN 30 AND 900),
    allowed_cidrs CIDR[] NOT NULL DEFAULT '{}',
    max_body_bytes INTEGER NOT NULL DEFAULT 65536 CHECK (max_body_bytes BETWEEN 1024 AND 262144),
    payload_schema_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    last_received_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rotated_at TIMESTAMPTZ
);

CREATE TABLE external_object_links (
    id BIGSERIAL PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('clickup', 'google_calendar', 'outlook_365', 'frameio')),
    external_id TEXT NOT NULL CHECK (length(external_id) BETWEEN 1 AND 200),
    external_container_id TEXT NOT NULL DEFAULT '',
    entity_kind TEXT NOT NULL CHECK (entity_kind IN ('deliverable', 'internal_task', 'milestone', 'calendar_event')),
    entity_id INTEGER NOT NULL,
    remote_updated_at TIMESTAMPTZ,
    local_synced_sha256 TEXT NOT NULL DEFAULT '',
    remote_synced_sha256 TEXT NOT NULL DEFAULT '',
    last_direction TEXT CHECK (last_direction IN ('push', 'pull')),
    last_synced_at TIMESTAMPTZ,
    sync_state TEXT NOT NULL DEFAULT 'linked' CHECK (sync_state IN ('linked', 'conflict', 'unlinked', 'error')),
    last_error TEXT NOT NULL DEFAULT '',
    UNIQUE (provider, external_id),
    UNIQUE (provider, entity_kind, entity_id)
);

CREATE TABLE clickup_list_bindings (
    id SERIAL PRIMARY KEY,
    clickup_list_id TEXT NOT NULL UNIQUE CHECK (clickup_list_id ~ '^[0-9A-Za-z_-]{1,40}$'),
    project_id INTEGER REFERENCES projects(id),
    status_map_json JSONB NOT NULL CHECK (jsonb_typeof(status_map_json) = 'object'),
    field_map_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    direction TEXT NOT NULL DEFAULT 'two_way' CHECK (direction IN ('pull_only', 'push_only', 'two_way')),
    conflict_policy TEXT NOT NULL DEFAULT 'erp_wins' CHECK (conflict_policy IN ('erp_wins', 'clickup_wins', 'manual')),
    webhook_id TEXT NOT NULL DEFAULT '',
    webhook_secret_encrypted TEXT NOT NULL DEFAULT '',
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    last_full_sync_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

## 2.10 `050_crm_ai_outreach.sql`

```sql
-- 050_crm_ai_outreach.sql

CREATE TABLE organizations (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 200),
    kind TEXT NOT NULL DEFAULT 'creator' CHECK (kind IN ('creator', 'brand', 'agency', 'media_company', 'other')),
    primary_domain TEXT CHECK (primary_domain IS NULL OR primary_domain ~ '^[a-z0-9.-]+\.[a-z]{2,}$'),
    youtube_channel_id TEXT CHECK (youtube_channel_id IS NULL OR youtube_channel_id ~ '^UC[A-Za-z0-9_-]{22}$'),
    channel_url TEXT NOT NULL DEFAULT '' CHECK (channel_url = '' OR channel_url ~* '^https://'),
    subscriber_count BIGINT CHECK (subscriber_count >= 0),
    subscriber_tier TEXT GENERATED ALWAYS AS (CASE
        WHEN subscriber_count IS NULL THEN 'unknown'
        WHEN subscriber_count < 10000 THEN 'nano'
        WHEN subscriber_count < 100000 THEN 'micro'
        WHEN subscriber_count < 1000000 THEN 'mid'
        WHEN subscriber_count < 10000000 THEN 'macro'
        ELSE 'mega' END) STORED,
    niche TEXT NOT NULL DEFAULT '',
    upload_cadence_per_month NUMERIC(6,2) CHECK (upload_cadence_per_month >= 0),
    avg_video_minutes NUMERIC(6,2) CHECK (avg_video_minutes >= 0),
    country_code CHAR(2) CHECK (country_code IS NULL OR country_code ~ '^[A-Z]{2}$'),
    owner_user_id INTEGER REFERENCES users(id),
    source TEXT NOT NULL DEFAULT 'manual',
    lifecycle TEXT NOT NULL DEFAULT 'prospect'
        CHECK (lifecycle IN ('prospect', 'active_client', 'past_client', 'partner', 'disqualified')),
    ltv_bdt NUMERIC(14,2) NOT NULL DEFAULT 0.00 CHECK (ltv_bdt >= 0),
    ltv_computed_at TIMESTAMPTZ,
    metrics_refreshed_at TIMESTAMPTZ,
    legacy_client_id INTEGER UNIQUE REFERENCES clients(id),
    merged_into_id INTEGER REFERENCES organizations(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_org_not_merged_self CHECK (merged_into_id IS NULL OR merged_into_id <> id)
);
CREATE UNIQUE INDEX uq_org_domain ON organizations (primary_domain) WHERE primary_domain IS NOT NULL AND merged_into_id IS NULL;
CREATE UNIQUE INDEX uq_org_youtube ON organizations (youtube_channel_id) WHERE youtube_channel_id IS NOT NULL AND merged_into_id IS NULL;
CREATE INDEX idx_org_name ON organizations (lower(name));

CREATE TABLE crm_people (
    id SERIAL PRIMARY KEY,
    full_name TEXT NOT NULL CHECK (length(btrim(full_name)) BETWEEN 1 AND 200),
    email TEXT NOT NULL DEFAULT '' CHECK (email = '' OR (email ~ '^[^@[:space:]]+@[^@[:space:]]+$' AND length(email) <= 254)),
    email_lower TEXT GENERATED ALWAYS AS (NULLIF(lower(email), '')) STORED,
    phone TEXT NOT NULL DEFAULT '',
    role_title TEXT NOT NULL DEFAULT '',
    social_handles JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(social_handles) = 'object'),
    timezone TEXT NOT NULL DEFAULT '',
    consent_basis TEXT NOT NULL DEFAULT 'legitimate_interest'
        CHECK (consent_basis IN ('legitimate_interest', 'consent', 'contract', 'none')),
    email_unverified BOOLEAN NOT NULL DEFAULT TRUE,
    legacy_contact_id INTEGER UNIQUE REFERENCES contacts(id),
    merged_into_id INTEGER REFERENCES crm_people(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_people_email ON crm_people (email_lower) WHERE email_lower IS NOT NULL AND merged_into_id IS NULL;

CREATE TABLE organization_people (
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES crm_people(id) ON DELETE CASCADE,
    relationship TEXT NOT NULL DEFAULT 'contact'
        CHECK (relationship IN ('owner', 'manager', 'producer', 'editor', 'finance', 'contact')),
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (organization_id, person_id)
);
CREATE UNIQUE INDEX uq_org_people_primary ON organization_people (organization_id) WHERE is_primary;

-- Backfill: one organization per client, people from client contacts. clients.company_name and contacts.full_name
-- have no length or blank check today, so names are trimmed, cut to 200 and a blank client name gets a placeholder.
INSERT INTO organizations (name, kind, lifecycle, source, legacy_client_id)
SELECT COALESCE(NULLIF(left(btrim(c.company_name), 200), ''), 'Client #' || c.id), 'creator',
       CASE WHEN c.status = 'churned' THEN 'past_client' ELSE 'active_client' END,
       'client_backfill', c.id
FROM clients c
ON CONFLICT (legacy_client_id) DO NOTHING;

ALTER TABLE clients ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id);
UPDATE clients c SET organization_id = o.id FROM organizations o WHERE o.legacy_client_id = c.id AND c.organization_id IS NULL;

-- The legacy channels table (migration 002) already holds one or more channel URLs per client. Take the largest.
UPDATE organizations o
SET channel_url = ch.channel_url,
    subscriber_count = NULLIF(ch.subscriber_count, 0)
FROM (
    SELECT DISTINCT ON (client_id) client_id, channel_url, subscriber_count
    FROM channels
    WHERE platform = 'YouTube' AND channel_url ~* '^https://'
    ORDER BY client_id, subscriber_count DESC, id
) ch
WHERE o.legacy_client_id = ch.client_id AND o.channel_url = '';

INSERT INTO crm_people (full_name, email, phone, role_title, email_unverified, legacy_contact_id)
SELECT left(btrim(ct.full_name), 200),
       CASE WHEN ct.email ~ '^[^@[:space:]]+@[^@[:space:]]+$' AND length(ct.email) <= 254 THEN ct.email ELSE '' END,
       ct.phone, ct.role_title, FALSE, ct.id
FROM contacts ct
WHERE length(btrim(ct.full_name)) >= 1
ON CONFLICT DO NOTHING;

INSERT INTO organization_people (organization_id, person_id, is_primary)
SELECT c.organization_id, p.id, FALSE
FROM contacts ct
JOIN clients c ON c.id = ct.client_id
JOIN crm_people p ON p.legacy_contact_id = ct.id
   OR (p.email_lower IS NOT NULL AND p.email_lower = NULLIF(lower(ct.email), ''))
WHERE c.organization_id IS NOT NULL
ON CONFLICT DO NOTHING;
-- Primary flags are set by the app's first dedupe pass, which can pick one per organization safely.

CREATE TABLE crm_pipelines (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_crm_pipelines_default ON crm_pipelines ((TRUE)) WHERE is_default;

CREATE TABLE crm_pipeline_stages (
    pipeline_id INTEGER NOT NULL REFERENCES crm_pipelines(id),
    stage_key TEXT NOT NULL CHECK (stage_key ~ '^[a-z][a-z0-9_]{1,30}$'),
    label TEXT NOT NULL,
    sort_order SMALLINT NOT NULL,
    probability_pct SMALLINT NOT NULL CHECK (probability_pct BETWEEN 0 AND 100),
    max_age_days SMALLINT CHECK (max_age_days > 0),
    requires_next_action BOOLEAN NOT NULL DEFAULT TRUE,
    required_fields TEXT[] NOT NULL DEFAULT '{}',
    outcome TEXT NOT NULL DEFAULT 'open' CHECK (outcome IN ('open', 'won', 'lost')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (pipeline_id, stage_key),
    CONSTRAINT chk_cps_outcome_probability CHECK (
        (outcome = 'won' AND probability_pct = 100) OR (outcome = 'lost' AND probability_pct = 0) OR outcome = 'open')
);

INSERT INTO crm_pipelines (name, is_default) VALUES ('Creator Sales', TRUE) ON CONFLICT (name) DO NOTHING;
INSERT INTO crm_pipeline_stages
    (pipeline_id, stage_key, label, sort_order, probability_pct, max_age_days, requires_next_action, required_fields, outcome)
SELECT p.id, v.stage_key, v.label, v.sort_order, v.probability_pct, v.max_age_days, v.requires_next_action, v.required_fields, v.outcome
FROM crm_pipelines p
CROSS JOIN (VALUES
    ('new', 'New', 1, 5, 3, TRUE, ARRAY[]::TEXT[], 'open'),
    ('discovery', 'Discovery', 2, 15, 7, TRUE, ARRAY[]::TEXT[], 'open'),
    ('proposal', 'Proposal', 3, 40, 10, TRUE, ARRAY['organization_id', 'estimated_budget'], 'open'),
    ('negotiation', 'Negotiation', 4, 60, 10, TRUE, ARRAY['organization_id', 'estimated_budget'], 'open'),
    ('deposit_paid', 'Deposit Paid', 5, 90, 5, TRUE, ARRAY['organization_id'], 'open'),
    ('won', 'Won', 6, 100, NULL, FALSE, ARRAY['organization_id'], 'won'),
    ('lost', 'Lost', 7, 0, NULL, FALSE, ARRAY['lost_reason'], 'lost')
) AS v(stage_key, label, sort_order, probability_pct, max_age_days, requires_next_action, required_fields, outcome)
WHERE p.name = 'Creator Sales'
ON CONFLICT DO NOTHING;

ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id),
    ADD COLUMN IF NOT EXISTS primary_person_id INTEGER REFERENCES crm_people(id),
    ADD COLUMN IF NOT EXISTS pipeline_id INTEGER REFERENCES crm_pipelines(id),
    ADD COLUMN IF NOT EXISTS stage_entered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS won_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lost_at TIMESTAMPTZ;
UPDATE leads SET pipeline_id = (SELECT id FROM crm_pipelines WHERE is_default) WHERE pipeline_id IS NULL;
UPDATE leads SET stage_entered_at = updated_at;
UPDATE leads l SET organization_id = c.organization_id
FROM clients c WHERE c.id = l.converted_client_id AND l.organization_id IS NULL;
ALTER TABLE leads ALTER COLUMN pipeline_id SET NOT NULL;

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'leads'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%stage%' AND pg_get_constraintdef(oid) LIKE '%discovery%'
    LOOP
        EXECUTE format('ALTER TABLE leads DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE leads ADD CONSTRAINT fk_leads_pipeline_stage
    FOREIGN KEY (pipeline_id, stage) REFERENCES crm_pipeline_stages (pipeline_id, stage_key) NOT VALID;
ALTER TABLE leads VALIDATE CONSTRAINT fk_leads_pipeline_stage;
CREATE INDEX IF NOT EXISTS idx_leads_org ON leads (organization_id);
CREATE INDEX IF NOT EXISTS idx_leads_pipeline_stage ON leads (pipeline_id, stage, stage_entered_at);

CREATE TABLE lead_stage_history (
    id BIGSERIAL PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    from_stage TEXT,
    to_stage TEXT NOT NULL,
    changed_by INTEGER REFERENCES users(id),
    next_action TEXT NOT NULL DEFAULT '',
    next_action_due DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_lsh_lead ON lead_stage_history (lead_id, created_at);
INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, created_at)
SELECT id, NULL, stage, created_at FROM leads;

CREATE TABLE lead_scoring_rules (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    attribute TEXT NOT NULL CHECK (attribute ~ '^[a-z][a-z0-9_.]{1,60}$'),
    operator TEXT NOT NULL CHECK (operator IN ('eq', 'neq', 'in', 'gte', 'lte', 'contains', 'exists')),
    value_json JSONB NOT NULL DEFAULT 'null'::jsonb,
    points SMALLINT NOT NULL CHECK (points BETWEEN -100 AND 100),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE lead_score_snapshots (
    id BIGSERIAL PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    score SMALLINT NOT NULL CHECK (score BETWEEN 0 AND 100),
    breakdown_json JSONB NOT NULL CHECK (jsonb_typeof(breakdown_json) = 'array'),
    rules_sha256 TEXT NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_lss_lead ON lead_score_snapshots (lead_id, computed_at DESC);

CREATE TABLE crm_dedupe_candidates (
    id BIGSERIAL PRIMARY KEY,
    entity_kind TEXT NOT NULL CHECK (entity_kind IN ('organization', 'person', 'lead')),
    left_id INTEGER NOT NULL,
    right_id INTEGER NOT NULL,
    match_key TEXT NOT NULL CHECK (match_key IN ('email', 'domain', 'youtube_channel_id', 'channel_url')),
    match_value TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'merged', 'dismissed')),
    decided_by INTEGER REFERENCES users(id),
    decided_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (entity_kind, left_id, right_id, match_key),
    CONSTRAINT chk_dedupe_order CHECK (left_id < right_id),
    CONSTRAINT chk_dedupe_decided CHECK (status = 'open' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL))
);

CREATE TABLE outreach_mailboxes (
    id SERIAL PRIMARY KEY,
    email_address TEXT NOT NULL UNIQUE CHECK (email_address ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
    display_name TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL CHECK (provider IN ('gmail_oauth', 'imap_smtp', 'resend')),
    sending_domain TEXT NOT NULL CHECK (sending_domain ~ '^[a-z0-9.-]+\.[a-z]{2,}$'),
    credentials_encrypted TEXT NOT NULL DEFAULT '',
    daily_cap SMALLINT NOT NULL DEFAULT 20 CHECK (daily_cap BETWEEN 1 AND 500),
    ramp_target_cap SMALLINT NOT NULL DEFAULT 40 CHECK (ramp_target_cap BETWEEN 1 AND 500),
    ramp_step_per_day SMALLINT NOT NULL DEFAULT 5 CHECK (ramp_step_per_day BETWEEN 0 AND 50),
    send_window_start TIME NOT NULL DEFAULT '09:00',
    send_window_end TIME NOT NULL DEFAULT '17:00',
    send_window_tz TEXT NOT NULL DEFAULT 'America/New_York',
    min_gap_seconds INTEGER NOT NULL DEFAULT 120 CHECK (min_gap_seconds BETWEEN 30 AND 3600),
    imap_uidvalidity BIGINT,
    imap_last_uid BIGINT,
    last_sync_at TIMESTAMPTZ,
    health TEXT NOT NULL DEFAULT 'unknown' CHECK (health IN ('unknown', 'healthy', 'warning', 'paused')),
    paused_reason TEXT NOT NULL DEFAULT '',
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_om_window CHECK (send_window_end > send_window_start),
    CONSTRAINT chk_om_ramp CHECK (daily_cap <= ramp_target_cap)
);

CREATE TABLE outreach_send_counters (
    mailbox_id INTEGER NOT NULL REFERENCES outreach_mailboxes(id),
    send_date DATE NOT NULL,
    sent_count SMALLINT NOT NULL DEFAULT 0 CHECK (sent_count >= 0),
    last_sent_at TIMESTAMPTZ,
    PRIMARY KEY (mailbox_id, send_date)
);

CREATE TABLE outreach_dns_checks (
    id BIGSERIAL PRIMARY KEY,
    domain TEXT NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    spf_status TEXT NOT NULL CHECK (spf_status IN ('pass', 'warn', 'fail')),
    dkim_status TEXT NOT NULL CHECK (dkim_status IN ('pass', 'warn', 'fail')),
    dmarc_status TEXT NOT NULL CHECK (dmarc_status IN ('pass', 'warn', 'fail')),
    mx_status TEXT NOT NULL CHECK (mx_status IN ('pass', 'warn', 'fail')),
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX idx_outreach_dns_domain ON outreach_dns_checks (domain, checked_at DESC);

CREATE TABLE email_threads (
    id BIGSERIAL PRIMARY KEY,
    mailbox_id INTEGER NOT NULL REFERENCES outreach_mailboxes(id),
    provider_thread_id TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
    person_id INTEGER REFERENCES crm_people(id) ON DELETE SET NULL,
    last_message_at TIMESTAMPTZ,
    category TEXT CHECK (category IN ('interested', 'objection', 'ooo', 'unsubscribe', 'bounce', 'other')),
    category_source TEXT CHECK (category_source IN ('rule', 'ai', 'human')),
    needs_reply BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (mailbox_id, provider_thread_id),
    CONSTRAINT chk_et_category_source CHECK ((category IS NULL) = (category_source IS NULL))
);
CREATE INDEX idx_email_threads_inbox ON email_threads (needs_reply, last_message_at DESC);

CREATE TABLE email_messages (
    id BIGSERIAL PRIMARY KEY,
    thread_id BIGINT NOT NULL REFERENCES email_threads(id) ON DELETE CASCADE,
    rfc_message_id TEXT NOT NULL CHECK (length(rfc_message_id) BETWEEN 3 AND 998),
    direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    from_email TEXT NOT NULL,
    to_emails TEXT[] NOT NULL DEFAULT '{}',
    sent_at TIMESTAMPTZ NOT NULL,
    snippet TEXT NOT NULL DEFAULT '' CHECK (length(snippet) <= 500),
    body_text TEXT NOT NULL DEFAULT '' CHECK (length(body_text) <= 50000),
    is_auto_reply BOOLEAN NOT NULL DEFAULT FALSE,
    is_bounce BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (thread_id, rfc_message_id)
);

CREATE TABLE ai_jobs (
    id BIGSERIAL PRIMARY KEY,
    job_type TEXT NOT NULL CHECK (job_type IN ('lead_enrichment', 'channel_audit', 'outreach_draft', 'followup_draft',
        'revision_summary', 'chatter_summary', 'reply_classification')),
    entity_kind TEXT NOT NULL CHECK (entity_kind IN ('lead', 'organization', 'person', 'deliverable', 'email_thread')),
    entity_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'awaiting_review', 'approved',
        'rejected', 'failed', 'cancelled', 'fallback_done')),
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    prompt_template_key TEXT NOT NULL,
    prompt_template_version SMALLINT NOT NULL DEFAULT 1,
    input_sha256 TEXT NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    output_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence_urls TEXT[] NOT NULL DEFAULT '{}',
    fit_score SMALLINT CHECK (fit_score BETWEEN 0 AND 100),
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_usd_micros BIGINT NOT NULL DEFAULT 0 CHECK (cost_usd_micros >= 0),
    attempts SMALLINT NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '' CHECK (length(last_error) <= 1000),
    requested_by INTEGER REFERENCES users(id),
    reviewed_by INTEGER REFERENCES users(id),
    reviewed_at TIMESTAMPTZ,
    review_note TEXT NOT NULL DEFAULT '',
    lease_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    CONSTRAINT chk_ai_review CHECK (status NOT IN ('approved', 'rejected') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL))
);
CREATE UNIQUE INDEX uq_ai_jobs_inflight ON ai_jobs (job_type, entity_kind, entity_id, input_sha256)
    WHERE status IN ('queued', 'running', 'awaiting_review');
CREATE INDEX idx_ai_jobs_queue ON ai_jobs (status, created_at) WHERE status IN ('queued', 'running', 'awaiting_review');
CREATE INDEX idx_ai_jobs_month_cost ON ai_jobs (created_at) WHERE cost_usd_micros > 0;

CREATE TABLE outreach_drafts (
    id BIGSERIAL PRIMARY KEY,
    ai_job_id BIGINT REFERENCES ai_jobs(id),
    lead_id INTEGER REFERENCES leads(id),
    person_id INTEGER REFERENCES crm_people(id),
    mailbox_id INTEGER REFERENCES outreach_mailboxes(id),
    enrollment_id INTEGER REFERENCES email_sequence_enrollments(id),
    channel TEXT NOT NULL DEFAULT 'email'
        CHECK (channel IN ('email', 'linkedin_manual', 'instagram_manual', 'youtube_comment_manual')),
    subject TEXT NOT NULL DEFAULT '' CHECK (length(subject) <= 300),
    body_text TEXT NOT NULL CHECK (length(body_text) BETWEEN 1 AND 20000),
    origin TEXT NOT NULL CHECK (origin IN ('ai', 'template', 'human')),
    status TEXT NOT NULL DEFAULT 'pending_review'
        CHECK (status IN ('pending_review', 'approved', 'rejected', 'queued', 'sent', 'failed', 'cancelled')),
    approved_by INTEGER REFERENCES users(id),
    approved_at TIMESTAMPTZ,
    approved_content_sha256 TEXT CHECK (approved_content_sha256 IS NULL OR approved_content_sha256 ~ '^[0-9a-f]{64}$'),
    created_by INTEGER REFERENCES users(id),
    sent_at TIMESTAMPTZ,
    email_delivery_id BIGINT REFERENCES email_deliveries(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_od_send_needs_approval CHECK (status NOT IN ('approved', 'queued', 'sent')
        OR (approved_by IS NOT NULL AND approved_at IS NOT NULL AND approved_content_sha256 IS NOT NULL)),
    CONSTRAINT chk_od_sent_has_delivery CHECK (status <> 'sent' OR channel <> 'email' OR email_delivery_id IS NOT NULL)
);
CREATE INDEX idx_outreach_drafts_queue ON outreach_drafts (status, created_at) WHERE status IN ('pending_review', 'approved', 'queued');

-- Any edit to an approved draft's content sends it back for review.
CREATE OR REPLACE FUNCTION sz_outreach_draft_reapproval() RETURNS trigger AS $$
BEGIN
    IF (NEW.subject IS DISTINCT FROM OLD.subject OR NEW.body_text IS DISTINCT FROM OLD.body_text)
       AND OLD.status IN ('approved', 'queued') THEN
        NEW.status := 'pending_review';
        NEW.approved_by := NULL;
        NEW.approved_at := NULL;
        NEW.approved_content_sha256 := NULL;
    END IF;
    IF OLD.status IN ('sent', 'rejected', 'cancelled')
       AND (NEW.subject IS DISTINCT FROM OLD.subject OR NEW.body_text IS DISTINCT FROM OLD.body_text) THEN
        RAISE EXCEPTION 'Draft % is closed', OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_outreach_drafts_reapproval BEFORE UPDATE ON outreach_drafts
    FOR EACH ROW EXECUTE FUNCTION sz_outreach_draft_reapproval();

ALTER TABLE email_sequences
    ADD COLUMN IF NOT EXISTS stop_on_reply BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS stop_on_bounce BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS mailbox_pool INTEGER[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS require_draft_approval BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE email_sequence_enrollments
    ADD COLUMN IF NOT EXISTS mailbox_id INTEGER REFERENCES outreach_mailboxes(id),
    ADD COLUMN IF NOT EXISTS thread_id BIGINT REFERENCES email_threads(id),
    ADD COLUMN IF NOT EXISTS stopped_reason TEXT NOT NULL DEFAULT '';

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'email_sequence_enrollments'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%status%' AND pg_get_constraintdef(oid) LIKE '%replied%'
    LOOP
        EXECUTE format('ALTER TABLE email_sequence_enrollments DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE email_sequence_enrollments ADD CONSTRAINT email_sequence_enrollments_status_check
    CHECK (status IN ('active', 'paused', 'completed', 'replied', 'unsubscribed', 'bounced', 'stopped'));

-- Custom fields on the new record types, plus user and record-reference field types (01-competitive-matrix 1.1, 1.3).
-- The entity list keeps every value app/settings_engine.py VALID_CUSTOM_FIELD_ENTITIES accepts today, including 'contract'.
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'custom_field_definitions'::regclass AND contype = 'c'
          AND (pg_get_constraintdef(oid) LIKE '%entity_type%' OR pg_get_constraintdef(oid) LIKE '%field_type%')
    LOOP
        EXECUTE format('ALTER TABLE custom_field_definitions DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE custom_field_definitions ADD COLUMN IF NOT EXISTS ref_entity_kind TEXT;
ALTER TABLE custom_field_definitions ADD CONSTRAINT chk_cfd_entity_type CHECK (entity_type IN (
    'lead', 'client', 'contract', 'project', 'deliverable', 'asset', 'ticket',
    'organization', 'person', 'internal_task', 'employee'));
ALTER TABLE custom_field_definitions ADD CONSTRAINT chk_cfd_field_type CHECK (field_type IN (
    'text', 'number', 'select', 'date', 'boolean', 'url', 'user', 'record_ref'));
ALTER TABLE custom_field_definitions ADD CONSTRAINT chk_cfd_ref_kind CHECK (
    (field_type = 'record_ref') = (ref_entity_kind IS NOT NULL)
    AND (ref_entity_kind IS NULL OR ref_entity_kind IN ('organization', 'person', 'lead')));
-- Code that must change in the same PR: VALID_CUSTOM_FIELD_ENTITIES in app/settings_engine.py:803,
-- the hardcoded field type tuple in app/blueprints/settings_api.py:104, and validate_custom_values
-- (app/settings_engine.py:834), which checks 'user' values against active users.id and 'record_ref'
-- values against the referenced table. Values on 'employee' are readable only with people.view on that employee.
```

## 2.11 Runtime role, grants and retention

`scripts/setup_dml_role.sql` needs one edit: extend the explicit `REVOKE UPDATE` list.

```sql
-- before
WHERE schemaname = 'public' AND tablename IN ('fx_rates', 'document_counters')
-- after
WHERE schemaname = 'public' AND tablename IN (
    'fx_rates', 'document_counters', 'attendance_raw_events', 'hr_policy_versions',
    'payroll_run_lines', 'goal_checkins', 'lead_score_snapshots', 'lead_stage_history'
)
```

Tables whose `trg_<table>_no_delete` trigger makes the script revoke `DELETE, TRUNCATE` automatically: `roles`, `attendance_raw_events`, `hr_policy_versions`, `late_explanations`, `late_streak_penalties`, `overtime_candidates`, `off_day_work_awards`, `employee_red_flags`, `payroll_run_lines`, `payroll_payout_holds`, `employee_identity_docs`, `employee_payout_methods`, `goal_checkins`, `deliverable_qc_overrides`, `time_entries`.

New regression test `tests/test_v2_dml_role.py` connects as `APP_DB_USER` and asserts, for every table above, that `DELETE` fails with `insufficient_privilege` and, for the `REVOKE UPDATE` list, that `UPDATE` fails the same way.

Retention:

| Data | Rule |
|---|---|
| `attendance_raw_events`, `raw_punches` | No purge in v2.0. Volume is about 40k rows per year for 25 staff. Counsel confirms the statutory retention period before any purge job is written |
| `ai_jobs` | Purged 180 days after `finished_at` when `status IN ('rejected', 'failed', 'cancelled')`. Approved jobs are kept with their entity |
| `email_messages.body_text` | Blanked after 365 days by the existing retention job; `snippet` and metadata stay |
| `outreach_drafts` | `rejected` and `cancelled` rows purged after 180 days. Sent drafts are kept |
| `automation_run_steps` | Purged with their parent run by the existing `_purge_automation_runs` |

Capacity check against the KVM2 budget (`postgres` 3 GB, `app` 2 GB, `worker` 768 MB): the largest new tables grow by tens of thousands of rows per year. No new index exceeds a few MB in the first three years, so no tuning change is required.

