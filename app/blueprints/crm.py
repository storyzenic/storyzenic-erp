"""CRM & Pipeline blueprint: Leads, Framer webhook, Proposals, 1-click Conversion & BD Commissions."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import uuid

from flask import Blueprint, g, jsonify, render_template, request
from psycopg.types.json import Jsonb

from app.adapters import FramerWebhookAdapter
from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.utils import d2, d4

crm_bp = Blueprint("crm", __name__)

LEAD_STAGES = ["new", "discovery", "proposal", "negotiation", "deposit_paid", "won", "lost"]


@crm_bp.route("/crm")
@require_module("crm", "view")
def crm_home():
    leads = query_all(
        """
        SELECT l.*, u.full_name AS owner_name
        FROM leads l
        LEFT JOIN users u ON u.id = l.owner_id
        ORDER BY l.updated_at DESC, l.id DESC
        """
    )
    proposals = query_all(
        """
        SELECT p.*, l.lead_name, l.brand_name
        FROM proposals p
        JOIN leads l ON l.id = p.lead_id
        ORDER BY p.created_at DESC
        """
    )
    packages = query_all("SELECT * FROM packages WHERE is_active = TRUE ORDER BY id")
    commissions = query_all(
        """
        SELECT c.*, u.full_name AS bd_name, l.lead_name, l.brand_name
        FROM commissions c
        JOIN users u ON u.id = c.bd_user_id
        LEFT JOIN leads l ON l.id = c.lead_id
        ORDER BY c.created_at DESC
        """
    )
    bd_users = query_all(
        """
        SELECT u.id, u.full_name, d.code AS designation_code
        FROM users u JOIN designations d ON d.id = u.designation_id
        WHERE u.status = 'active' AND d.code IN ('bd', 'owner')
        ORDER BY u.full_name
        """
    )
    sources_summary = query_all(
        """
        SELECT source, COUNT(*) AS total, COUNT(*) FILTER (WHERE stage = 'won') AS won,
               COALESCE(SUM(estimated_budget), 0) AS pipeline_val
        FROM leads GROUP BY source ORDER BY total DESC
        """
    )
    campaigns = query_all(
        """
        SELECT ec.*, u.full_name AS creator_name
        FROM email_campaigns ec
        LEFT JOIN users u ON u.id = ec.created_by
        ORDER BY ec.id DESC LIMIT 40
        """
    )
    sequences = query_all(
        """
        SELECT es.*,
               (SELECT COUNT(*) FROM email_sequence_steps st WHERE st.sequence_id = es.id) AS step_count,
               (SELECT COUNT(*) FROM email_sequence_enrollments en WHERE en.sequence_id = es.id AND en.status = 'active') AS active_enrolled
        FROM email_sequences es
        ORDER BY es.id DESC
        """
    )
    onboarding_rows = query_all(
        """
        SELECT coc.*, c.company_name, c.status AS client_status
        FROM client_onboarding_checklists coc
        JOIN clients c ON c.id = coc.client_id
        ORDER BY coc.client_id DESC, coc.sort_order ASC
        """
    )
    onboarding_clients: dict[int, dict] = {}
    for ob in onboarding_rows:
        cid = ob["client_id"]
        if cid not in onboarding_clients:
            onboarding_clients[cid] = {"client_id": cid, "company_name": ob["company_name"], "status": ob["client_status"], "steps": [], "done": 0, "total": 0}
        onboarding_clients[cid]["steps"].append(ob)
        onboarding_clients[cid]["total"] += 1
        if ob["is_done"]:
            onboarding_clients[cid]["done"] += 1

    email_stats = query_one(
        """
        SELECT COUNT(*) AS total_sent,
               COUNT(*) FILTER (WHERE status IN ('opened', 'clicked', 'replied')) AS engaged,
               COUNT(*) FILTER (WHERE status = 'replied') AS replied
        FROM email_deliveries
        """
    ) or {"total_sent": 0, "engaged": 0, "replied": 0}
    funnel_kpis = {
        "total_leads": len(leads),
        "hot_leads": sum(1 for l in leads if int(l.get("lead_score") or 0) >= 70 and l.get("stage") != "lost"),
        "pipeline_value": sum(float(l.get("estimated_budget") or 0) for l in leads if l.get("stage") not in ("won", "lost")),
        "won_count": sum(1 for l in leads if l.get("stage") == "won"),
        "emails_sent": int(email_stats.get("total_sent") or 0),
        "emails_engaged": int(email_stats.get("engaged") or 0),
        "onboarding_active": len(onboarding_clients),
    }
    return render_template(
        "crm.html",
        leads=leads,
        proposals=proposals,
        packages=packages,
        commissions=commissions,
        bd_users=bd_users,
        sources_summary=sources_summary,
        campaigns=campaigns,
        sequences=sequences,
        onboarding_clients=list(onboarding_clients.values()),
        funnel_kpis=funnel_kpis,
        stages=LEAD_STAGES,
    )


@crm_bp.route("/crm/api/leads/bulk-assign", methods=["POST"])
@require_module("crm", "edit")
def api_bulk_assign_leads():
    data = request.get_json(silent=True) or {}
    lead_ids = [int(x) for x in (data.get("lead_ids") or []) if str(x).isdigit()]
    owner_id = int(data.get("owner_id") or 0)
    if not lead_ids or not owner_id:
        return jsonify({"error": "lead_ids and owner_id are required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE leads SET owner_id = %s, updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = ANY(%s)", (owner_id, lead_ids))
        updated_cnt = cur.rowcount
    log_audit("leads_bulk_assigned", "lead", 0, new_data={"lead_ids": lead_ids, "owner_id": owner_id})
    return jsonify({"ok": True, "updated": updated_cnt})


@crm_bp.route("/crm/api/leads", methods=["POST"])
@require_module("crm", "create")
def api_create_lead():
    data = request.get_json(silent=True) or {}
    lead_name = (data.get("lead_name") or "").strip()
    if not lead_name:
        return jsonify({"error": "lead_name is required"}), 400
    stage = data.get("stage", "new")
    if stage not in LEAD_STAGES:
        return jsonify({"error": "Invalid stage"}), 400
    idem = (data.get("idempotency_key") or "").strip() or None

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads
                (lead_name, brand_name, contact_email, contact_phone, creator_channel_url,
                 source, utm_source, utm_campaign, service_interest, estimated_budget, currency, stage, owner_id,
                 next_action, next_action_due, idempotency_key, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            (
                lead_name,
                (data.get("brand_name") or "").strip(),
                (data.get("contact_email") or "").strip(),
                (data.get("contact_phone") or "").strip(),
                (data.get("creator_channel_url") or "").strip(),
                (data.get("source") or "manual").strip(),
                (data.get("utm_source") or "").strip(),
                (data.get("utm_campaign") or "").strip(),
                (data.get("service_interest") or "").strip(),
                d2(data.get("estimated_budget", 0)),
                data.get("currency", "USD"),
                stage,
                data.get("owner_id") or g.current_user["id"],
                (data.get("next_action") or "").strip(),
                data.get("next_action_due") or None,
                idem,
                (data.get("notes") or "").strip(),
            ),
        )
        row = cur.fetchone()
    if row:
        from app.crm_journey import recompute_lead_score, record_touchpoint

        scored = recompute_lead_score(row["id"])
        if scored:
            row["lead_score"] = scored["lead_score"]
            row["temperature"] = scored["temperature"]
            row["journey_stage"] = scored["journey_stage"]
        record_touchpoint(
            row["id"],
            None,
            "lead_created",
            f"Lead Captured ({row['source']})",
            f"Budget {row['currency']} {row['estimated_budget']} · {row.get('service_interest') or 'Inbound inquiry'}",
            actor_id=g.current_user["id"],
        )
        log_audit("lead_created", "lead", row["id"], new_data={"lead_name": lead_name, "stage": stage})
        from app.automation_engine import trigger_automations
        trigger_automations(
            "lead.created",
            {"entity_type": "lead", "entity_id": row["id"], "lead_id": row["id"], "lead_name": lead_name, "stage": stage, "estimated_budget": float(row["estimated_budget"] or 0), "owner_id": row["owner_id"]},
            idempotency_key_base=f"lead.created:{row['id']}",
        )
        return jsonify({"ok": True, "lead": row}), 201
    existing = query_one("SELECT * FROM leads WHERE idempotency_key = %s", (idem,))
    return jsonify({"ok": True, "deduplicated": True, "lead": existing}), 200


@crm_bp.route("/crm/api/leads/<int:lead_id>/stage", methods=["POST"])
@require_module("crm", "edit")
def api_update_lead_stage(lead_id: int):
    data = request.get_json(silent=True) or {}
    stage = data.get("stage")
    if stage not in LEAD_STAGES:
        return jsonify({"error": "Invalid stage"}), 400
    lost_reason = (data.get("lost_reason") or "").strip()
    if stage == "lost" and not lost_reason:
        return jsonify({"error": "lost_reason is required when marking a lead lost"}), 400

    old = query_one("SELECT stage FROM leads WHERE id = %s", (lead_id,))
    if not old:
        return jsonify({"error": "Lead not found"}), 404

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE leads
            SET stage = %s, lost_reason = %s, updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s
            RETURNING *
            """,
            (stage, lost_reason, lead_id),
        )
        updated = cur.fetchone()
    from app.crm_journey import recompute_lead_score, record_touchpoint

    scored = recompute_lead_score(lead_id)
    if scored:
        updated["lead_score"] = scored["lead_score"]
        updated["temperature"] = scored["temperature"]
        updated["journey_stage"] = scored["journey_stage"]
    record_touchpoint(
        lead_id,
        updated.get("converted_client_id"),
        "stage_changed",
        f"Pipeline moved: {old['stage']} -> {stage}",
        lost_reason or "Stage transition recorded",
        actor_id=g.current_user["id"],
    )
    log_audit("lead_stage_changed", "lead", lead_id, old_data=old, new_data={"stage": stage, "lost_reason": lost_reason})
    return jsonify({"ok": True, "lead": updated})


@crm_bp.route("/crm/api/proposals", methods=["POST"])
@require_module("crm", "create")
def api_create_proposal():
    data = request.get_json(silent=True) or {}
    lead_id = data.get("lead_id")
    lead = query_one("SELECT * FROM leads WHERE id = %s", (lead_id,))
    if not lead:
        return jsonify({"error": "Lead not found"}), 404

    items = data.get("line_items") or []
    if not items and data.get("package_id"):
        pkg = query_one("SELECT * FROM packages WHERE id = %s", (data["package_id"],))
        if pkg:
            items = [{"description": pkg["name"], "qty": 1, "unit_price": float(pkg["default_price"])}]
    if not items:
        amt = float(d2(data.get("total_amount") or lead["estimated_budget"] or 1000))
        items = [{"description": data.get("title") or "Video Production Package", "qty": 1, "unit_price": amt}]

    subtotal = sum(d2(i.get("qty", 1)) * d2(i.get("unit_price", 0)) for i in items)
    discount = d2(data.get("discount", 0))
    total = max(Decimal("0.00"), d2(subtotal - discount))

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO proposals
                (lead_id, title, currency, subtotal, discount, total_amount, billing_type,
                 monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours,
                 deposit_percent, line_items_json, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'sent', %s)
            RETURNING *
            """,
            (
                lead_id,
                (data.get("title") or f"{lead['brand_name'] or lead['lead_name']} Production Proposal").strip(),
                data.get("currency") or lead["currency"],
                subtotal,
                discount,
                total,
                data.get("billing_type", "retainer"),
                int(data.get("monthly_deliverables", 4)),
                int(data.get("included_revisions", 2)),
                d2(data.get("extra_revision_fee", 150)),
                int(data.get("sla_turnaround_hours", 48)),
                d2(data.get("deposit_percent", 50)),
                Jsonb(items),
                g.current_user["id"],
            ),
        )
        prop = cur.fetchone()
        cur.execute("UPDATE leads SET stage = 'proposal', updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s AND stage IN ('new', 'discovery')", (lead_id,))

    log_audit("proposal_created", "proposal", prop["id"], new_data={"lead_id": lead_id, "total": str(total)})
    return jsonify({"ok": True, "proposal": prop}), 201


@crm_bp.route("/crm/api/proposals/<int:proposal_id>/convert", methods=["POST"])
@require_module("crm", "edit")
def api_convert_proposal(proposal_id: int):
    """1-click conversion: Proposal -> Client + Contract (v1) + Project + Deposit Invoice (with Journal) + BD Commission."""
    prop = query_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not prop:
        return jsonify({"error": "Proposal not found"}), 404
    if prop["status"] == "converted":
        return jsonify({"error": "Proposal already converted"}), 409

    from app.blueprints.accounting import MissingFXRateError, resolve_fx_rate

    lead = query_one("SELECT * FROM leads WHERE id = %s", (prop["lead_id"],))
    currency = prop["currency"]
    try:
        fx_rate = resolve_fx_rate(currency)
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    deposit_amount = d2(prop["total_amount"] * (prop["deposit_percent"] / Decimal("100.00")))
    if deposit_amount <= Decimal("0.00"):
        deposit_amount = d2(prop["total_amount"])
    deposit_bdt = d2(deposit_amount * fx_rate)

    with db_cursor(commit=True) as cur:
        # 1. Client
        if lead["converted_client_id"]:
            client_id = lead["converted_client_id"]
        else:
            cur.execute(
                """
                INSERT INTO clients (company_name, primary_contact_name, primary_email, primary_phone, billing_currency)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    lead["brand_name"] or lead["lead_name"],
                    lead["lead_name"],
                    lead["contact_email"],
                    lead["contact_phone"],
                    currency,
                ),
            )
            client_id = cur.fetchone()["id"]
            if lead["creator_channel_url"]:
                cur.execute(
                    "INSERT INTO channels (client_id, channel_name, platform, channel_url) VALUES (%s, %s, 'YouTube', %s)",
                    (client_id, lead["brand_name"] or lead["lead_name"], lead["creator_channel_url"]),
                )

        # 2. Contract & Version 1
        ctr_code = f"CTR-{client_id:03d}-{uuid.uuid4().hex[:5].upper()}"
        cur.execute(
            """
            INSERT INTO contracts (client_id, contract_code, title, current_version, status)
            VALUES (%s, %s, %s, 1, 'active')
            RETURNING id
            """,
            (client_id, ctr_code, prop["title"]),
        )
        contract_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO contract_versions
                (contract_id, version_number, billing_type, monthly_fee, currency,
                 monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours,
                 retainer_credits_remaining, start_date, created_by)
            VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_DATE, %s)
            """,
            (
                contract_id,
                prop["billing_type"],
                prop["total_amount"],
                currency,
                prop["monthly_deliverables"],
                prop["included_revisions"],
                prop["extra_revision_fee"],
                prop["sla_turnaround_hours"],
                prop["monthly_deliverables"],
                g.current_user["id"],
            ),
        )

        # 3. Project
        cur.execute(
            """
            INSERT INTO projects (client_id, contract_id, title, budget_amount, currency, pm_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (client_id, contract_id, prop["title"], prop["total_amount"], currency, g.current_user["id"]),
        )
        project_id = cur.fetchone()["id"]

        # 4. Deposit Invoice + Balanced Double-Entry Journal (DR Accounts Receivable / CR Revenue)
        inv_num = f"INV-{date.today().strftime('%Y%m')}-{uuid.uuid4().hex[:5].upper()}"
        cur.execute(
            """
            INSERT INTO invoices
                (invoice_number, client_id, contract_id, project_id, milestone_type, currency,
                 subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, created_by)
            VALUES (%s, %s, %s, %s, 'deposit', %s, %s, %s, %s, %s, CURRENT_DATE, CURRENT_DATE + 7, 'sent', %s)
            RETURNING id
            """,
            (
                inv_num, client_id, contract_id, project_id, currency,
                deposit_amount, deposit_amount, fx_rate, deposit_bdt, g.current_user["id"],
            ),
        )
        invoice_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
            (invoice_id, f"Deposit ({prop['deposit_percent']}%) — {prop['title']}", deposit_amount, deposit_amount),
        )

        # Post AR / Revenue Journal Entry
        ar_acc = query_one("SELECT id FROM accounts WHERE code = '1100'")
        rev_code = "4000" if prop["billing_type"] == "retainer" else "4010"
        rev_acc = query_one("SELECT id FROM accounts WHERE code = %s", (rev_code,))
        if ar_acc and rev_acc and deposit_bdt > Decimal("0.00"):
            from app.blueprints.accounting import post_balanced_journal
            je_id = post_balanced_journal(
                cur,
                date.today(),
                "invoice",
                invoice_id,
                f"Invoice {inv_num} ({currency} {deposit_amount})",
                [
                    {"account_id": ar_acc["id"], "debit_bdt": deposit_bdt, "credit_bdt": 0, "currency": currency, "amount_fx": deposit_amount, "fx_rate": fx_rate, "memo": f"AR {inv_num}"},
                    {"account_id": rev_acc["id"], "debit_bdt": 0, "credit_bdt": deposit_bdt, "currency": currency, "amount_fx": deposit_amount, "fx_rate": fx_rate, "memo": f"Revenue {inv_num}"},
                ],
                g.current_user["id"],
            )
            cur.execute("UPDATE invoices SET journal_entry_id = %s WHERE id = %s", (je_id, invoice_id))

        # 5. BD Commission rule (pending until deposit invoice is paid)
        if lead["owner_id"]:
            cur.execute(
                "SELECT * FROM commission_rules WHERE bd_user_id = %s AND is_active = TRUE LIMIT 1",
                (lead["owner_id"],),
            )
            rule = cur.fetchone()
            if rule:
                comm_amt = d2(prop["total_amount"] * (d2(rule["rate_percent"]) / Decimal("100.00")))
                cur.execute(
                    """
                    INSERT INTO commissions (lead_id, proposal_id, invoice_id, bd_user_id, base_amount, currency, rate_percent, commission_amount, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending')
                    """,
                    (lead["id"], proposal_id, invoice_id, lead["owner_id"], prop["total_amount"], currency, rule["rate_percent"], comm_amt),
                )

        cur.execute("UPDATE proposals SET status = 'converted' WHERE id = %s", (proposal_id,))
        cur.execute(
            "UPDATE leads SET stage = 'won', converted_client_id = %s, updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s",
            (client_id, lead["id"]),
        )
        from app.crm_journey import create_client_onboarding_checklist, recompute_lead_score, record_touchpoint

        cur.execute(
            "UPDATE email_sequence_enrollments SET status = 'completed' WHERE lead_id = %s AND status = 'active'",
            (lead["id"],),
        )
        record_touchpoint(
            lead["id"],
            client_id,
            "converted_client",
            f"Won & Converted to Client #{client_id} ({ctr_code})",
            f"Project #{project_id} & Deposit Invoice {inv_num} ({currency} {deposit_amount}) created.",
            {"contract_id": contract_id, "project_id": project_id, "invoice_id": invoice_id},
            actor_id=g.current_user["id"],
            cur=cur,
        )
        create_client_onboarding_checklist(cur, client_id, contract_id, lead_id=lead["id"], actor_id=g.current_user["id"])
        recompute_lead_score(lead["id"], cur=cur)

    log_audit(
        "proposal_converted",
        "proposal",
        proposal_id,
        new_data={"client_id": client_id, "contract_id": contract_id, "project_id": project_id, "invoice_id": invoice_id},
    )
    push_notification(
        title=f"Deal Converted: {prop['title']}",
        body=f"Contract {ctr_code} & Deposit Invoice {inv_num} created.",
        link="/clients",
        severity="success",
        role_code="accounts",
    )
    return jsonify(
        {
            "ok": True,
            "client_id": client_id,
            "contract_id": contract_id,
            "project_id": project_id,
            "invoice_id": invoice_id,
            "invoice_number": inv_num,
        }
    ), 201


@crm_bp.route("/api/v1/webhooks/framer", methods=["POST"])
def webhook_framer_lead():
    """Optional Framer website form intake with HMAC signature & idempotency deduplication."""
    raw = request.get_data()
    sig = request.headers.get("X-Framer-Signature")
    if not FramerWebhookAdapter.verify_signature(raw, sig):
        return jsonify({"error": "Invalid Framer webhook signature"}), 401

    data = request.get_json(silent=True) or {}
    sub_id = (data.get("submission_id") or "").strip()
    if not sub_id:
        return jsonify({"error": "submission_id required"}), 400
    idem = f"framer:{sub_id}"

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, estimated_budget, currency, stage, idempotency_key)
            VALUES (%s, %s, %s, %s, 'Framer Website Form', %s, %s, %s, 'new', %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (
                (data.get("name") or "Framer Lead").strip(),
                (data.get("brand") or "").strip(),
                (data.get("email") or "").strip(),
                (data.get("channel_url") or "").strip(),
                (data.get("service_interest") or "").strip(),
                d2(data.get("budget", 0)),
                data.get("currency", "USD"),
                idem,
            ),
        )
        row = cur.fetchone()
    return jsonify({"ok": True, "created": bool(row), "lead_id": row["id"] if row else None})


# ---------------------------------------------------------------------------
# Email Marketing Campaigns, Drip Sequences, Lead Scoring & Client Journey
# ---------------------------------------------------------------------------

@crm_bp.route("/crm/api/leads/import", methods=["POST"])
@require_module("crm", "create")
def api_import_leads():
    """Bulk JSON/CSV lead import with idempotency, lead scoring, and optional sequence enrollment."""
    import csv
    import io

    data = request.get_json(silent=True) or {}
    rows_in = data.get("leads")
    if not rows_in and data.get("csv_text"):
        reader = csv.DictReader(io.StringIO(str(data["csv_text"])))
        rows_in = list(reader)
    if not isinstance(rows_in, list) or not rows_in:
        return jsonify({"error": "Provide a non-empty 'leads' array or 'csv_text'"}), 400
    if len(rows_in) > 500:
        return jsonify({"error": "Maximum 500 leads per import batch"}), 400

    seq_id = int(data["sequence_id"]) if data.get("sequence_id") else None
    created_ids: list[int] = []
    skipped = 0
    from app.crm_journey import recompute_lead_score, record_touchpoint

    with db_cursor(commit=True) as cur:
        for raw_r in rows_in:
            lname = (raw_r.get("lead_name") or raw_r.get("name") or "").strip()
            email = (raw_r.get("contact_email") or raw_r.get("email") or "").strip().lower()
            if not lname:
                skipped += 1
                continue
            idem = f"import:{email or lname.lower()}"
            cur.execute(
                """
                INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, utm_source, utm_campaign, service_interest, estimated_budget, currency, stage, owner_id, idempotency_key)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'new', %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                (
                    lname,
                    (raw_r.get("brand_name") or raw_r.get("brand") or "").strip(),
                    email,
                    (raw_r.get("creator_channel_url") or raw_r.get("channel_url") or "").strip(),
                    (raw_r.get("source") or "Import").strip(),
                    (raw_r.get("utm_source") or "").strip(),
                    (raw_r.get("utm_campaign") or "").strip(),
                    (raw_r.get("service_interest") or "").strip(),
                    d2(raw_r.get("estimated_budget") or raw_r.get("budget") or 0),
                    (raw_r.get("currency") or "USD").strip().upper() if (raw_r.get("currency") or "USD").strip().upper() in ("USD", "EUR", "GBP", "BDT") else "USD",
                    g.current_user["id"],
                    idem,
                ),
            )
            ins = cur.fetchone()
            if not ins:
                skipped += 1
                continue
            lid = ins["id"]
            created_ids.append(lid)
            recompute_lead_score(lid, cur=cur)
            record_touchpoint(lid, None, "lead_created", "Imported into CRM Pipeline", f"Source: {raw_r.get('source') or 'Import'}", actor_id=g.current_user["id"], cur=cur)
            if seq_id and email:
                cur.execute(
                    """
                    INSERT INTO email_sequence_enrollments (sequence_id, lead_id, current_step, status, next_run_at)
                    VALUES (%s, %s, 0, 'active', NOW())
                    ON CONFLICT (sequence_id, lead_id) DO NOTHING
                    """,
                    (seq_id, lid),
                )
    log_audit("leads_imported", "lead", 0, new_data={"imported": len(created_ids), "skipped": skipped, "sequence_id": seq_id})
    return jsonify({"ok": True, "imported": len(created_ids), "skipped": skipped, "lead_ids": created_ids}), 201


@crm_bp.route("/crm/api/leads/<int:lead_id>/journey", methods=["GET"])
@require_module("crm", "view")
def api_lead_journey(lead_id: int):
    lead = query_one(
        "SELECT l.*, u.full_name AS owner_name FROM leads l LEFT JOIN users u ON u.id = l.owner_id WHERE l.id = %s",
        (lead_id,),
    )
    if not lead:
        return jsonify({"error": "Lead not found"}), 404
    if lead.get("converted_client_id"):
        touchpoints = query_all(
            """
            SELECT lt.*, u.full_name AS actor_name
            FROM lead_touchpoints lt
            LEFT JOIN users u ON u.id = lt.actor_id
            WHERE lt.lead_id = %s OR lt.client_id = %s
            ORDER BY lt.created_at DESC, lt.id DESC
            LIMIT 80
            """,
            (lead_id, int(lead["converted_client_id"])),
        )
    else:
        touchpoints = query_all(
            """
            SELECT lt.*, u.full_name AS actor_name
            FROM lead_touchpoints lt
            LEFT JOIN users u ON u.id = lt.actor_id
            WHERE lt.lead_id = %s
            ORDER BY lt.created_at DESC, lt.id DESC
            LIMIT 80
            """,
            (lead_id,),
        )
    emails = query_all(
        "SELECT id, subject, provider, status, sent_at, opened_at, clicked_at, replied_at FROM email_deliveries WHERE lead_id = %s ORDER BY id DESC LIMIT 30",
        (lead_id,),
    )
    proposals = query_all("SELECT id, title, total_amount, currency, status, created_at FROM proposals WHERE lead_id = %s ORDER BY id DESC", (lead_id,))
    onboarding = (
        query_all("SELECT * FROM client_onboarding_checklists WHERE client_id = %s ORDER BY sort_order ASC", (lead["converted_client_id"],))
        if lead.get("converted_client_id")
        else []
    )
    return jsonify({
        "ok": True,
        "lead": lead,
        "touchpoints": touchpoints,
        "emails": emails,
        "proposals": proposals,
        "onboarding": onboarding,
    })


@crm_bp.route("/crm/api/leads/<int:lead_id>/touchpoints", methods=["POST"])
@require_module("crm", "create")
def api_add_lead_touchpoint(lead_id: int):
    lead = query_one("SELECT id, brand_name, lead_name, converted_client_id FROM leads WHERE id = %s", (lead_id,))
    if not lead:
        return jsonify({"error": "Lead not found"}), 404
    data = request.get_json(silent=True) or {}
    ttype = (data.get("touch_type") or "note").strip()[:40]
    title = (data.get("title") or "").strip()
    detail = (data.get("detail") or "").strip()
    if not title:
        return jsonify({"error": "Touchpoint title is required"}), 400
    from app.crm_journey import recompute_lead_score, record_touchpoint

    tid = record_touchpoint(lead_id, lead.get("converted_client_id"), ttype, title, detail, actor_id=g.current_user["id"])
    if data.get("schedule_calendar_at"):
        with db_cursor(commit=True) as cur:
            from app.blueprints.calendar_mod import _parse_dt
            from app.utils import utc_now

            st = _parse_dt(data["schedule_calendar_at"], utc_now() + timedelta(days=1))
            cur.execute(
                """
                INSERT INTO calendar_events (title, category, start_at, end_at, linked_entity_type, linked_entity_id, color, notes, created_by)
                VALUES (%s, 'discovery_call', %s, %s, 'lead', %s, '#a78bfa', %s, %s)
                """,
                (f"{title} — {lead.get('brand_name') or lead['lead_name']}", st, st + timedelta(minutes=45), lead_id, detail, g.current_user["id"]),
            )
    scored = recompute_lead_score(lead_id)
    return jsonify({"ok": True, "touchpoint_id": tid, "score": scored}), 201


@crm_bp.route("/crm/api/campaigns", methods=["GET", "POST"])
@require_module("crm", "view")
def api_email_campaigns():
    if request.method == "GET":
        rows = query_all("SELECT * FROM email_campaigns ORDER BY id DESC LIMIT 50")
        return jsonify({"ok": True, "campaigns": rows})
    from app.rbac import has_permission

    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    subject = (data.get("subject") or "").strip()
    body_text = (data.get("body_text") or "").strip()
    if not name or not subject or not body_text:
        return jsonify({"error": "name, subject, and body_text are required"}), 400
    seg = (data.get("target_segment") or "all_leads").strip()
    prov = (data.get("email_provider") or "resend").strip().lower()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_campaigns (name, subject, preview_text, body_text, target_segment, email_provider, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name[:160], subject[:200], (data.get("preview_text") or "").strip()[:200], body_text, seg, prov, g.current_user["id"]),
        )
        camp = cur.fetchone()
    log_audit("crm_campaign_created", "email_campaign", camp["id"], new_data={"name": name, "segment": seg})
    return jsonify({"ok": True, "campaign": camp}), 201


@crm_bp.route("/crm/api/campaigns/<int:campaign_id>/send", methods=["POST"])
@require_module("crm", "edit")
def api_send_email_campaign(campaign_id: int):
    from app.crm_journey import dispatch_email_campaign

    data = request.get_json(silent=True) or {}
    dry_run = data.get("dry_run") if "dry_run" in data else None
    res = dispatch_email_campaign(campaign_id, actor_id=g.current_user["id"], dry_run=dry_run)
    if not res.get("ok"):
        return jsonify(res), 400
    log_audit("crm_campaign_dispatched", "email_campaign", campaign_id, new_data=res)
    return jsonify(res)


@crm_bp.route("/crm/api/sequences", methods=["GET", "POST"])
@require_module("crm", "view")
def api_email_sequences():
    if request.method == "GET":
        seqs = query_all("SELECT * FROM email_sequences ORDER BY id DESC")
        for s in seqs:
            s["steps"] = query_all("SELECT * FROM email_sequence_steps WHERE sequence_id = %s ORDER BY step_order ASC", (s["id"],))
        return jsonify({"ok": True, "sequences": seqs})
    from app.rbac import has_permission

    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    steps = data.get("steps") or []
    if not name or not isinstance(steps, list) or not steps:
        return jsonify({"error": "Sequence name and at least one step required"}), 400
    ttype = (data.get("trigger_type") or "manual").strip()
    if ttype not in ("manual", "lead_created", "proposal_sent", "client_onboarded"):
        ttype = "manual"
    prov = (data.get("email_provider") or "resend").strip().lower()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_sequences (name, description, trigger_type, email_provider, created_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name[:160], (data.get("description") or "").strip()[:300], ttype, prov, g.current_user["id"]),
        )
        seq = cur.fetchone()
        for idx, st in enumerate(steps, start=1):
            cur.execute(
                """
                INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (seq["id"], idx, max(0, int(st.get("delay_days") or 0)), str(st.get("subject") or f"Step {idx}")[:200], str(st.get("body_text") or "")),
            )
    log_audit("crm_sequence_created", "email_sequence", seq["id"], new_data={"name": name, "steps": len(steps)})
    return jsonify({"ok": True, "sequence": seq}), 201


@crm_bp.route("/crm/api/sequences/<int:sequence_id>/enroll", methods=["POST"])
@require_module("crm", "edit")
def api_enroll_sequence(sequence_id: int):
    data = request.get_json(silent=True) or {}
    lead_ids = data.get("lead_ids") or ([data.get("lead_id")] if data.get("lead_id") else [])
    clean_ids = [int(x) for x in lead_ids if str(x).isdigit()]
    if not clean_ids:
        return jsonify({"error": "lead_id or lead_ids required"}), 400
    seq = query_one("SELECT id FROM email_sequences WHERE id = %s", (sequence_id,))
    if not seq:
        return jsonify({"error": "Sequence not found"}), 404
    enrolled = 0
    with db_cursor(commit=True) as cur:
        for lid in clean_ids:
            cur.execute(
                """
                INSERT INTO email_sequence_enrollments (sequence_id, lead_id, current_step, status, next_run_at)
                SELECT %s, id, 0, 'active', NOW()
                FROM leads WHERE id = %s AND email_opt_out = FALSE AND contact_email LIKE '%@%'
                ON CONFLICT (sequence_id, lead_id) DO NOTHING
                RETURNING id
                """,
                (sequence_id, lid),
            )
            if cur.fetchone():
                enrolled += 1
    return jsonify({"ok": True, "enrolled": enrolled})


@crm_bp.route("/crm/api/sequences/process", methods=["POST"])
@require_module("crm", "edit")
def api_process_sequences_now():
    from app.crm_journey import process_due_email_sequences

    res = process_due_email_sequences(actor_id=g.current_user["id"])
    return jsonify({"ok": True, **res})


@crm_bp.route("/crm/api/onboarding/<int:item_id>/toggle", methods=["POST"])
@require_module("crm", "edit")
def api_toggle_onboarding_step(item_id: int):
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE client_onboarding_checklists
            SET is_done = NOT is_done,
                completed_by = CASE WHEN NOT is_done THEN %s ELSE NULL END,
                completed_at = CASE WHEN NOT is_done THEN NOW() ELSE NULL END
            WHERE id = %s
            RETURNING *
            """,
            (g.current_user["id"], item_id),
        )
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "Onboarding step not found"}), 404
    from app.crm_journey import record_touchpoint

    record_touchpoint(
        None,
        row["client_id"],
        "onboarding_step",
        f"Onboarding {'Completed' if row['is_done'] else 'Reopened'}: {row['title']}",
        actor_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "step": row})


@crm_bp.route("/crm/email/track/<event_kind>/<token>")
def public_track_email_event(event_kind: str, token: str):
    """Record email open/click engagement and boost lead score."""
    deliv = query_one("SELECT * FROM email_deliveries WHERE tracking_token = %s", (token,))
    if not deliv:
        return jsonify({"ok": False}), 404
    kind = event_kind.strip().lower()
    if kind not in ("open", "click"):
        return jsonify({"ok": False}), 400
    with db_cursor(commit=True) as cur:
        if kind == "open":
            cur.execute(
                "UPDATE email_deliveries SET status = 'opened', opened_at = COALESCE(opened_at, NOW()) WHERE id = %s",
                (deliv["id"],),
            )
            if deliv.get("campaign_id"):
                cur.execute("UPDATE email_campaigns SET open_count = open_count + 1 WHERE id = %s", (deliv["campaign_id"],))
            new_status = "opened"
        else:
            cur.execute(
                "UPDATE email_deliveries SET status = 'clicked', clicked_at = COALESCE(clicked_at, NOW()) WHERE id = %s",
                (deliv["id"],),
            )
            if deliv.get("campaign_id"):
                cur.execute("UPDATE email_campaigns SET click_count = click_count + 1 WHERE id = %s", (deliv["campaign_id"],))
            new_status = "clicked"
    if deliv.get("lead_id"):
        from app.crm_journey import recompute_lead_score, record_touchpoint

        record_touchpoint(deliv["lead_id"], deliv.get("client_id"), f"email_{new_status}", f"Email {new_status}: {deliv['subject'][:100]}")
        recompute_lead_score(deliv["lead_id"])
    return jsonify({"ok": True, "recorded": new_status})


@crm_bp.route("/crm/email/unsubscribe/<token>", methods=["GET", "POST"])
def public_email_unsubscribe(token: str):
    """One-click opt-out endpoint setting leads.email_opt_out = TRUE."""
    deliv = query_one("SELECT * FROM email_deliveries WHERE tracking_token = %s", (token,))
    if not deliv:
        return "Invalid unsubscribe link.", 404
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE email_deliveries SET status = 'unsubscribed' WHERE id = %s", (deliv["id"],))
        if deliv.get("campaign_id"):
            cur.execute("UPDATE email_campaigns SET unsub_count = unsub_count + 1 WHERE id = %s", (deliv["campaign_id"],))
        if deliv.get("lead_id"):
            cur.execute("UPDATE leads SET email_opt_out = TRUE WHERE id = %s", (deliv["lead_id"],))
            cur.execute("UPDATE email_sequence_enrollments SET status = 'unsubscribed' WHERE lead_id = %s AND status = 'active'", (deliv["lead_id"],))
    return "You have been unsubscribed from StoryZenic email communications.", 200
