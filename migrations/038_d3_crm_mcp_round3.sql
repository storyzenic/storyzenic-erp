-- Round-3 remediation (area D): CRM / MCP / website / integrations / portal.
-- Idempotent; safe on top of 001..034 and on databases with seed data.

-- R3-D-01: e-sign mailbox binding. Empty hash means a legacy link (no code was issued).
ALTER TABLE esign_requests
    ADD COLUMN IF NOT EXISTS sign_code_hash TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS sign_code_verified_at TIMESTAMPTZ;

-- R3-D-05: unauthenticated ingress must not inherit "consented" from the column default.
ALTER TABLE leads ALTER COLUMN email_unverified SET DEFAULT TRUE;

UPDATE leads
SET email_unverified = TRUE
WHERE source IN ('Framer Website Form', 'mcp_agent')
  AND email_unverified = FALSE
  AND consent_confirmed_at IS NULL;

-- R3-D-07: historical Telegram link codes must not remain readable in the event log.
UPDATE integration_events
SET payload_json = jsonb_set(COALESCE(payload_json, '{}'::jsonb), '{text}', '"[redacted]"'::jsonb, TRUE)
WHERE provider = 'telegram'
  AND COALESCE(payload_json->>'text', '') ILIKE '%link code%';
