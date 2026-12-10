-- 057_clickup_import.sql
-- ERP v3 Phase 4: ClickUp Importer & Parallel Sync / Retirement (Steps A-F).
-- Extends external_object_links.entity_kind and adds clickup_import_runs + clickup_import_issues.
-- Idempotent; constraints added NOT VALID then VALIDATEd; zero runtime DDL.

-- 1. Extend external_object_links.entity_kind CHECK ----------------------------------------------------------------
-- Keep all existing kinds (deliverable, internal_task, milestone, calendar_event, meeting)
-- and add subtask, checklist_item, comment, time_entry.
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'external_object_links'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%entity_kind%'
    LOOP
        EXECUTE format('ALTER TABLE external_object_links DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;

ALTER TABLE external_object_links ADD CONSTRAINT chk_eol_entity_kind
    CHECK (entity_kind IN (
        'deliverable', 'internal_task', 'milestone', 'calendar_event', 'meeting',
        'subtask', 'checklist_item', 'comment', 'time_entry'
    )) NOT VALID;
ALTER TABLE external_object_links VALIDATE CONSTRAINT chk_eol_entity_kind;

-- 2. ClickUp Import Runs (Steps A-F state, cursor resume, counts & mapping) ----------------------------------------
CREATE TABLE IF NOT EXISTS clickup_import_runs (
    id SERIAL PRIMARY KEY,
    binding_id INTEGER REFERENCES clickup_list_bindings(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    phase TEXT NOT NULL DEFAULT 'A',
    cursor_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    counts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    mapping_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_runs'::regclass AND conname = 'chk_cir_status') THEN
        ALTER TABLE clickup_import_runs ADD CONSTRAINT chk_cir_status
            CHECK (status IN ('pending', 'running', 'paused_rate_limit', 'completed', 'failed')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_runs'::regclass AND conname = 'chk_cir_phase') THEN
        ALTER TABLE clickup_import_runs ADD CONSTRAINT chk_cir_phase
            CHECK (phase IN ('A', 'B', 'C', 'D', 'E', 'F')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_runs'::regclass AND conname = 'chk_cir_cursor_json') THEN
        ALTER TABLE clickup_import_runs ADD CONSTRAINT chk_cir_cursor_json
            CHECK (jsonb_typeof(cursor_json) = 'object') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_runs'::regclass AND conname = 'chk_cir_counts_json') THEN
        ALTER TABLE clickup_import_runs ADD CONSTRAINT chk_cir_counts_json
            CHECK (jsonb_typeof(counts_json) = 'object') NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_runs'::regclass AND conname = 'chk_cir_mapping_json') THEN
        ALTER TABLE clickup_import_runs ADD CONSTRAINT chk_cir_mapping_json
            CHECK (jsonb_typeof(mapping_json) = 'object') NOT VALID;
    END IF;
END $$;

ALTER TABLE clickup_import_runs VALIDATE CONSTRAINT chk_cir_status;
ALTER TABLE clickup_import_runs VALIDATE CONSTRAINT chk_cir_phase;
ALTER TABLE clickup_import_runs VALIDATE CONSTRAINT chk_cir_cursor_json;
ALTER TABLE clickup_import_runs VALIDATE CONSTRAINT chk_cir_counts_json;
ALTER TABLE clickup_import_runs VALIDATE CONSTRAINT chk_cir_mapping_json;

CREATE INDEX IF NOT EXISTS idx_cir_binding_created ON clickup_import_runs (binding_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cir_status_phase ON clickup_import_runs (status, phase);

-- 3. ClickUp Import & Drift Issues ---------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS clickup_import_issues (
    id BIGSERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES clickup_import_runs(id) ON DELETE CASCADE,
    remote_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'warning',
    message TEXT NOT NULL DEFAULT '',
    resolved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_issues'::regclass AND conname = 'chk_cii_kind') THEN
        ALTER TABLE clickup_import_issues ADD CONSTRAINT chk_cii_kind
            CHECK (length(btrim(kind)) BETWEEN 1 AND 60) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_issues'::regclass AND conname = 'chk_cii_remote_id_len') THEN
        ALTER TABLE clickup_import_issues ADD CONSTRAINT chk_cii_remote_id_len
            CHECK (length(remote_id) <= 200) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'clickup_import_issues'::regclass AND conname = 'chk_cii_message_len') THEN
        ALTER TABLE clickup_import_issues ADD CONSTRAINT chk_cii_message_len
            CHECK (length(message) <= 2000) NOT VALID;
    END IF;
END $$;

ALTER TABLE clickup_import_issues VALIDATE CONSTRAINT chk_cii_kind;
ALTER TABLE clickup_import_issues VALIDATE CONSTRAINT chk_cii_remote_id_len;
ALTER TABLE clickup_import_issues VALIDATE CONSTRAINT chk_cii_message_len;

CREATE INDEX IF NOT EXISTS idx_cii_run_open ON clickup_import_issues (run_id, resolved_at);
CREATE INDEX IF NOT EXISTS idx_cii_remote ON clickup_import_issues (remote_id) WHERE remote_id <> '';
