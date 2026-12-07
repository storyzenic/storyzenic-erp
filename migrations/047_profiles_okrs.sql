-- 047_profiles_okrs.sql

CREATE TABLE departments (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE CHECK (length(btrim(name)) BETWEEN 2 AND 60),
    head_employee_id INTEGER REFERENCES employees(id),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- employees.department has no length limit today. Names are cut to 60 characters in both the insert and the
-- join below, so every employee still maps; HR renames a cut department in Settings afterwards.
INSERT INTO departments (name)
SELECT DISTINCT left(btrim(department), 60) FROM employees WHERE length(btrim(department)) >= 2
ON CONFLICT (name) DO NOTHING;

CREATE TABLE employee_avatars (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    mime_type TEXT NOT NULL CHECK (mime_type IN ('image/webp', 'image/jpeg')),
    byte_size INTEGER NOT NULL CHECK (byte_size BETWEEN 1 AND 524288),
    width_px SMALLINT NOT NULL CHECK (width_px BETWEEN 64 AND 1024),
    height_px SMALLINT NOT NULL,
    uploaded_by INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'replaced', 'removed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (employee_id, sha256),
    CONSTRAINT chk_avatar_square CHECK (height_px = width_px)
);
CREATE UNIQUE INDEX uq_employee_avatar_active ON employee_avatars (employee_id) WHERE status = 'active';

ALTER TABLE employees
    ADD COLUMN IF NOT EXISTS department_id INTEGER REFERENCES departments(id),
    ADD COLUMN IF NOT EXISTS job_designation_id INTEGER REFERENCES designations(id),
    ADD COLUMN IF NOT EXISTS manager_employee_id INTEGER REFERENCES employees(id),
    ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS bio TEXT NOT NULL DEFAULT '' CHECK (length(bio) <= 1000),
    ADD COLUMN IF NOT EXISTS avatar_id INTEGER REFERENCES employee_avatars(id),
    ADD COLUMN IF NOT EXISTS workstation_label TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS preferred_language TEXT NOT NULL DEFAULT 'en' CHECK (preferred_language IN ('en', 'bn'));
ALTER TABLE employees ADD CONSTRAINT chk_employees_not_own_manager
    CHECK (manager_employee_id IS NULL OR manager_employee_id <> id);
UPDATE employees e SET department_id = d.id
FROM departments d WHERE d.name = left(btrim(e.department), 60) AND e.department_id IS NULL;
UPDATE employees e SET job_designation_id = u.designation_id
FROM users u WHERE u.id = e.user_id AND e.job_designation_id IS NULL;

CREATE OR REPLACE FUNCTION sz_employee_manager_guard() RETURNS trigger AS $$
BEGIN
    IF NEW.manager_employee_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        WITH RECURSIVE chain(id, depth) AS (
            SELECT NEW.manager_employee_id, 1
            UNION ALL
            SELECT e.manager_employee_id, c.depth + 1
            FROM employees e JOIN chain c ON e.id = c.id
            WHERE e.manager_employee_id IS NOT NULL AND c.depth < 20
        )
        SELECT 1 FROM chain WHERE id = NEW.id
    ) THEN
        RAISE EXCEPTION 'Manager chain would loop back to employee %', NEW.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER trg_employees_manager_guard BEFORE INSERT OR UPDATE OF manager_employee_id ON employees
    FOR EACH ROW EXECUTE FUNCTION sz_employee_manager_guard();

CREATE TABLE skills (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL CHECK (category IN ('software', 'craft', 'language', 'domain')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);
INSERT INTO skills (name, category) VALUES
    ('Adobe Premiere Pro', 'software'), ('Adobe After Effects', 'software'), ('DaVinci Resolve', 'software'),
    ('Final Cut Pro', 'software'), ('Blender', 'software'), ('Adobe Photoshop', 'software'), ('Figma', 'software'),
    ('Retention editing', 'craft'), ('Color grading', 'craft'), ('Sound design', 'craft'),
    ('Motion graphics', 'craft'), ('Thumbnail design', 'craft'), ('Scriptwriting', 'craft'),
    ('Bangla', 'language'), ('English', 'language')
ON CONFLICT (name) DO NOTHING;
INSERT INTO skills (name, category)
SELECT DISTINCT btrim(t), 'craft' FROM employees, unnest(skill_tags) AS t WHERE length(btrim(t)) >= 2
ON CONFLICT (name) DO NOTHING;

CREATE TABLE employee_skills (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    skill_id INTEGER NOT NULL REFERENCES skills(id),
    level SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 5),
    endorsed_by INTEGER REFERENCES users(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (employee_id, skill_id)
);
INSERT INTO employee_skills (employee_id, skill_id, level)
SELECT DISTINCT e.id, s.id, 3
FROM employees e, unnest(e.skill_tags) AS t JOIN skills s ON s.name = btrim(t)
ON CONFLICT DO NOTHING;

CREATE TABLE employee_identity_docs (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    doc_type TEXT NOT NULL CHECK (doc_type IN ('nid', 'passport', 'birth_certificate', 'tin', 'driving_license', 'contract', 'other')),
    number_encrypted TEXT NOT NULL DEFAULT '',
    number_last4 TEXT NOT NULL DEFAULT '' CHECK (number_last4 ~ '^[0-9A-Za-z]{0,4}$'),
    issued_on DATE,
    expires_on DATE,
    document_link TEXT NOT NULL DEFAULT '' CHECK (document_link = '' OR document_link ~* '^https://'),
    verified_by INTEGER REFERENCES users(id),
    verified_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_eid_dates CHECK (expires_on IS NULL OR issued_on IS NULL OR expires_on > issued_on)
);
CREATE UNIQUE INDEX uq_eid_active_type ON employee_identity_docs (employee_id, doc_type)
    WHERE status = 'active' AND doc_type <> 'other';
CREATE TRIGGER trg_employee_identity_docs_no_delete BEFORE DELETE ON employee_identity_docs
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
-- employees.nid and employees.emergency_contact are plaintext today. Encryption needs the app key, so the
-- one-off worker step migrate_legacy_identity() (same pattern as migrate_legacy_secrets) copies NID into
-- employee_identity_docs and the free-text emergency contact into employee_emergency_contacts
-- (full_name = the legacy text, relationship = 'unspecified', phone parsed when it matches ^\+?[0-9 -]{8,}$),
-- encrypts, verifies the round trip, then blanks both legacy columns in the same transaction.

CREATE TABLE employee_emergency_contacts (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    relationship TEXT NOT NULL,
    phone_encrypted TEXT NOT NULL,
    phone_last4 TEXT NOT NULL DEFAULT '',
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_eec_primary ON employee_emergency_contacts (employee_id) WHERE is_primary;

CREATE TABLE employee_payout_methods (
    id SERIAL PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    method TEXT NOT NULL CHECK (method IN ('bank', 'bkash', 'nagad', 'rocket', 'cash')),
    account_name TEXT NOT NULL DEFAULT '',
    provider_name TEXT NOT NULL DEFAULT '',
    account_number_encrypted TEXT NOT NULL DEFAULT '',
    account_last4 TEXT NOT NULL DEFAULT '',
    routing_number_encrypted TEXT NOT NULL DEFAULT '',
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'superseded', 'rejected')),
    approval_id INTEGER REFERENCES approvals(id),
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_epm_dual CHECK (approved_by IS NULL OR created_by IS NULL OR created_by <> approved_by),
    CONSTRAINT chk_epm_account CHECK (method = 'cash' OR account_number_encrypted <> '' OR status IN ('rejected', 'superseded'))
);
CREATE UNIQUE INDEX uq_epm_primary_active ON employee_payout_methods (employee_id) WHERE is_primary AND status = 'active';
CREATE TRIGGER trg_employee_payout_methods_no_delete BEFORE DELETE ON employee_payout_methods
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();

-- Backfill: the legacy columns already hold ciphertext from encrypt_sensitive_field. Bank is primary when present.
INSERT INTO employee_payout_methods
    (employee_id, method, account_name, provider_name, account_number_encrypted, routing_number_encrypted, is_primary, status)
SELECT e.id, 'bank', e.bank_account_name, e.bank_name, e.bank_account_number, e.bank_routing_number, TRUE, 'active'
FROM employees e
WHERE e.bank_account_number <> '';
INSERT INTO employee_payout_methods (employee_id, method, account_number_encrypted, is_primary, status)
SELECT e.id, lower(e.wallet_provider), e.wallet_number, e.bank_account_number = '', 'active'
FROM employees e
WHERE e.wallet_number <> '' AND lower(e.wallet_provider) IN ('bkash', 'nagad', 'rocket');
-- account_last4 is filled by the worker step migrate_payout_last4(), which can decrypt.

CREATE TABLE goal_periods (
    id SERIAL PRIMARY KEY,
    label TEXT NOT NULL UNIQUE,
    starts_on DATE NOT NULL,
    ends_on DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('planned', 'active', 'closed')),
    CONSTRAINT chk_goal_period_range CHECK (ends_on >= starts_on)
);

CREATE TABLE goals (
    id SERIAL PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES goal_periods(id),
    parent_goal_id INTEGER REFERENCES goals(id),
    category TEXT NOT NULL CHECK (category IN ('sales', 'operations', 'department', 'people')),
    title TEXT NOT NULL CHECK (length(btrim(title)) BETWEEN 3 AND 200),
    owner_user_id INTEGER REFERENCES users(id),
    department_id INTEGER REFERENCES departments(id),
    visibility TEXT NOT NULL DEFAULT 'company' CHECK (visibility IN ('company', 'department', 'private')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft', 'active', 'achieved', 'missed', 'archived')),
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_goals_not_own_parent CHECK (parent_goal_id IS NULL OR parent_goal_id <> id)
);

CREATE TABLE goal_key_results (
    id SERIAL PRIMARY KEY,
    goal_id INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    metric_key TEXT NOT NULL CHECK (metric_key ~ '^[a-z][a-z0-9_.]{2,60}$'),
    metric_params JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metric_params) = 'object'),
    unit TEXT NOT NULL CHECK (unit IN ('count', 'percent', 'bdt', 'usd', 'hours', 'minutes')),
    direction TEXT NOT NULL DEFAULT 'increase' CHECK (direction IN ('increase', 'decrease', 'maintain')),
    baseline_value NUMERIC(16,4) NOT NULL DEFAULT 0,
    target_value NUMERIC(16,4) NOT NULL,
    current_value NUMERIC(16,4),
    current_computed_at TIMESTAMPTZ,
    weight NUMERIC(5,2) NOT NULL DEFAULT 1 CHECK (weight > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_gkr_target CHECK (direction = 'maintain' OR target_value <> baseline_value)
);

CREATE TABLE goal_checkins (
    id BIGSERIAL PRIMARY KEY,
    key_result_id INTEGER NOT NULL REFERENCES goal_key_results(id),
    value NUMERIC(16,4) NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('auto', 'manual')),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 2000),
    confidence SMALLINT CHECK (confidence BETWEEN 1 AND 10),
    created_by INTEGER REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_gc_manual_actor CHECK (source = 'auto' OR created_by IS NOT NULL)
);
CREATE INDEX idx_goal_checkins_kr ON goal_checkins (key_result_id, created_at DESC);
CREATE TRIGGER trg_goal_checkins_no_delete BEFORE DELETE ON goal_checkins
    FOR EACH ROW EXECUTE FUNCTION forbid_financial_row_delete();
CREATE TRIGGER trg_goal_checkins_no_update BEFORE UPDATE ON goal_checkins
    FOR EACH ROW EXECUTE FUNCTION sz_forbid_update();
