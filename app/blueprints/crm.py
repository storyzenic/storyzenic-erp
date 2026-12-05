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
    return render_template(
        "crm.html",
        leads=leads,
        proposals=proposals,
        packages=packages,
        commissions=commissions,
        bd_users=bd_users,
        sources_summary=sources_summary,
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
                 source, service_interest, estimated_budget, currency, stage, owner_id,
                 next_action, next_action_due, idempotency_key, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
