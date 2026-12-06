-- 024_a_auth_hardening.sql
-- Server-side session registry (logout/idle/absolute expiry), MFA recovery codes,
-- and removal of plaintext bank/wallet numbers from already-decided approvals.

CREATE TABLE IF NOT EXISTS auth_sessions (
    id BIGSERIAL PRIMARY KEY,
    sid_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    ip_address TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_active ON auth_sessions (user_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_auth_sessions_created ON auth_sessions (created_at);

CREATE TABLE IF NOT EXISTS mfa_recovery_codes (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    used_at TIMESTAMPTZ,
    UNIQUE (user_id, code_hash)
);
CREATE INDEX IF NOT EXISTS idx_mfa_recovery_codes_user ON mfa_recovery_codes (user_id) WHERE used_at IS NULL;

UPDATE approvals
SET payload_json = payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
WHERE entity_type = 'employee_bank'
  AND status <> 'pending'
  AND jsonb_typeof(payload_json) = 'object'
  AND (payload_json ? 'bank_account_number' OR payload_json ? 'bank_routing_number' OR payload_json ? 'wallet_number');
