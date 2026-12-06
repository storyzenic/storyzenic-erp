-- 030_a2_auth_round2.sql
-- Round-2 audit area A: R-A-05 (one-time MFA enrolment code after an admin reset), R-A-24 (keyed approval digest and
-- ciphertext scrub on superseded/expired rows). Additive and idempotent.

ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enrol_code_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enrol_code_expires_at TIMESTAMPTZ;

ALTER TABLE approvals ADD COLUMN IF NOT EXISTS payload_digest TEXT NOT NULL DEFAULT '';

-- Superseded/rejected/approved rows must not keep bank or wallet ciphertext (decide_approval already scrubs the decided ones).
UPDATE approvals
SET payload_json = payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
WHERE status <> 'pending'
  AND jsonb_typeof(payload_json) = 'object'
  AND (payload_json ? 'bank_account_number' OR payload_json ? 'bank_routing_number' OR payload_json ? 'wallet_number');

-- Pending rows whose TTL has already passed can no longer be approved: drop the ciphertext (status is left untouched).
UPDATE approvals
SET payload_json = payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < NOW()
  AND jsonb_typeof(payload_json) = 'object'
  AND (payload_json ? 'bank_account_number' OR payload_json ? 'bank_routing_number' OR payload_json ? 'wallet_number');
