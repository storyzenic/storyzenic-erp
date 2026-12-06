-- 035_a3_auth_round3.sql
-- Round-3 area A. Server-side step-up proof (R3-A-01), a non-null identity for settings approvals
-- so the one-pending index applies (R3-A-02), and ciphertext scrub on cancelled rows (R3-A-04).
-- Idempotent. Identity assignment runs only on still-pending NULL entity_id rows, after older
-- duplicates of the same key are rejected, so the unique index cannot fail on existing data.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

ALTER TABLE auth_sessions ADD COLUMN IF NOT EXISTS step_up_at TIMESTAMPTZ;
ALTER TABLE auth_sessions ADD COLUMN IF NOT EXISTS totp_proven BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE auth_sessions AS s
SET step_up_at = s.created_at,
    totp_proven = COALESCE(u.totp_enabled, FALSE)
FROM users AS u
WHERE s.user_id = u.id
  AND s.revoked_at IS NULL
  AND s.step_up_at IS NULL;

UPDATE approvals
SET payload_json = payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
WHERE status = 'cancelled'
  AND jsonb_typeof(payload_json) = 'object'
  AND payload_json ?| ARRAY['bank_account_number', 'bank_routing_number', 'wallet_number'];

CREATE TEMP TABLE sz_settings_approval_identity ON COMMIT DROP AS
SELECT a.id,
       a.created_at,
       CASE
           WHEN a.entity_type = 'system_setting' THEN 'sys:' || COALESCE(a.payload_json->>'key', '')
           WHEN a.entity_type = 'module_settings' AND jsonb_typeof(a.payload_json->'settings') = 'object' THEN
               'mod:' || COALESCE(a.payload_json->>'module_key', '') || ':' || COALESCE((
                   SELECT string_agg(k, ',' ORDER BY k)
                   FROM jsonb_object_keys(a.payload_json->'settings') AS k
               ), '')
           ELSE ''
       END AS fp
FROM approvals a
WHERE a.status = 'pending'
  AND a.entity_id IS NULL
  AND a.entity_type IN ('system_setting', 'module_settings');

DELETE FROM sz_settings_approval_identity
WHERE fp = '' OR fp = 'sys:' OR fp ~ '^mod:[^:]*:$';

WITH ranked AS (
    SELECT id, row_number() OVER (PARTITION BY fp ORDER BY created_at DESC, id DESC) AS rn
    FROM sz_settings_approval_identity
)
UPDATE approvals AS a
SET status = 'rejected',
    decision_note = 'Superseded by a newer settings request (migration 035)',
    decided_at = (NOW() AT TIME ZONE 'UTC'),
    payload_json = CASE
        WHEN jsonb_typeof(a.payload_json) = 'object'
        THEN a.payload_json - 'bank_account_number' - 'bank_routing_number' - 'wallet_number'
        ELSE a.payload_json
    END
FROM ranked r
WHERE a.id = r.id AND r.rn > 1 AND a.status = 'pending';

UPDATE approvals AS a
SET request_fingerprint = i.fp,
    entity_id = CASE
        WHEN v.n = 0 THEN 1
        ELSE v.n
    END
FROM sz_settings_approval_identity i
CROSS JOIN LATERAL (
    SELECT (('x' || substr(encode(digest(i.fp, 'sha256'), 'hex'), 1, 8))::bit(32)::int & 2147483647) AS n
) v
WHERE a.id = i.id
  AND a.status = 'pending'
  AND a.entity_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending_settings_fingerprint
    ON approvals (entity_type, request_fingerprint)
    WHERE status = 'pending'
      AND entity_type IN ('system_setting', 'module_settings')
      AND request_fingerprint IS NOT NULL;
