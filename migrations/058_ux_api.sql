-- 058_ux_api.sql
-- ERP v3 Phase 6: Mobile UX & /api/v1 Native App Readiness (ADR-039, spec 06 §6.8-6.9, spec 08 §8.1).
-- Additive & idempotent only. Zero runtime DDL; all altered constraints use NOT VALID -> VALIDATE CONSTRAINT.

-- 1. User preferences (server-side theme, density, pins, saved default views) ------------------------------------
CREATE TABLE IF NOT EXISTS user_preferences (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    theme TEXT NOT NULL DEFAULT 'dark',
    density TEXT NOT NULL DEFAULT 'comfortable',
    pinned_items JSONB NOT NULL DEFAULT '[]'::jsonb,
    default_views JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_user_preferences_theme CHECK (theme IN ('dark', 'light')),
    CONSTRAINT chk_user_preferences_density CHECK (density IN ('comfortable', 'compact')),
    CONSTRAINT chk_user_preferences_pinned_json CHECK (jsonb_typeof(pinned_items) = 'array'),
    CONSTRAINT chk_user_preferences_views_json CHECK (jsonb_typeof(default_views) = 'object')
);

-- 2. Idempotent archive columns on non-financial work & CRM tables ------------------------------------------------
ALTER TABLE internal_tasks
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE internal_tasks DROP CONSTRAINT IF EXISTS chk_internal_tasks_archived_by;
ALTER TABLE internal_tasks ADD CONSTRAINT chk_internal_tasks_archived_by
    CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE internal_tasks VALIDATE CONSTRAINT chk_internal_tasks_archived_by;
CREATE INDEX IF NOT EXISTS idx_internal_tasks_active ON internal_tasks (id) WHERE archived_at IS NULL;

ALTER TABLE organizations
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE organizations DROP CONSTRAINT IF EXISTS chk_organizations_archived_by;
ALTER TABLE organizations ADD CONSTRAINT chk_organizations_archived_by
    CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE organizations VALIDATE CONSTRAINT chk_organizations_archived_by;
CREATE INDEX IF NOT EXISTS idx_organizations_active ON organizations (id) WHERE archived_at IS NULL;

ALTER TABLE crm_people
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE crm_people DROP CONSTRAINT IF EXISTS chk_crm_people_archived_by;
ALTER TABLE crm_people ADD CONSTRAINT chk_crm_people_archived_by
    CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE crm_people VALIDATE CONSTRAINT chk_crm_people_archived_by;
CREATE INDEX IF NOT EXISTS idx_crm_people_active ON crm_people (id) WHERE archived_at IS NULL;

ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE leads DROP CONSTRAINT IF EXISTS chk_leads_archived_by;
ALTER TABLE leads ADD CONSTRAINT chk_leads_archived_by
    CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE leads VALIDATE CONSTRAINT chk_leads_archived_by;
CREATE INDEX IF NOT EXISTS idx_leads_active ON leads (id) WHERE archived_at IS NULL;

-- 3. Native app devices & encrypted push tokens -------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_devices (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    device_name TEXT NOT NULL DEFAULT '',
    push_token_encrypted TEXT NOT NULL DEFAULT '',
    last_seen_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_api_devices_user_device UNIQUE (user_id, device_id),
    CONSTRAINT chk_api_devices_device_id_len CHECK (length(btrim(device_id)) BETWEEN 1 AND 128),
    CONSTRAINT chk_api_devices_platform CHECK (platform IN ('android', 'ios', 'web')),
    CONSTRAINT chk_api_devices_name_len CHECK (length(device_name) <= 160)
);
CREATE INDEX IF NOT EXISTS idx_api_devices_user_active ON api_devices (user_id, last_seen_at DESC) WHERE revoked_at IS NULL;

-- 4. Revocable DB-backed refresh tokens ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_refresh_tokens (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    last_used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_api_refresh_tokens_hash_len CHECK (length(btrim(token_hash)) BETWEEN 32 AND 128),
    CONSTRAINT chk_api_refresh_tokens_device_len CHECK (length(device_id) <= 128)
);
CREATE INDEX IF NOT EXISTS idx_api_refresh_tokens_user_device ON api_refresh_tokens (user_id, device_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_api_refresh_tokens_expires ON api_refresh_tokens (expires_at) WHERE revoked_at IS NULL;

-- 5. Extend api_idempotency_keys (from 022) with user_id scoping for /api/v1/* endpoints -------------------------
ALTER TABLE api_idempotency_keys
    ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_api_idempotency_user_scope_key
    ON api_idempotency_keys (user_id, scope, idempotency_key)
    WHERE user_id IS NOT NULL;
