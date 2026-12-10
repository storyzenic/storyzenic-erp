-- Representative legacy data at schema 040, including edge cases the current constraints allow.
BEGIN;

INSERT INTO clients (company_name, status) VALUES
    ('Northline Studio', 'active'),
    ('Old Client Ltd', 'churned'),
    (repeat('Very Long Client Name ', 10), 'active'),   -- 220 chars, allowed today
    ('   ', 'paused');                                  -- blank name, allowed today

INSERT INTO users (email, password_hash, full_name, designation_id, client_id) VALUES
    ('owner@example.test', 'x', 'Owner One', 1, NULL),
    ('cfo@example.test', 'x', 'Cfo One', 2, NULL),
    ('pm@example.test', 'x', 'Pm One', 3, NULL),
    ('editor@example.test', 'x', 'Editor One', 4, NULL),
    ('editor2@example.test', 'x', 'Editor Two', 4, NULL),
    ('bd@example.test', 'x', 'Bd One', 5, NULL),
    ('client@example.test', 'x', 'Client Login', 6, (SELECT id FROM clients WHERE company_name = 'Northline Studio'));

-- Per-user override rows in the legacy 4-flag matrix.
INSERT INTO access_rules (module_key, module_title, module_group, route_path, user_id, can_view, can_create, can_edit, can_approve)
SELECT 'crm', 'CRM & Pipeline', 'Growth', '/crm', id, TRUE, FALSE, FALSE, FALSE FROM users WHERE email = 'editor@example.test';
INSERT INTO access_rules (module_key, module_title, module_group, route_path, user_id, can_view, can_create, can_edit, can_approve)
SELECT 'portal', 'Client Portal', 'Portal', '/portal', id, TRUE, FALSE, FALSE, FALSE FROM users WHERE email = 'client@example.test';

INSERT INTO employees (user_id, employee_code, full_name, work_email, department, skill_tags,
                       bank_name, bank_account_name, bank_account_number, bank_routing_number,
                       wallet_provider, wallet_number, nid, emergency_contact, start_date, employment_type)
SELECT u.id, v.code, v.name, v.email, v.dept, v.skills, v.bank_name, v.name, v.bank_no, v.routing,
       v.wallet_provider, v.wallet_no, v.nid, v.ec, v.start_date::date, v.etype
FROM (VALUES
    ('owner@example.test', 'SZ-001', 'Owner One', 'Management', '{}'::text[], '', '', '', '', '', '', '', '2023-01-01', 'in_house'),
    ('cfo@example.test', 'SZ-002', 'Cfo One', ' Finance ', '{}'::text[], 'BRAC Bank', 'gAAAAbank2', 'gAAAArt2', 'bKash', 'gAAAAwal2', '', '', '2023-02-01', 'in_house'),
    ('pm@example.test', 'SZ-003', 'Pm One', 'Post Production', '{"Retention editing","Storyboarding"}'::text[], '', '', '', 'Nagad', 'gAAAAwal3', '', '', '2023-03-01', 'in_house'),
    ('editor@example.test', 'SZ-004', 'Editor One', 'Post Production', '{" Color grading ","X"}'::text[], '', '', '', 'Upay', 'gAAAAwal4', '1990123456789', 'Mother +8801711000000', '2024-01-15', 'in_house'),
    ('editor2@example.test', 'SZ-005', 'Editor Two', repeat('Long department ', 5), '{}'::text[], 'City Bank', 'gAAAAbank5', '', '', '', '', '', '2024-06-01', 'freelance'),
    ('bd@example.test', 'SZ-006', 'Bd One', 'P', '{}'::text[], '', '', '', '', '', '', '', '2025-01-01', 'hybrid')
) AS v(email, code, name, dept, skills, bank_name, bank_no, routing, wallet_provider, wallet_no, nid, ec, start_date, etype)
JOIN users u ON u.email = v.email;
INSERT INTO employees (employee_code, full_name, work_email, department) VALUES ('SZ-007', 'No Login', 'nologin@example.test', 'Production');

INSERT INTO slack_user_links (user_id, slack_user_id, team_id, is_active)
SELECT id, 'U_EDITOR', '', TRUE FROM users WHERE email = 'editor@example.test'
UNION ALL SELECT id, 'U_PM', 'T_PINNED', TRUE FROM users WHERE email = 'pm@example.test'
UNION ALL SELECT id, 'U_BD_OLD', '', FALSE FROM users WHERE email = 'bd@example.test';
INSERT INTO telegram_user_links (user_id, telegram_user_id, is_active)
SELECT id, '5550001', TRUE FROM users WHERE email = 'editor@example.test';

INSERT INTO contacts (client_id, full_name, email, phone, role_title)
SELECT c.id, v.name, v.email, v.phone, v.role FROM (VALUES
    ('Northline Studio', 'Sara K', 'sara@northline.tv', '+8801700000001', 'Producer'),
    ('Old Client Ltd', 'Sara K', 'SARA@northline.tv', '', 'Producer'),
    ('Old Client Ltd', 'Bad Email Person', 'not an email', '', ''),
    ('Northline Studio', repeat('Long Name ', 25), '', '', '')
) AS v(client, name, email, phone, role)
JOIN clients c ON c.company_name = v.client;

INSERT INTO channels (client_id, channel_name, platform, channel_url, subscriber_count)
SELECT c.id, v.name, v.platform, v.url, v.subs FROM (VALUES
    ('Northline Studio', 'Main', 'YouTube', 'https://www.youtube.com/@northline', 120000),
    ('Northline Studio', 'Clips', 'YouTube', 'https://www.youtube.com/@northlineclips', 50000),
    ('Northline Studio', 'IG', 'Instagram', 'https://www.instagram.com/northline', 900000),
    ('Old Client Ltd', 'Legacy', 'YouTube', 'http://youtube.com/oldclient', 1000),
    ('Old Client Ltd', 'New', 'YouTube', 'https://youtube.com/@oldclient', 0)
) AS v(client, name, platform, url, subs)
JOIN clients c ON c.company_name = v.client;

INSERT INTO leads (lead_name, stage, converted_client_id, lost_reason, contact_email)
SELECT 'Lead ' || s, s, CASE WHEN s = 'won' THEN (SELECT id FROM clients WHERE company_name = 'Northline Studio') END,
       CASE WHEN s = 'lost' THEN 'budget' ELSE '' END, 'lead_' || s || '@example.test'
FROM unnest(ARRAY['new', 'discovery', 'proposal', 'negotiation', 'deposit_paid', 'won', 'lost']) AS s;

INSERT INTO email_sequences (name) VALUES ('Cold intro');
INSERT INTO email_sequence_enrollments (sequence_id, lead_id, status)
SELECT (SELECT id FROM email_sequences WHERE name = 'Cold intro'), l.id, st
FROM unnest(ARRAY['active', 'paused', 'completed', 'replied', 'unsubscribed']) WITH ORDINALITY AS t(st, n)
JOIN leads l ON l.lead_name = 'Lead ' || (ARRAY['new', 'discovery', 'proposal', 'negotiation', 'deposit_paid'])[t.n];

INSERT INTO leave_requests (employee_id, leave_date, leave_type)
SELECT id, DATE '2026-11-10', 'casual' FROM employees WHERE employee_code = 'SZ-004';

INSERT INTO payroll_runs (month_key, status, total_bdt, created_by, approved_by)
SELECT v.mk, v.st, 0, (SELECT id FROM users WHERE email = 'cfo@example.test'),
       CASE WHEN v.approved THEN (SELECT id FROM users WHERE email = 'owner@example.test') END
FROM (VALUES ('2026-08', 'voided', FALSE), ('2026-09', 'paid', TRUE), ('2026-10', 'finalized', FALSE), ('2026-11', 'draft', FALSE))
    AS v(mk, st, approved);
INSERT INTO payslips (payroll_run_id, employee_id, month_key, snapshot_json)
SELECT r.id, e.id, r.month_key, '{"net": 0}'::jsonb
FROM payroll_runs r CROSS JOIN employees e WHERE r.month_key = '2026-09' AND e.employee_code IN ('SZ-002', 'SZ-004');

INSERT INTO custom_field_definitions (entity_type, field_key, label, field_type) VALUES
    ('contract', 'po_number', 'PO Number', 'text'),
    ('deliverable', 'target_aspect_ratio', 'Target Aspect Ratio', 'select');

INSERT INTO wiki_pages (slug, title, content_md) VALUES ('qc-sop', 'QC SOP', '# QC'), ('brand-voice', 'Brand Voice', '# Voice');
INSERT INTO automation_rules (name, trigger_event, action_type) VALUES ('Late alert', 'attendance.late', 'notify_slack');

COMMIT;
