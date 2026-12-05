-- Migration 023: Live ZKTeco K40 Telemetry, Calendar External Sync (Google/ClickUp/Outlook/ICS),
-- and End-to-End CRM Email Marketing & Client Journey Engine

-- 1. ZKTeco K40 Live Device Metadata
ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS serial_number TEXT NOT NULL DEFAULT '';
ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS firmware_version TEXT NOT NULL DEFAULT '';
ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS pulse_bridge_url TEXT NOT NULL DEFAULT '';
ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS last_device_time TEXT NOT NULL DEFAULT '';
ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS last_error TEXT NOT NULL DEFAULT '';

-- 2. Calendar External Sync Feeds & Cached Events (Google Calendar, ClickUp, Outlook 365, Calendly, ICS)
CREATE TABLE IF NOT EXISTS calendar_external_feeds (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'custom_ics' CHECK (
        provider IN ('google_calendar', 'clickup', 'outlook_365', 'calendly', 'apple_ical', 'notion', 'custom_ics')
    ),
    feed_url TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#38bdf8',
    sync_direction TEXT NOT NULL DEFAULT 'pull' CHECK (sync_direction IN ('pull', 'two_way', 'push')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_synced_at TIMESTAMPTZ,
    last_sync_status TEXT NOT NULL DEFAULT 'untested',
    last_sync_message TEXT NOT NULL DEFAULT '',
    last_event_count INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS external_calendar_events (
    id BIGSERIAL PRIMARY KEY,
    feed_id INTEGER REFERENCES calendar_external_feeds(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    external_uid TEXT NOT NULL,
    title TEXT NOT NULL,
    start_at TIMESTAMPTZ NOT NULL,
    end_at TIMESTAMPTZ NOT NULL,
    all_day BOOLEAN NOT NULL DEFAULT FALSE,
    location TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    external_url TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#38bdf8',
    raw_status TEXT NOT NULL DEFAULT 'confirmed',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (provider, external_uid)
);
CREATE INDEX IF NOT EXISTS idx_ext_cal_events_window ON external_calendar_events (start_at, end_at);

-- Extend calendar_events to track synced remote IDs (two-way Google Calendar / ClickUp task mapping)
ALTER TABLE calendar_events
    ADD COLUMN IF NOT EXISTS external_refs_json JSONB NOT NULL DEFAULT '{}'::jsonb;

-- 3. CRM Enrichment: Lead Scoring, Journey Stage, UTM Attribution & Opt-Out
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS lead_score INTEGER NOT NULL DEFAULT 50;
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS temperature TEXT NOT NULL DEFAULT 'warm';
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS utm_source TEXT NOT NULL DEFAULT '';
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS utm_campaign TEXT NOT NULL DEFAULT '';
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS journey_stage TEXT NOT NULL DEFAULT 'awareness';
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS last_contacted_at TIMESTAMPTZ;
ALTER TABLE leads
    ADD COLUMN IF NOT EXISTS email_opt_out BOOLEAN NOT NULL DEFAULT FALSE;

-- 4. Email Marketing Campaigns, Automated Drip Sequences, Delivery Analytics & Client Journey Timeline
CREATE TABLE IF NOT EXISTS email_campaigns (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    subject TEXT NOT NULL,
    preview_text TEXT NOT NULL DEFAULT '',
    body_text TEXT NOT NULL,
    target_segment TEXT NOT NULL DEFAULT 'all_leads',
    email_provider TEXT NOT NULL DEFAULT 'resend',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'scheduled', 'sending', 'sent', 'paused')),
    scheduled_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ,
    total_recipients INTEGER NOT NULL DEFAULT 0,
    sent_count INTEGER NOT NULL DEFAULT 0,
    open_count INTEGER NOT NULL DEFAULT 0,
    click_count INTEGER NOT NULL DEFAULT 0,
    reply_count INTEGER NOT NULL DEFAULT 0,
    unsub_count INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS email_sequences (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    trigger_type TEXT NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual', 'lead_created', 'proposal_sent', 'client_onboarded')),
    email_provider TEXT NOT NULL DEFAULT 'resend',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS email_sequence_steps (
    id SERIAL PRIMARY KEY,
    sequence_id INTEGER NOT NULL REFERENCES email_sequences(id) ON DELETE CASCADE,
    step_order INTEGER NOT NULL,
    delay_days INTEGER NOT NULL DEFAULT 0,
    subject TEXT NOT NULL,
    body_text TEXT NOT NULL,
    UNIQUE (sequence_id, step_order)
);

CREATE TABLE IF NOT EXISTS email_sequence_enrollments (
    id SERIAL PRIMARY KEY,
    sequence_id INTEGER NOT NULL REFERENCES email_sequences(id) ON DELETE CASCADE,
    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    current_step INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'completed', 'replied', 'unsubscribed')),
    next_run_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (sequence_id, lead_id)
);

CREATE TABLE IF NOT EXISTS email_deliveries (
    id BIGSERIAL PRIMARY KEY,
    campaign_id INTEGER REFERENCES email_campaigns(id) ON DELETE CASCADE,
    sequence_id INTEGER REFERENCES email_sequences(id) ON DELETE CASCADE,
    step_order INTEGER,
    lead_id INTEGER REFERENCES leads(id) ON DELETE CASCADE,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    recipient_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'resend',
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'sent', 'simulated', 'opened', 'clicked', 'replied', 'bounced', 'unsubscribed', 'failed')
    ),
    tracking_token TEXT UNIQUE NOT NULL,
    target_url TEXT NOT NULL DEFAULT '',
    opened_at TIMESTAMPTZ,
    clicked_at TIMESTAMPTZ,
    replied_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_email_deliveries_lead ON email_deliveries (lead_id, created_at DESC);

CREATE TABLE IF NOT EXISTS lead_touchpoints (
    id BIGSERIAL PRIMARY KEY,
    lead_id INTEGER REFERENCES leads(id) ON DELETE CASCADE,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    touch_type TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_lead_touchpoints_lead ON lead_touchpoints (lead_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_lead_touchpoints_client ON lead_touchpoints (client_id, created_at DESC);

CREATE TABLE IF NOT EXISTS client_onboarding_checklists (
    id SERIAL PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    contract_id INTEGER REFERENCES contracts(id) ON DELETE SET NULL,
    step_key TEXT NOT NULL,
    title TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 10,
    is_done BOOLEAN NOT NULL DEFAULT FALSE,
    completed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (client_id, step_key)
);

-- Allow Calendly in provider catalog if referenced by feeds (no constraint on integration_connections.provider, just settings/events)
INSERT INTO system_settings (key, value_json, description) VALUES
    ('crm_journey_config', '{"hot_score_threshold": 70, "warm_score_threshold": 40, "auto_create_onboarding": true, "default_email_provider": "resend"}'::jsonb, 'CRM scoring thresholds and client journey automation config')
ON CONFLICT (key) DO NOTHING;
