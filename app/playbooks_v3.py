"""ERP v3 Phase 5 Automation Playbooks (Chains A-D), Action Executors, YouTube Prospecting & Weekly CEO Report."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import logging
from typing import Any
import uuid

from psycopg.types.json import Jsonb

from app.adapters import EmailTransportAdapter, YouTubeDataAdapter
from app.audit import log_audit, push_notification
from app.crm_journey import is_email_suppressed, record_touchpoint
from app.crm_service import (
    extract_youtube_channel_id,
    find_organization_dedupe_matches,
    normalize_channel_url,
)
from app.db import db_cursor, query_all, query_one
from app.mcp_server import _untrusted
from app.safe_input import ValidationError, bounded_int, clean_email, clean_text
from app.scheduling_service import configured_calendly_url
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, d2, today_dhaka, utc_now
from app.work_service import add_working_days, instantiate_work_template, load_holiday_dates

logger = logging.getLogger("storyzenic.playbooks_v3")

# Code-defined Automation v2 playbook definitions (switchable via automations.playbooks_enabled).
PLAYBOOK_RULES: tuple[dict[str, Any], ...] = (
    {
        "playbook_key": "chain_a_proposal_signed",
        "playbook_chain": "chain_a",
        "name": "Playbook A1: Proposal Signed -> Client Onboarding",
        "description": "Chain A: Flag org as active client, draft contract, create project & working-day deliverables, assign PM, draft deposit invoice, onboarding checklist & welcome AI draft.",
        "trigger_event": "proposal.signed",
        "condition_json": {},
        "actions_json": [
            {"type": "project.create_from_template", "config": {"source": "proposal"}},
            {"type": "email.draft", "config": {"template_kind": "welcome_kickoff", "allow_client_auto_send": False}},
        ],
    },
    {
        "playbook_key": "chain_a_deal_won",
        "playbook_chain": "chain_a",
        "name": "Playbook A2: Deal Won + Deposit -> Client Onboarding",
        "description": "Chain A: Trigger onboarding from won deal with deposit when onboarding.start_on='deposit'.",
        "trigger_event": "deal.won",
        "condition_json": {},
        "actions_json": [
            {"type": "project.create_from_template", "config": {"source": "deal"}},
            {"type": "email.draft", "config": {"template_kind": "welcome_kickoff", "allow_client_auto_send": False}},
        ],
    },
    {
        "playbook_key": "chain_b_to_do_assign",
        "playbook_chain": "chain_b",
        "name": "Playbook B1: Task Enters To-Do -> Suggest or Assign Editor",
        "description": "Chain B: Match skill tag, lowest load, and leave status; auto-assign if production.auto_assign is enabled and unique fit, else suggest to PM.",
        "trigger_event": "deliverable.status_changed",
        "condition_json": {"field": "to_status", "op": "eq", "value": "to_do"},
        "actions_json": [
            {"type": "task.suggest_assignee", "config": {}},
        ],
    },
    {
        "playbook_key": "chain_b_feedback_48h",
        "playbook_chain": "chain_b",
        "name": "Playbook B2: Client Feedback Overdue (48h) -> Draft Follow-up",
        "description": "Chain B: Delivered >= 48h without client reply queues an approve-first follow-up draft in AI Queue.",
        "trigger_event": "client.feedback_overdue",
        "condition_json": {"field": "stage_window", "op": "eq", "value": "48h"},
        "actions_json": [
            {"type": "email.draft", "config": {"template_kind": "feedback_followup", "allow_client_auto_send": True}},
        ],
    },
    {
        "playbook_key": "chain_c_completed_invoice_line",
        "playbook_chain": "chain_c",
        "name": "Playbook C1: Deliverable Completed -> Draft Invoice Line",
        "description": "Chain C: Add completed deliverable (and approved overage fees) onto client's monthly draft invoice.",
        "trigger_event": "deliverable.status_changed",
        "condition_json": {"field": "to_status", "op": "eq", "value": "completed"},
        "actions_json": [
            {"type": "invoice.draft_line", "config": {}},
        ],
    },
    {
        "playbook_key": "chain_c_payment_receipt",
        "playbook_chain": "chain_c",
        "name": "Playbook C2: Payment Received -> Receipt Draft",
        "description": "Chain C: Create approve-first payment receipt draft when payment is recorded.",
        "trigger_event": "payment.received",
        "condition_json": {},
        "actions_json": [
            {"type": "email.draft", "config": {"template_kind": "payment_receipt", "allow_client_auto_send": True}},
        ],
    },
    {
        "playbook_key": "chain_c_payroll_prepare",
        "playbook_chain": "chain_c",
        "name": "Playbook C3: Month Attendance Closed -> Prepare Payroll v2 Draft",
        "description": "Chain C: Prepare Engine v2 draft payroll run (OT, Friday 2x + lunch, late penalties, per-project items, points incentive).",
        "trigger_event": "month.attendance_closed",
        "condition_json": {},
        "actions_json": [
            {"type": "payroll.prepare_run", "config": {}},
        ],
    },
    {
        "playbook_key": "chain_d_interested_reply",
        "playbook_chain": "chain_d",
        "name": "Playbook D1: Interested Reply -> Discovery + Booking Reply Draft",
        "description": "Chain D: Move/create deal into discovery and queue approve-first booking-link reply draft.",
        "trigger_event": "outreach.reply_received",
        "condition_json": {"field": "category", "op": "eq", "value": "interested"},
        "actions_json": [
            {"type": "update_lead_stage", "config": {"to_stage": "discovery", "next_action": "Send booking link", "only_from_stages": ["new"]}},
            {"type": "email.draft", "config": {"template_kind": "interested_booking_reply", "allow_client_auto_send": False}},
        ],
    },
)


def is_playbook_enabled(chain_key: str) -> bool:
    cfg = get_setting("automations", "playbooks_enabled", None)
    if not isinstance(cfg, dict):
        return False
    return cfg.get(chain_key) is True


def is_client_auto_send(client_id: int | None) -> bool:
    if not client_id:
        return False
    raw = get_setting("clients", "auto_send_client_ids", []) or []
    try:
        return int(client_id) in {int(x) for x in raw}
    except (TypeError, ValueError):
        return False


def ensure_playbook_rules() -> list[dict[str, Any]]:
    """Idempotently register the code-defined Automation v2 playbook rules."""
    created_or_existing: list[dict[str, Any]] = []
    with db_cursor(commit=True) as cur:
        for spec in PLAYBOOK_RULES:
            pkey = spec["playbook_key"]
            cur.execute(
                "SELECT * FROM automation_rules WHERE trigger_config_json ->> 'playbook_key' = %s ORDER BY id LIMIT 1",
                (pkey,),
            )
            row = cur.fetchone()
            if row:
                created_or_existing.append(row)
                continue
            cur.execute(
                """
                INSERT INTO automation_rules (
                    name, description, trigger_event, condition_json, trigger_config_json,
                    actions_json, engine_version, max_runs_per_hour, is_enabled
                )
                VALUES (%s, %s, %s, %s, %s, %s, 2, 240, TRUE)
                RETURNING *
                """,
                (
                    spec["name"],
                    spec["description"],
                    spec["trigger_event"],
                    Jsonb(spec["condition_json"]),
                    Jsonb({"playbook_chain": spec["playbook_chain"], "playbook_key": pkey}),
                    Jsonb(spec["actions_json"]),
                ),
            )
            created_or_existing.append(cur.fetchone())
    return created_or_existing


def _resolve_fx_safe(cur: Any, currency: str) -> Decimal:
    ccy = (currency or "USD").upper()
    if ccy == "BDT":
        return Decimal("1.0000")
    cur.execute(
        "SELECT rate_to_bdt FROM fx_rates WHERE currency = %s ORDER BY effective_date DESC, id DESC LIMIT 1",
        (ccy,),
    )
    row = cur.fetchone()
    if row and row.get("rate_to_bdt"):
        return Decimal(str(row["rate_to_bdt"]))
    defaults = {"USD": Decimal("120.0000"), "EUR": Decimal("130.0000"), "GBP": Decimal("150.0000")}
    return defaults.get(ccy, Decimal("120.0000"))


def _pick_pm_fewest_active_projects(cur: Any, fallback_uid: int | None = None) -> int | None:
    cur.execute(
        """
        SELECT u.id,
               COUNT(p.id) FILTER (WHERE p.status = 'active') AS active_projects
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        LEFT JOIN projects p ON p.pm_id = u.id
        WHERE u.status = 'active' AND u.client_id IS NULL
          AND (r.code IN ('project_manager', 'social_content_manager') OR d.code = 'pm')
        GROUP BY u.id
        ORDER BY active_projects ASC, u.id ASC
        LIMIT 1
        """
    )
    row = cur.fetchone()
    if row:
        return int(row["id"])
    if fallback_uid:
        return int(fallback_uid)
    cur.execute(
        """
        SELECT u.id FROM users u
        LEFT JOIN roles r ON r.id = u.role_id
        JOIN designations d ON d.id = u.designation_id
        WHERE u.status = 'active' AND u.client_id IS NULL AND (r.is_superadmin = TRUE OR d.code = 'owner')
        ORDER BY u.id ASC LIMIT 1
        """
    )
    ow = cur.fetchone()
    return int(ow["id"]) if ow else None


def _ensure_ai_draft_in_queue(
    cur: Any,
    *,
    job_type: str,
    entity_kind: str,
    entity_id: int,
    subject: str,
    body_text: str,
    cta: str = "",
    evidence_urls: list[str] | None = None,
    requested_by: int | None = None,
    dedupe_tag: str = "",
) -> dict[str, Any]:
    """Insert an approve-first draft into ai_jobs (`awaiting_review`), idempotently by input_sha256."""
    sha_src = json.dumps(
        {"job_type": job_type, "entity_kind": entity_kind, "entity_id": entity_id, "tag": dedupe_tag or subject},
        sort_keys=True,
    ).encode("utf-8")
    input_sha = hashlib.sha256(sha_src).hexdigest()
    cur.execute(
        "SELECT * FROM ai_jobs WHERE job_type = %s AND entity_kind = %s AND entity_id = %s AND input_sha256 = %s ORDER BY id DESC LIMIT 1",
        (job_type, entity_kind, entity_id, input_sha),
    )
    existing = cur.fetchone()
    if existing:
        return existing
    out_json = {
        "subject": clean_text(subject, 300, keep_newlines=False) or "StoryZenic Update",
        "body_text": str(body_text or "").strip()[:20000] or "Hello,",
        "cta": clean_text(cta, 200, keep_newlines=False),
    }
    cur.execute(
        """
        INSERT INTO ai_jobs (
            job_type, entity_kind, entity_id, status, provider, model,
            prompt_template_key, input_sha256, output_json, evidence_urls, requested_by
        )
        VALUES (%s, %s, %s, 'awaiting_review', 'template', 'playbook-v3', %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (job_type, entity_kind, entity_id, job_type, input_sha, Jsonb(out_json), evidence_urls or [], requested_by),
    )
    return cur.fetchone()


# ---------------------------------------------------------------------------
# Chain A: Client onboarding to project setup
# ---------------------------------------------------------------------------

CHAIN_A_CHECKLIST_ITEMS: tuple[tuple[str, str, int], ...] = (
    ("style_memory_form", "Style memory form completed", 10),
    ("brand_assets_link", "Brand assets link shared", 20),
    ("channel_access", "Channel access confirmed", 30),
    ("footage_delivery_method", "Footage delivery method agreed", 40),
    ("preferred_channel", "Preferred client channel (Email or Slack) confirmed", 50),
)


def run_chain_a_onboarding(
    *,
    lead_id: int | None = None,
    proposal_id: int | None = None,
    actor_id: int | None = None,
    template_id: int | None = None,
) -> dict[str, Any]:
    """Chain A: Org -> Client -> Contract draft -> Project & deliverables -> PM -> Draft invoice -> Checklist."""
    from app.blueprints.accounting import allocate_invoice_number
    from app.blueprints.clients import _contract_version_values

    today = today_dhaka()
    with db_cursor(commit=True) as cur:
        prop = None
        if proposal_id:
            cur.execute("SELECT * FROM proposals WHERE id = %s FOR UPDATE", (int(proposal_id),))
            prop = cur.fetchone()
            if prop and not lead_id:
                lead_id = int(prop["lead_id"])
        if not lead_id:
            raise ValidationError("lead_id or proposal_id is required for Chain A onboarding.")
        cur.execute("SELECT * FROM leads WHERE id = %s FOR UPDATE", (int(lead_id),))
        lead = cur.fetchone()
        if not lead:
            raise LookupError(f"Deal #{lead_id} not found.")

        if not prop:
            cur.execute("SELECT * FROM proposals WHERE lead_id = %s ORDER BY id DESC LIMIT 1", (lead["id"],))
            prop = cur.fetchone()

        # Check idempotency: if a project + contract already exist for this proposal/lead onboarding marker
        marker_tag = f"chain_a:lead:{lead['id']}:prop:{prop['id'] if prop else 0}"
        cur.execute(
            "SELECT id, entity_id, new_data FROM audit_log WHERE action = 'chain_a_onboarded' AND new_data ->> 'marker' = %s ORDER BY id DESC LIMIT 1",
            (marker_tag,),
        )
        prev_audit = cur.fetchone()
        if prev_audit and isinstance(prev_audit.get("new_data"), dict):
            return {"ok": True, "idempotent_replay": True, **prev_audit["new_data"]}

        eff_actor = actor_id or lead.get("owner_id")
        if not eff_actor:
            cur.execute("SELECT id FROM users WHERE status = 'active' AND client_id IS NULL ORDER BY id LIMIT 1")
            u0 = cur.fetchone()
            eff_actor = int(u0["id"]) if u0 else None

        # 1. Organization flagged as active_client & clients row linked via organization_id
        org_id = lead.get("organization_id")
        org_name = clean_text(lead.get("brand_name") or lead.get("lead_name") or f"Client {lead['id']}", 200, keep_newlines=False)
        if org_id:
            cur.execute(
                "UPDATE organizations SET lifecycle = 'active_client', updated_at = NOW() WHERE id = %s RETURNING *",
                (org_id,),
            )
            org = cur.fetchone()
        else:
            cur.execute(
                """
                INSERT INTO organizations (name, kind, channel_url, owner_user_id, source, lifecycle)
                VALUES (%s, 'creator', %s, %s, %s, 'active_client')
                RETURNING *
                """,
                (org_name, lead.get("creator_channel_url") or "", lead.get("owner_id"), lead.get("source") or "crm"),
            )
            org = cur.fetchone()
            org_id = int(org["id"])
            cur.execute("UPDATE leads SET organization_id = %s WHERE id = %s", (org_id, lead["id"]))

        client_id = lead.get("converted_client_id")
        if not client_id:
            cur.execute("SELECT id FROM clients WHERE organization_id = %s ORDER BY id LIMIT 1", (org_id,))
            cl_row = cur.fetchone()
            if cl_row:
                client_id = int(cl_row["id"])
        currency = ((prop.get("currency") if prop else None) or lead.get("currency") or "USD").upper()
        if currency not in ("USD", "EUR", "GBP", "BDT"):
            currency = "USD"
        if client_id:
            cur.execute(
                "UPDATE clients SET organization_id = COALESCE(organization_id, %s), status = 'active', updated_at = NOW() WHERE id = %s",
                (org_id, client_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO clients (company_name, primary_contact_name, primary_email, primary_phone, billing_currency, organization_id, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'active')
                RETURNING id
                """,
                (
                    (org["name"] if org else org_name),
                    lead.get("lead_name") or "",
                    lead.get("contact_email") or "",
                    lead.get("contact_phone") or "",
                    currency,
                    org_id,
                ),
            )
            client_id = int(cur.fetchone()["id"])
        cur.execute("UPDATE organizations SET legacy_client_id = COALESCE(legacy_client_id, %s) WHERE id = %s", (client_id, org_id))
        cur.execute("UPDATE leads SET converted_client_id = COALESCE(converted_client_id, %s) WHERE id = %s", (client_id, lead["id"]))

        # 2. Contract draft (paused until dual-control approval / e-sign)
        billing_type = (prop.get("billing_type") if prop else None) or "retainer"
        monthly_fee = d2((prop.get("total_amount") if prop else None) or lead.get("estimated_budget") or 1000)
        monthly_delivs = int((prop.get("monthly_deliverables") if prop else None) or 4)
        terms = _contract_version_values(
            {
                "billing_type": billing_type,
                "monthly_fee": monthly_fee,
                "currency": currency,
                "monthly_deliverables": max(1, monthly_delivs),
                "included_revisions": (prop.get("included_revisions") if prop else None) or 2,
                "extra_revision_fee": (prop.get("extra_revision_fee") if prop else None) or 150,
                "sla_turnaround_hours": (prop.get("sla_turnaround_hours") if prop else None) or 48,
                "terms_notes": f"Drafted by Chain A from {'proposal #' + str(prop['id']) if prop else 'deal #' + str(lead['id'])}",
            },
            None,
        )
        ctr_title = (prop.get("title") if prop else None) or f"{org_name} Retainer"
        ctr_code = f"CTR-{client_id:03d}-{uuid.uuid4().hex[:5].upper()}"
        cur.execute(
            "INSERT INTO contracts (client_id, contract_code, title, current_version, status) VALUES (%s, %s, %s, 1, 'paused') RETURNING id",
            (client_id, ctr_code, ctr_title[:200]),
        )
        contract_id = int(cur.fetchone()["id"])
        cur.execute(
            """
            INSERT INTO contract_versions (
                contract_id, version_number, billing_type, monthly_fee, currency,
                monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours,
                retainer_credits_remaining, start_date, terms_notes, created_by
            ) VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                contract_id,
                terms["billing_type"],
                terms["monthly_fee"],
                terms["currency"],
                terms["monthly_deliverables"],
                terms["included_revisions"],
                terms["extra_revision_fee"],
                terms["sla_turnaround_hours"],
                terms["monthly_deliverables"],
                today,
                terms["terms_notes"],
                eff_actor,
            ),
        )
        if eff_actor:
            cur.execute(
                """
                INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, reason, creator_id)
                VALUES ('contract_version', %s, 'create', %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (
                    contract_id,
                    Jsonb({"contract_id": contract_id, "billing_type": terms["billing_type"], "monthly_fee": str(terms["monthly_fee"]), "currency": terms["currency"]}),
                    f"Dual-control commercial terms review for {ctr_code}",
                    eff_actor,
                ),
            )

        # 3. Assign PM with fewest active projects & create Project
        pm_id = _pick_pm_fewest_active_projects(cur, fallback_uid=eff_actor)
        cur.execute(
            """
            INSERT INTO projects (client_id, contract_id, title, budget_amount, currency, pm_id, status)
            VALUES (%s, %s, %s, %s, %s, %s, 'active')
            RETURNING id
            """,
            (client_id, contract_id, ctr_title[:200], monthly_fee, currency, pm_id),
        )
        project_id = int(cur.fetchone()["id"])

        # 4. Create deliverables from work template (or package quota) with working-day due dates in awaiting_assets
        chosen_tpl_id = template_id
        if not chosen_tpl_id:
            cur.execute(
                """
                SELECT id FROM work_templates
                WHERE is_active = TRUE
                ORDER BY CASE WHEN lower(project_type) = lower(%s) THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                (lead.get("service_interest") or "",),
            )
            tpl_row = cur.fetchone()
            chosen_tpl_id = int(tpl_row["id"]) if tpl_row else None

        deliverable_ids: list[int] = []
        if chosen_tpl_id and eff_actor:
            inst = instantiate_work_template(cur, chosen_tpl_id, project_id, today, eff_actor)
            for ref in (inst.get("refs") or {}).values():
                if ref.get("kind") == "deliverable":
                    deliverable_ids.append(int(ref["id"]))
        holidays = load_holiday_dates(cur)
        quota = max(1, int(terms["monthly_deliverables"] or 1))
        if len(deliverable_ids) < quota:
            for idx in range(len(deliverable_ids) + 1, quota + 1):
                offset_days = (idx - 1) * 3 + 2
                due_d = add_working_days(today, offset_days, holidays)
                due_dt = datetime.combine(due_d, time(18, 0), tzinfo=DHAKA_TZ)
                cur.execute(
                    """
                    INSERT INTO deliverables (
                        project_id, client_id, title, deliverable_type, work_type_key,
                        estimated_hours, included_revisions_snapshot, sla_hours,
                        start_on, due_at, stage, status, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, 'YouTube Video', 'long_form', 8.0, %s, %s, %s, %s, 'footage_received', 'awaiting_assets', NOW(), NOW())
                    RETURNING id
                    """,
                    (
                        project_id,
                        client_id,
                        f"{org_name} Video #{idx}",
                        terms["included_revisions"],
                        terms["sla_turnaround_hours"],
                        today,
                        due_dt,
                    ),
                )
                deliverable_ids.append(int(cur.fetchone()["id"]))
        if deliverable_ids:
            cur.execute(
                "UPDATE deliverables SET status = 'awaiting_assets', stage = 'footage_received', sla_paused_at = COALESCE(sla_paused_at, NOW()) WHERE id = ANY(%s)",
                (deliverable_ids,),
            )

        # 5. Draft deposit or first retainer invoice (NEVER auto-issued/posted)
        dep_pct = Decimal(str(prop["deposit_percent"])) if (prop and prop.get("deposit_percent")) else Decimal("100.00")
        inv_amt = d2(monthly_fee * dep_pct / Decimal("100.00"))
        if inv_amt <= Decimal("0.00"):
            inv_amt = d2(monthly_fee)
        fx_rate = _resolve_fx_safe(cur, currency)
        inv_bdt = d2(inv_amt * fx_rate)
        inv_num = allocate_invoice_number(cur, today)
        m_type = "deposit" if (prop and prop.get("deposit_percent") and Decimal(str(prop["deposit_percent"])) < Decimal("100")) else "retainer"
        cur.execute(
            """
            INSERT INTO invoices (
                invoice_number, client_id, contract_id, project_id, milestone_type, currency,
                subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, created_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s)
            RETURNING id
            """,
            (inv_num, client_id, contract_id, project_id, m_type, currency, inv_amt, inv_amt, fx_rate, inv_bdt, today, today + timedelta(days=7), eff_actor),
        )
        invoice_id = int(cur.fetchone()["id"])
        cur.execute(
            "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
            (invoice_id, f"{m_type.title()} — {ctr_title}", inv_amt, inv_amt),
        )

        # 6. Onboarding checklist
        for step_key, step_title, sort_ord in CHAIN_A_CHECKLIST_ITEMS:
            cur.execute(
                """
                INSERT INTO client_onboarding_checklists (client_id, contract_id, step_key, title, sort_order)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (client_id, step_key) DO NOTHING
                """,
                (client_id, contract_id, step_key, step_title, sort_ord),
            )

        record_touchpoint(
            lead["id"],
            client_id,
            "onboarding_started",
            f"Chain A Onboarding Provisioned ({ctr_code})",
            f"Project #{project_id}, {len(deliverable_ids)} deliverables (awaiting_assets), Draft {inv_num}",
            actor_id=eff_actor,
            cur=cur,
        )

        result = {
            "marker": marker_tag,
            "organization_id": org_id,
            "client_id": client_id,
            "contract_id": contract_id,
            "project_id": project_id,
            "pm_id": pm_id,
            "deliverable_ids": deliverable_ids,
            "invoice_id": invoice_id,
            "invoice_number": inv_num,
        }
        log_audit("chain_a_onboarded", "project", project_id, new_data=result, actor_id=eff_actor, cur=cur)

        if pm_id:
            push_notification(
                title=f"New Client Project Assigned: {ctr_title}",
                body=f"Client {org_name} onboarded with {len(deliverable_ids)} deliverables and draft {inv_num}.",
                link=f"/production?project_id={project_id}",
                severity="info",
                user_id=pm_id,
                commit=False,
            )
    return {"ok": True, **result}


def action_project_create_from_template(cfg: dict[str, Any], payload: dict[str, Any], *, actor_uid: int | None = None) -> dict[str, Any]:
    lead_id = cfg.get("lead_id") or payload.get("lead_id") or (payload.get("lead") or {}).get("id")
    prop_id = cfg.get("proposal_id") or payload.get("proposal_id") or (payload.get("proposal") or {}).get("id")
    tpl_id = cfg.get("template_id")
    start_on = str(get_setting("onboarding", "start_on", "deposit") or "deposit").strip().lower()
    src = str(cfg.get("source") or "").strip().lower()
    if src == "proposal" and start_on != "signature" and not cfg.get("force"):
        return {"skipped": "waiting_for_deposit", "start_on": start_on}
    return run_chain_a_onboarding(
        lead_id=int(lead_id) if lead_id else None,
        proposal_id=int(prop_id) if prop_id else None,
        actor_id=actor_uid,
        template_id=int(tpl_id) if tpl_id else None,
    )


def action_email_draft(cfg: dict[str, Any], payload: dict[str, Any], *, actor_uid: int | None = None) -> dict[str, Any]:
    """Queue an approve-first AI email draft (or outreach_drafts if client auto-send enabled & allowed)."""
    kind = str(cfg.get("template_kind") or "followup").strip().lower()
    allow_auto = bool(cfg.get("allow_client_auto_send", False))
    lead_id = payload.get("lead_id") or (payload.get("lead") or {}).get("id")
    deliv_id = payload.get("deliverable_id") or (payload.get("deliverable") or {}).get("id")
    client_id = payload.get("client_id") or (payload.get("client") or {}).get("id")
    booking_url = configured_calendly_url()
    auto_send_to: str | None = None
    job: dict[str, Any] | None = None

    with db_cursor(commit=True) as cur:
        entity_kind = "lead"
        entity_id = int(lead_id or 0)
        subj = "StoryZenic Follow-up"
        body = "Hello,\n\nSharing a quick update from StoryZenic Digital.\n\nBest,\nStoryZenic Team"
        cta = ""
        job_type = "followup_draft"

        if kind == "welcome_kickoff" and lead_id:
            cur.execute("SELECT id, lead_name, brand_name, contact_email FROM leads WHERE id = %s", (int(lead_id),))
            ld = cur.fetchone() or {}
            name = _untrusted(ld.get("lead_name") or "there", 120)
            brand = _untrusted(ld.get("brand_name") or "your channel", 120)
            job_type = "outreach_draft"
            subj = f"Welcome to StoryZenic — Kickoff for {ld.get('brand_name') or ld.get('lead_name') or 'your project'}"
            book_line = f"\nBook your kickoff call here: {booking_url}\n" if booking_url else "\nReply with your preferred kickoff slot.\n"
            body = f"Hi {name},\n\nWelcome aboard! Your workspace and onboarding checklist for {brand} are ready.{book_line}\nBest,\nStoryZenic Team"
            cta = booking_url or "Schedule kickoff call"
            allow_auto = False  # Welcome emails are NEVER auto-sent per Chain A spec
        elif kind == "interested_booking_reply" and lead_id:
            cur.execute("SELECT id, lead_name, brand_name, contact_email FROM leads WHERE id = %s", (int(lead_id),))
            ld = cur.fetchone() or {}
            name = _untrusted(ld.get("lead_name") or "there", 120)
            job_type = "outreach_draft"
            subj = f"Quick call for {ld.get('brand_name') or ld.get('lead_name') or 'your channel'}"
            book_line = f"Here is my booking link: {booking_url}" if booking_url else "When works best for a quick 15-minute intro call?"
            body = f"Hi {name},\n\nThanks for replying! {book_line}\n\nBest,\nStoryZenic Team"
            cta = booking_url or "Book discovery call"
            allow_auto = False
        elif kind == "feedback_followup" and deliv_id:
            cur.execute(
                """
                SELECT d.id, d.title, d.client_id, c.company_name, c.primary_email
                FROM deliverables d JOIN clients c ON c.id = d.client_id
                WHERE d.id = %s
                """,
                (int(deliv_id),),
            )
            dr = cur.fetchone() or {}
            client_id = dr.get("client_id") or client_id
            entity_kind = "deliverable"
            entity_id = int(deliv_id)
            subj = f"Review reminder: {dr.get('title') or f'Deliverable #{deliv_id}'}"
            body = (
                f"Hi {_untrusted(dr.get('company_name') or 'team', 120)},\n\n"
                f"Checking in on '{_untrusted(dr.get('title') or '', 200)}' which was delivered 48+ hours ago. "
                "Please let us know if you have any feedback or if we can mark it complete.\n\nBest,\nStoryZenic Team"
            )
            cta = "Review deliverable"
        elif kind == "payment_receipt":
            inv_num = payload.get("invoice_number") or f"#{payload.get('invoice_id') or ''}"
            subj = f"Payment receipt — Invoice {inv_num}"
            body = f"Hi,\n\nThank you! We received your payment for invoice {inv_num}.\n\nBest,\nStoryZenic Accounts"
            if lead_id:
                entity_kind, entity_id = "lead", int(lead_id)
            elif client_id:
                cur.execute("SELECT organization_id FROM clients WHERE id = %s", (int(client_id),))
                cr = cur.fetchone()
                if cr and cr.get("organization_id"):
                    entity_kind, entity_id = "organization", int(cr["organization_id"])

        if entity_id <= 0:
            return {"skipped": "missing_target_entity"}

        if allow_auto and client_id and is_client_auto_send(int(client_id)):
            cur.execute("SELECT primary_email FROM clients WHERE id = %s", (int(client_id),))
            cl = cur.fetchone() or {}
            to_email = clean_email(cl.get("primary_email") or "")
            if to_email and not is_email_suppressed(to_email, cur=cur):
                auto_send_to = to_email

        if auto_send_to is None:
            job = _ensure_ai_draft_in_queue(
                cur,
                job_type=job_type,
                entity_kind=entity_kind,
                entity_id=entity_id,
                subject=subj,
                body_text=body,
                cta=cta,
                requested_by=actor_uid,
                dedupe_tag=f"{kind}:{entity_kind}:{entity_id}:{payload.get('stage_window') or payload.get('payment_id') or ''}",
            )

    if auto_send_to is not None:
        # Send after the transaction commits (no external I/O while holding locks), then audit the outcome (ADR-051).
        res = EmailTransportAdapter.send("resend", auto_send_to, subj, body) or {}
        with db_cursor(commit=True) as cur:
            log_audit(
                "playbook_client_email_auto_sent" if res.get("ok") else "playbook_client_email_auto_send_failed",
                "client",
                int(client_id),
                new_data={
                    "template_kind": kind,
                    "entity_kind": entity_kind,
                    "entity_id": entity_id,
                    "subject": subj,
                    "provider": res.get("provider"),
                    "dry_run": bool(res.get("dry_run")),
                    "error": res.get("error"),
                },
                actor_id=actor_uid,
                cur=cur,
            )
        return {"auto_sent": bool(res.get("ok")), "client_id": int(client_id), "subject": subj}
    if job is None:
        return {"skipped": "no_draft"}
    return {"ai_job_id": int(job["id"]), "status": job["status"], "auto_sent": False}


# ---------------------------------------------------------------------------
# Chain B: Task assignment, stale nudges & client feedback follow-up
# ---------------------------------------------------------------------------

def suggest_or_assign_assignee(deliverable_id: int, *, force_assign: bool = False, actor_uid: int | None = None) -> dict[str, Any]:
    """Find best active editor (skill match, lowest load, not on leave). Auto-assign only if unique fit & allowed."""
    today_d = today_dhaka()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT d.id, d.title, d.deliverable_type, d.work_type_key, d.assigned_editor_id, d.due_at,
                   p.id AS project_id, p.pm_id
            FROM deliverables d
            JOIN projects p ON p.id = d.project_id
            WHERE d.id = %s FOR UPDATE OF d
            """,
            (int(deliverable_id),),
        )
        deliv = cur.fetchone()
        if not deliv:
            raise LookupError("Deliverable not found.")

        cur.execute(
            """
            SELECT e.id, e.user_id, e.full_name, e.skill_tags, e.weekly_capacity_hours,
                   COALESCE((
                       SELECT SUM(COALESCE(d2.estimated_hours, 4))
                       FROM deliverables d2
                       WHERE d2.assigned_editor_id = e.id
                         AND d2.status NOT IN ('completed', 'rejected')
                   ), 0) AS active_load_hours
            FROM employees e
            JOIN users u ON u.id = e.user_id
            JOIN designations d ON d.id = u.designation_id
            WHERE e.status = 'active' AND u.status = 'active' AND d.code = 'editor'
              AND NOT EXISTS (
                  SELECT 1 FROM leave_requests lr
                  WHERE lr.employee_id = e.id AND lr.leave_date = %s AND lr.status = 'approved'
              )
            ORDER BY e.id ASC
            """,
            (today_d,),
        )
        candidates = cur.fetchall()
        if not candidates:
            return {"suggested": None, "assigned": False, "reason": "no_available_editors"}

        need_tokens = {
            str(deliv.get("work_type_key") or "").strip().lower(),
            str(deliv.get("deliverable_type") or "").strip().lower(),
        } - {""}
        cur.execute(
            "SELECT lower(t.name) AS name FROM deliverable_tags dt JOIN tags t ON t.id = dt.tag_id WHERE dt.deliverable_id = %s",
            (deliverable_id,),
        )
        for tr in cur.fetchall():
            if tr.get("name"):
                need_tokens.add(tr["name"])

        scored: list[tuple[bool, float, int, dict[str, Any]]] = []
        for emp in candidates:
            tags = {str(t).strip().lower() for t in (emp.get("skill_tags") or []) if str(t).strip()}
            skill_match = bool(need_tokens & tags) or any(any(tok in tg or tg in tok for tg in tags) for tok in need_tokens)
            load = float(emp.get("active_load_hours") or 0)
            scored.append((skill_match, -load, -int(emp["id"]), emp))

        skill_matched = [c for c in scored if c[0]]
        pool = skill_matched if skill_matched else scored
        pool.sort(key=lambda item: (-item[1], int(item[3]["id"])))
        best = pool[0][3]
        unique_fit = len(skill_matched) == 1 if skill_matched else len(pool) == 1

        auto_assign_on = bool(get_setting("production", "auto_assign", False))
        if (force_assign or (auto_assign_on and unique_fit)) and not deliv.get("assigned_editor_id"):
            cur.execute(
                "UPDATE deliverables SET assigned_editor_id = %s, updated_at = NOW() WHERE id = %s",
                (int(best["id"]), int(deliverable_id)),
            )
            log_audit(
                "deliverable_auto_assigned",
                "deliverable",
                int(deliverable_id),
                new_data={"employee_id": int(best["id"]), "unique_fit": unique_fit},
                actor_id=actor_uid,
                cur=cur,
            )
            if best.get("user_id"):
                push_notification(
                    title=f"Task Assigned: {deliv['title']}",
                    body=f"Assigned based on skill & capacity ({float(best['active_load_hours']):.1f}h load).",
                    link=f"/production?highlight={deliverable_id}",
                    severity="info",
                    user_id=int(best["user_id"]),
                    commit=False,
                )
            return {"suggested": {"employee_id": int(best["id"]), "full_name": best["full_name"]}, "assigned": True, "unique_fit": unique_fit}

        pm_uid = deliv.get("pm_id")
        push_notification(
            title=f"Suggested Assignee for {deliv['title']}: {best['full_name']}",
            body=f"Active load: {float(best['active_load_hours']):.1f}h. Tap to assign.",
            link=f"/production?highlight={deliverable_id}&suggest_assignee={best['id']}",
            severity="info",
            user_id=int(pm_uid) if pm_uid else None,
            role_code="pm" if not pm_uid else None,
            commit=False,
        )
        return {"suggested": {"employee_id": int(best["id"]), "full_name": best["full_name"]}, "assigned": False, "unique_fit": unique_fit}


def action_task_suggest_or_assign(cfg: dict[str, Any], payload: dict[str, Any], *, force_assign: bool = False, actor_uid: int | None = None) -> dict[str, Any]:
    did = int(cfg.get("deliverable_id") or payload.get("deliverable_id") or (payload.get("deliverable") or {}).get("id") or 0)
    if did <= 0:
        raise ValidationError("deliverable_id required")
    return suggest_or_assign_assignee(did, force_assign=force_assign, actor_uid=actor_uid)


def action_meeting_create_prep_task(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    mid = int(cfg.get("meeting_id") or payload.get("meeting_id") or 0)
    if mid <= 0:
        raise ValidationError("meeting_id required")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM meetings WHERE id = %s", (mid,))
        m = cur.fetchone()
        if not m:
            raise LookupError("Meeting not found")
        cur.execute("SELECT 1 FROM internal_tasks WHERE meeting_id = %s AND task_kind = 'meeting_prep' LIMIT 1", (mid,))
        if cur.fetchone():
            return {"meeting_id": mid, "created": False}
        emp_id = None
        if m.get("host_user_id"):
            cur.execute("SELECT id FROM employees WHERE user_id = %s", (m["host_user_id"],))
            er = cur.fetchone()
            emp_id = int(er["id"]) if er else None
        prep_due = m["starts_at"] - timedelta(hours=2)
        cur.execute(
            """
            INSERT INTO internal_tasks (title, status, priority, assignee_employee_id, due_on, due_at, lead_id, meeting_id, task_kind)
            VALUES (%s, 'todo', 2, %s, %s, %s, %s, %s, 'meeting_prep')
            RETURNING id
            """,
            (f"Prep: {m['title']}"[:300], emp_id, prep_due.astimezone(DHAKA_TZ).date(), prep_due, m.get("lead_id"), mid),
        )
        tid = int(cur.fetchone()["id"])
    return {"meeting_id": mid, "created": True, "prep_task_id": tid}


def _working_hours_elapsed(start_utc: datetime, end_utc: datetime, holidays: set[date], office_start: time, office_end: time, weekly_holiday: str) -> float:
    """Count office working hours elapsed between start_utc and end_utc."""
    if end_utc <= start_utc:
        return 0.0
    cur_dt = start_utc.astimezone(DHAKA_TZ)
    end_local = end_utc.astimezone(DHAKA_TZ)
    total_sec = 0.0
    for _ in range(90):
        day = cur_dt.date()
        if day > end_local.date():
            break
        if day.strftime("%A") != weekly_holiday and day not in holidays:
            d_start = datetime.combine(day, office_start, tzinfo=DHAKA_TZ)
            d_end = datetime.combine(day, office_end, tzinfo=DHAKA_TZ)
            seg_start = max(cur_dt, d_start)
            seg_end = min(end_local, d_end)
            if seg_end > seg_start:
                total_sec += (seg_end - seg_start).total_seconds()
        cur_dt = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=DHAKA_TZ)
    return round(total_sec / 3600.0, 2)


def _already_nudged(nudge_key: str) -> bool:
    return bool(
        query_one(
            "SELECT 1 FROM audit_log WHERE action = 'chain_b_nudge_sent' AND new_data ->> 'nudge_key' = %s LIMIT 1",
            (nudge_key,),
        )
    )


def run_chain_b_nudges(now_utc: datetime | None = None) -> dict[str, int]:
    """Chain B worker step: stale in_progress (8h/16h), in_review (>4h), and feedback_overdue (48h/7d) once per window."""
    if not is_playbook_enabled("chain_b"):
        return {"stale_nudges": 0, "review_nudges": 0, "feedback_drafts": 0, "feedback_confirm_prompts": 0}

    from app.automation_engine import trigger_automations
    from app.gamification import run_gamification_auto_confirm

    now = now_utc or utc_now()
    stale_cfg = get_setting("production", "stale_hours", {"in_progress": 8, "in_review": 4}) or {}
    in_prog_hours = float(stale_cfg.get("in_progress") or 8)
    pm_prog_hours = in_prog_hours * 2.0
    in_rev_hours = float(stale_cfg.get("in_review") or 4)
    auto_confirm_days = int(get_setting("gamification", "auto_confirm_days", 7) or 7)

    with db_cursor(commit=False) as cur:
        holidays = load_holiday_dates(cur)
    office_start = time(10, 0)
    office_end = time(19, 0)
    weekly_holiday = str(get_setting("hr", "office.weekly_holiday", "Friday") or "Friday")

    counts = {"stale_nudges": 0, "review_nudges": 0, "feedback_drafts": 0, "feedback_confirm_prompts": 0}

    # 1. Stale in_progress and in_review tasks
    active_rows = query_all(
        """
        SELECT d.id, d.title, d.status, d.assigned_editor_id, d.updated_at, d.sla_paused_at,
               p.pm_id, e.user_id AS assignee_user_id,
               GREATEST(
                   COALESCE((SELECT MAX(ds.created_at) FROM deliverable_stages ds WHERE ds.deliverable_id = d.id), d.updated_at),
                   COALESCE((SELECT MAX(COALESCE(te.ended_at, te.started_at)) FROM time_entries te WHERE te.deliverable_id = d.id AND te.status = 'active'), d.updated_at)
               ) AS last_activity_at
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE d.status IN ('in_progress', 'in_review')
        LIMIT 300
        """
    )
    for row in active_rows:
        last_act = row["last_activity_at"] or row["updated_at"]
        elapsed_wh = _working_hours_elapsed(last_act, now, holidays, office_start, office_end, weekly_holiday)
        win_tag = last_act.strftime("%Y%m%d%H%M")
        if row["status"] == "in_progress":
            if elapsed_wh >= in_prog_hours:
                nkey = f"stale:in_progress:8h:{row['id']}:{win_tag}"
                if not _already_nudged(nkey):
                    target_uid = row.get("assignee_user_id")
                    if target_uid:
                        push_notification(
                            title=f"Task Nudge: {row['title']}",
                            body=f"No status update or time logged for {elapsed_wh:.1f} working hours.",
                            link=f"/production?highlight={row['id']}",
                            severity="warn",
                            user_id=int(target_uid),
                        )
                    with db_cursor(commit=True) as cur:
                        log_audit("chain_b_nudge_sent", "deliverable", row["id"], new_data={"nudge_key": nkey, "target": "assignee"}, cur=cur)
                    trigger_automations(
                        "task.stale",
                        {"entity_type": "deliverable", "entity_id": row["id"], "deliverable_id": row["id"], "status": "in_progress", "hours_stale": elapsed_wh, "nudge_target": "assignee"},
                        idempotency_key_base=nkey,
                    )
                    counts["stale_nudges"] += 1
            if elapsed_wh >= pm_prog_hours:
                nkey = f"stale:in_progress:16h:{row['id']}:{win_tag}"
                if not _already_nudged(nkey):
                    push_notification(
                        title=f"PM Alert — Stale Task: {row['title']}",
                        body=f"In progress with no activity for {elapsed_wh:.1f} working hours.",
                        link=f"/production?highlight={row['id']}",
                        severity="warn",
                        user_id=int(row["pm_id"]) if row.get("pm_id") else None,
                        role_code="pm" if not row.get("pm_id") else None,
                    )
                    with db_cursor(commit=True) as cur:
                        log_audit("chain_b_nudge_sent", "deliverable", row["id"], new_data={"nudge_key": nkey, "target": "pm"}, cur=cur)
                    trigger_automations(
                        "task.stale",
                        {"entity_type": "deliverable", "entity_id": row["id"], "deliverable_id": row["id"], "status": "in_progress", "hours_stale": elapsed_wh, "nudge_target": "pm"},
                        idempotency_key_base=nkey,
                    )
                    counts["stale_nudges"] += 1
        elif row["status"] == "in_review" and elapsed_wh >= in_rev_hours:
            nkey = f"stale:in_review:4h:{row['id']}:{win_tag}"
            if not _already_nudged(nkey):
                push_notification(
                    title=f"Review Waiting: {row['title']}",
                    body=f"Waiting in review for {elapsed_wh:.1f} working hours.",
                    link=f"/production?highlight={row['id']}",
                    severity="info",
                    user_id=int(row["pm_id"]) if row.get("pm_id") else None,
                    role_code="pm" if not row.get("pm_id") else None,
                )
                with db_cursor(commit=True) as cur:
                    log_audit("chain_b_nudge_sent", "deliverable", row["id"], new_data={"nudge_key": nkey, "target": "reviewer"}, cur=cur)
                trigger_automations(
                    "task.stale",
                    {"entity_type": "deliverable", "entity_id": row["id"], "deliverable_id": row["id"], "status": "in_review", "hours_stale": elapsed_wh, "nudge_target": "reviewer"},
                    idempotency_key_base=nkey,
                )
                counts["review_nudges"] += 1

    # 2. Client feedback overdue (48h follow-up draft & 7d auto-confirm + PM prompt)
    delivered_rows = query_all(
        """
        SELECT d.id, d.title, d.client_id, COALESCE(d.sla_paused_at, d.updated_at) AS waiting_since, p.pm_id
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        WHERE d.status = 'delivered'
        LIMIT 300
        """
    )
    for dr in delivered_rows:
        since = dr["waiting_since"]
        hours_waiting = max(0.0, (now - since).total_seconds() / 3600.0)
        win_tag = since.strftime("%Y%m%d%H%M")
        if hours_waiting >= 48.0:
            nkey48 = f"feedback:48h:{dr['id']}:{win_tag}"
            if not _already_nudged(nkey48):
                action_email_draft(
                    {"template_kind": "feedback_followup", "allow_client_auto_send": True},
                    {"deliverable_id": dr["id"], "client_id": dr["client_id"], "stage_window": "48h"},
                )
                with db_cursor(commit=True) as cur:
                    log_audit("chain_b_nudge_sent", "deliverable", dr["id"], new_data={"nudge_key": nkey48, "target": "client_followup"}, cur=cur)
                trigger_automations(
                    "client.feedback_overdue",
                    {"entity_type": "deliverable", "entity_id": dr["id"], "deliverable_id": dr["id"], "status": "delivered", "hours_waiting": round(hours_waiting, 1), "stage_window": "48h"},
                    idempotency_key_base=nkey48,
                )
                counts["feedback_drafts"] += 1
        if hours_waiting >= auto_confirm_days * 24.0:
            nkey7d = f"feedback:7d:{dr['id']}:{win_tag}"
            if not _already_nudged(nkey7d):
                run_gamification_auto_confirm(now_utc=now)
                push_notification(
                    title=f"Mark Completed? {dr['title']}",
                    body=f"Client feedback overdue {auto_confirm_days}d. Points auto-confirmed; please confirm completion.",
                    link=f"/production?highlight={dr['id']}",
                    severity="info",
                    user_id=int(dr["pm_id"]) if dr.get("pm_id") else None,
                    role_code="pm" if not dr.get("pm_id") else None,
                )
                with db_cursor(commit=True) as cur:
                    log_audit("chain_b_nudge_sent", "deliverable", dr["id"], new_data={"nudge_key": nkey7d, "target": "pm_complete_prompt"}, cur=cur)
                trigger_automations(
                    "client.feedback_overdue",
                    {"entity_type": "deliverable", "entity_id": dr["id"], "deliverable_id": dr["id"], "status": "delivered", "days_waiting": round(hours_waiting / 24.0, 1), "stage_window": "7d"},
                    idempotency_key_base=nkey7d,
                )
                counts["feedback_confirm_prompts"] += 1

    return counts


# ---------------------------------------------------------------------------
# Chain C: Invoice lines, Dunning, Payment receipt, Payroll v2 draft
# ---------------------------------------------------------------------------

def draft_deliverable_invoice_line(deliverable_id: int, *, actor_uid: int | None = None) -> dict[str, Any]:
    """Chain C: Add completed deliverable (+ approved overage fees) to the client's monthly draft invoice."""
    from app.blueprints.accounting import allocate_invoice_number

    today = today_dhaka()
    month_tag = today.strftime("%Y%m")
    marker = f"[DELIV #{int(deliverable_id)}]"
    overage_marker = f"[OVERAGE #{int(deliverable_id)}]"

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT d.id, d.title, d.client_id, d.project_id, d.extra_revision_approved, d.extra_revision_fee_applied,
                   p.contract_id, p.budget_amount, p.currency AS proj_currency,
                   c.billing_currency,
                   cv.billing_type, cv.monthly_fee, cv.monthly_deliverables, cv.currency AS contract_currency
            FROM deliverables d
            JOIN projects p ON p.id = d.project_id
            JOIN clients c ON c.id = d.client_id
            LEFT JOIN contracts ctr ON ctr.id = p.contract_id
            LEFT JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
            WHERE d.id = %s FOR UPDATE OF d
            """,
            (int(deliverable_id),),
        )
        deliv = cur.fetchone()
        if not deliv:
            raise LookupError("Deliverable not found")

        currency = (deliv.get("contract_currency") or deliv.get("proj_currency") or deliv.get("billing_currency") or "USD").upper()
        billing_type = deliv.get("billing_type") or "package"
        overage_fee = d2(deliv.get("extra_revision_fee_applied") or 0) if deliv.get("extra_revision_approved") else Decimal("0.00")

        unit_price = Decimal("0.00")
        if billing_type != "retainer":
            if deliv.get("monthly_fee") and int(deliv.get("monthly_deliverables") or 0) > 0:
                unit_price = d2(Decimal(str(deliv["monthly_fee"])) / Decimal(str(deliv["monthly_deliverables"])))
            elif deliv.get("budget_amount"):
                unit_price = d2(deliv["budget_amount"])

        if unit_price <= Decimal("0.00") and overage_fee <= Decimal("0.00"):
            return {"deliverable_id": int(deliverable_id), "lines_added": 0, "skipped": "retainer_covered_no_overage"}

        # Find or create current month's draft invoice for this client
        cur.execute(
            """
            SELECT * FROM invoices
            WHERE client_id = %s AND status = 'draft' AND to_char(issue_date, 'YYYYMM') = %s
            ORDER BY id DESC LIMIT 1 FOR UPDATE
            """,
            (deliv["client_id"], month_tag),
        )
        inv = cur.fetchone()
        fx_rate = _resolve_fx_safe(cur, currency)
        if not inv:
            inv_num = allocate_invoice_number(cur, today)
            cur.execute(
                """
                INSERT INTO invoices (
                    invoice_number, client_id, contract_id, project_id, milestone_type, currency,
                    subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, created_by
                )
                VALUES (%s, %s, %s, %s, 'delivery', %s, 0.00, 0.00, %s, 0.00, %s, %s, 'draft', %s)
                RETURNING *
                """,
                (inv_num, deliv["client_id"], deliv.get("contract_id"), deliv["project_id"], currency, fx_rate, today, today + timedelta(days=7), actor_uid),
            )
            inv = cur.fetchone()

        inv_id = int(inv["id"])
        lines_added = 0
        if unit_price > Decimal("0.00"):
            cur.execute("SELECT 1 FROM invoice_lines il JOIN invoices i ON i.id = il.invoice_id WHERE i.status <> 'voided' AND il.description LIKE %s LIMIT 1", (f"%{marker}%",))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
                    (inv_id, f"{deliv['title']} {marker}", unit_price, unit_price),
                )
                lines_added += 1

        if overage_fee > Decimal("0.00"):
            cur.execute("SELECT 1 FROM invoice_lines il JOIN invoices i ON i.id = il.invoice_id WHERE i.status <> 'voided' AND il.description LIKE %s LIMIT 1", (f"%{overage_marker}%",))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
                    (inv_id, f"Approved Extra Revision Fee — {deliv['title']} {overage_marker}", overage_fee, overage_fee),
                )
                lines_added += 1

        if lines_added:
            cur.execute("SELECT COALESCE(SUM(line_total), 0) AS total FROM invoice_lines WHERE invoice_id = %s", (inv_id,))
            new_tot = d2(cur.fetchone()["total"])
            new_bdt = d2(new_tot * Decimal(str(inv["fx_rate_to_bdt"] or fx_rate)))
            cur.execute(
                "UPDATE invoices SET subtotal = %s, total_amount = %s, total_bdt_invoice_date = %s WHERE id = %s",
                (new_tot, new_tot, new_bdt, inv_id),
            )
            log_audit(
                "invoice_draft_line_added",
                "invoice",
                inv_id,
                new_data={"deliverable_id": int(deliverable_id), "lines_added": lines_added, "total_amount": str(new_tot)},
                actor_id=actor_uid,
                cur=cur,
            )
        return {"invoice_id": inv_id, "invoice_number": inv["invoice_number"], "lines_added": lines_added}


def action_invoice_draft_line(cfg: dict[str, Any], payload: dict[str, Any], *, actor_uid: int | None = None) -> dict[str, Any]:
    did = int(cfg.get("deliverable_id") or payload.get("deliverable_id") or (payload.get("deliverable") or {}).get("id") or 0)
    if did <= 0:
        raise ValidationError("deliverable_id required for invoice.draft_line")
    return draft_deliverable_invoice_line(did, actor_uid=actor_uid)


def run_chain_c_dunning(today_d: date | None = None) -> dict[str, int]:
    """Chain C worker step: queue dunning reminder drafts at 3, 7, 14 days overdue (once per milestone)."""
    if not is_playbook_enabled("chain_c"):
        return {"drafts_created": 0}
    today = today_d or today_dhaka()
    milestones = sorted(int(x) for x in (get_setting("accounting", "dunning_reminder_days", [3, 7, 14]) or [3, 7, 14]))
    rows = query_all(
        """
        SELECT i.id, i.invoice_number, i.client_id, i.due_date, i.total_amount, i.currency,
               c.company_name, c.primary_email,
               (SELECT o.id FROM organizations o WHERE o.legacy_client_id = c.id LIMIT 1) AS org_id
        FROM invoices i
        JOIN clients c ON c.id = i.client_id
        WHERE i.status IN ('sent', 'partial') AND i.due_date < %s
        ORDER BY i.id ASC
        LIMIT 200
        """,
        (today,),
    )
    created = 0
    for inv in rows:
        days_over = (today - inv["due_date"]).days
        reached = [m for m in milestones if days_over >= m]
        if not reached:
            continue
        milestone = reached[-1]
        dtag = f"dunning:{inv['id']}:d{milestone}"
        if query_one("SELECT 1 FROM audit_log WHERE action = 'chain_c_dunning_drafted' AND new_data ->> 'tag' = %s LIMIT 1", (dtag,)):
            continue
        entity_kind = "organization" if inv.get("org_id") else "lead"
        entity_id = int(inv["org_id"]) if inv.get("org_id") else 0
        if entity_id <= 0:
            lrow = query_one("SELECT id FROM leads WHERE converted_client_id = %s ORDER BY id DESC LIMIT 1", (inv["client_id"],))
            if lrow:
                entity_kind, entity_id = "lead", int(lrow["id"])
        if entity_id > 0:
            with db_cursor(commit=True) as cur:
                subj = f"Payment reminder ({milestone}d overdue): Invoice {inv['invoice_number']}"
                body = (
                    f"Hi {_untrusted(inv['company_name'], 120)},\n\n"
                    f"Friendly reminder that invoice {inv['invoice_number']} ({inv['currency']} {inv['total_amount']}) "
                    f"was due on {inv['due_date'].isoformat()} ({days_over} days ago).\n\nBest,\nStoryZenic Accounts"
                )
                _ensure_ai_draft_in_queue(
                    cur,
                    job_type="followup_draft",
                    entity_kind=entity_kind,
                    entity_id=entity_id,
                    subject=subj,
                    body_text=body,
                    cta="Settle overdue invoice",
                    dedupe_tag=dtag,
                )
                log_audit("chain_c_dunning_drafted", "invoice", inv["id"], new_data={"tag": dtag, "milestone_days": milestone}, cur=cur)
                created += 1
    return {"drafts_created": created}


def action_payroll_prepare_run(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Chain C: Prepare Engine v2 draft payroll run (never verifies or approves)."""
    from app.payroll_engine import PayrollDraftConflict, create_or_rebuild_draft_run

    month_key = str(cfg.get("month_key") or payload.get("month_key") or "").strip()
    if not month_key:
        first_this = today_dhaka().replace(day=1)
        month_key = (first_this - timedelta(days=1)).strftime("%Y-%m")
    try:
        with db_cursor(commit=True) as cur:
            run, rebuilt, _plan = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
            return {"month_key": month_key, "run_id": int(run["id"]), "status": run["status"], "rebuilt": rebuilt}
    except PayrollDraftConflict as exc:
        return {"month_key": month_key, "skipped": str(exc)}


def close_attendance_month(month_key: str, actor_id: int) -> dict[str, Any]:
    """Mark attendance closed for `month_key` (YYYY-MM) and fire `month.attendance_closed` for Chain C payroll draft."""
    from app.automation_engine import trigger_automations

    clean_m = clean_text(month_key, 7, keep_newlines=False)
    if len(clean_m) != 7 or clean_m[4] != "-":
        raise ValidationError("month_key must be YYYY-MM")
    today_s = today_dhaka().isoformat()
    with db_cursor(commit=True) as cur:
        log_audit(
            "attendance_month_closed",
            "payroll_run",
            clean_m,
            new_data={"month_key": clean_m, "closed_on": today_s},
            actor_id=actor_id,
            cur=cur,
        )
    run_ids = trigger_automations(
        "month.attendance_closed",
        {"entity_type": "payroll_month", "entity_id": clean_m, "month_key": clean_m, "closed_on": today_s},
        idempotency_key_base=f"month.closed:{clean_m}",
    )
    return {"ok": True, "month_key": clean_m, "closed_on": today_s, "automation_runs": run_ids}


# ---------------------------------------------------------------------------
# Chain D: YouTube Prospect Discovery, BD Queue Enrolment, Interested Reply & Weekly CEO Report
# ---------------------------------------------------------------------------

def _youtube_quota_spent_today() -> int:
    row = query_one(
        """
        SELECT COALESCE(SUM((payload_json ->> 'quota_units')::INTEGER), 0) AS used
        FROM integration_events
        WHERE provider = 'youtube_data' AND created_at >= DATE_TRUNC('day', NOW() AT TIME ZONE 'UTC')
        """
    )
    return int((row or {}).get("used") or 0)


def list_youtube_searches(user: dict[str, Any]) -> list[dict[str, Any]]:
    rows = query_all(
        """
        SELECT id, name, owner_user_id, config_json, created_at, updated_at
        FROM saved_views
        WHERE module_key = 'crm' AND view_type = 'list'
          AND config_json ->> 'kind' = 'youtube_search'
        ORDER BY id DESC
        LIMIT 50
        """
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        cfg = r.get("config_json") or {}
        out.append({
            "id": int(r["id"]),
            "name": r["name"],
            "query": cfg.get("query") or "",
            "niche": cfg.get("niche") or "",
            "min_subscribers": cfg.get("min_subscribers") or 0,
            "top_n": cfg.get("top_n") or 10,
            "is_active": bool(cfg.get("is_active", True)),
            "last_refreshed_at": cfg.get("last_refreshed_at"),
            "candidate_count": len(cfg.get("candidates") or []),
            "candidates": cfg.get("candidates") or [],
        })
    return out


def create_youtube_search(actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    name = clean_text(data.get("name"), 80, keep_newlines=False)
    query_txt = clean_text(data.get("query"), 200, keep_newlines=False)
    if not name or not query_txt:
        raise ValidationError("name and query are required for a saved YouTube search.")
    cfg = {
        "kind": "youtube_search",
        "query": query_txt,
        "niche": clean_text(data.get("niche") or "", 80, keep_newlines=False),
        "min_subscribers": bounded_int(data.get("min_subscribers") or 0, 0, 100_000_000),
        "top_n": bounded_int(data.get("top_n") or 10, 1, 50),
        "is_active": bool(data.get("is_active", True)),
        "last_refreshed_at": None,
        "candidates": [],
    }
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO saved_views (module_key, view_type, name, owner_user_id, visibility, config_json, is_default_for_owner)
            VALUES ('crm', 'list', %s, %s, 'everyone', %s, FALSE)
            RETURNING *
            """,
            (name, actor_id, Jsonb(cfg)),
        )
        row = cur.fetchone()
        log_audit("youtube_search_saved", "saved_view", row["id"], new_data={"name": name, "query": query_txt}, actor_id=actor_id, cur=cur)
    return {"id": int(row["id"]), "name": row["name"], **cfg}


def _score_candidate(cand: dict[str, Any]) -> int:
    subs = int(cand.get("subscriber_count") or 0)
    score = 30
    if subs >= 100_000:
        score += 35
    elif subs >= 10_000:
        score += 20
    elif subs >= 1_000:
        score += 10
    if cand.get("email"):
        score += 20
    if cand.get("channel_url"):
        score += 10
    return min(100, score)


def refresh_youtube_search(
    search_id: int,
    actor_id: int | None = None,
    *,
    candidates_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Refresh one saved YouTube search within crm.youtube_daily_quota_units, dedupe & score candidates."""
    sv = query_one(
        "SELECT * FROM saved_views WHERE id = %s AND module_key = 'crm' AND config_json ->> 'kind' = 'youtube_search'",
        (int(search_id),),
    )
    if not sv:
        raise LookupError("Saved YouTube search not found.")
    cfg = dict(sv.get("config_json") or {})
    daily_cap = int(get_setting("crm", "youtube_daily_quota_units", 2000) or 2000)
    spent = _youtube_quota_spent_today()
    if spent >= daily_cap and candidates_override is None:
        return {"ok": False, "status": "quota_exhausted", "quota_used": spent, "daily_cap": daily_cap, "candidates": []}

    raw_candidates: list[dict[str, Any]] = []
    quota_cost = 0
    if candidates_override is not None:
        raw_candidates = list(candidates_override)
        quota_cost = min(100, len(raw_candidates))
        if spent + quota_cost > daily_cap:
            return {"ok": False, "status": "quota_exhausted", "quota_used": spent, "daily_cap": daily_cap, "candidates": []}
    else:
        configured, _ = YouTubeDataAdapter.is_configured()
        if not configured:
            return {"ok": True, "status": "unconfigured", "quota_used": spent, "daily_cap": daily_cap, "candidates": cfg.get("candidates") or []}
        # When live adapter is configured, query stored candidate channel IDs within remaining quota
        for ch_id in (cfg.get("seed_channel_ids") or [])[:10]:
            if spent + quota_cost >= daily_cap:
                break
            res = YouTubeDataAdapter.fetch_channel_stats(ch_id)
            quota_cost += int(res.get("quota_units") or 0)
            if res.get("ok"):
                raw_candidates.append({
                    "name": ch_id,
                    "youtube_channel_id": ch_id,
                    "channel_url": f"https://youtube.com/channel/{ch_id}",
                    "subscriber_count": res.get("subscriber_count") or 0,
                })

    if quota_cost:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO integration_events (provider, event_type, payload_json, status) VALUES ('youtube_data', 'prospect_search', %s, %s)",
                (Jsonb({"search_id": int(search_id), "quota_units": quota_cost}), "sent" if candidates_override is None else "simulated"),
            )

    existing_items = {str(c.get("id")): c for c in (cfg.get("candidates") or []) if c.get("id")}
    min_subs = int(cfg.get("min_subscribers") or 0)
    top_n = int(cfg.get("top_n") or 10)
    added = 0
    deduped = 0

    for rc in raw_candidates:
        subs = int(rc.get("subscriber_count") or 0)
        if subs < min_subs:
            continue
        email = clean_email(str(rc.get("email") or "")) or ""
        ch_url = normalize_channel_url(rc.get("channel_url") or "")
        yt_id = extract_youtube_channel_id(rc.get("youtube_channel_id") or ch_url)
        # Dedupe against existing Organizations & People
        org_matches = find_organization_dedupe_matches(None, yt_id, ch_url)
        person_match = query_one("SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL", (email,)) if email else None
        if org_matches or person_match:
            deduped += 1
            continue
        cand_id = f"yt:{search_id}:{yt_id or email or hashlib.sha256(str(rc.get('name') or '').encode()).hexdigest()[:10]}"
        if cand_id in existing_items:
            continue
        existing_items[cand_id] = {
            "id": cand_id,
            "search_id": int(search_id),
            "name": clean_text(rc.get("name") or yt_id or "Creator", 160, keep_newlines=False),
            "email": email,
            "channel_url": ch_url,
            "youtube_channel_id": yt_id,
            "subscriber_count": subs,
            "niche": clean_text(rc.get("niche") or cfg.get("niche") or "", 80, keep_newlines=False),
            "score": _score_candidate(rc),
            "status": "pending_review",
            "reject_reason": "",
            "created_at": utc_now().isoformat(),
        }
        added += 1

    all_cands = sorted(existing_items.values(), key=lambda c: (c.get("status") != "pending_review", -(c.get("score") or 0)))
    pending_capped = [c for c in all_cands if c.get("status") == "pending_review"][:top_n]
    decided = [c for c in all_cands if c.get("status") != "pending_review"]
    cfg["candidates"] = pending_capped + decided[:100]
    cfg["last_refreshed_at"] = utc_now().isoformat()

    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE saved_views SET config_json = %s, updated_at = NOW() WHERE id = %s", (Jsonb(cfg), int(search_id)))
        log_audit("youtube_search_refreshed", "saved_view", int(search_id), new_data={"added": added, "deduped": deduped, "quota_units": quota_cost}, actor_id=actor_id, cur=cur)

    return {"ok": True, "status": "ok", "added": added, "deduped": deduped, "quota_used": spent + quota_cost, "candidates": pending_capped}


def list_prospect_queue() -> list[dict[str, Any]]:
    rows = query_all(
        "SELECT id, name, config_json FROM saved_views WHERE module_key = 'crm' AND view_type = 'list' AND config_json ->> 'kind' = 'youtube_search' ORDER BY id DESC"
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        for c in (r.get("config_json") or {}).get("candidates") or []:
            if c.get("status") == "pending_review":
                items.append({**c, "search_name": r["name"], "search_id": int(r["id"])})
    items.sort(key=lambda c: -(c.get("score") or 0))
    return items


def decide_prospect_candidate(
    item_id: str,
    decision: str,
    actor_id: int,
    *,
    sequence_id: int | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """BD review queue decision: approve to create org/person/deal & enrol respecting caps/unsubscribes, or reject with reason."""
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        raise ValidationError("decision must be 'approve' or 'reject'")
    clean_reason = clean_text(reason or "", 300, keep_newlines=False)
    if dec == "reject" and not clean_reason:
        raise ValidationError("reason is required when rejecting a prospect")

    rows = query_all(
        "SELECT id, config_json FROM saved_views WHERE module_key = 'crm' AND view_type = 'list' AND config_json ->> 'kind' = 'youtube_search' ORDER BY id DESC"
    )
    target_sv = None
    target_cand = None
    for sv in rows:
        for c in (sv.get("config_json") or {}).get("candidates") or []:
            if c.get("id") == item_id:
                target_sv = sv
                target_cand = c
                break
        if target_cand:
            break
    if not target_sv or not target_cand:
        raise LookupError("Prospect queue candidate not found.")
    if target_cand.get("status") != "pending_review":
        raise ValidationError(f"Candidate already decided ({target_cand.get('status')}).")

    with db_cursor(commit=True) as cur:
        cfg = dict(target_sv["config_json"])
        for c in cfg.get("candidates") or []:
            if c.get("id") == item_id:
                c["status"] = "approved" if dec == "approve" else "rejected"
                c["reject_reason"] = clean_reason if dec == "reject" else ""
                c["decided_by"] = actor_id
                c["decided_at"] = utc_now().isoformat()
                break

        enrolled = False
        lead_id = None
        skipped_enrol_reason = ""
        if dec == "approve":
            email = clean_email(target_cand.get("email") or "") or ""
            # Create or find organization & person & lead
            org_id = None
            if target_cand.get("youtube_channel_id"):
                cur.execute("SELECT id FROM organizations WHERE youtube_channel_id = %s AND merged_into_id IS NULL LIMIT 1", (target_cand["youtube_channel_id"],))
                orow = cur.fetchone()
                org_id = int(orow["id"]) if orow else None
            if not org_id:
                cur.execute(
                    """
                    INSERT INTO organizations (name, kind, youtube_channel_id, channel_url, subscriber_count, niche, owner_user_id, source, lifecycle)
                    VALUES (%s, 'creator', %s, %s, %s, %s, %s, 'youtube_discovery', 'prospect')
                    RETURNING id
                    """,
                    (
                        target_cand["name"][:200],
                        target_cand.get("youtube_channel_id"),
                        target_cand.get("channel_url") or "",
                        target_cand.get("subscriber_count"),
                        target_cand.get("niche") or "",
                        actor_id,
                    ),
                )
                org_id = int(cur.fetchone()["id"])

            person_id = None
            if email:
                cur.execute("SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL LIMIT 1", (email,))
                pr = cur.fetchone()
                if pr:
                    person_id = int(pr["id"])
                else:
                    cur.execute(
                        "INSERT INTO crm_people (full_name, email, consent_basis, email_unverified) VALUES (%s, %s, 'legitimate_interest', FALSE) RETURNING id",
                        (target_cand["name"][:200], email),
                    )
                    person_id = int(cur.fetchone()["id"])
                cur.execute(
                    "INSERT INTO organization_people (organization_id, person_id, relationship, is_primary) VALUES (%s, %s, 'owner', TRUE) ON CONFLICT DO NOTHING",
                    (org_id, person_id),
                )

            cur.execute(
                """
                INSERT INTO leads (
                    lead_name, brand_name, contact_email, creator_channel_url, source,
                    stage, owner_id, organization_id, primary_person_id, lead_score,
                    email_unverified, consent_confirmed_at
                )
                VALUES (%s, %s, %s, %s, 'YouTube Discovery', 'new', %s, %s, %s, %s, FALSE, NOW())
                RETURNING id
                """,
                (
                    target_cand["name"][:200],
                    target_cand["name"][:200],
                    email,
                    target_cand.get("channel_url") or "",
                    actor_id,
                    org_id,
                    person_id,
                    int(target_cand.get("score") or 0),
                ),
            )
            lead_id = int(cur.fetchone()["id"])

            if sequence_id:
                if not email:
                    skipped_enrol_reason = "missing_email"
                elif is_email_suppressed(email, cur=cur):
                    skipped_enrol_reason = "unsubscribed_or_suppressed"
                else:
                    cur.execute("SELECT email_opt_out FROM leads WHERE id = %s", (lead_id,))
                    l_opt = cur.fetchone()
                    if l_opt and l_opt.get("email_opt_out"):
                        skipped_enrol_reason = "email_opt_out"
                    else:
                        global_cap = int(get_setting("outreach", "global_daily_cap", 150) or 150)
                        cur.execute(
                            "SELECT COALESCE(SUM(sent_count), 0) AS sent_today FROM outreach_send_counters WHERE send_date = CURRENT_DATE"
                        )
                        sent_today = int((cur.fetchone() or {}).get("sent_today") or 0)
                        cur.execute("SELECT COALESCE(SUM(daily_cap), 0) AS cap_sum FROM outreach_mailboxes WHERE is_enabled = TRUE AND health <> 'paused'")
                        mb_cap = int((cur.fetchone() or {}).get("cap_sum") or 0)
                        eff_cap = min(global_cap, mb_cap) if mb_cap > 0 else global_cap
                        cur.execute("SELECT COUNT(*) AS active_cnt FROM email_sequence_enrollments WHERE status = 'active' AND created_at >= DATE_TRUNC('day', NOW() AT TIME ZONE 'UTC')")
                        enr_today = int((cur.fetchone() or {}).get("active_cnt") or 0)
                        if sent_today >= eff_cap or enr_today >= eff_cap:
                            skipped_enrol_reason = "daily_cap_reached"
                        else:
                            cur.execute(
                                """
                                INSERT INTO email_sequence_enrollments (sequence_id, lead_id, current_step, status, next_run_at)
                                VALUES (%s, %s, 0, 'active', NOW())
                                ON CONFLICT (sequence_id, lead_id) DO NOTHING
                                RETURNING id
                                """,
                                (int(sequence_id), lead_id),
                            )
                            enrolled = cur.fetchone() is not None

        cur.execute("UPDATE saved_views SET config_json = %s, updated_at = NOW() WHERE id = %s", (Jsonb(cfg), int(target_sv["id"])))
        log_audit(
            f"prospect_{dec}ed",
            "saved_view",
            int(target_sv["id"]),
            new_data={"item_id": item_id, "lead_id": lead_id, "enrolled": enrolled, "skipped_enrol_reason": skipped_enrol_reason, "reason": clean_reason},
            actor_id=actor_id,
            cur=cur,
        )
    return {
        "ok": True,
        "decision": dec,
        "item_id": item_id,
        "lead_id": lead_id,
        "enrolled": enrolled,
        "skipped_enrol_reason": skipped_enrol_reason,
    }


def run_chain_d_weekly_prospects(now_utc: datetime | None = None) -> dict[str, int]:
    """Worker step: refresh saved YouTube searches at most once per 7 days within daily quota."""
    if not is_playbook_enabled("chain_d"):
        return {"refreshed": 0}
    now = now_utc or utc_now()
    rows = query_all(
        "SELECT id, config_json FROM saved_views WHERE module_key = 'crm' AND view_type = 'list' AND config_json ->> 'kind' = 'youtube_search'"
    )
    refreshed = 0
    for r in rows:
        cfg = r.get("config_json") or {}
        if not cfg.get("is_active", True):
            continue
        last_ref = cfg.get("last_refreshed_at")
        if last_ref:
            try:
                prev_dt = datetime.fromisoformat(str(last_ref).replace("Z", "+00:00"))
                if (now - prev_dt) < timedelta(days=7):
                    continue
            except ValueError:
                pass
        res = refresh_youtube_search(int(r["id"]))
        if res.get("ok") and res.get("status") == "ok":
            refreshed += 1
    return {"refreshed": refreshed}


def on_outreach_reply_interested(thread_id: int, actor_id: int | None = None) -> dict[str, Any]:
    """Chain D: On interested reply, create/move deal to 'discovery' & queue approve-first booking reply draft."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM email_threads WHERE id = %s FOR UPDATE", (int(thread_id),))
        th = cur.fetchone()
        if not th:
            raise LookupError("Thread not found")
        lead_id = th.get("lead_id")
        if not lead_id:
            cur.execute("SELECT from_email FROM email_messages WHERE thread_id = %s AND direction = 'inbound' ORDER BY id DESC LIMIT 1", (thread_id,))
            msg = cur.fetchone()
            sender = (msg or {}).get("from_email") or ""
            cur.execute(
                """
                INSERT INTO leads (lead_name, contact_email, source, stage, primary_person_id, next_action)
                VALUES (%s, %s, 'Outreach Reply', 'discovery', %s, 'Send booking link')
                RETURNING id
                """,
                (sender.split("@")[0] or "Interested Prospect", sender, th.get("person_id")),
            )
            lead_id = int(cur.fetchone()["id"])
            cur.execute("UPDATE email_threads SET lead_id = %s WHERE id = %s", (lead_id, thread_id))
        else:
            cur.execute("SELECT id, stage FROM leads WHERE id = %s FOR UPDATE", (int(lead_id),))
            ld = cur.fetchone()
            if ld and ld["stage"] == "new":
                cur.execute(
                    "UPDATE leads SET stage = 'discovery', stage_entered_at = NOW(), next_action = COALESCE(NULLIF(next_action, ''), 'Send booking link'), updated_at = NOW() WHERE id = %s",
                    (lead_id,),
                )
                cur.execute(
                    "INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action) VALUES (%s, 'new', 'discovery', %s, 'Interested reply')",
                    (lead_id, actor_id),
                )

    draft_res = action_email_draft(
        {"template_kind": "interested_booking_reply", "allow_client_auto_send": False},
        {"lead_id": int(lead_id), "thread_id": int(thread_id)},
        actor_uid=actor_id,
    )
    return {"lead_id": int(lead_id), **draft_res}


# ---------------------------------------------------------------------------
# Weekly CEO Report (Monday 10:00 Asia/Dhaka + on-demand)
# ---------------------------------------------------------------------------

def build_weekly_ceo_report() -> dict[str, Any]:
    """Compute the weekly CEO report snapshot (pipeline, meetings, outreach, production, finance, points).

    Read-only: nothing is stored, pushed or emailed. `generate_weekly_ceo_report` stores and sends it.
    """
    from app.analytics_service import open_ar_bdt_sql
    from app.gamification import get_leaderboard, is_gamification_active

    today_d = today_dhaka()
    week_key = f"{today_d.isocalendar().year}-W{today_d.isocalendar().week:02d}"
    since_7d = utc_now() - timedelta(days=7)

    pipe_row = query_one(
        """
        SELECT COUNT(*) FILTER (WHERE created_at >= %s) AS new_deals_7d,
               COUNT(*) FILTER (WHERE won_at >= %s) AS won_7d,
               COUNT(*) FILTER (WHERE lost_at >= %s) AS lost_7d,
               COALESCE(SUM(estimated_budget) FILTER (WHERE stage NOT IN ('won', 'lost')), 0) AS open_pipeline_val
        FROM leads
        """,
        (since_7d, since_7d, since_7d),
    ) or {}
    moved_row = query_one("SELECT COUNT(*) AS moves_7d FROM lead_stage_history WHERE created_at >= %s", (since_7d,)) or {}

    meet_row = query_one(
        """
        SELECT COUNT(*) FILTER (WHERE created_at >= %s) AS booked_7d,
               COUNT(*) FILTER (WHERE status = 'completed' AND updated_at >= %s) AS completed_7d,
               COUNT(*) FILTER (WHERE status = 'canceled' AND updated_at >= %s) AS canceled_7d,
               COUNT(*) FILTER (WHERE status = 'no_show' AND updated_at >= %s) AS no_show_7d
        FROM meetings
        """,
        (since_7d, since_7d, since_7d, since_7d),
    ) or {}

    out_row = query_one(
        """
        SELECT COUNT(*) FILTER (WHERE sent_at >= %s) AS sent_7d,
               COUNT(*) FILTER (WHERE opened_at >= %s) AS opened_7d,
               COUNT(*) FILTER (WHERE replied_at >= %s) AS replied_7d
        FROM email_deliveries
        """,
        (since_7d, since_7d, since_7d),
    ) or {}

    prod_row = query_one(
        """
        SELECT COUNT(*) FILTER (WHERE status = 'completed' AND updated_at >= %s) AS completed_7d,
               COUNT(*) FILTER (WHERE status = 'completed' AND updated_at >= %s AND (delivered_at IS NULL OR delivered_at <= due_at)) AS on_time_7d,
               COUNT(*) FILTER (WHERE status NOT IN ('completed', 'rejected')) AS active_total
        FROM deliverables
        """,
        (since_7d, since_7d),
    ) or {}
    comp_7d = int(prod_row.get("completed_7d") or 0)
    on_time_rate = round((int(prod_row.get("on_time_7d") or 0) / comp_7d * 100.0), 1) if comp_7d else 100.0

    fin_row = query_one(
        f"""
        SELECT COALESCE((SELECT SUM(actual_bdt_received) FROM payments WHERE status = 'posted' AND payment_date >= %s), 0) AS cash_7d_bdt,
               COALESCE((SELECT SUM({open_ar_bdt_sql('i')}) FROM invoices i WHERE i.status IN ('sent', 'partial')), 0) AS open_ar_bdt,
               COALESCE((SELECT SUM({open_ar_bdt_sql('i')}) FROM invoices i WHERE i.status IN ('sent', 'partial') AND i.due_date < %s), 0) AS overdue_ar_bdt
        """,  # nosec B608  # open_ar_bdt_sql uses literal alias 'i'
        (today_d - timedelta(days=7), today_d),
    ) or {}

    points_top3: list[dict[str, Any]] = []
    if is_gamification_active():
        lb = get_leaderboard(today_d.strftime("%Y-%m"), None)
        for r in (lb.get("rows") or [])[:3]:
            points_top3.append({"rank": r.get("rank"), "full_name": r.get("full_name"), "points": r.get("confirmed_points")})

    report = {
        "week_key": week_key,
        "generated_at": utc_now().isoformat(),
        "pipeline_movement": {
            "new_deals_7d": int(pipe_row.get("new_deals_7d") or 0),
            "stage_moves_7d": int(moved_row.get("moves_7d") or 0),
            "won_7d": int(pipe_row.get("won_7d") or 0),
            "lost_7d": int(pipe_row.get("lost_7d") or 0),
            "open_pipeline_val": float(pipe_row.get("open_pipeline_val") or 0),
        },
        "meetings": {
            "booked_7d": int(meet_row.get("booked_7d") or 0),
            "completed_7d": int(meet_row.get("completed_7d") or 0),
            "canceled_7d": int(meet_row.get("canceled_7d") or 0),
            "no_show_7d": int(meet_row.get("no_show_7d") or 0),
        },
        "outreach_stats": {
            "sent_7d": int(out_row.get("sent_7d") or 0),
            "opened_7d": int(out_row.get("opened_7d") or 0),
            "replied_7d": int(out_row.get("replied_7d") or 0),
        },
        "production": {
            "completed_7d": comp_7d,
            "on_time_rate": on_time_rate,
            "active_total": int(prod_row.get("active_total") or 0),
        },
        "finance": {
            "cash_7d_bdt": float(fin_row.get("cash_7d_bdt") or 0),
            "open_ar_bdt": float(fin_row.get("open_ar_bdt") or 0),
            "overdue_ar_bdt": float(fin_row.get("overdue_ar_bdt") or 0),
        },
        "points_top3": points_top3,
    }
    return report


def generate_weekly_ceo_report(actor_id: int | None = None) -> dict[str, Any]:
    """Build, store and send the weekly CEO report (worker job or an explicit POST by a bi.edit holder)."""
    report = build_weekly_ceo_report()
    week_key = report["week_key"]
    comp_7d = report["production"]["completed_7d"]
    on_time_rate = report["production"]["on_time_rate"]

    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO integration_events (provider, event_type, payload_json, status) VALUES ('weekly_ceo_report', 'weekly_report', %s, 'simulated') RETURNING id",
            (Jsonb(report),),
        )
        ev_id = int(cur.fetchone()["id"])
        log_audit("weekly_ceo_report_generated", "integration_event", ev_id, new_data={"week_key": week_key}, actor_id=actor_id, cur=cur)

    push_notification(
        title=f"Weekly CEO Report ({week_key})",
        body=f"Won: {report['pipeline_movement']['won_7d']}, Deliveries: {comp_7d} ({on_time_rate}% on-time), Cash 7d: BDT {report['finance']['cash_7d_bdt']:,.0f}",
        link="/overview#ceo-report",
        severity="info",
        role_code="owner",
    )

    # Optional email adapter delivery (off by default, zero real HTTP in tests)
    owners = query_all(
        "SELECT u.email FROM users u LEFT JOIN roles r ON r.id = u.role_id JOIN designations d ON d.id = u.designation_id WHERE u.status = 'active' AND (r.is_superadmin = TRUE OR d.code = 'owner')"
    )
    for ow in owners[:3]:
        if ow.get("email"):
            EmailTransportAdapter.send(
                "resend",
                ow["email"],
                f"StoryZenic Weekly CEO Report ({week_key})",
                f"Pipeline won (7d): {report['pipeline_movement']['won_7d']}\nDeliveries (7d): {comp_7d} ({on_time_rate}% on-time)\nCash collected (7d): BDT {report['finance']['cash_7d_bdt']:,.0f}",
            )

    return report


def get_latest_weekly_ceo_report() -> dict[str, Any] | None:
    row = query_one(
        "SELECT payload_json, created_at FROM integration_events WHERE provider = 'weekly_ceo_report' AND event_type = 'weekly_report' ORDER BY id DESC LIMIT 1"
    )
    if not row:
        return None
    return row.get("payload_json")


def run_weekly_ceo_report_job(now_utc: datetime | None = None) -> dict[str, Any]:
    """Worker job: generate & send weekly CEO report Mondays >= 10:00 Asia/Dhaka (idempotent per ISO week)."""
    if not is_playbook_enabled("chain_d"):
        return {"skipped": "chain_d_disabled"}
    local_dt = (now_utc or utc_now()).astimezone(DHAKA_TZ)
    if local_dt.weekday() != 0 or local_dt.hour < 10:
        return {"skipped": "outside_schedule"}
    week_key = f"{local_dt.isocalendar().year}-W{local_dt.isocalendar().week:02d}"
    if query_one(
        "SELECT 1 FROM integration_events WHERE provider = 'weekly_ceo_report' AND payload_json ->> 'week_key' = %s LIMIT 1",
        (week_key,),
    ):
        return {"skipped": "already_sent", "week_key": week_key}
    rep = generate_weekly_ceo_report()
    return {"generated": True, "week_key": rep["week_key"]}
