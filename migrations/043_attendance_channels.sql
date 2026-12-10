-- 043_attendance_channels.sql
-- Pluggable attendance channels. K40 keeps raw_punches; every other channel writes attendance_raw_events.

CREATE TABLE attendance_channels (
    id SERIAL PRIMARY KEY,
    channel_key TEXT NOT NULL UNIQUE CHECK (channel_key ~ '^[a-z][a-z0-9_]{1,30}$'),
    adapter_key TEXT NOT NULL CHECK (adapter_key IN ('slack', 'zk_k40', 'telegram', 'web', 'manual')),
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('primary', 'corroborating', 'fallback', 'disabled')),
    priority SMALLINT NOT NULL CHECK (priority BETWEEN 1 AND 99),
    trust_level TEXT NOT NULL CHECK (trust_level IN ('identity_verified', 'device_verified', 'self_reported', 'manual_approved')),
    can_check_in BOOLEAN NOT NULL DEFAULT TRUE,
    can_check_out BOOLEAN NOT NULL DEFAULT TRUE,
    counts_as_presence BOOLEAN NOT NULL DEFAULT TRUE,
    config_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(config_json) = 'object'),
    secret_encrypted TEXT NOT NULL DEFAULT '',
    health_status TEXT NOT NULL DEFAULT 'unknown' CHECK (health_status IN ('unknown', 'healthy', 'degraded', 'down')),
    last_event_at TIMESTAMPTZ,
    last_health_at TIMESTAMPTZ,
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_attendance_channels_disabled CHECK (role <> 'disabled' OR NOT is_enabled)
);
CREATE UNIQUE INDEX uq_attendance_channels_one_primary ON attendance_channels ((TRUE)) WHERE role = 'primary' AND is_enabled;
CREATE UNIQUE INDEX uq_attendance_channels_priority ON attendance_channels (priority) WHERE is_enabled;

INSERT INTO attendance_channels
    (channel_key, adapter_key, display_name, role, priority, trust_level, config_json, is_enabled)
VALUES
    ('slack', 'slack', 'Slack attendance channel', 'primary', 10, 'identity_verified',
     '{"channel_id": "", "team_id": "", "commands": ["/in", "/out", "/leave", "/wfh"],
       "keywords_in": ["in", "checkin", "check in"], "keywords_out": ["out", "checkout", "check out"]}', FALSE),
    ('zk_k40', 'zk_k40', 'ZKTeco K40 door', 'corroborating', 20, 'device_verified', '{}', TRUE),
    ('web', 'web', 'Web check-in', 'fallback', 30, 'self_reported', '{"allowed_cidrs": []}', FALSE),
    ('telegram', 'telegram', 'Telegram bot', 'disabled', 40, 'identity_verified', '{}', FALSE),
    ('manual', 'manual', 'HR manual entry', 'fallback', 90, 'manual_approved', '{}', TRUE)
ON CONFLICT (channel_key) DO NOTHING;

CREATE TABLE attendance_channel_identities (
    id SERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    external_subject TEXT NOT NULL CHECK (length(external_subject) BETWEEN 1 AND 128),
    external_tenant TEXT NOT NULL DEFAULT '',
    valid_from DATE NOT NULL,
    valid_to DATE,
    verification_method TEXT NOT NULL DEFAULT 'admin_link'
        CHECK (verification_method IN ('admin_link', 'oauth_self_link', 'otp_dm')),
    verified_by INTEGER REFERENCES users(id),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deactivated_at TIMESTAMPTZ,
    CONSTRAINT chk_aci_range CHECK (valid_to IS NULL OR valid_to >= valid_from)
);
CREATE UNIQUE INDEX uq_aci_subject_active ON attendance_channel_identities (channel_id, external_tenant, external_subject) WHERE is_active;
CREATE UNIQUE INDEX uq_aci_employee_channel_active ON attendance_channel_identities (channel_id, employee_id) WHERE is_active;

-- Backfill: verified Slack and Telegram links already exist (slack_user_links from 014, telegram_user_links from 006).
-- slack_user_links.team_id (migration 027) is '' for links made before workspace pinning. The tenant copies it, and
-- '' keeps meaning "the workspace configured on the channel", the same rule integrations.py applies today.
INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, external_tenant, valid_from)
SELECT c.id, e.id, s.slack_user_id, s.team_id, e.start_date
FROM slack_user_links s
JOIN employees e ON e.user_id = s.user_id
JOIN attendance_channels c ON c.channel_key = 'slack'
WHERE s.is_active
ON CONFLICT DO NOTHING;

INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, valid_from)
SELECT c.id, e.id, t.telegram_user_id, e.start_date
FROM telegram_user_links t
JOIN employees e ON e.user_id = t.user_id
JOIN attendance_channels c ON c.channel_key = 'telegram'
WHERE t.is_active
ON CONFLICT DO NOTHING;

-- Append-only event store for every non-K40 channel. Identity resolution happens at read time,
-- so linking a Slack account after the fact never requires rewriting events.
CREATE TABLE attendance_raw_events (
    id BIGSERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    external_event_id TEXT NOT NULL CHECK (length(external_event_id) BETWEEN 1 AND 200),
    external_subject TEXT NOT NULL CHECK (length(external_subject) BETWEEN 1 AND 128),
    external_tenant TEXT NOT NULL DEFAULT '',
    event_kind TEXT NOT NULL CHECK (event_kind IN ('check_in', 'check_out', 'presence', 'leave_notice', 'wfh_notice', 'retract')),
    occurred_at_utc TIMESTAMPTZ NOT NULL,
    received_at_utc TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    clock_source TEXT NOT NULL CHECK (clock_source IN ('provider', 'device', 'server')),
    raw_text TEXT NOT NULL DEFAULT '' CHECK (length(raw_text) <= 500),
    payload_sha256 TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    source_ip INET,
    retracts_event_id BIGINT REFERENCES attendance_raw_events(id),
    entered_by INTEGER REFERENCES users(id),
    UNIQUE (channel_id, external_event_id),
    CONSTRAINT chk_are_retract CHECK ((event_kind = 'retract') = (retracts_event_id IS NOT NULL)),
    CONSTRAINT chk_are_no_future CHECK (occurred_at_utc <= received_at_utc + INTERVAL '5 minutes'),
    CONSTRAINT chk_are_manual_actor CHECK (clock_source <> 'server' OR entered_by IS NOT NULL OR external_event_id NOT LIKE 'manual:%')
);
CREATE INDEX idx_are_subject_time ON attendance_raw_events (channel_id, external_tenant, external_subject, occurred_at_utc);
CREATE INDEX idx_are_received ON attendance_raw_events (received_at_utc);

CREATE TRIGGER trg_attendance_raw_events_no_delete BEFORE DELETE ON attendance_raw_events
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_attendance_raw_events_no_update BEFORE UPDATE ON attendance_raw_events
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();

-- Read model for analytics and audits. The reconciler uses adapter fetchers instead
-- (see 03-state-machines.md 3.1) so K40 legacy badge fallback and mock filtering stay exactly as today.
CREATE VIEW v_attendance_events AS
SELECT
    'are:' || e.id::TEXT AS event_ref,
    c.channel_key,
    c.role AS channel_role,
    c.priority AS channel_priority,
    i.employee_id,
    e.event_kind,
    e.occurred_at_utc,
    e.clock_source
FROM attendance_raw_events e
JOIN attendance_channels c ON c.id = e.channel_id
JOIN attendance_channel_identities i
  ON i.channel_id = e.channel_id
 AND i.external_tenant = e.external_tenant
 AND i.external_subject = e.external_subject
 AND (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE >= i.valid_from
 AND (i.valid_to IS NULL OR (e.occurred_at_utc AT TIME ZONE 'Asia/Dhaka')::DATE <= i.valid_to)
WHERE e.event_kind <> 'retract'
  AND NOT EXISTS (SELECT 1 FROM attendance_raw_events r WHERE r.retracts_event_id = e.id)
UNION ALL
SELECT
    'rp:' || rp.id::TEXT,
    c.channel_key,
    c.role,
    c.priority,
    m.employee_id,
    'presence',
    COALESCE(rp.corrected_time_utc, rp.punch_time_utc),
    'device'
FROM raw_punches rp
JOIN device_user_map m ON m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id
JOIN attendance_channels c ON c.channel_key = 'zk_k40'
WHERE rp.source <> 'mock';

CREATE TABLE attendance_channel_outages (
    id SERIAL PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES attendance_channels(id),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    detected_by TEXT NOT NULL CHECK (detected_by IN ('health_probe', 'event_gap', 'hr_declared')),
    note TEXT NOT NULL DEFAULT '',
    declared_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_aco_range CHECK (ended_at IS NULL OR ended_at > started_at)
);
CREATE INDEX idx_aco_open ON attendance_channel_outages (channel_id, started_at) WHERE ended_at IS NULL;

ALTER TABLE attendance_days
    ADD COLUMN IF NOT EXISTS expected_working_day BOOLEAN,
    ADD COLUMN IF NOT EXISTS in_channel_key TEXT,
    ADD COLUMN IF NOT EXISTS out_channel_key TEXT,
    ADD COLUMN IF NOT EXISTS verification_state TEXT NOT NULL DEFAULT 'legacy',
    ADD COLUMN IF NOT EXISTS conflict_flags TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS post_shift_minutes INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS off_day_kind TEXT,
    ADD COLUMN IF NOT EXISTS policy_version_id INTEGER,
    ADD COLUMN IF NOT EXISTS reconciled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS inputs_sha256 TEXT NOT NULL DEFAULT '';

ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_verification_state CHECK (verification_state IN
    ('legacy', 'verified', 'uncorroborated', 'conflict', 'manual', 'pending_review')) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_conflict_flags CHECK (conflict_flags <@ ARRAY[
    'missing_primary', 'uncorroborated', 'door_after_checkin', 'checkout_before_last_door',
    'multi_channel_skew', 'outside_window', 'identity_unverified', 'channel_outage'
]::TEXT[]) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_off_day_kind
    CHECK (off_day_kind IS NULL OR off_day_kind IN ('friday', 'holiday')) NOT VALID;
ALTER TABLE attendance_days ADD CONSTRAINT chk_ad_post_shift CHECK (post_shift_minutes >= 0) NOT VALID;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_verification_state;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_conflict_flags;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_off_day_kind;
ALTER TABLE attendance_days VALIDATE CONSTRAINT chk_ad_post_shift;

-- HR conflict resolution reuses the existing dual-controlled punch_corrections workflow.
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'punch_corrections'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%correction_type%'
    LOOP
        EXECUTE format('ALTER TABLE punch_corrections DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE punch_corrections ADD CONSTRAINT punch_corrections_correction_type_check
    CHECK (correction_type IN ('missing_punch', 'remote_checkin', 'time_fix', 'channel_conflict'));
