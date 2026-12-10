-- 056_scheduling.sql
-- ERP v3 Phase 3: Calendly webhooks, Google Calendar two-way sync, meetings, webhook receipts, watch channels,
-- and booking round-robin support on assignment_rules (ADR-039: alters 051 assignment_rules instead of creating a second table).
-- Idempotent; constraints added NOT VALID and validated immediately; zero runtime DDL.

-- 1. Meetings -----------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meetings (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'manual',
    external_uri TEXT,
    title TEXT NOT NULL DEFAULT '',
    event_type_name TEXT NOT NULL DEFAULT '',
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    host_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL,
    person_id INTEGER REFERENCES crm_people(id) ON DELETE SET NULL,
    organization_id INTEGER REFERENCES organizations(id) ON DELETE SET NULL,
    join_url TEXT NOT NULL DEFAULT '',
    cancel_url TEXT NOT NULL DEFAULT '',
    reschedule_url TEXT NOT NULL DEFAULT '',
    answers_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    utm_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    rescheduled_from_id INTEGER REFERENCES meetings(id) ON DELETE SET NULL,
    no_show_count INTEGER NOT NULL DEFAULT 0,
    outcome_status TEXT NOT NULL DEFAULT '',
    outcome_notes TEXT NOT NULL DEFAULT '',
    outcome_logged_at TIMESTAMPTZ,
    outcome_logged_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_meetings_provider_external_uri UNIQUE (provider, external_uri)
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_provider') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_provider
            CHECK (provider IN ('calendly', 'google_calendar', 'manual')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_range') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_range
            CHECK (ends_at >= starts_at) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_status') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_status
            CHECK (status IN ('scheduled', 'canceled', 'no_show', 'completed')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_join_url') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_join_url
            CHECK (join_url = '' OR join_url ~* '^https://') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_cancel_url') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_cancel_url
            CHECK (cancel_url = '' OR cancel_url ~* '^https://') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_reschedule_url') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_reschedule_url
            CHECK (reschedule_url = '' OR reschedule_url ~* '^https://') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_answers_json') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_answers_json
            CHECK (jsonb_typeof(answers_json) IN ('array', 'object')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_utm_json') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_utm_json
            CHECK (jsonb_typeof(utm_json) = 'object') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_not_rescheduled_self') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_not_rescheduled_self
            CHECK (rescheduled_from_id IS NULL OR rescheduled_from_id <> id) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'meetings'::regclass AND conname = 'chk_meetings_no_show_count') THEN
        ALTER TABLE meetings ADD CONSTRAINT chk_meetings_no_show_count
            CHECK (no_show_count >= 0) NOT VALID;
    END IF;
END $$;

ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_provider;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_range;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_status;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_join_url;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_cancel_url;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_reschedule_url;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_answers_json;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_utm_json;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_not_rescheduled_self;
ALTER TABLE meetings VALIDATE CONSTRAINT chk_meetings_no_show_count;

CREATE INDEX IF NOT EXISTS idx_meetings_window ON meetings (starts_at, ends_at);
CREATE INDEX IF NOT EXISTS idx_meetings_host_starts ON meetings (host_user_id, starts_at) WHERE host_user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_meetings_lead ON meetings (lead_id) WHERE lead_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_meetings_person ON meetings (person_id) WHERE person_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_meetings_org ON meetings (organization_id) WHERE organization_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_meetings_rescheduled_from ON meetings (rescheduled_from_id) WHERE rescheduled_from_id IS NOT NULL;

-- 2. Webhook receipts (operational idempotency log; pruned after 90 days by worker; NOT financial) --------------
CREATE TABLE IF NOT EXISTS webhook_receipts (
    id BIGSERIAL PRIMARY KEY,
    provider TEXT NOT NULL,
    receipt_key TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL DEFAULT '',
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_webhook_receipts_provider_key UNIQUE (provider, receipt_key)
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'webhook_receipts'::regclass AND conname = 'chk_wr_provider') THEN
        ALTER TABLE webhook_receipts ADD CONSTRAINT chk_wr_provider
            CHECK (length(btrim(provider)) BETWEEN 1 AND 60) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'webhook_receipts'::regclass AND conname = 'chk_wr_receipt_key') THEN
        ALTER TABLE webhook_receipts ADD CONSTRAINT chk_wr_receipt_key
            CHECK (length(btrim(receipt_key)) BETWEEN 1 AND 300) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'webhook_receipts'::regclass AND conname = 'chk_wr_payload_sha256') THEN
        ALTER TABLE webhook_receipts ADD CONSTRAINT chk_wr_payload_sha256
            CHECK (payload_sha256 = '' OR payload_sha256 ~ '^[0-9a-f]{64}$') NOT VALID;
    END IF;
END $$;

ALTER TABLE webhook_receipts VALIDATE CONSTRAINT chk_wr_provider;
ALTER TABLE webhook_receipts VALIDATE CONSTRAINT chk_wr_receipt_key;
ALTER TABLE webhook_receipts VALIDATE CONSTRAINT chk_wr_payload_sha256;

CREATE INDEX IF NOT EXISTS idx_webhook_receipts_received_at ON webhook_receipts (received_at);

-- 3. Calendar watch channels (Google Calendar events.watch + encrypted sync tokens) -------------------------------
CREATE TABLE IF NOT EXISTS calendar_watch_channels (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL DEFAULT 'google_calendar',
    calendar_id TEXT NOT NULL DEFAULT 'primary',
    channel_id TEXT NOT NULL UNIQUE,
    resource_id TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    sync_token_encrypted TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_notified_at TIMESTAMPTZ,
    last_synced_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'calendar_watch_channels'::regclass AND conname = 'chk_cwc_provider') THEN
        ALTER TABLE calendar_watch_channels ADD CONSTRAINT chk_cwc_provider
            CHECK (provider IN ('google_calendar', 'outlook_365')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'calendar_watch_channels'::regclass AND conname = 'chk_cwc_token_hash') THEN
        ALTER TABLE calendar_watch_channels ADD CONSTRAINT chk_cwc_token_hash
            CHECK (token_hash ~ '^[0-9a-f]{64}$') NOT VALID;
    END IF;
END $$;

ALTER TABLE calendar_watch_channels VALIDATE CONSTRAINT chk_cwc_provider;
ALTER TABLE calendar_watch_channels VALIDATE CONSTRAINT chk_cwc_token_hash;

CREATE INDEX IF NOT EXISTS idx_cwc_expiring ON calendar_watch_channels (expires_at) WHERE is_active = TRUE;
CREATE INDEX IF NOT EXISTS idx_cwc_user_provider ON calendar_watch_channels (user_id, provider, calendar_id);

-- 4. Widen assignment_rules from 051 for booking round-robin / load-balance (ADR-039) -----------------------------
ALTER TABLE assignment_rules
    ADD COLUMN IF NOT EXISTS event_type_slug TEXT NOT NULL DEFAULT '';

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'assignment_rules'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%module%'
    LOOP
        EXECUTE format('ALTER TABLE assignment_rules DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

ALTER TABLE assignment_rules ADD CONSTRAINT chk_assignment_rules_module
    CHECK (module IN ('crm', 'scheduling', 'meetings')) NOT VALID;
ALTER TABLE assignment_rules VALIDATE CONSTRAINT chk_assignment_rules_module;

-- 5. Widen external_object_links to include calendly + meeting ----------------------------------------------------
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'external_object_links'::regclass AND contype = 'c'
          AND (pg_get_constraintdef(oid) LIKE '%provider%' OR pg_get_constraintdef(oid) LIKE '%entity_kind%')
    LOOP
        EXECUTE format('ALTER TABLE external_object_links DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

ALTER TABLE external_object_links ADD CONSTRAINT chk_eol_provider
    CHECK (provider IN ('clickup', 'google_calendar', 'outlook_365', 'frameio', 'calendly')) NOT VALID;
ALTER TABLE external_object_links VALIDATE CONSTRAINT chk_eol_provider;

ALTER TABLE external_object_links ADD CONSTRAINT chk_eol_entity_kind
    CHECK (entity_kind IN ('deliverable', 'internal_task', 'milestone', 'calendar_event', 'meeting')) NOT VALID;
ALTER TABLE external_object_links VALIDATE CONSTRAINT chk_eol_entity_kind;

-- 6. Deal no-show counter, task meeting link / 15m reminder, and per-user external calendar privacy ----------------
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS no_show_count INTEGER NOT NULL DEFAULT 0;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'leads'::regclass AND conname = 'chk_leads_no_show_count') THEN
        ALTER TABLE leads ADD CONSTRAINT chk_leads_no_show_count
            CHECK (no_show_count >= 0) NOT VALID;
    END IF;
END $$;
ALTER TABLE leads VALIDATE CONSTRAINT chk_leads_no_show_count;

ALTER TABLE internal_tasks
    ADD COLUMN IF NOT EXISTS meeting_id INTEGER REFERENCES meetings(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS reminder_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS task_kind TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_internal_tasks_meeting ON internal_tasks (meeting_id) WHERE meeting_id IS NOT NULL;

ALTER TABLE external_calendar_events
    ADD COLUMN IF NOT EXISTS owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_ext_cal_events_owner ON external_calendar_events (owner_user_id) WHERE owner_user_id IS NOT NULL;
