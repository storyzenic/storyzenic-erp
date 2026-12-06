-- Round-2 remediation (area D): CRM / MCP / website / integrations / portal.
-- Idempotent; safe on top of 001..029 and on databases with seed data.

-- R-D-09: unsubscribe tokens must outlive email_deliveries retention (hashed, never purged).
CREATE TABLE IF NOT EXISTS email_unsubscribe_tokens (
    token_hash TEXT PRIMARY KEY,
    email_lower TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_email_unsubscribe_tokens_email ON email_unsubscribe_tokens (email_lower);

INSERT INTO email_unsubscribe_tokens (token_hash, email_lower)
SELECT encode(sha256(convert_to(tracking_token, 'UTF8')), 'hex'), lower(recipient_email)
FROM email_deliveries
WHERE tracking_token <> '' AND recipient_email <> ''
ON CONFLICT (token_hash) DO NOTHING;

-- R-D-11: leads created from unauthenticated public inquiries are not marketing recipients until consent is confirmed.
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS email_unverified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS consent_confirmed_at TIMESTAMPTZ;

UPDATE leads SET email_unverified = TRUE WHERE source = 'website_contact' AND email_unverified = FALSE AND consent_confirmed_at IS NULL;

-- R-D-17: durable per-recipient de-dup guard and an index the recipient selectors can actually use.
CREATE INDEX IF NOT EXISTS idx_email_deliveries_campaign_recipient_all
    ON email_deliveries (campaign_id, lower(recipient_email))
    WHERE campaign_id IS NOT NULL;

UPDATE email_deliveries ed
SET status = 'failed', error_message = 'Legacy duplicate delivery superseded by migration 033'
WHERE ed.campaign_id IS NOT NULL
  AND ed.status <> 'failed'
  AND EXISTS (
      SELECT 1 FROM email_deliveries older
      WHERE older.campaign_id = ed.campaign_id
        AND lower(older.recipient_email) = lower(ed.recipient_email)
        AND older.status <> 'failed'
        AND older.id < ed.id
  );

CREATE UNIQUE INDEX IF NOT EXISTS uq_email_deliveries_campaign_recipient
    ON email_deliveries (campaign_id, lower(recipient_email))
    WHERE campaign_id IS NOT NULL AND status <> 'failed';

-- R-D-06: agent-written style memory stays pending until a human approves it.
ALTER TABLE client_style_memory
    ADD COLUMN IF NOT EXISTS review_status TEXT NOT NULL DEFAULT 'approved',
    ADD COLUMN IF NOT EXISTS reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_style_memory_review_status') THEN
        ALTER TABLE client_style_memory
            ADD CONSTRAINT chk_style_memory_review_status CHECK (review_status IN ('pending', 'approved', 'rejected'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_style_memory_review ON client_style_memory (client_id, review_status) WHERE is_active = TRUE;
