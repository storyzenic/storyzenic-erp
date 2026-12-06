-- Migration 040: CRM Hardening (Client Opt-Out, CTA Target URLs, Commission Uniqueness, Indexes & PM Onboarding View)

ALTER TABLE clients
    ADD COLUMN IF NOT EXISTS email_opt_out BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE email_campaigns
    ADD COLUMN IF NOT EXISTS target_url TEXT NOT NULL DEFAULT '';

ALTER TABLE email_sequence_steps
    ADD COLUMN IF NOT EXISTS target_url TEXT NOT NULL DEFAULT '';

ALTER TABLE email_deliveries
    ADD COLUMN IF NOT EXISTS target_url TEXT NOT NULL DEFAULT '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_commissions_unique_proposal
    ON commissions (proposal_id) WHERE proposal_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_esign_requests_entity
    ON esign_requests (entity_type, entity_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_leads_owner_stage
    ON leads (owner_id, stage);

CREATE INDEX IF NOT EXISTS idx_leads_email_lower
    ON leads (LOWER(contact_email)) WHERE contact_email <> '';

CREATE INDEX IF NOT EXISTS idx_email_seq_enrollments_due
    ON email_sequence_enrollments (status, next_run_at) WHERE status = 'active';

-- Allow Project Managers read-only CRM visibility so they can track Client Onboarding & Journey handoffs
INSERT INTO access_rules
    (module_key, module_title, module_group, route_path, icon_key, sort_order, designation_id, can_view, can_create, can_edit, can_approve)
SELECT
    'crm', 'CRM & Pipeline', 'Growth', '/crm', 'briefcase', 10, d.id, TRUE, FALSE, FALSE, FALSE
FROM designations d
WHERE d.code = 'pm'
ON CONFLICT (module_key, designation_id) WHERE designation_id IS NOT NULL
DO UPDATE SET
    can_view = TRUE;
