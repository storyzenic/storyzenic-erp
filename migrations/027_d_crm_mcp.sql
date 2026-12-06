-- 027_d_crm_mcp.sql
-- Audit D remediation: CRM / MCP / website / integrations hardening (D-01 .. D-41).
-- Idempotent and defensive: invalid legacy rows are cleaned before constraints are added,
-- and constraints that could fail on production data are added NOT VALID.

-- ---------------------------------------------------------------------------
-- Shared DB-backed rate limiter (MCP, public contact form, failed MCP auth)  [D-05, D-14]
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rate_limit_events (
    id BIGSERIAL PRIMARY KEY,
    bucket TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_rate_limit_events_bucket ON rate_limit_events (bucket, created_at DESC);

-- ---------------------------------------------------------------------------
-- D-01: lead / channel URLs must be http(s) or empty
-- ---------------------------------------------------------------------------
UPDATE leads SET creator_channel_url = ''
WHERE creator_channel_url <> ''
  AND (creator_channel_url !~* '^https?://[^[:space:]\\]+$' OR length(creator_channel_url) > 500);

UPDATE channels SET channel_url = ''
WHERE channel_url <> ''
  AND (channel_url !~* '^https?://[^[:space:]\\]+$' OR length(channel_url) > 500);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_leads_channel_url_http') THEN
        ALTER TABLE leads ADD CONSTRAINT chk_leads_channel_url_http
            CHECK (creator_channel_url = '' OR creator_channel_url ~* '^https?://') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_channels_channel_url_http') THEN
        ALTER TABLE channels ADD CONSTRAINT chk_channels_channel_url_http
            CHECK (channel_url = '' OR channel_url ~* '^https?://') NOT VALID;
    END IF;
END $$;
ALTER TABLE leads VALIDATE CONSTRAINT chk_leads_channel_url_http;
ALTER TABLE channels VALIDATE CONSTRAINT chk_channels_channel_url_http;

-- ---------------------------------------------------------------------------
-- D-10: a lead e-mail must be a single address (no list separators / whitespace)
-- ---------------------------------------------------------------------------
UPDATE leads
SET notes = CASE WHEN notes = '' THEN '' ELSE notes || E'\n' END
            || '[invalid contact_email removed: ' || left(contact_email, 200) || ']',
    contact_email = ''
WHERE contact_email <> ''
  AND (contact_email ~ '[[:space:],;<>()"]' OR contact_email !~ '^[^@]+@[^@]+$' OR length(contact_email) > 254);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_leads_contact_email_single') THEN
        ALTER TABLE leads ADD CONSTRAINT chk_leads_contact_email_single
            CHECK (contact_email = '' OR (contact_email !~ '[[:space:],;<>()"]' AND contact_email ~ '^[^@]+@[^@]+$' AND length(contact_email) <= 254)) NOT VALID;
    END IF;
END $$;
ALTER TABLE leads VALIDATE CONSTRAINT chk_leads_contact_email_single;

-- ---------------------------------------------------------------------------
-- D-02 / D-03: proposal bounds and one-conversion-per-proposal guard
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_proposals_deposit_percent_range') THEN
        ALTER TABLE proposals ADD CONSTRAINT chk_proposals_deposit_percent_range
            CHECK (deposit_percent >= 0 AND deposit_percent <= 100) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_proposals_amounts_non_negative') THEN
        ALTER TABLE proposals ADD CONSTRAINT chk_proposals_amounts_non_negative
            CHECK (subtotal >= 0 AND discount >= 0 AND total_amount >= 0) NOT VALID;
    END IF;
END $$;
DO $$
BEGIN
    ALTER TABLE proposals VALIDATE CONSTRAINT chk_proposals_deposit_percent_range;
EXCEPTION WHEN check_violation THEN
    RAISE NOTICE 'proposals.deposit_percent has legacy out-of-range rows; constraint left NOT VALID (enforced for new rows)';
END $$;
DO $$
BEGIN
    ALTER TABLE proposals VALIDATE CONSTRAINT chk_proposals_amounts_non_negative;
EXCEPTION WHEN check_violation THEN
    RAISE NOTICE 'proposals has legacy negative amounts; constraint left NOT VALID (enforced for new rows)';
END $$;

CREATE TABLE IF NOT EXISTS proposal_conversions (
    proposal_id INTEGER PRIMARY KEY REFERENCES proposals(id) ON DELETE RESTRICT,
    client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    converted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    override_unaccepted BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- D-04 / D-05: MCP token expiry, non-secret prefix, optional IP allow-list
-- ---------------------------------------------------------------------------
ALTER TABLE mcp_tokens ADD COLUMN IF NOT EXISTS allowed_cidrs TEXT[] NOT NULL DEFAULT '{}';

UPDATE mcp_tokens
SET expires_at = GREATEST(created_at, NOW()) + INTERVAL '90 days'
WHERE expires_at IS NULL;

ALTER TABLE mcp_tokens ALTER COLUMN expires_at SET DEFAULT (NOW() + INTERVAL '90 days');
ALTER TABLE mcp_tokens ALTER COLUMN expires_at SET NOT NULL;

UPDATE mcp_tokens
SET token_prefix = 'szmcp_legacy_' || id::text
WHERE token_prefix !~ '^szmcp_(legacy_[0-9]+|[A-Za-z0-9]{8})$';

-- ---------------------------------------------------------------------------
-- D-11: campaign / sequence claiming, retry bookkeeping
-- ---------------------------------------------------------------------------
ALTER TABLE email_sequence_enrollments
    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS last_error TEXT NOT NULL DEFAULT '';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM email_deliveries
        WHERE campaign_id IS NOT NULL AND status <> 'failed'
        GROUP BY campaign_id, lower(recipient_email) HAVING COUNT(*) > 1
    ) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS uq_email_deliveries_campaign_recipient
            ON email_deliveries (campaign_id, lower(recipient_email))
            WHERE campaign_id IS NOT NULL AND status <> 'failed';
    ELSE
        RAISE NOTICE 'duplicate legacy campaign deliveries found; unique (campaign_id, recipient) index skipped';
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- D-12: durable per-address suppression list
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS email_suppressions (
    email_lower TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT 'unsubscribed',
    source TEXT NOT NULL DEFAULT 'unsubscribe_link',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO email_suppressions (email_lower, reason, source)
SELECT DISTINCT lower(contact_email), 'unsubscribed', 'lead_backfill'
FROM leads
WHERE email_opt_out = TRUE AND contact_email <> ''
ON CONFLICT (email_lower) DO NOTHING;

-- ---------------------------------------------------------------------------
-- D-32: tracking tokens must not live in touchpoint metadata
-- ---------------------------------------------------------------------------
UPDATE lead_touchpoints SET metadata_json = metadata_json - 'tracking_token'
WHERE metadata_json ? 'tracking_token';

-- ---------------------------------------------------------------------------
-- D-28: Telegram links require a one-time verification; Slack links record the workspace
-- ---------------------------------------------------------------------------
ALTER TABLE telegram_user_links
    ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS verification_hash TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS verification_expires_at TIMESTAMPTZ;
UPDATE telegram_user_links SET verified_at = created_at WHERE verified_at IS NULL;

ALTER TABLE slack_user_links ADD COLUMN IF NOT EXISTS team_id TEXT NOT NULL DEFAULT '';

-- ---------------------------------------------------------------------------
-- D-20: bounded free-text on asset links (new rows only; legacy rows are never rewritten)
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chk_asset_links_access_note_len') THEN
        ALTER TABLE asset_links ADD CONSTRAINT chk_asset_links_access_note_len CHECK (length(access_note) <= 2000) NOT VALID;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- D-16: audit trail linkage for dual-control overage approvals
-- ---------------------------------------------------------------------------
ALTER TABLE revisions ADD COLUMN IF NOT EXISTS overage_reason TEXT NOT NULL DEFAULT '';
