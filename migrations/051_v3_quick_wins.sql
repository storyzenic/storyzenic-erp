-- 051_v3_quick_wins.sql
-- ERP v3 Phase 0 (quick wins), behind QUICK_WINS_V3 (default off). Additive only; nothing here changes v2 behaviour
-- until the flag is on. Numbering: applied migrations are immutable (checksums), so Phase 0 takes 051 and later
-- phases continue in implementation order (ADR-039, docs/specs/v3/08 section 8.1).
--
-- 1. assignment_rules (the Phase 0 slice of spec 055 scheduling; Phase 3's 056 ALTERs this table).
-- 2. goals / key results: description, key result owner and version column, archive and restore.
-- 3. internal_tasks: deal link and exact due time for first-response tasks.
-- 4. website_submissions: optional company field, automatic intake state, 'needs_review' status.
-- Pins and theme already have stores (user_dashboard_layouts.pinned_routes_json, theme cookie), so no
-- user_preferences table is created here (ADR-041).

-- 1. Assignment rules ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS assignment_rules (
    id SERIAL PRIMARY KEY,
    module TEXT NOT NULL,
    name TEXT NOT NULL,
    condition_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    strategy TEXT NOT NULL DEFAULT 'round_robin',
    user_pool JSONB NOT NULL,
    last_assigned_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_assignment_rules_module CHECK (module ~ '^[a-z][a-z0-9_]{1,40}$'),
    CONSTRAINT chk_assignment_rules_name CHECK (length(btrim(name)) BETWEEN 2 AND 120),
    CONSTRAINT chk_assignment_rules_strategy CHECK (strategy IN ('round_robin', 'load_balance')),
    CONSTRAINT chk_assignment_rules_pool CHECK (
        (jsonb_typeof(user_pool) = 'array' AND jsonb_array_length(user_pool) BETWEEN 1 AND 50)
        OR (jsonb_typeof(user_pool) = 'string' AND (user_pool #>> '{}') ~ '^[a-z][a-z0-9_]{1,40}$')
    ),
    CONSTRAINT chk_assignment_rules_condition CHECK (jsonb_typeof(condition_json) = 'object')
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_assignment_rules_module_name ON assignment_rules (module, lower(name));
CREATE INDEX IF NOT EXISTS idx_assignment_rules_active ON assignment_rules (module, is_active);

-- Default website lead rule: active Business Development users, fewest open deals first, ties rotate round robin.
INSERT INTO assignment_rules (module, name, condition_json, strategy, user_pool)
VALUES ('crm', 'Website leads', '{"source": "website"}'::jsonb, 'load_balance', '"business_development"'::jsonb)
ON CONFLICT (module, lower(name)) DO NOTHING;

-- 2. Goals and key results -----------------------------------------------------------------------------------------
ALTER TABLE goals
    ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE goals DROP CONSTRAINT IF EXISTS chk_goals_description_len;
ALTER TABLE goals ADD CONSTRAINT chk_goals_description_len CHECK (length(description) <= 4000) NOT VALID;
ALTER TABLE goals VALIDATE CONSTRAINT chk_goals_description_len;
ALTER TABLE goals DROP CONSTRAINT IF EXISTS chk_goals_archived_by;
ALTER TABLE goals ADD CONSTRAINT chk_goals_archived_by CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE goals VALIDATE CONSTRAINT chk_goals_archived_by;

ALTER TABLE goal_key_results
    ADD COLUMN IF NOT EXISTS owner_user_id INTEGER REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS archived_by INTEGER REFERENCES users(id);
ALTER TABLE goal_key_results DROP CONSTRAINT IF EXISTS chk_gkr_archived_by;
ALTER TABLE goal_key_results ADD CONSTRAINT chk_gkr_archived_by CHECK (archived_by IS NULL OR archived_at IS NOT NULL) NOT VALID;
ALTER TABLE goal_key_results VALIDATE CONSTRAINT chk_gkr_archived_by;
CREATE INDEX IF NOT EXISTS idx_goals_period_active ON goals (period_id) WHERE archived_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_gkr_goal_active ON goal_key_results (goal_id) WHERE archived_at IS NULL;

-- 3. Internal tasks: first-response tasks link to the deal and carry an exact due time ------------------------------
ALTER TABLE internal_tasks
    ADD COLUMN IF NOT EXISTS lead_id INTEGER REFERENCES leads(id),
    ADD COLUMN IF NOT EXISTS due_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_internal_tasks_lead_open ON internal_tasks (lead_id) WHERE lead_id IS NOT NULL AND status IN ('todo', 'in_progress', 'blocked');

-- 4. Website submissions: automatic intake --------------------------------------------------------------------------
ALTER TABLE website_submissions
    ADD COLUMN IF NOT EXISTS company TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS intake_status TEXT,
    ADD COLUMN IF NOT EXISTS intake_note TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS intake_processed_at TIMESTAMPTZ;
ALTER TABLE website_submissions DROP CONSTRAINT IF EXISTS chk_website_submissions_company_len;
ALTER TABLE website_submissions ADD CONSTRAINT chk_website_submissions_company_len CHECK (length(company) <= 120) NOT VALID;
ALTER TABLE website_submissions VALIDATE CONSTRAINT chk_website_submissions_company_len;
ALTER TABLE website_submissions DROP CONSTRAINT IF EXISTS chk_website_submissions_intake_status;
ALTER TABLE website_submissions ADD CONSTRAINT chk_website_submissions_intake_status
    CHECK (intake_status IS NULL OR intake_status IN ('pending', 'done', 'needs_review', 'failed')) NOT VALID;
ALTER TABLE website_submissions VALIDATE CONSTRAINT chk_website_submissions_intake_status;

-- Widen the status set ('needs_review' = failed the spam/quality check, no deal). Old values stay valid.
DO $$
DECLARE cname TEXT;
BEGIN
    FOR cname IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'website_submissions'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%status%' AND pg_get_constraintdef(oid) LIKE '%converted%'
    LOOP
        EXECUTE format('ALTER TABLE website_submissions DROP CONSTRAINT %I', cname);
    END LOOP;
END $$;
ALTER TABLE website_submissions ADD CONSTRAINT website_submissions_status_check
    CHECK (status IN ('new', 'converted', 'archived', 'needs_review')) NOT VALID;
ALTER TABLE website_submissions VALIDATE CONSTRAINT website_submissions_status_check;
CREATE INDEX IF NOT EXISTS idx_website_submissions_intake_pending ON website_submissions (created_at) WHERE intake_status = 'pending';
