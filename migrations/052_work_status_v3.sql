-- 052_work_status_v3.sql
-- ERP v3 Phase 1: ClickUp-parity 10-status model, transition rules, client task prefixes & deliverable seq, tags.
-- Idempotent; constraints added NOT VALID then VALIDATEd; no runtime sync trigger on stage/status
-- (app transition function keeps stage/status in step while BOARD_STATUS_MODEL=legacy).

-- 1. Work statuses -------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS work_statuses (
    key TEXT PRIMARY KEY CHECK (key ~ '^[a-z][a-z0-9_]{1,40}$'),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 60),
    color_dark TEXT NOT NULL CHECK (color_dark ~ '^#[0-9A-Fa-f]{6}$'),
    color_light TEXT NOT NULL CHECK (color_light ~ '^#[0-9A-Fa-f]{6}$'),
    category TEXT NOT NULL CHECK (category IN ('open', 'waiting_client', 'active', 'review', 'done', 'closed')),
    sla_mode TEXT NOT NULL CHECK (sla_mode IN ('not_started', 'running', 'paused', 'stopped')),
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

INSERT INTO work_statuses (key, label, color_dark, color_light, category, sla_mode, sort_order) VALUES
    ('to_do',           'TO DO',             '#F2C94C', '#F2C94C', 'open',           'running',     1),
    ('awaiting_assets', 'AWAITING ASSETS',   '#4B5563', '#4B5563', 'waiting_client', 'not_started', 2),
    ('in_progress',     'IN PROGRESS',       '#3B82F6', '#2563EB', 'active',         'running',     3),
    ('in_review',       'IN REVIEW',         '#F97316', '#C2410C', 'review',         'running',     4),
    ('in_revision',     'IN REVISION',       '#EC4899', '#BE185D', 'active',         'running',     5),
    ('delivered',       'DELIVERED',         '#22C55E', '#22C55E', 'waiting_client', 'paused',      6),
    ('client_feedback', 'CLIENT''S FEEDBACK','#EF4444', '#DC2626', 'active',         'running',     7),
    ('completed',       'COMPLETED',         '#15803D', '#15803D', 'done',           'stopped',     8),
    ('rejected',        'REJECTED',          '#111827', '#111827', 'closed',         'stopped',     9),
    ('on_hold',         'ON-HOLD',           '#9CA3AF', '#6B7280', 'waiting_client', 'paused',     10)
ON CONFLICT (key) DO NOTHING;

-- 2. Deliverables status column & backfill from 7 v2 stages --------------------------------------------------------
ALTER TABLE deliverables ADD COLUMN IF NOT EXISTS status TEXT;

UPDATE deliverables
SET status = CASE stage
    WHEN 'footage_received' THEN 'to_do'
    WHEN 'rough_cut'        THEN 'in_progress'
    WHEN 'sound_color'      THEN 'in_progress'
    WHEN 'internal_qc'      THEN 'in_review'
    WHEN 'client_review'    THEN 'delivered'
    WHEN 'revisions'        THEN 'in_revision'
    WHEN 'final_delivery'   THEN 'completed'
    ELSE 'to_do'
END
WHERE status IS NULL;

ALTER TABLE deliverables ALTER COLUMN status SET DEFAULT 'to_do';
ALTER TABLE deliverables ALTER COLUMN status SET NOT NULL;

ALTER TABLE deliverables DROP CONSTRAINT IF EXISTS fk_deliverables_status;
ALTER TABLE deliverables ADD CONSTRAINT fk_deliverables_status
    FOREIGN KEY (status) REFERENCES work_statuses(key) NOT VALID;
ALTER TABLE deliverables VALIDATE CONSTRAINT fk_deliverables_status;

CREATE INDEX IF NOT EXISTS idx_deliverables_status_sla ON deliverables (status, sla_status);

-- 3. Deliverable stages history: nullable v3 status columns --------------------------------------------------------
ALTER TABLE deliverable_stages
    ADD COLUMN IF NOT EXISTS from_status TEXT,
    ADD COLUMN IF NOT EXISTS to_status TEXT;

ALTER TABLE deliverable_stages DROP CONSTRAINT IF EXISTS fk_deliverable_stages_from_status;
ALTER TABLE deliverable_stages ADD CONSTRAINT fk_deliverable_stages_from_status
    FOREIGN KEY (from_status) REFERENCES work_statuses(key) NOT VALID;
ALTER TABLE deliverable_stages VALIDATE CONSTRAINT fk_deliverable_stages_from_status;

ALTER TABLE deliverable_stages DROP CONSTRAINT IF EXISTS fk_deliverable_stages_to_status;
ALTER TABLE deliverable_stages ADD CONSTRAINT fk_deliverable_stages_to_status
    FOREIGN KEY (to_status) REFERENCES work_statuses(key) NOT VALID;
ALTER TABLE deliverable_stages VALIDATE CONSTRAINT fk_deliverable_stages_to_status;

-- 4. Role status transition rules ----------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS status_transition_rules (
    id SERIAL PRIMARY KEY,
    role_code TEXT NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    UNIQUE (role_code, from_status, to_status)
);

ALTER TABLE status_transition_rules DROP CONSTRAINT IF EXISTS fk_str_role_code;
ALTER TABLE status_transition_rules ADD CONSTRAINT fk_str_role_code
    FOREIGN KEY (role_code) REFERENCES roles(code) ON DELETE CASCADE NOT VALID;
ALTER TABLE status_transition_rules VALIDATE CONSTRAINT fk_str_role_code;

ALTER TABLE status_transition_rules DROP CONSTRAINT IF EXISTS fk_str_from_status;
ALTER TABLE status_transition_rules ADD CONSTRAINT fk_str_from_status
    FOREIGN KEY (from_status) REFERENCES work_statuses(key) ON DELETE CASCADE NOT VALID;
ALTER TABLE status_transition_rules VALIDATE CONSTRAINT fk_str_from_status;

ALTER TABLE status_transition_rules DROP CONSTRAINT IF EXISTS fk_str_to_status;
ALTER TABLE status_transition_rules ADD CONSTRAINT fk_str_to_status
    FOREIGN KEY (to_status) REFERENCES work_statuses(key) ON DELETE CASCADE NOT VALID;
ALTER TABLE status_transition_rules VALIDATE CONSTRAINT fk_str_to_status;

ALTER TABLE status_transition_rules DROP CONSTRAINT IF EXISTS chk_str_not_self;
ALTER TABLE status_transition_rules ADD CONSTRAINT chk_str_not_self
    CHECK (from_status <> to_status) NOT VALID;
ALTER TABLE status_transition_rules VALIDATE CONSTRAINT chk_str_not_self;

-- Seed all moves for super_admin and project_manager, plus editor defaults (spec 03 section 3.3).
INSERT INTO status_transition_rules (role_code, from_status, to_status)
SELECT r.code, f.key, t.key
FROM roles r
CROSS JOIN work_statuses f
CROSS JOIN work_statuses t
WHERE r.code IN ('super_admin', 'project_manager')
  AND f.key <> t.key
ON CONFLICT (role_code, from_status, to_status) DO NOTHING;

INSERT INTO status_transition_rules (role_code, from_status, to_status)
SELECT r.code, v.from_status, v.to_status
FROM (VALUES
    ('to_do',           'in_progress'),
    ('in_progress',     'in_review'),
    ('client_feedback', 'in_revision'),
    ('in_revision',     'in_review')
) AS v(from_status, to_status)
JOIN roles r ON r.code = 'editor'
ON CONFLICT (role_code, from_status, to_status) DO NOTHING;

-- 5. Client task_prefix and deliverable seq (task codes like "NORTHL #1") ------------------------------------------
ALTER TABLE clients ADD COLUMN IF NOT EXISTS task_prefix TEXT;

CREATE OR REPLACE FUNCTION sz_derive_task_prefix(p_name TEXT, p_id INTEGER) RETURNS TEXT AS $$
DECLARE
    cleaned TEXT;
BEGIN
    cleaned := regexp_replace(upper(coalesce(p_name, '')), '[^A-Z0-9]+', '', 'g');
    IF length(cleaned) < 2 THEN
        cleaned := 'CL' || coalesce(p_id, 0)::TEXT;
    END IF;
    RETURN left(cleaned, 6);
END;
$$ LANGUAGE plpgsql IMMUTABLE;

DO $$
DECLARE
    rec RECORD;
    base_prefix TEXT;
    cand TEXT;
    suffix INTEGER;
BEGIN
    FOR rec IN
        SELECT id, company_name
        FROM clients
        WHERE task_prefix IS NULL OR btrim(task_prefix) = ''
        ORDER BY id ASC
    LOOP
        base_prefix := sz_derive_task_prefix(rec.company_name, rec.id);
        cand := base_prefix;
        suffix := 2;
        WHILE EXISTS (SELECT 1 FROM clients WHERE task_prefix = cand AND id <> rec.id) LOOP
            cand := left(base_prefix, 12 - length(suffix::TEXT)) || suffix::TEXT;
            suffix := suffix + 1;
        END LOOP;
        UPDATE clients SET task_prefix = cand WHERE id = rec.id;
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_clients_task_prefix ON clients (task_prefix);
ALTER TABLE clients DROP CONSTRAINT IF EXISTS chk_clients_task_prefix;
ALTER TABLE clients ADD CONSTRAINT chk_clients_task_prefix
    CHECK (task_prefix ~ '^[A-Z0-9]{2,12}$') NOT VALID;
ALTER TABLE clients VALIDATE CONSTRAINT chk_clients_task_prefix;
ALTER TABLE clients ALTER COLUMN task_prefix SET NOT NULL;

CREATE OR REPLACE FUNCTION sz_clients_assign_task_prefix() RETURNS trigger AS $$
DECLARE
    base_prefix TEXT;
    cand TEXT;
    suffix INTEGER;
BEGIN
    IF NEW.task_prefix IS NULL OR btrim(NEW.task_prefix) = '' THEN
        PERFORM pg_advisory_xact_lock(hashtext('clients_task_prefix'));
        base_prefix := sz_derive_task_prefix(NEW.company_name, COALESCE(NEW.id, 0));
        cand := base_prefix;
        suffix := 2;
        WHILE EXISTS (SELECT 1 FROM clients WHERE task_prefix = cand) LOOP
            cand := left(base_prefix, 12 - length(suffix::TEXT)) || suffix::TEXT;
            suffix := suffix + 1;
        END LOOP;
        NEW.task_prefix := cand;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_clients_assign_task_prefix ON clients;
CREATE TRIGGER trg_clients_assign_task_prefix
    BEFORE INSERT ON clients
    FOR EACH ROW EXECUTE FUNCTION sz_clients_assign_task_prefix();

ALTER TABLE deliverables ADD COLUMN IF NOT EXISTS seq INTEGER;

WITH max_seq AS (
    SELECT client_id, COALESCE(MAX(seq), 0) AS base_seq
    FROM deliverables
    GROUP BY client_id
),
numbered AS (
    SELECT d.id,
           m.base_seq + ROW_NUMBER() OVER (PARTITION BY d.client_id ORDER BY d.created_at ASC, d.id ASC) AS rn
    FROM deliverables d
    JOIN max_seq m ON m.client_id = d.client_id
    WHERE d.seq IS NULL
)
UPDATE deliverables d
SET seq = n.rn
FROM numbered n
WHERE d.id = n.id;

CREATE UNIQUE INDEX IF NOT EXISTS uq_deliverables_client_seq ON deliverables (client_id, seq);
ALTER TABLE deliverables DROP CONSTRAINT IF EXISTS chk_deliverables_seq_pos;
ALTER TABLE deliverables ADD CONSTRAINT chk_deliverables_seq_pos
    CHECK (seq > 0) NOT VALID;
ALTER TABLE deliverables VALIDATE CONSTRAINT chk_deliverables_seq_pos;
ALTER TABLE deliverables ALTER COLUMN seq SET NOT NULL;

CREATE OR REPLACE FUNCTION sz_deliverables_assign_seq() RETURNS trigger AS $$
BEGIN
    IF NEW.seq IS NULL THEN
        PERFORM pg_advisory_xact_lock(hashtext('deliverables_seq:' || NEW.client_id::TEXT));
        SELECT COALESCE(MAX(seq), 0) + 1 INTO NEW.seq
        FROM deliverables
        WHERE client_id = NEW.client_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_deliverables_assign_seq ON deliverables;
CREATE TRIGGER trg_deliverables_assign_seq
    BEFORE INSERT ON deliverables
    FOR EACH ROW EXECUTE FUNCTION sz_deliverables_assign_seq();

-- 6. Tags & bracketed [tag] backfill -------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tags (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 60),
    slug TEXT NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9_-]{0,59}$'),
    color TEXT NOT NULL DEFAULT '#64748B' CHECK (color ~ '^#[0-9A-Fa-f]{6}$'),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

CREATE TABLE IF NOT EXISTS deliverable_tags (
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    PRIMARY KEY (deliverable_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_deliverable_tags_tag ON deliverable_tags (tag_id, deliverable_id);

CREATE TABLE IF NOT EXISTS internal_task_tags (
    internal_task_id INTEGER NOT NULL REFERENCES internal_tasks(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    PRIMARY KEY (internal_task_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_internal_task_tags_tag ON internal_task_tags (tag_id, internal_task_id);

DO $$
DECLARE
    has_notes BOOLEAN;
    rec RECORD;
    tok_match TEXT[];
    raw_name TEXT;
    tag_slug TEXT;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'deliverables' AND column_name = 'notes'
    ) INTO has_notes;

    FOR rec IN
        SELECT id, brief_notes AS txt FROM deliverables WHERE brief_notes LIKE '%[%]%'
    LOOP
        FOR tok_match IN
            SELECT m FROM regexp_matches(rec.txt, '\[([^\[\]\r\n]{1,60})\]', 'g') AS m
        LOOP
            raw_name := left(btrim(tok_match[1]), 60);
            tag_slug := left(btrim(regexp_replace(lower(raw_name), '[^a-z0-9_-]+', '-', 'g'), '-_'), 60);
            IF tag_slug ~ '^[a-z0-9][a-z0-9_-]{0,59}$' AND length(raw_name) >= 1 THEN
                INSERT INTO tags (name, slug) VALUES (raw_name, tag_slug) ON CONFLICT (slug) DO NOTHING;
                INSERT INTO deliverable_tags (deliverable_id, tag_id)
                SELECT rec.id, t.id FROM tags t WHERE t.slug = tag_slug
                ON CONFLICT (deliverable_id, tag_id) DO NOTHING;
            END IF;
        END LOOP;
    END LOOP;

    IF has_notes THEN
        FOR rec IN EXECUTE
            'SELECT id, notes AS txt FROM deliverables WHERE notes IS NOT NULL AND notes LIKE ''%[%]%'''
        LOOP
            FOR tok_match IN
                SELECT m FROM regexp_matches(rec.txt, '\[([^\[\]\r\n]{1,60})\]', 'g') AS m
            LOOP
                raw_name := left(btrim(tok_match[1]), 60);
                tag_slug := left(btrim(regexp_replace(lower(raw_name), '[^a-z0-9_-]+', '-', 'g'), '-_'), 60);
                IF tag_slug ~ '^[a-z0-9][a-z0-9_-]{0,59}$' AND length(raw_name) >= 1 THEN
                    INSERT INTO tags (name, slug) VALUES (raw_name, tag_slug) ON CONFLICT (slug) DO NOTHING;
                    INSERT INTO deliverable_tags (deliverable_id, tag_id)
                    SELECT rec.id, t.id FROM tags t WHERE t.slug = tag_slug
                    ON CONFLICT (deliverable_id, tag_id) DO NOTHING;
                END IF;
            END LOOP;
        END LOOP;
    END IF;
END $$;
