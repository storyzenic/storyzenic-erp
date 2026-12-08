-- 049_automation_v2_integrations.sql
-- v1 rules (single action) keep working. v2 rules carry a condition tree and up to 6 chained actions.

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'automation_rules'::regclass AND contype = 'c'
          AND (pg_get_constraintdef(oid) LIKE '%trigger_event%' OR pg_get_constraintdef(oid) LIKE '%action_type%')
    LOOP
        EXECUTE format('ALTER TABLE automation_rules DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

ALTER TABLE automation_rules
    ADD COLUMN IF NOT EXISTS engine_version SMALLINT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS trigger_config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS actions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS max_runs_per_hour INTEGER NOT NULL DEFAULT 120,
    ADD COLUMN IF NOT EXISTS last_fired_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS updated_by INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE automation_rules ALTER COLUMN action_type DROP NOT NULL;

ALTER TABLE automation_rules
    ADD CONSTRAINT chk_ar_engine_version CHECK (engine_version IN (1, 2)),
    ADD CONSTRAINT chk_ar_trigger_event CHECK (trigger_event ~ '^[a-z_]+\.[a-z_]+$'),
    ADD CONSTRAINT chk_ar_v1_action CHECK (engine_version = 2 OR action_type IN
        ('notify_slack', 'notify_discord', 'notify_telegram', 'send_email', 'create_activity', 'webhook_post')),
    ADD CONSTRAINT chk_ar_v2_actions CHECK (engine_version = 1 OR (
        jsonb_typeof(actions_json) = 'array' AND jsonb_array_length(actions_json) BETWEEN 1 AND 6)),
    ADD CONSTRAINT chk_ar_rate CHECK (max_runs_per_hour BETWEEN 1 AND 3600);

DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'automation_runs'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%status%' AND pg_get_constraintdef(oid) LIKE '%dead_letter%'
    LOOP
        EXECUTE format('ALTER TABLE automation_runs DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE automation_runs
    ADD COLUMN IF NOT EXISTS current_step SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS chain_depth SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE automation_runs ADD CONSTRAINT chk_automation_runs_status CHECK (status IN ('queued', 'succeeded', 'retrying', 'dead_letter', 'skipped'));
ALTER TABLE automation_runs ADD CONSTRAINT chk_automation_runs_chain_depth CHECK (chain_depth BETWEEN 0 AND 3);

CREATE TABLE automation_run_steps (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES automation_runs(id) ON DELETE CASCADE,
    step_no SMALLINT NOT NULL CHECK (step_no BETWEEN 1 AND 6),
    action_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'skipped', 'failed', 'dead_letter')),
    attempt INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    output_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_error TEXT NOT NULL DEFAULT '' CHECK (length(last_error) <= 1000),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    UNIQUE (run_id, step_no)
);

CREATE TABLE inbound_webhook_endpoints (
    id SERIAL PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9-]{16,64}$'),
    label TEXT NOT NULL,
    secret_encrypted TEXT NOT NULL,
    replay_window_seconds INTEGER NOT NULL DEFAULT 300 CHECK (replay_window_seconds BETWEEN 30 AND 900),
    allowed_cidrs CIDR[] NOT NULL DEFAULT '{}',
    max_body_bytes INTEGER NOT NULL DEFAULT 65536 CHECK (max_body_bytes BETWEEN 1024 AND 262144),
    payload_schema_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    last_received_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    rotated_at TIMESTAMPTZ
);

CREATE TABLE external_object_links (
    id BIGSERIAL PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('clickup', 'google_calendar', 'outlook_365', 'frameio')),
    external_id TEXT NOT NULL CHECK (length(external_id) BETWEEN 1 AND 200),
    external_container_id TEXT NOT NULL DEFAULT '',
    entity_kind TEXT NOT NULL CHECK (entity_kind IN ('deliverable', 'internal_task', 'milestone', 'calendar_event')),
    entity_id INTEGER NOT NULL,
    remote_updated_at TIMESTAMPTZ,
    local_synced_sha256 TEXT NOT NULL DEFAULT '',
    remote_synced_sha256 TEXT NOT NULL DEFAULT '',
    last_direction TEXT CHECK (last_direction IN ('push', 'pull')),
    last_synced_at TIMESTAMPTZ,
    sync_state TEXT NOT NULL DEFAULT 'linked' CHECK (sync_state IN ('linked', 'conflict', 'unlinked', 'error')),
    last_error TEXT NOT NULL DEFAULT '',
    UNIQUE (provider, external_id),
    UNIQUE (provider, entity_kind, entity_id)
);

CREATE TABLE clickup_list_bindings (
    id SERIAL PRIMARY KEY,
    clickup_list_id TEXT NOT NULL UNIQUE CHECK (clickup_list_id ~ '^[0-9A-Za-z_-]{1,40}$'),
    project_id INTEGER REFERENCES projects(id),
    status_map_json JSONB NOT NULL CHECK (jsonb_typeof(status_map_json) = 'object'),
    field_map_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    direction TEXT NOT NULL DEFAULT 'two_way' CHECK (direction IN ('pull_only', 'push_only', 'two_way')),
    conflict_policy TEXT NOT NULL DEFAULT 'erp_wins' CHECK (conflict_policy IN ('erp_wins', 'clickup_wins', 'manual')),
    webhook_id TEXT NOT NULL DEFAULT '',
    webhook_secret_encrypted TEXT NOT NULL DEFAULT '',
    is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    last_full_sync_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
