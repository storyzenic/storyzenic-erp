-- Migration 022: Independent Audit Hardening (MFA columns, Idempotency, Audit TRUNCATE guard,
-- Draft Invoice CHECK, Closed-Period DB Trigger, and Production Core Bootstrap)

-- 1. MFA pending secret & replay-prevention step counter (SZ-055, SZ-056)
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS totp_pending_secret_encrypted TEXT NOT NULL DEFAULT '';
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS totp_last_used_step BIGINT NOT NULL DEFAULT 0;

-- 2. API Idempotency Keys table for money-moving endpoints (SZ-024)
CREATE TABLE IF NOT EXISTS api_idempotency_keys (
    id BIGSERIAL PRIMARY KEY,
    scope TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status_code INT NOT NULL,
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (scope, idempotency_key)
);

-- 3. Block TRUNCATE on immutable audit_log (SZ-007)
CREATE OR REPLACE FUNCTION forbid_audit_log_truncate() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is strictly immutable and cannot be truncated';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_log_no_truncate ON audit_log;
CREATE TRIGGER trg_audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT
    EXECUTE FUNCTION forbid_audit_log_truncate();

-- 4. Draft invoice invariant: non-draft invoices must have a posted journal_entry_id at commit (SZ-004)
CREATE OR REPLACE FUNCTION enforce_issued_invoice_has_je() RETURNS trigger AS $$
DECLARE
    cur_inv RECORD;
BEGIN
    SELECT invoice_number, status, journal_entry_id
    INTO cur_inv
    FROM invoices
    WHERE id = NEW.id;
    IF FOUND AND cur_inv.status <> 'draft' AND cur_inv.journal_entry_id IS NULL THEN
        RAISE EXCEPTION 'Issued invoice % (status=%) must have a posted journal_entry_id', cur_inv.invoice_number, cur_inv.status;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_invoices_issued_has_je ON invoices;
CREATE CONSTRAINT TRIGGER trg_invoices_issued_has_je
    AFTER INSERT OR UPDATE ON invoices
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION enforce_issued_invoice_has_je();

-- 5. Fiscal period range CHECK + DB-level trigger rejecting journal entries in closed periods (SZ-020)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_accounting_periods_date_order'
    ) THEN
        ALTER TABLE accounting_periods
            ADD CONSTRAINT chk_accounting_periods_date_order
            CHECK (start_date <= end_date) NOT VALID;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION forbid_closed_period_journal_insert() RETURNS trigger AS $$
DECLARE
    closed_key TEXT;
BEGIN
    SELECT period_key INTO closed_key
    FROM accounting_periods
    WHERE status = 'closed'
      AND NEW.entry_date BETWEEN start_date AND end_date
    LIMIT 1;
    IF closed_key IS NOT NULL THEN
        RAISE EXCEPTION 'Fiscal period % is closed; cannot post journal entry for date %', closed_key, NEW.entry_date;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_journal_entries_closed_period ON journal_entries;
CREATE TRIGGER trg_journal_entries_closed_period
    BEFORE INSERT ON journal_entries
    FOR EACH ROW
    EXECUTE FUNCTION forbid_closed_period_journal_insert();

-- 6. Production Core Bootstrap (SZ-001): Designations, Default RBAC Access Rules,
-- Chart of Accounts, Base FX Rates, System Settings, and Default Shift.
-- Completely idempotent (ON CONFLICT DO NOTHING) and creates ZERO demo users or demo tokens.

INSERT INTO designations (code, name, description) VALUES
    ('owner', 'Owner / Admin', 'Full agency access, approvals, and company P&L'),
    ('accounts', 'Accounts', 'Billing, double-entry journal, payroll, FX, subscriptions'),
    ('pm', 'Project Manager', 'Clients, briefs, production QC, capacity, attendance'),
    ('editor', 'Editor', 'Assigned deliverables, links, own attendance & payslips'),
    ('bd', 'Business Development', 'Leads, proposals, pipeline, own commission view'),
    ('client', 'Client', 'Restricted white-labeled client portal')
ON CONFLICT (code) DO NOTHING;

-- Seed default RBAC access_rules for all 6 roles across all 19 modules (DO NOTHING preserves operator customizations)
WITH mods(module_key, module_title, module_group, route_path, icon_key, sort_order) AS (
    VALUES
        ('calendar', 'Master Calendar', 'Core', '/calendar', 'calendar', 5),
        ('crm', 'CRM & Pipeline', 'Growth', '/crm', 'briefcase', 10),
        ('clients', 'Clients & Contracts', 'Growth', '/clients', 'users', 20),
        ('production', 'Production Board', 'Production', '/production', 'film', 30),
        ('capacity', 'Team & Capacity', 'Production', '/capacity', 'chart', 40),
        ('accounting', 'Billing & Accounting', 'Finance', '/accounting', 'book', 50),
        ('subscriptions', 'Subscriptions', 'Finance', '/accounting/subscriptions', 'card', 60),
        ('vendors', 'Vendors & POs', 'Finance', '/vendors', 'briefcase', 65),
        ('payroll', 'Pay Profiles & Payroll', 'People', '/payroll', 'card', 70),
        ('attendance', 'Attendance & K40', 'People', '/attendance', 'clock', 80),
        ('assets', 'Hardware & Licenses', 'Operations', '/assets', 'monitor', 90),
        ('bi', 'Executive BI', 'Analytics', '/bi', 'chart', 100),
        ('wiki', 'Internal Wiki & SOPs', 'Operations', '/wiki', 'book', 105),
        ('helpdesk', 'Client Helpdesk', 'Operations', '/helpdesk', 'bell', 108),
        ('website', 'Website Studio', 'Growth', '/website', 'monitor', 112),
        ('integrations', 'Integrations & MCP', 'System', '/integrations', 'grid', 114),
        ('admin', 'Admin & Approvals', 'System', '/admin', 'shield', 115),
        ('audit', 'Audit Log', 'System', '/audit', 'file', 120),
        ('portal', 'Client Portal', 'Portal', '/portal', 'home', 130)
),
perms(role_code, module_key, can_view, can_create, can_edit, can_approve) AS (
    VALUES
        -- owner: full access to everything except portal
        ('owner', 'calendar', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'crm', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'clients', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'production', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'capacity', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'accounting', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'subscriptions', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'vendors', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'payroll', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'attendance', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'assets', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'bi', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'wiki', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'helpdesk', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'website', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'integrations', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'admin', TRUE, TRUE, TRUE, TRUE),
        ('owner', 'audit', TRUE, TRUE, TRUE, TRUE),
        -- accounts
        ('accounts', 'calendar', TRUE, TRUE, TRUE, TRUE),
        ('accounts', 'accounting', TRUE, TRUE, TRUE, TRUE),
        ('accounts', 'subscriptions', TRUE, TRUE, TRUE, TRUE),
        ('accounts', 'vendors', TRUE, TRUE, TRUE, TRUE),
        ('accounts', 'payroll', TRUE, TRUE, TRUE, TRUE),
        ('accounts', 'clients', TRUE, FALSE, FALSE, FALSE),
        ('accounts', 'attendance', TRUE, FALSE, FALSE, FALSE),
        ('accounts', 'assets', TRUE, TRUE, TRUE, FALSE),
        ('accounts', 'bi', TRUE, FALSE, FALSE, FALSE),
        ('accounts', 'wiki', TRUE, FALSE, FALSE, FALSE),
        ('accounts', 'admin', TRUE, TRUE, TRUE, TRUE),
        -- pm
        ('pm', 'calendar', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'clients', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'production', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'capacity', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'helpdesk', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'vendors', TRUE, TRUE, TRUE, FALSE),
        ('pm', 'attendance', TRUE, TRUE, TRUE, TRUE),
        ('pm', 'assets', TRUE, TRUE, FALSE, FALSE),
        ('pm', 'bi', TRUE, FALSE, FALSE, FALSE),
        ('pm', 'wiki', TRUE, TRUE, TRUE, FALSE),
        ('pm', 'admin', TRUE, TRUE, FALSE, FALSE),
        -- editor
        ('editor', 'calendar', TRUE, TRUE, TRUE, FALSE),
        ('editor', 'production', TRUE, FALSE, TRUE, FALSE),
        ('editor', 'attendance', TRUE, TRUE, FALSE, FALSE),
        ('editor', 'payroll', TRUE, FALSE, FALSE, FALSE),
        ('editor', 'wiki', TRUE, FALSE, FALSE, FALSE),
        -- bd
        ('bd', 'calendar', TRUE, TRUE, TRUE, FALSE),
        ('bd', 'crm', TRUE, TRUE, TRUE, FALSE),
        ('bd', 'clients', TRUE, TRUE, FALSE, FALSE),
        ('bd', 'website', TRUE, TRUE, TRUE, FALSE),
        ('bd', 'wiki', TRUE, FALSE, FALSE, FALSE),
        -- client
        ('client', 'portal', TRUE, TRUE, TRUE, TRUE)
)
INSERT INTO access_rules
    (module_key, module_title, module_group, route_path, icon_key, sort_order, designation_id, can_view, can_create, can_edit, can_approve)
SELECT
    m.module_key,
    m.module_title,
    m.module_group,
    m.route_path,
    m.icon_key,
    m.sort_order,
    d.id,
    COALESCE(p.can_view, FALSE),
    COALESCE(p.can_create, FALSE),
    COALESCE(p.can_edit, FALSE),
    COALESCE(p.can_approve, FALSE)
FROM mods m
CROSS JOIN designations d
LEFT JOIN perms p ON p.role_code = d.code AND p.module_key = m.module_key
ON CONFLICT (module_key, designation_id) WHERE designation_id IS NOT NULL
DO NOTHING;

-- Core Chart of Accounts
INSERT INTO accounts (code, name, account_type, currency, description) VALUES
    ('1010', 'Cash & Bank BDT', 'ASSET', 'BDT', 'Main operating BDT bank and cash accounts'),
    ('1020', 'Wise USD Settlement', 'ASSET', 'BDT', 'Wise USD balance tracked in BDT functional currency'),
    ('1030', 'Payoneer USD Settlement', 'ASSET', 'BDT', 'Payoneer USD clearing balance'),
    ('1100', 'Accounts Receivable', 'ASSET', 'BDT', 'Open client invoices valued at invoice-date BDT'),
    ('1500', 'Hardware & Equipment', 'ASSET', 'BDT', 'Workstations, GPUs, NAS storage'),
    ('2010', 'Accounts Payable', 'LIABILITY', 'BDT', 'Vendor bills and accrued expenses'),
    ('2100', 'Payroll Payable', 'LIABILITY', 'BDT', 'Approved editor & staff pay items awaiting disbursement'),
    ('3000', 'Owner Equity', 'EQUITY', 'BDT', 'Retained earnings and capital'),
    ('4000', 'Production Retainer Revenue', 'INCOME', 'BDT', 'Recurring monthly retainers'),
    ('4010', 'Project & Package Revenue', 'INCOME', 'BDT', 'One-off packages and extra revision fees'),
    ('4200', 'FX Gain', 'INCOME', 'BDT', 'Realized foreign exchange gain on invoice settlement'),
    ('5000', 'Editor & Creative Payouts', 'EXPENSE', 'BDT', 'Direct production salaries and per-project payouts'),
    ('5100', 'Software Subscriptions', 'EXPENSE', 'BDT', 'Adobe, Frame.io, AI tools, cloud storage'),
    ('5200', 'Payment Gateway & Bank Fees', 'EXPENSE', 'BDT', 'Wise/Payoneer/Stripe settlement fees'),
    ('5300', 'FX Loss', 'EXPENSE', 'BDT', 'Realized foreign exchange loss on invoice settlement'),
    ('5400', 'General & Hardware Expense', 'EXPENSE', 'BDT', 'Office overhead and maintenance')
ON CONFLICT (code) DO NOTHING;

-- Base FX Rates
INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source) VALUES
    ('BDT', 1.0000, CURRENT_DATE, 'bootstrap'),
    ('USD', 120.0000, CURRENT_DATE, 'bootstrap'),
    ('EUR', 130.0000, CURRENT_DATE, 'bootstrap'),
    ('GBP', 152.0000, CURRENT_DATE, 'bootstrap')
ON CONFLICT (currency, effective_date) DO NOTHING;

-- Core System Settings
INSERT INTO system_settings (key, value_json, description) VALUES
    ('office_schedule', '{"timezone": "Asia/Dhaka", "shift_start": "10:00", "shift_end": "19:00", "weekly_holiday": "Friday", "grace_minutes": 15, "break_minutes": 60}'::jsonb, 'Default StoryZenic office schedule'),
    ('payout_budget_ceiling_percent', '{"percent": 35.0}'::jsonb, 'Red flag threshold for total editor pay vs project revenue'),
    ('duplicate_punch_merge_minutes', '{"minutes": 2}'::jsonb, 'Merge consecutive K40 punches within N minutes'),
    ('tax_withholding_percent', '{"percent": 0.0, "note": "Confirm with company accountant"}'::jsonb, 'Configurable BD/Payroll tax withholding %')
ON CONFLICT (key) DO NOTHING;

-- Default Office Shift
INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_hours, ot_threshold_hours, ot_multiplier, crosses_midnight, weekly_holiday, is_default)
VALUES ('Dhaka Standard (10:00-19:00)', '10:00:00', '19:00:00', 15, 4.50, 9.00, 1.25, FALSE, 'Friday', TRUE)
ON CONFLICT (name) DO NOTHING;
