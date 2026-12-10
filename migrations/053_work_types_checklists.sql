-- 053_work_types_checklists.sql
-- ERP v3 Phase 1: work_types, subtask_types, checklist templates (Long form, Short form, Demo, Thumbnail),
-- deliverable work_type_key backfill, deliverable_subtasks extensions, and non-completed deliverable checklist backfill.

-- 1. Checklist templates & items (migration 048) ------------------------------------------------------------------
WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('Long form', 'long_form')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
),
resolved AS (
    SELECT id FROM t
    UNION ALL
    SELECT id FROM checklist_templates WHERE name = 'Long form' AND NOT EXISTS (SELECT 1 FROM t)
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT r.id, v.pass_no, v.label, v.sort_order
FROM resolved r
CROSS JOIN (VALUES
    (1, 'Footage check',         10),
    (1, 'Rough cut',             20),
    (1, 'Sound & color',         30),
    (1, 'Graphics and captions', 40),
    (2, 'Internal QC pass 1',    10),
    (2, 'Internal QC pass 2',    20),
    (2, 'Internal QC pass 3',    30),
    (3, 'Export and review link',10)
) AS v(pass_no, label, sort_order)
ON CONFLICT (template_id, pass_no, label) DO NOTHING;

WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('Short form', 'short_form')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
),
resolved AS (
    SELECT id FROM t
    UNION ALL
    SELECT id FROM checklist_templates WHERE name = 'Short form' AND NOT EXISTS (SELECT 1 FROM t)
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT r.id, v.pass_no, v.label, v.sort_order
FROM resolved r
CROSS JOIN (VALUES
    (1, 'Hook selected', 10),
    (1, 'Cut',           20),
    (1, 'Captions',      30),
    (1, 'Sound',         40),
    (2, 'QC',            10),
    (3, 'Export',        10)
) AS v(pass_no, label, sort_order)
ON CONFLICT (template_id, pass_no, label) DO NOTHING;

WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('Demo', 'demo_video')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
),
resolved AS (
    SELECT id FROM t
    UNION ALL
    SELECT id FROM checklist_templates WHERE name = 'Demo' AND NOT EXISTS (SELECT 1 FROM t)
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT r.id, v.pass_no, v.label, v.sort_order
FROM resolved r
CROSS JOIN (VALUES
    (1, 'Brief check', 10),
    (1, 'Cut',         20),
    (2, 'QC',          10),
    (3, 'Export',      10)
) AS v(pass_no, label, sort_order)
ON CONFLICT (template_id, pass_no, label) DO NOTHING;

WITH t AS (
    INSERT INTO checklist_templates (name, deliverable_type)
    VALUES ('Thumbnail', 'thumbnail_pack')
    ON CONFLICT (name) DO NOTHING
    RETURNING id
),
resolved AS (
    SELECT id FROM t
    UNION ALL
    SELECT id FROM checklist_templates WHERE name = 'Thumbnail' AND NOT EXISTS (SELECT 1 FROM t)
)
INSERT INTO checklist_template_items (template_id, pass_no, label, sort_order)
SELECT r.id, v.pass_no, v.label, v.sort_order
FROM resolved r
CROSS JOIN (VALUES
    (1, 'Concept check',         10),
    (1, 'Layout and typography', 20),
    (2, 'QC',                    10),
    (3, 'Export',                10)
) AS v(pass_no, label, sort_order)
ON CONFLICT (template_id, pass_no, label) DO NOTHING;

-- 2. Work types ----------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS work_types (
    key TEXT PRIMARY KEY CHECK (key ~ '^[a-z][a-z0-9_]{1,40}$'),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    points NUMERIC(6,2) NOT NULL DEFAULT 0 CHECK (points >= 0),
    default_estimate_minutes INTEGER CHECK (default_estimate_minutes IS NULL OR default_estimate_minutes >= 0),
    default_sla_hours INTEGER CHECK (default_sla_hours IS NULL OR default_sla_hours > 0),
    checklist_template_id INTEGER REFERENCES checklist_templates(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

INSERT INTO work_types (key, label, points, default_estimate_minutes, default_sla_hours, checklist_template_id, sort_order)
SELECT v.key, v.label, v.points, v.est_min, v.sla_hrs, ct.id, v.sort_order
FROM (VALUES
    ('long_form',      'Long form video',  4.00, 720,  72, 'Long form',  10),
    ('short_form',     'Short form video', 2.00, 180,  24, 'Short form', 20),
    ('demo_video',     'Demo video',       1.00, 120,  24, 'Demo',       30),
    ('thumbnail_pack', 'Thumbnail pack',   0.00,  60,  24, 'Thumbnail',  40),
    ('internal',       'Internal task',    0.00, NULL::INTEGER, NULL::INTEGER, NULL::TEXT, 50)
) AS v(key, label, points, est_min, sla_hrs, tpl_name, sort_order)
LEFT JOIN checklist_templates ct ON ct.name = v.tpl_name
ON CONFLICT (key) DO NOTHING;

UPDATE work_types wt
SET checklist_template_id = ct.id
FROM (VALUES
    ('long_form',      'Long form'),
    ('short_form',     'Short form'),
    ('demo_video',     'Demo'),
    ('thumbnail_pack', 'Thumbnail')
) AS m(wt_key, tpl_name)
JOIN checklist_templates ct ON ct.name = m.tpl_name
WHERE wt.key = m.wt_key
  AND wt.checklist_template_id IS NULL;

-- 3. Deliverables work_type_key & backfill -------------------------------------------------------------------------
ALTER TABLE deliverables ADD COLUMN IF NOT EXISTS work_type_key TEXT;

UPDATE deliverables
SET work_type_key = CASE lower(btrim(COALESCE(deliverable_type, '')))
    WHEN 'long_form'          THEN 'long_form'
    WHEN 'youtube video'      THEN 'long_form'
    WHEN 'youtube long-form'  THEN 'long_form'
    WHEN 'vsl'                THEN 'long_form'
    WHEN 'short_form'         THEN 'short_form'
    WHEN 'shorts pack'        THEN 'short_form'
    WHEN 'shorts'             THEN 'short_form'
    WHEN 'short'              THEN 'short_form'
    WHEN 'reel'               THEN 'short_form'
    WHEN 'tiktok'             THEN 'short_form'
    WHEN 'demo_video'         THEN 'demo_video'
    WHEN 'demo video'         THEN 'demo_video'
    WHEN 'demo'               THEN 'demo_video'
    WHEN 'thumbnail_pack'     THEN 'thumbnail_pack'
    WHEN 'thumbnail pack'     THEN 'thumbnail_pack'
    WHEN 'thumbnail'          THEN 'thumbnail_pack'
    WHEN 'internal'           THEN 'internal'
    WHEN 'internal task'      THEN 'internal'
    ELSE 'long_form'
END
WHERE work_type_key IS NULL;

ALTER TABLE deliverables ALTER COLUMN work_type_key SET DEFAULT 'long_form';
ALTER TABLE deliverables ALTER COLUMN work_type_key SET NOT NULL;

ALTER TABLE deliverables DROP CONSTRAINT IF EXISTS fk_deliverables_work_type;
ALTER TABLE deliverables ADD CONSTRAINT fk_deliverables_work_type
    FOREIGN KEY (work_type_key) REFERENCES work_types(key) NOT VALID;
ALTER TABLE deliverables VALIDATE CONSTRAINT fk_deliverables_work_type;

-- 4. Subtask types & deliverable_subtasks columns ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS subtask_types (
    key TEXT PRIMARY KEY CHECK (key ~ '^[a-z][a-z0-9_]{1,40}$'),
    label TEXT NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    points NUMERIC(6,2) NOT NULL DEFAULT 0 CHECK (points >= 0),
    sort_order INTEGER NOT NULL DEFAULT 100,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
);

INSERT INTO subtask_types (key, label, points, sort_order) VALUES
    ('thumbnail',       'Thumbnail',       0.00, 10),
    ('script',          'Script',          0.00, 20),
    ('color_grade',     'Color grade',     0.00, 30),
    ('sound_design',    'Sound design',    0.00, 40),
    ('motion_graphics', 'Motion graphics', 0.00, 50),
    ('captions',        'Captions',        0.00, 60),
    ('shorts_cutdown',  'Shorts cutdown',  0.00, 70),
    ('research',        'Research',        0.00, 80)
ON CONFLICT (key) DO NOTHING;

ALTER TABLE deliverable_subtasks
    ADD COLUMN IF NOT EXISTS subtask_type_key TEXT,
    ADD COLUMN IF NOT EXISTS estimate_minutes INTEGER,
    ADD COLUMN IF NOT EXISTS points_override NUMERIC(6,2);

ALTER TABLE deliverable_subtasks DROP CONSTRAINT IF EXISTS fk_ds_subtask_type;
ALTER TABLE deliverable_subtasks ADD CONSTRAINT fk_ds_subtask_type
    FOREIGN KEY (subtask_type_key) REFERENCES subtask_types(key) NOT VALID;
ALTER TABLE deliverable_subtasks VALIDATE CONSTRAINT fk_ds_subtask_type;

ALTER TABLE deliverable_subtasks DROP CONSTRAINT IF EXISTS chk_ds_estimate_minutes;
ALTER TABLE deliverable_subtasks ADD CONSTRAINT chk_ds_estimate_minutes
    CHECK (estimate_minutes IS NULL OR estimate_minutes >= 0) NOT VALID;
ALTER TABLE deliverable_subtasks VALIDATE CONSTRAINT chk_ds_estimate_minutes;

ALTER TABLE deliverable_subtasks DROP CONSTRAINT IF EXISTS chk_ds_points_override;
ALTER TABLE deliverable_subtasks ADD CONSTRAINT chk_ds_points_override
    CHECK (points_override IS NULL OR points_override >= 0) NOT VALID;
ALTER TABLE deliverable_subtasks VALIDATE CONSTRAINT chk_ds_points_override;

-- 5. Backfill checklist items on existing non-completed deliverables (spec 03 section 3.2) -------------------------
-- Preserve existing QC checklist rounds on internal_qc and later deliverables; only materialize checklists
-- for non-completed deliverables that currently have no deliverable_checklist_items rows at all.
DO $$
DECLARE
    drec RECORD;
    tpl_id INTEGER;
    rev_round INTEGER;
    actor_uid INTEGER;
BEGIN
    FOR drec IN
        SELECT d.id, d.stage, d.status, d.work_type_key, d.checklist_template_id,
               GREATEST(COALESCE(d.revision_count, 0), 0) AS rev_round,
               p.pm_id, e.user_id AS editor_user_id
        FROM deliverables d
        LEFT JOIN projects p ON p.id = d.project_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE d.stage <> 'final_delivery'
          AND d.status NOT IN ('completed', 'rejected')
          AND NOT EXISTS (
              SELECT 1 FROM deliverable_checklist_items dci WHERE dci.deliverable_id = d.id
          )
    LOOP
        tpl_id := drec.checklist_template_id;
        IF tpl_id IS NULL THEN
            SELECT wt.checklist_template_id INTO tpl_id
            FROM work_types wt
            WHERE wt.key = drec.work_type_key;
        END IF;

        IF tpl_id IS NOT NULL THEN
            UPDATE deliverables
            SET checklist_template_id = COALESCE(checklist_template_id, tpl_id)
            WHERE id = drec.id;

            rev_round := drec.rev_round;
            INSERT INTO deliverable_checklist_items
                (deliverable_id, template_item_id, pass_no, label, is_required, revision_round, sort_order)
            SELECT drec.id, cti.id, cti.pass_no, cti.label, cti.is_required, rev_round, cti.sort_order
            FROM checklist_template_items cti
            WHERE cti.template_id = tpl_id
            ON CONFLICT (deliverable_id, template_item_id, revision_round)
                WHERE template_item_id IS NOT NULL DO NOTHING;

            -- For sound_color deliverables, tick "Rough cut" (and "Footage check"), leaving "Sound & color" open.
            IF drec.stage = 'sound_color' THEN
                actor_uid := COALESCE(
                    drec.editor_user_id,
                    drec.pm_id,
                    (SELECT id FROM users ORDER BY id ASC LIMIT 1)
                );
                IF actor_uid IS NOT NULL THEN
                    UPDATE deliverable_checklist_items
                    SET checked_by = actor_uid,
                        checked_at = (NOW() AT TIME ZONE 'UTC')
                    WHERE deliverable_id = drec.id
                      AND revision_round = rev_round
                      AND lower(label) IN ('footage check', 'rough cut')
                      AND checked_at IS NULL;
                END IF;
            END IF;
        END IF;
    END LOOP;
END $$;
