-- 060_api_token_hardening.sql
-- ERP v3 Phase 6 remediation (ADR-051): bind /api/v1 refresh tokens to the session version, the MFA proof and the
-- time of the original password login, and group rotations into a family so a replayed (already rotated) refresh
-- token revokes the whole family. Rows written before this migration have no session_version and stop refreshing
-- (the app requires a fresh login).
-- Additive & idempotent. Zero runtime DDL; constraints use NOT VALID -> VALIDATE CONSTRAINT.

ALTER TABLE api_refresh_tokens
    ADD COLUMN IF NOT EXISTS session_version INTEGER,
    ADD COLUMN IF NOT EXISTS mfa_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS auth_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS family_id TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS replaced_by_id INTEGER;

ALTER TABLE api_refresh_tokens DROP CONSTRAINT IF EXISTS fk_api_refresh_tokens_replaced_by;
ALTER TABLE api_refresh_tokens ADD CONSTRAINT fk_api_refresh_tokens_replaced_by
    FOREIGN KEY (replaced_by_id) REFERENCES api_refresh_tokens(id) ON DELETE SET NULL NOT VALID;
ALTER TABLE api_refresh_tokens VALIDATE CONSTRAINT fk_api_refresh_tokens_replaced_by;

ALTER TABLE api_refresh_tokens DROP CONSTRAINT IF EXISTS chk_api_refresh_tokens_family_len;
ALTER TABLE api_refresh_tokens ADD CONSTRAINT chk_api_refresh_tokens_family_len
    CHECK (length(family_id) <= 64) NOT VALID;
ALTER TABLE api_refresh_tokens VALIDATE CONSTRAINT chk_api_refresh_tokens_family_len;

CREATE INDEX IF NOT EXISTS idx_api_refresh_tokens_family
    ON api_refresh_tokens (family_id)
    WHERE family_id <> '' AND revoked_at IS NULL;
