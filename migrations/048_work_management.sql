-- 048_work_management.sql

CREATE TABLE milestones (
    id SERIAL PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 200),
    due_on DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'met', 'missed', 'cancelled')),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE internal_tasks (
    id SERIAL PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 300),
    description_md TEXT NOT NULL DEFAULT '' CHECK (length(description_md) <= 20000),
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'blocked', 'done', 'cancelled')),
    priority SMALLINT NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 4),
    assignee_employee_id INTEGER REFERENCES employees(id),
    start_on DATE,
    due_on DATE,
    estimate_minutes INTEGER CHECK (estimate_minutes >= 0),
    is_billable BOOLEAN NOT NULL DEFAULT FALSE,
    board_rank NUMERIC(20,10),
    created_by INTEGER REFERENCES users(id),
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_it_dates CHECK (due_on IS NULL OR start_on IS NULL OR due_on >= start_on),
    CONSTRAINT chk_it_done CHECK ((status = 'done') = (completed_at IS NOT NULL))
);
CREATE INDEX idx_internal_tasks_assignee ON internal_tasks (assignee_employee_id, status);

CREATE TABLE checklist_templates (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    deliverable_type TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE checklist_template_items (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE,
    pass_no SMALLINT NOT NULL CHECK (pass_no BETWEEN 1 AND 3),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 2 AND 200),
    is_required BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    UNIQUE (template_id, pass_no, label)
);

WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('YouTube long-form 3-pass QC', 'YouTube Video')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT t.id, v.pass_no, v.label, v.sort_order
FROM t, (VALUES
    (1, 'Export plays end to end with no black or flash frames', 10),
    (1, 'Audio loudness and peaks match the client delivery spec', 20),
    (1, 'Captions and on-screen text spell-checked', 30),
    (1, 'Brand kit applied: fonts, colours, lower thirds, end screen', 40),
    (2, 'Hook and pacing reviewed against the retention brief', 10),
    (2, 'Colour consistent across scenes and cameras', 20),
    (2, 'Music and stock licences recorded in the asset links', 30),
    (3, 'Client style memory rules checked', 10),
    (3, 'Export settings match the delivery spec', 20),
    (3, 'Review link permissions and expiry set correctly', 30)
) AS v(pass_no, label, sort_order);

ALTER TABLE deliverables
    ADD COLUMN IF NOT EXISTS priority SMALLINT NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS start_on DATE,
    ADD COLUMN IF NOT EXISTS milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS board_rank NUMERIC(20,10),
    ADD COLUMN IF NOT EXISTS checklist_template_id INTEGER REFERENCES checklist_templates(id);
ALTER TABLE deliverables ADD CONSTRAINT chk_deliverables_priority CHECK (priority BETWEEN 1 AND 4) NOT VALID;
ALTER TABLE deliverables VALIDATE CONSTRAINT chk_deliverables_priority;

CREATE TABLE deliverable_subtasks (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER REFERENCES deliverables(id) ON DELETE CASCADE,
    internal_task_id INTEGER REFERENCES internal_tasks(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 2 AND 300),
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'done', 'cancelled')),
    assignee_employee_id INTEGER REFERENCES employees(id),
    due_on DATE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    CONSTRAINT chk_subtask_one_parent CHECK (num_nonnulls(deliverable_id, internal_task_id) = 1)
);
CREATE INDEX idx_subtasks_deliverable ON deliverable_subtasks (deliverable_id) WHERE deliverable_id IS NOT NULL;
CREATE INDEX idx_subtasks_task ON deliverable_subtasks (internal_task_id) WHERE internal_task_id IS NOT NULL;

CREATE TABLE deliverable_checklist_items (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id) ON DELETE CASCADE,
    template_item_id INTEGER REFERENCES checklist_template_items(id) ON DELETE SET NULL,
    pass_no SMALLINT NOT NULL CHECK (pass_no BETWEEN 1 AND 3),
    label TEXT NOT NULL,
    is_required BOOLEAN NOT NULL DEFAULT TRUE,
    revision_round INTEGER NOT NULL DEFAULT 0 CHECK (revision_round >= 0),
    checked_by INTEGER REFERENCES users(id),
    checked_at TIMESTAMPTZ,
    sort_order INTEGER NOT NULL DEFAULT 100,
    CONSTRAINT chk_dci_checked CHECK ((checked_by IS NULL) = (checked_at IS NULL))
);
CREATE UNIQUE INDEX uq_dci_item_round ON deliverable_checklist_items (deliverable_id, template_item_id, revision_round)
    WHERE template_item_id IS NOT NULL;

CREATE TABLE deliverable_qc_overrides (
    id SERIAL PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id),
    revision_round INTEGER NOT NULL DEFAULT 0,
    unchecked_item_ids INTEGER[] NOT NULL,
    reason TEXT NOT NULL CHECK (length(btrim(reason)) >= 15),
    overridden_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TRIGGER trg_deliverable_qc_overrides_no_delete BEFORE DELETE ON deliverable_qc_overrides
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE OR REPLACE FUNCTION sz_work_ref_exists(p_kind TEXT, p_id INTEGER) RETURNS BOOLEAN AS $$
    SELECT CASE p_kind
        WHEN 'deliverable' THEN EXISTS (SELECT 1 FROM deliverables WHERE id = p_id)
        WHEN 'internal_task' THEN EXISTS (SELECT 1 FROM internal_tasks WHERE id = p_id)
        WHEN 'milestone' THEN EXISTS (SELECT 1 FROM milestones WHERE id = p_id)
        ELSE FALSE
    END;
$$ LANGUAGE sql STABLE;

CREATE TABLE task_dependencies (
    id SERIAL PRIMARY KEY,
    blocker_kind TEXT NOT NULL CHECK (blocker_kind IN ('deliverable', 'internal_task', 'milestone')),
    blocker_id INTEGER NOT NULL,
    blocked_kind TEXT NOT NULL CHECK (blocked_kind IN ('deliverable', 'internal_task', 'milestone')),
    blocked_id INTEGER NOT NULL,
    lag_working_days SMALLINT NOT NULL DEFAULT 0 CHECK (lag_working_days BETWEEN 0 AND 60),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (blocker_kind, blocker_id, blocked_kind, blocked_id),
    CONSTRAINT chk_dep_not_self CHECK (NOT (blocker_kind = blocked_kind AND blocker_id = blocked_id))
);
CREATE INDEX idx_dep_blocked ON task_dependencies (blocked_kind, blocked_id);

CREATE OR REPLACE FUNCTION sz_task_dependency_guard() RETURNS trigger AS $$
DECLARE
    creates_cycle BOOLEAN;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('task_dependencies'));
    IF NOT sz_work_ref_exists(NEW.blocker_kind, NEW.blocker_id)
       OR NOT sz_work_ref_exists(NEW.blocked_kind, NEW.blocked_id) THEN
        RAISE EXCEPTION 'Dependency references a missing work item';
    END IF;
    WITH RECURSIVE downstream(kind, ref_id, depth) AS (
        SELECT NEW.blocked_kind, NEW.blocked_id, 0
        UNION
        SELECT d.blocked_kind, d.blocked_id, w.depth + 1
        FROM task_dependencies d
        JOIN downstream w ON d.blocker_kind = w.kind AND d.blocker_id = w.ref_id
        WHERE w.depth < 200
    )
    SELECT EXISTS (SELECT 1 FROM downstream WHERE kind = NEW.blocker_kind AND ref_id = NEW.blocker_id)
    INTO creates_cycle;
    IF creates_cycle THEN
        RAISE EXCEPTION 'Dependency % % -> % % would create a cycle',
            NEW.blocker_kind, NEW.blocker_id, NEW.blocked_kind, NEW.blocked_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_task_dependencies_guard BEFORE INSERT OR UPDATE ON task_dependencies
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_guard();

CREATE OR REPLACE FUNCTION sz_task_dependency_cleanup() RETURNS trigger AS $$
BEGIN
    DELETE FROM task_dependencies
    WHERE (blocker_kind = TG_ARGV[0] AND blocker_id = OLD.id)
       OR (blocked_kind = TG_ARGV[0] AND blocked_id = OLD.id);
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_deliverables_dep_cleanup AFTER DELETE ON deliverables
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('deliverable');
CREATE TRIGGER trg_internal_tasks_dep_cleanup AFTER DELETE ON internal_tasks
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('internal_task');
CREATE TRIGGER trg_milestones_dep_cleanup AFTER DELETE ON milestones
    FOR EACH ROW EXECUTE FUNCTION sz_task_dependency_cleanup('milestone');

CREATE TABLE time_entries (
    id BIGSERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    deliverable_id INTEGER REFERENCES deliverables(id),
    internal_task_id INTEGER REFERENCES internal_tasks(id),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    duration_seconds INTEGER GENERATED ALWAYS AS (
        CASE WHEN ended_at IS NULL THEN NULL ELSE EXTRACT(EPOCH FROM (ended_at - started_at))::INTEGER END
    ) STORED,
    source TEXT NOT NULL DEFAULT 'timer' CHECK (source IN ('timer', 'manual', 'legacy_log_hours')),
    is_billable BOOLEAN NOT NULL DEFAULT TRUE,
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
    voided_reason TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_te_one_target CHECK (num_nonnulls(deliverable_id, internal_task_id) <= 1),
    CONSTRAINT chk_te_order CHECK (ended_at IS NULL OR ended_at > started_at),
    CONSTRAINT chk_te_max_span CHECK (ended_at IS NULL OR ended_at - started_at <= INTERVAL '16 hours'),
    CONSTRAINT chk_te_void_reason CHECK (status <> 'voided' OR length(btrim(voided_reason)) >= 5)
);
CREATE UNIQUE INDEX uq_time_entries_one_running ON time_entries (employee_id) WHERE ended_at IS NULL AND status = 'active';
CREATE INDEX idx_time_entries_deliverable ON time_entries (deliverable_id) WHERE status = 'active';
CREATE INDEX idx_time_entries_employee_day ON time_entries (employee_id, started_at);
CREATE TRIGGER trg_time_entries_no_delete BEFORE DELETE ON time_entries
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

CREATE VIEW v_deliverable_time_in_status AS
SELECT
    ds.deliverable_id,
    ds.to_stage AS stage,
    ds.created_at AS entered_at,
    LEAD(ds.created_at) OVER w AS left_at,
    EXTRACT(EPOCH FROM (COALESCE(LEAD(ds.created_at) OVER w, NOW()) - ds.created_at))::BIGINT AS seconds_in_stage,
    (LEAD(ds.created_at) OVER w IS NULL) AS is_current
FROM deliverable_stages ds
WINDOW w AS (PARTITION BY ds.deliverable_id ORDER BY ds.created_at, ds.id);

CREATE TABLE saved_views (
    id SERIAL PRIMARY KEY,
    module_key TEXT NOT NULL REFERENCES app_modules(module_key),
    view_type TEXT NOT NULL CHECK (view_type IN ('board', 'list', 'table', 'gantt', 'calendar')),
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 80),
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    visibility TEXT NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'role', 'everyone')),
    shared_role_id INTEGER REFERENCES roles(id),
    config_json JSONB NOT NULL CHECK (jsonb_typeof(config_json) = 'object' AND octet_length(config_json::TEXT) <= 16384),
    config_schema_version SMALLINT NOT NULL DEFAULT 1,
    is_default_for_owner BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_sv_role CHECK ((visibility = 'role') = (shared_role_id IS NOT NULL))
);
CREATE UNIQUE INDEX uq_saved_views_default ON saved_views (owner_user_id, module_key, view_type) WHERE is_default_for_owner;

CREATE TABLE work_templates (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    project_type TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE work_template_items (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES work_templates(id) ON DELETE CASCADE,
    item_key TEXT NOT NULL CHECK (item_key ~ '^[a-z0-9_]{1,40}$'),
    item_kind TEXT NOT NULL CHECK (item_kind IN ('deliverable', 'internal_task', 'milestone', 'subtask')),
    parent_item_key TEXT,
    title TEXT NOT NULL,
    deliverable_type TEXT NOT NULL DEFAULT '',
    offset_working_days SMALLINT NOT NULL DEFAULT 0 CHECK (offset_working_days BETWEEN 0 AND 365),
    duration_working_days SMALLINT NOT NULL DEFAULT 1 CHECK (duration_working_days BETWEEN 0 AND 120),
    depends_on_item_keys TEXT[] NOT NULL DEFAULT '{}',
    checklist_template_id INTEGER REFERENCES checklist_templates(id),
    estimated_hours NUMERIC(6,2) NOT NULL DEFAULT 0 CHECK (estimated_hours >= 0),
    sort_order INTEGER NOT NULL DEFAULT 100,
    UNIQUE (template_id, item_key),
    CONSTRAINT chk_wti_subtask_parent CHECK ((item_kind = 'subtask') = (parent_item_key IS NOT NULL))
);

ALTER TABLE wiki_pages
    ADD COLUMN IF NOT EXISTS parent_id INTEGER REFERENCES wiki_pages(id),
    ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 100,
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE wiki_pages ADD CONSTRAINT chk_wiki_not_own_parent CHECK (parent_id IS NULL OR parent_id <> id);

CREATE OR REPLACE FUNCTION sz_wiki_tree_guard() RETURNS trigger AS $$
DECLARE
    loop_hits INTEGER;
    ancestor_count INTEGER;
BEGIN
    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    WITH RECURSIVE up(id, parent_id, depth) AS (
        SELECT id, parent_id, 1 FROM wiki_pages WHERE id = NEW.parent_id
        UNION ALL
        SELECT w.id, w.parent_id, up.depth + 1
        FROM wiki_pages w JOIN up ON w.id = up.parent_id
        WHERE up.depth < 10
    )
    SELECT COUNT(*) FILTER (WHERE up.id = NEW.id), COALESCE(MAX(up.depth), 0)
    INTO loop_hits, ancestor_count
    FROM up;
    IF loop_hits > 0 THEN
        RAISE EXCEPTION 'Wiki page % cannot be its own ancestor', NEW.id;
    END IF;
    IF ancestor_count > 4 THEN
        RAISE EXCEPTION 'Wiki nesting is limited to 5 levels';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_wiki_pages_tree_guard BEFORE INSERT OR UPDATE OF parent_id ON wiki_pages
    FOR EACH ROW EXECUTE FUNCTION sz_wiki_tree_guard();

CREATE TABLE wiki_page_links (
    id SERIAL PRIMARY KEY,
    page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    deliverable_type TEXT,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    stage_key TEXT,
    CONSTRAINT chk_wpl_target CHECK (num_nonnulls(deliverable_type, client_id, stage_key) >= 1)
);
CREATE INDEX idx_wpl_type ON wiki_page_links (deliverable_type) WHERE deliverable_type IS NOT NULL;
CREATE INDEX idx_wpl_client ON wiki_page_links (client_id) WHERE client_id IS NOT NULL;
