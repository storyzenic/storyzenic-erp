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

CREATE OR REPLACE FUNCTION sz_leads_default_pipeline() RETURNS trigger AS $$
BEGIN
    IF NEW.pipeline_id IS NULL THEN
        SELECT id INTO NEW.pipeline_id FROM crm_pipelines WHERE is_default LIMIT 1;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_leads_default_pipeline ON leads;
CREATE TRIGGER trg_leads_default_pipeline BEFORE INSERT ON leads
    FOR EACH ROW EXECUTE FUNCTION sz_leads_default_pipeline();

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

ALTER TABLE chatter_messages DROP CONSTRAINT IF EXISTS chatter_messages_entity_type_check;
ALTER TABLE chatter_messages
    ADD CONSTRAINT chatter_messages_entity_type_check
    CHECK (entity_type IN ('lead', 'proposal', 'client', 'contract', 'project', 'deliverable', 'invoice', 'vendor', 'support_ticket', 'organization', 'person', 'internal_task', 'email_thread'));

ALTER TABLE scheduled_activities DROP CONSTRAINT IF EXISTS scheduled_activities_entity_type_check;
ALTER TABLE scheduled_activities
    ADD CONSTRAINT scheduled_activities_entity_type_check
    CHECK (entity_type IN ('lead', 'proposal', 'client', 'contract', 'project', 'deliverable', 'invoice', 'vendor', 'support_ticket', 'organization', 'person', 'internal_task', 'email_thread'));
