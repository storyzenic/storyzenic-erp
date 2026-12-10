"""CRM & Pipeline blueprint: Leads, Framer webhook, Proposals, 1-click Conversion & BD Commissions."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import logging
import re as _re
import uuid

from flask import Blueprint, Response, g, jsonify, redirect, render_template, request
from markupsafe import escape
from psycopg.types.json import Jsonb

from app.adapters import FramerWebhookAdapter, get_connection_raw
from app.audit import log_audit, push_notification
from app.auth import require_recent_auth
from app.crm_journey import CAMPAIGN_SEGMENTS, lead_in_scope, lead_visibility_clause, suppress_email, unsubscribe_token_hash
from app.db import db_cursor, query_all, query_one
from app.edit_framework import EditError, EntitySpec, FieldSpec, jsonable, patch_entity, v_bool, v_choice, v_text
from app.quick_wins import require_quick_wins
from app.rate_limit import hit as rate_hit
from app.rbac import has_permission, require_login, require_module
from app.safe_input import (
    ValidationError,
    ascii_digits,
    bounded_decimal,
    bounded_int,
    clean_email,
    clean_text,
    json_body,
    register_input_error_handlers,
    safe_http_url,
)
from app.site_urls import validate_site_urls_for_production
from app.utils import d2, get_json_object, today_dhaka

logger = logging.getLogger("storyzenic.crm")

crm_bp = Blueprint("crm", __name__)
register_input_error_handlers(crm_bp)


@crm_bp.record_once
def _validate_urls_on_boot(state) -> None:
    if not state.app.config.get("TESTING"):
        validate_site_urls_for_production()


LEAD_STAGES = ["new", "discovery", "proposal", "negotiation", "deposit_paid", "won", "lost"]
LEAD_CURRENCIES = ("USD", "EUR", "GBP", "BDT")
RESERVED_IDEMPOTENCY_PREFIXES = ("framer:", "import:", "websub:")
MANUAL_STAGE_TRANSITIONS: dict[str, set[str]] = {
    "new": {"discovery", "proposal", "negotiation", "lost"},
    "discovery": {"new", "proposal", "negotiation", "lost"},
    "proposal": {"discovery", "negotiation", "lost"},
    "negotiation": {"discovery", "proposal", "lost"},
    "deposit_paid": set(),
    "won": set(),
    "lost": {"new"},
}
EMAIL_PROVIDERS = ("resend", "brevo", "gmail", "zoho", "zoho_mail", "custom_email")
CAMPAIGNS_PER_USER_PER_DAY = 20
LEAD_LIST_LIMIT = 500
_TRANSPARENT_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)


def _is_pipeline_admin(user: dict | None) -> bool:
    from app.rbac import is_pipeline_admin_user

    return is_pipeline_admin_user(user)


def client_idempotency_key(user_id: int, raw: object) -> str | None:
    """Scope caller-supplied idempotency keys per user and reserve system prefixes (D-31)."""
    key = clean_text(raw, 120, keep_newlines=False)
    if not key:
        return None
    if key.lower().startswith(RESERVED_IDEMPOTENCY_PREFIXES):
        raise ValidationError("idempotency_key uses a reserved prefix")
    return f"u{int(user_id)}:{key}"


def _client_scope(user: dict | None, client_alias: str) -> tuple[str, tuple]:
    """Clients visible to a CRM user: pipeline admins / clients.view / production approvers see all; sales-only see own leads."""
    if _is_pipeline_admin(user) or has_permission(user, "clients", "approve") or has_permission(user, "production", "approve"):
        return "TRUE", ()
    return (
        f"EXISTS (SELECT 1 FROM leads lsc WHERE lsc.converted_client_id = {client_alias}.id AND lsc.owner_id = %s)",  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        (int((user or {}).get("id") or 0),),
    )


def _lead_scope(alias: str = "l") -> tuple[str, tuple]:
    return lead_visibility_clause(g.current_user, alias)


@crm_bp.route("/crm")
@require_module("crm", "view")
def crm_home():
    user = g.current_user
    lead_where, lead_params = _lead_scope("l")
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    offset = (page - 1) * LEAD_LIST_LIMIT
    leads = query_all(
        f"""
        SELECT l.*, u.full_name AS owner_name
        FROM leads l
        LEFT JOIN users u ON u.id = l.owner_id
        WHERE {lead_where}
        ORDER BY l.updated_at DESC, l.id DESC
        LIMIT %s OFFSET %s
        """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        (*lead_params, LEAD_LIST_LIMIT, offset),
    )
    proposals = query_all(
        f"""
        SELECT p.*, l.lead_name, l.brand_name,
               er.status AS esign_status
        FROM proposals p
        JOIN leads l ON l.id = p.lead_id
        LEFT JOIN LATERAL (
            SELECT status FROM esign_requests
            WHERE entity_type = 'proposal' AND entity_id = p.id
            ORDER BY id DESC LIMIT 1
        ) er ON TRUE
        WHERE {lead_where}
        ORDER BY p.created_at DESC
        LIMIT 200
        """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        lead_params,
    )
    packages = query_all("SELECT * FROM packages WHERE is_active = TRUE ORDER BY id")
    comm_scope, comm_params = ("TRUE", ()) if _is_pipeline_admin(user) else ("c.bd_user_id = %s", (user["id"],))
    commissions = query_all(
        f"""
        SELECT c.*, u.full_name AS bd_name, l.lead_name, l.brand_name
        FROM commissions c
        JOIN users u ON u.id = c.bd_user_id
        LEFT JOIN leads l ON l.id = c.lead_id
        WHERE {comm_scope}
        ORDER BY c.created_at DESC
        LIMIT 200
        """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        comm_params,
    )
    bd_users = query_all(
        """
        SELECT u.id, u.full_name, COALESCE(r.code, d.code) AS role_code
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.status = 'active' AND (d.code IN ('bd', 'owner') OR r.code IN ('business_development', 'super_admin'))
        ORDER BY u.full_name
        """
    )
    sources_summary = query_all(
        f"""
        SELECT l.source, COUNT(*) AS total, COUNT(*) FILTER (WHERE l.stage = 'won') AS won,
               COALESCE(SUM(l.estimated_budget), 0) AS pipeline_val
        FROM leads l WHERE {lead_where} GROUP BY l.source ORDER BY total DESC LIMIT 50
        """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        lead_params,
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
        LIMIT 100
        """
    )
    client_where, client_params = _client_scope(user, "c")
    onboarding_rows = query_all(
        f"""
        SELECT coc.*, c.company_name, c.status AS client_status
        FROM client_onboarding_checklists coc
        JOIN clients c ON c.id = coc.client_id
        WHERE {client_where}
        ORDER BY coc.client_id DESC, coc.sort_order ASC
        LIMIT 500
        """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
        client_params,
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
        can_create=has_permission(user, "crm", "create"),
        can_edit=has_permission(user, "crm", "edit"),
        can_approve=has_permission(user, "crm", "approve"),
        can_export=has_permission(user, "crm", "export"),
        can_toggle_onboarding=has_permission(user, "crm", "edit") or has_permission(user, "clients", "edit"),
        show_commissions=_is_pipeline_admin(user) or has_permission(user, "crm", "create"),
    )


def _active_assignee(owner_id: int) -> dict | None:
    return query_one(
        """
        SELECT u.id FROM users u JOIN designations d ON d.id = u.designation_id
        WHERE u.id = %s AND u.status = 'active' AND d.code IN ('bd', 'owner')
        """,
        (owner_id,),
    )


@crm_bp.route("/crm/api/leads/bulk-assign", methods=["POST"])
@require_module("crm", "edit")
def api_bulk_assign_leads():
    data = json_body()
    raw_ids = data.get("lead_ids") if isinstance(data.get("lead_ids"), list) else []
    lead_ids = [int(x) for x in raw_ids[:500] if ascii_digits(x)]
    owner_id = bounded_int(data.get("owner_id"), 1, 2**31 - 1, default=0)
    if not lead_ids or not owner_id:
        return jsonify({"error": "lead_ids and owner_id are required"}), 400
    if not _active_assignee(owner_id):
        return jsonify({"error": "owner_id must be an active BD or owner user"}), 400
    lead_where, lead_params = _lead_scope("leads")
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"UPDATE leads SET owner_id = %s, updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = ANY(%s) AND {lead_where}",  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
            (owner_id, lead_ids, *lead_params),
        )
        updated_cnt = cur.rowcount
        log_audit("leads_bulk_assigned", "lead", 0, new_data={"lead_ids": lead_ids, "owner_id": owner_id, "updated": updated_cnt}, cur=cur)
    return jsonify({"ok": True, "updated": updated_cnt})


def _clean_lead_input(src: dict, strict: bool) -> dict:
    """Validate/normalise lead fields; strict=True raises ValidationError, otherwise bad values are blanked."""
    email = clean_email(src.get("contact_email") if "contact_email" in src else src.get("email"))
    if email is None:
        if strict:
            raise ValidationError("contact_email must be a single valid e-mail address")
        email = ""
    raw_url = src.get("creator_channel_url") if "creator_channel_url" in src else src.get("channel_url")
    url = safe_http_url(raw_url) if raw_url not in (None, "") else ""
    if raw_url not in (None, "") and not url and strict:
        raise ValidationError("creator_channel_url must be a valid http(s) URL")
    currency = str(src.get("currency") or "USD").strip().upper()
    if currency not in LEAD_CURRENCIES:
        if strict:
            raise ValidationError("currency must be one of USD, EUR, GBP, BDT")
        currency = "USD"
    try:
        budget = bounded_decimal(src.get("estimated_budget", src.get("budget", 0)), Decimal("0"), Decimal("1000000000"), Decimal("0.00"))
    except ValidationError:
        if strict:
            raise
        budget = Decimal("0.00")
    return {
        "lead_name": clean_text(src.get("lead_name") or src.get("name"), 200, keep_newlines=False),
        "brand_name": clean_text(src.get("brand_name") if "brand_name" in src else src.get("brand"), 200, keep_newlines=False),
        "contact_email": email,
        "contact_phone": clean_text(src.get("contact_phone"), 40, keep_newlines=False),
        "creator_channel_url": url,
        "source": clean_text(src.get("source"), 100, keep_newlines=False),
        "utm_source": clean_text(src.get("utm_source"), 100, keep_newlines=False),
        "utm_campaign": clean_text(src.get("utm_campaign"), 100, keep_newlines=False),
        "service_interest": clean_text(src.get("service_interest"), 200, keep_newlines=False),
        "estimated_budget": budget,
        "currency": currency,
    }


@crm_bp.route("/crm/api/leads", methods=["POST"])
@require_module("crm", "create")
def api_create_lead():
    data = json_body()
    f = _clean_lead_input(data, strict=True)
    lead_name = f["lead_name"]
    if not lead_name:
        return jsonify({"error": "lead_name is required"}), 400
    stage = data.get("stage", "new")
    if stage not in LEAD_STAGES:
        return jsonify({"error": "Invalid stage"}), 400
    if stage in ("won", "deposit_paid"):
        return jsonify({"error": "Leads become won/deposit_paid only through proposal conversion and payment"}), 409
    idem = client_idempotency_key(g.current_user["id"], data.get("idempotency_key"))

    owner_id = g.current_user["id"]
    if data.get("owner_id") not in (None, ""):
        requested_owner = bounded_int(data.get("owner_id"), 1, 2**31 - 1)
        if requested_owner != owner_id:
            if not _is_pipeline_admin(g.current_user):
                return jsonify({"error": "Only owner/accounts may assign a lead to another user"}), 403
            if not _active_assignee(requested_owner):
                return jsonify({"error": "owner_id must be an active BD or owner user"}), 400
            owner_id = requested_owner
    due_raw = clean_text(data.get("next_action_due"), 10, keep_newlines=False)
    next_due = None
    if due_raw:
        try:
            next_due = date.fromisoformat(due_raw)
        except ValueError:
            return jsonify({"error": "next_action_due must be YYYY-MM-DD"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads
                (lead_name, brand_name, contact_email, contact_phone, creator_channel_url,
                 source, utm_source, utm_campaign, service_interest, estimated_budget, currency, stage, owner_id,
                 next_action, next_action_due, idempotency_key, notes, email_unverified)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            (
                lead_name,
                f["brand_name"],
                f["contact_email"],
                f["contact_phone"],
                f["creator_channel_url"],
                f["source"] or "manual",
                f["utm_source"],
                f["utm_campaign"],
                f["service_interest"],
                f["estimated_budget"],
                f["currency"],
                stage,
                owner_id,
                clean_text(data.get("next_action"), 300, keep_newlines=False),
                next_due,
                idem,
                clean_text(data.get("notes"), 2000),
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


@crm_bp.route("/crm/api/leads/<int:lead_id>", methods=["GET", "POST", "PATCH", "PUT"])
@require_module("crm", "view")
def api_lead_detail_or_update(lead_id: int):
    lead = query_one("SELECT * FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    if request.method == "GET":
        return jsonify({"ok": True, "lead": lead})
    if not has_permission(g.current_user, "crm", "edit"):
        return jsonify({"error": "Forbidden: missing crm.edit permission"}), 403

    data = json_body()
    lead_name = clean_text(data["lead_name"], 200, keep_newlines=False) if "lead_name" in data else lead["lead_name"]
    if not lead_name:
        return jsonify({"error": "lead_name is required"}), 400
    brand_name = clean_text(data["brand_name"], 200, keep_newlines=False) if "brand_name" in data else (lead.get("brand_name") or "")

    if "contact_email" in data:
        raw_em = clean_text(data.get("contact_email"), 254, keep_newlines=False)
        if raw_em:
            email = clean_email(raw_em)
            if email is None:
                raise ValidationError("contact_email must be a single valid e-mail address")
        else:
            email = ""
    else:
        email = lead.get("contact_email") or ""

    if "creator_channel_url" in data:
        raw_url = data.get("creator_channel_url")
        url = safe_http_url(raw_url) if raw_url not in (None, "") else ""
        if raw_url not in (None, "") and not url:
            raise ValidationError("creator_channel_url must be a valid http(s) URL")
    else:
        url = lead.get("creator_channel_url") or ""

    currency = str(data.get("currency") or lead.get("currency") or "USD").strip().upper()
    if currency not in LEAD_CURRENCIES:
        return jsonify({"error": "currency must be one of USD, EUR, GBP, BDT"}), 400

    budget = (
        bounded_decimal(data.get("estimated_budget"), Decimal("0"), Decimal("1000000000"), Decimal("0.00"))
        if "estimated_budget" in data
        else d2(lead.get("estimated_budget") or 0)
    )
    owner_id = lead.get("owner_id")
    if "owner_id" in data and data.get("owner_id") not in (None, ""):
        requested_owner = bounded_int(data.get("owner_id"), 1, 2**31 - 1)
        if requested_owner != owner_id:
            if not _is_pipeline_admin(g.current_user):
                return jsonify({"error": "Only owner/accounts may assign a lead to another user"}), 403
            if not _active_assignee(requested_owner):
                return jsonify({"error": "owner_id must be an active BD or owner user"}), 400
            owner_id = requested_owner

    next_due = lead.get("next_action_due")
    if "next_action_due" in data:
        due_raw = clean_text(data.get("next_action_due"), 10, keep_newlines=False)
        if due_raw:
            try:
                next_due = date.fromisoformat(due_raw)
            except ValueError:
                return jsonify({"error": "next_action_due must be YYYY-MM-DD"}), 400
        else:
            next_due = None

    email_opt_out = bool(data.get("email_opt_out")) if "email_opt_out" in data else bool(lead.get("email_opt_out"))
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE leads
            SET lead_name = %s,
                brand_name = %s,
                contact_email = %s,
                contact_phone = %s,
                creator_channel_url = %s,
                source = %s,
                service_interest = %s,
                estimated_budget = %s,
                currency = %s,
                owner_id = %s,
                next_action = %s,
                next_action_due = %s,
                notes = %s,
                email_opt_out = %s,
                updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s
            RETURNING *
            """,
            (
                lead_name,
                brand_name,
                email,
                clean_text(data.get("contact_phone"), 40, keep_newlines=False) if "contact_phone" in data else (lead.get("contact_phone") or ""),
                url,
                clean_text(data.get("source"), 100, keep_newlines=False) if "source" in data else (lead.get("source") or "manual"),
                clean_text(data.get("service_interest"), 200, keep_newlines=False) if "service_interest" in data else (lead.get("service_interest") or ""),
                budget,
                currency,
                owner_id,
                clean_text(data.get("next_action"), 300, keep_newlines=False) if "next_action" in data else (lead.get("next_action") or ""),
                next_due,
                clean_text(data.get("notes"), 2000) if "notes" in data else (lead.get("notes") or ""),
                email_opt_out,
                lead_id,
            ),
        )
        updated = cur.fetchone()
        if email_opt_out and email:
            suppress_email(cur, email, reason="manual_opt_out", source="lead_edit")
        from app.crm_journey import recompute_lead_score

        scored = recompute_lead_score(lead_id, cur=cur)
        if scored:
            updated["lead_score"] = scored["lead_score"]
            updated["temperature"] = scored["temperature"]
            updated["journey_stage"] = scored["journey_stage"]
        log_audit("lead_updated", "lead", lead_id, old_data={"lead_name": lead["lead_name"], "budget": str(lead.get("estimated_budget") or 0)}, new_data={"lead_name": lead_name, "budget": str(budget)}, cur=cur)
    return jsonify({"ok": True, "lead": updated})


@crm_bp.route("/crm/api/leads/<int:lead_id>/stage", methods=["POST"])
@require_module("crm", "edit")
def api_update_lead_stage(lead_id: int):
    data = json_body()
    stage = data.get("stage")
    if stage not in LEAD_STAGES:
        return jsonify({"error": "Invalid stage"}), 400
    lost_reason = clean_text(data.get("lost_reason"), 500, keep_newlines=False)
    if stage == "lost" and not lost_reason:
        return jsonify({"error": "lost_reason is required when marking a lead lost"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, stage, owner_id, converted_client_id FROM leads WHERE id = %s FOR UPDATE", (lead_id,))
        old = cur.fetchone()
        if not old or not lead_in_scope(g.current_user, old):
            return jsonify({"error": "Lead not found"}), 404
        if old["stage"] != stage:
            if old["converted_client_id"] or old["stage"] in ("won", "deposit_paid"):
                return jsonify({"error": "Converted leads are managed through the client/contract, not the pipeline stage"}), 409
            allowed = set(MANUAL_STAGE_TRANSITIONS.get(old["stage"], set()))
            if stage in ("deposit_paid",) and _is_pipeline_admin(g.current_user):
                accepted = None
                cur.execute("SELECT 1 AS ok FROM proposals WHERE lead_id = %s AND status = 'accepted' LIMIT 1", (lead_id,))
                accepted = cur.fetchone()
                if accepted:
                    allowed.add("deposit_paid")
            if old["stage"] == "lost" and not _is_pipeline_admin(g.current_user):
                allowed = set()
            if stage not in allowed:
                return jsonify({"error": f"Stage change {old['stage']} -> {stage} is not allowed manually (won/deposit_paid come from conversion/payment)"}), 409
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
        if stage in ("lost",):
            cur.execute("UPDATE email_sequence_enrollments SET status = 'completed' WHERE lead_id = %s AND status = 'active'", (lead_id,))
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
    log_audit("lead_stage_changed", "lead", lead_id, old_data={"stage": old["stage"]}, new_data={"stage": stage, "lost_reason": lost_reason})
    return jsonify({"ok": True, "lead": updated})


MAX_PROPOSAL_LINE_ITEMS = 50
MAX_LINE_QTY = Decimal("10000")
MAX_LINE_PRICE = Decimal("100000000")


def _validated_line_items(raw_items: object) -> tuple[list[dict], Decimal]:
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > MAX_PROPOSAL_LINE_ITEMS:
        raise ValidationError(f"line_items must be a list of 1..{MAX_PROPOSAL_LINE_ITEMS} items")
    items: list[dict] = []
    subtotal = Decimal("0.00")
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValidationError("Each line item must be an object")
        qty = bounded_decimal(item.get("qty", 1), Decimal("0.01"), MAX_LINE_QTY)
        price = bounded_decimal(item.get("unit_price", 0), Decimal("0"), MAX_LINE_PRICE)
        items.append({"description": clean_text(item.get("description"), 300, keep_newlines=False), "qty": float(qty), "unit_price": float(price)})
        subtotal += d2(qty * price)
    return items, d2(subtotal)


@crm_bp.route("/crm/api/proposals", methods=["POST"])
@require_module("crm", "create")
def api_create_proposal():
    data = json_body()
    lead_id = bounded_int(data.get("lead_id"), 1, 2**31 - 1, default=0)
    lead = query_one("SELECT * FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404

    items_raw = data.get("line_items")
    if not items_raw and data.get("package_id"):
        pkg = query_one("SELECT * FROM packages WHERE id = %s", (bounded_int(data.get("package_id"), 1, 2**31 - 1),))
        if pkg:
            items_raw = [{"description": pkg["name"], "qty": 1, "unit_price": float(pkg["default_price"])}]
    if not items_raw:
        amt = bounded_decimal(data.get("total_amount") or lead["estimated_budget"] or 1000, Decimal("0"), MAX_LINE_PRICE)
        items_raw = [{"description": data.get("title") or "Video Production Package", "qty": 1, "unit_price": float(amt)}]
    items, subtotal = _validated_line_items(items_raw)
    discount = bounded_decimal(data.get("discount", 0), Decimal("0"), subtotal if subtotal > 0 else Decimal("0"), Decimal("0.00"))
    total = max(Decimal("0.00"), d2(subtotal - discount))
    from app.blueprints.clients import MAX_CONTRACT_MONEY

    if total > MAX_CONTRACT_MONEY:
        return jsonify({"error": "Proposal total exceeds the contract fee cap"}), 422
    currency = str(data.get("currency") or lead["currency"] or "USD").strip().upper()
    if currency not in LEAD_CURRENCIES:
        return jsonify({"error": "currency must be one of USD, EUR, GBP, BDT"}), 400
    deposit_percent = bounded_decimal(data.get("deposit_percent", 50), Decimal("0.01"), Decimal("100"))
    billing_type = str(data.get("billing_type", "retainer"))
    if billing_type not in ("retainer", "package"):
        return jsonify({"error": "billing_type must be retainer or package"}), 400
    monthly_deliverables = bounded_int(data.get("monthly_deliverables", 4), 0, 1000)
    included_revisions = bounded_int(data.get("included_revisions", 2), 0, 50)
    extra_fee = bounded_decimal(data.get("extra_revision_fee", 150), Decimal("0"), MAX_CONTRACT_MONEY)
    sla_hours = bounded_int(data.get("sla_turnaround_hours", 48), 1, 24 * 60)
    title = clean_text(data.get("title"), 200, keep_newlines=False) or f"{lead['brand_name'] or lead['lead_name']} Production Proposal"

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
                title,
                currency,
                subtotal,
                discount,
                total,
                billing_type,
                monthly_deliverables,
                included_revisions,
                extra_fee,
                sla_hours,
                deposit_percent,
                Jsonb(items),
                g.current_user["id"],
            ),
        )
        prop = cur.fetchone()
        cur.execute("UPDATE leads SET stage = 'proposal', updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s AND stage IN ('new', 'discovery')", (lead_id,))
        log_audit("proposal_created", "proposal", prop["id"], new_data={"lead_id": lead_id, "total": str(total), "deposit_percent": str(deposit_percent)}, cur=cur)
    return jsonify({"ok": True, "proposal": prop}), 201


@crm_bp.route("/crm/api/proposals/<int:proposal_id>/status", methods=["POST"])
@require_module("crm", "edit")
def api_update_proposal_status(proposal_id: int):
    data = json_body()
    new_status = clean_text(data.get("status"), 30, keep_newlines=False).lower()
    if new_status != "declined":
        return jsonify({"error": "Only status 'declined' can be set via this endpoint"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM proposals WHERE id = %s FOR UPDATE", (proposal_id,))
        prop = cur.fetchone()
        if not prop:
            return jsonify({"error": "Proposal not found"}), 404
        cur.execute("SELECT id, owner_id FROM leads WHERE id = %s", (prop["lead_id"],))
        lead = cur.fetchone()
        if not lead or not lead_in_scope(g.current_user, lead):
            return jsonify({"error": "Proposal not found"}), 404
        if prop["status"] == "converted":
            return jsonify({"error": "Converted proposals cannot be declined"}), 409
        if prop["status"] not in ("draft", "sent", "declined"):
            return jsonify({"error": f"Proposal in status '{prop['status']}' cannot be declined"}), 409
        cur.execute("UPDATE proposals SET status = 'declined' WHERE id = %s RETURNING *", (proposal_id,))
        updated = cur.fetchone()
        log_audit("proposal_status_changed", "proposal", proposal_id, old_data={"status": prop["status"]}, new_data={"status": "declined"}, cur=cur)
    return jsonify({"ok": True, "proposal": updated})


@crm_bp.route("/crm/api/proposals/<int:proposal_id>/convert", methods=["POST"])
@require_module("crm", "edit")
def api_convert_proposal(proposal_id: int):
    """1-click conversion: Proposal -> Client + Contract (v1) + Project + Deposit Invoice + BD Commission.

    Owner/accounts post the AR/Revenue journal immediately. Any other user (BD) may only convert a
    client-accepted proposal, and the deposit invoice stays a draft (no journal) until accounts issues it.
    """
    from app.blueprints.accounting import MissingFXRateError, post_balanced_journal, resolve_fx_rate

    prop_pre = query_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not prop_pre:
        return jsonify({"error": "Proposal not found"}), 404
    lead_pre = query_one("SELECT * FROM leads WHERE id = %s", (prop_pre["lead_id"],))
    if not lead_pre or not lead_in_scope(g.current_user, lead_pre):
        return jsonify({"error": "Proposal not found"}), 404
    can_post = has_permission(g.current_user, "accounting", "approve")
    if not (Decimal("0") < prop_pre["deposit_percent"] <= Decimal("100")):
        return jsonify({"error": "Proposal deposit_percent is out of range (0-100]"}), 422

    currency = prop_pre["currency"]
    try:
        fx_rate = resolve_fx_rate(currency)
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    today = today_dhaka()

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM proposals WHERE id = %s FOR UPDATE", (proposal_id,))
        prop = cur.fetchone()
        if not prop or prop["status"] == "converted":
            return jsonify({"error": "Proposal already converted"}), 409
        if prop["status"] == "declined":
            return jsonify({"error": "A declined proposal cannot be converted"}), 409
        if prop["status"] != "accepted" and not can_post:
            return jsonify({"error": "Proposal must be accepted by the client (e-sign) before it can be converted"}), 409
        override_unaccepted = prop["status"] != "accepted"
        cur.execute("SELECT * FROM leads WHERE id = %s FOR UPDATE", (prop["lead_id"],))
        lead = cur.fetchone()
        from app.blueprints.clients import MAX_CONTRACT_MONEY, _contract_version_values

        try:
            terms = _contract_version_values(
                {
                    "billing_type": prop["billing_type"],
                    "monthly_fee": prop["total_amount"],
                    "currency": currency,
                    "monthly_deliverables": prop["monthly_deliverables"],
                    "included_revisions": prop["included_revisions"],
                    "extra_revision_fee": prop["extra_revision_fee"],
                    "sla_turnaround_hours": prop["sla_turnaround_hours"],
                },
                None,
            )
        except (ValueError, TypeError, InvalidOperation) as exc:
            return jsonify({"error": f"Proposal terms exceed contract limits: {exc}"}), 422
        deposit_amount = d2(prop["total_amount"] * (prop["deposit_percent"] / Decimal("100.00")))
        if deposit_amount <= Decimal("0.00"):
            return jsonify({"error": "Deposit amount must be positive"}), 422
        if deposit_amount > MAX_CONTRACT_MONEY:
            return jsonify({"error": "Deposit amount exceeds the contract fee cap"}), 422
        deposit_bdt = d2(deposit_amount * fx_rate)
        if deposit_bdt > MAX_CONTRACT_MONEY * Decimal("1000"):
            return jsonify({"error": "Deposit in BDT exceeds the posting cap"}), 422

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
            channel_url = safe_http_url(lead["creator_channel_url"])
            if channel_url:
                cur.execute(
                    "INSERT INTO channels (client_id, channel_name, platform, channel_url) VALUES (%s, %s, 'YouTube', %s)",
                    (client_id, lead["brand_name"] or lead["lead_name"], channel_url),
                )

        # 2. Contract & Version 1. A BD conversion stays paused until a mailbox-bound e-sign exists.
        from app.blueprints.enterprise import _is_staff_mailbox

        cur.execute(
            """
            SELECT recipient_email FROM esign_requests
            WHERE entity_type = 'proposal' AND entity_id = %s AND status = 'signed' AND sign_code_verified_at IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (proposal_id,),
        )
        bound_sign = cur.fetchone()
        mailbox_bound = bool(bound_sign) and not _is_staff_mailbox(bound_sign["recipient_email"])
        contract_status = "active" if (can_post or mailbox_bound) else "paused"
        ctr_code = f"CTR-{client_id:03d}-{uuid.uuid4().hex[:5].upper()}"
        cur.execute(
            """
            INSERT INTO contracts (client_id, contract_code, title, current_version, status)
            VALUES (%s, %s, %s, 1, %s)
            RETURNING id
            """,
            (client_id, ctr_code, prop["title"], contract_status),
        )
        contract_id = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO contract_versions
                (contract_id, version_number, billing_type, monthly_fee, currency,
                 monthly_deliverables, included_revisions, extra_revision_fee, sla_turnaround_hours,
                 retainer_credits_remaining, start_date, created_by)
            VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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

        # 4. Deposit Invoice (+ balanced AR / Revenue journal when posted by owner/accounts)
        from app.blueprints.accounting import allocate_invoice_number

        inv_num = allocate_invoice_number(cur, today)
        inv_status = "sent" if can_post else "draft"
        cur.execute(
            """
            INSERT INTO invoices
                (invoice_number, client_id, contract_id, project_id, milestone_type, currency,
                 subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, created_by)
            VALUES (%s, %s, %s, %s, 'deposit', %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                inv_num, client_id, contract_id, project_id, currency,
                deposit_amount, deposit_amount, fx_rate, deposit_bdt, today, today + timedelta(days=7), inv_status, g.current_user["id"],
            ),
        )
        invoice_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
            (invoice_id, f"Deposit ({prop['deposit_percent']}%) — {prop['title']}", deposit_amount, deposit_amount),
        )

        je_id = None
        if can_post:
            cur.execute("SELECT id FROM accounts WHERE code = '1100'")
            ar_acc = cur.fetchone()
            rev_code = "4000" if prop["billing_type"] == "retainer" else "4010"
            cur.execute("SELECT id FROM accounts WHERE code = %s", (rev_code,))
            rev_acc = cur.fetchone()
            if ar_acc and rev_acc and deposit_bdt > Decimal("0.00"):
                je_id = post_balanced_journal(
                    cur,
                    today,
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

        cur.execute("UPDATE proposals SET status = 'converted' WHERE id = %s AND status <> 'converted' RETURNING id", (proposal_id,))
        if not cur.fetchone():
            raise ValidationError("Proposal was converted concurrently")
        cur.execute(
            "INSERT INTO proposal_conversions (proposal_id, client_id, invoice_id, converted_by, override_unaccepted) VALUES (%s, %s, %s, %s, %s)",
            (proposal_id, client_id, invoice_id, g.current_user["id"], override_unaccepted),
        )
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
            new_data={
                "client_id": client_id,
                "contract_id": contract_id,
                "project_id": project_id,
                "invoice_id": invoice_id,
                "invoice_status": inv_status,
                "journal_entry_id": je_id,
                "deposit_amount": str(deposit_amount),
                "override_unaccepted": override_unaccepted,
            },
            cur=cur,
        )
        push_notification(
            title=f"Deal Converted: {prop['title']}",
            body=f"Contract {ctr_code} & Deposit Invoice {inv_num} created" + ("." if can_post else " as DRAFT — please review and issue."),
            link="/accounting" if not can_post else "/clients",
            severity="success",
            role_code="accounts",
            commit=False,
        )
    return jsonify(
        {
            "ok": True,
            "client_id": client_id,
            "contract_id": contract_id,
            "project_id": project_id,
            "invoice_id": invoice_id,
            "invoice_number": inv_num,
            "invoice_status": inv_status,
            "journal_posted": je_id is not None,
        }
    ), 201


@crm_bp.route("/api/v1/webhooks/framer", methods=["POST"])
def webhook_framer_lead():
    """Optional Framer website form intake with HMAC signature & idempotency deduplication."""
    raw = request.get_data()
    sig = request.headers.get("X-Framer-Signature")
    if not FramerWebhookAdapter.verify_signature(raw, sig):
        return jsonify({"error": "Invalid Framer webhook signature"}), 401

    data = json_body()
    sub_id = clean_text(data.get("submission_id"), 100, keep_newlines=False)
    if not sub_id:
        return jsonify({"error": "submission_id required"}), 400
    idem = f"framer:{sub_id}"
    f = _clean_lead_input(data, strict=False)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, estimated_budget, currency, stage, idempotency_key, email_unverified)
            VALUES (%s, %s, %s, %s, 'Framer Website Form', %s, %s, %s, 'new', %s, TRUE)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (
                f["lead_name"] or "Framer Lead",
                f["brand_name"],
                f["contact_email"],
                f["creator_channel_url"],
                f["service_interest"],
                f["estimated_budget"],
                f["currency"],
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

    data = json_body()
    rows_in = data.get("leads")
    if not rows_in and data.get("csv_text"):
        try:
            reader = csv.DictReader(io.StringIO(clean_text(data["csv_text"], 1_000_000)))
            rows_in = list(reader)
        except csv.Error:
            return jsonify({"error": "csv_text is malformed or contains a field that is too large"}), 400
    if not isinstance(rows_in, list) or not rows_in:
        return jsonify({"error": "Provide a non-empty 'leads' array or 'csv_text'"}), 400
    if len(rows_in) > 500:
        return jsonify({"error": "Maximum 500 leads per import batch"}), 400

    seq_id = bounded_int(data.get("sequence_id"), 1, 2**31 - 1) if data.get("sequence_id") else None
    if seq_id and not query_one("SELECT id FROM email_sequences WHERE id = %s", (seq_id,)):
        return jsonify({"error": "sequence_id does not exist"}), 400
    created_ids: list[int] = []
    skipped = 0
    from app.crm_journey import is_email_suppressed, recompute_lead_score, record_touchpoint

    with db_cursor(commit=True) as cur:
        for raw_r in rows_in:
            if not isinstance(raw_r, dict):
                skipped += 1
                continue
            f = _clean_lead_input({k: v for k, v in raw_r.items() if isinstance(k, str)}, strict=False)
            lname = f["lead_name"]
            email = f["contact_email"].lower()
            if not lname:
                skipped += 1
                continue
            idem = f"import:{email or lname.lower()}"
            cur.execute(
                """
                INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, utm_source, utm_campaign, service_interest, estimated_budget, currency, stage, owner_id, idempotency_key, email_unverified, consent_confirmed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'new', %s, %s, FALSE, NOW())
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                (
                    lname,
                    f["brand_name"],
                    email,
                    f["creator_channel_url"],
                    f["source"] or "Import",
                    f["utm_source"],
                    f["utm_campaign"],
                    f["service_interest"],
                    f["estimated_budget"],
                    f["currency"],
                    g.current_user["id"],
                    idem[:300],
                ),
            )
            ins = cur.fetchone()
            if not ins:
                skipped += 1
                continue
            lid = ins["id"]
            created_ids.append(lid)
            recompute_lead_score(lid, cur=cur)
            record_touchpoint(lid, None, "lead_created", "Imported into CRM Pipeline", f"Source: {f['source'] or 'Import'}", actor_id=g.current_user["id"], cur=cur)
            if seq_id and email and not is_email_suppressed(email, cur=cur):
                cur.execute(
                    """
                    INSERT INTO email_sequence_enrollments (sequence_id, lead_id, current_step, status, next_run_at)
                    VALUES (%s, %s, 0, 'active', NOW())
                    ON CONFLICT (sequence_id, lead_id) DO NOTHING
                    """,
                    (seq_id, lid),
                )
        log_audit("leads_imported", "lead", 0, new_data={"imported": len(created_ids), "skipped": skipped, "sequence_id": seq_id}, cur=cur)
    return jsonify({"ok": True, "imported": len(created_ids), "skipped": skipped, "lead_ids": created_ids}), 201


TOUCHPOINT_PUBLIC_COLUMNS = "lt.id, lt.lead_id, lt.client_id, lt.touch_type, lt.title, lt.detail, lt.actor_id, lt.created_at"


@crm_bp.route("/crm/api/leads/<int:lead_id>/journey", methods=["GET"])
@require_module("crm", "view")
def api_lead_journey(lead_id: int):
    lead = query_one(
        "SELECT l.*, u.full_name AS owner_name FROM leads l LEFT JOIN users u ON u.id = l.owner_id WHERE l.id = %s",
        (lead_id,),
    )
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    if lead.get("converted_client_id"):
        client_touch = "lt.client_id = %s" if _is_pipeline_admin(g.current_user) else "(lt.client_id = %s AND lt.lead_id IS NULL)"
        touchpoints = query_all(
            f"""
            SELECT {TOUCHPOINT_PUBLIC_COLUMNS}, u.full_name AS actor_name
            FROM lead_touchpoints lt
            LEFT JOIN users u ON u.id = lt.actor_id
            WHERE lt.lead_id = %s OR {client_touch}
            ORDER BY lt.created_at DESC, lt.id DESC
            LIMIT 80
            """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
            (lead_id, int(lead["converted_client_id"])),
        )
    else:
        touchpoints = query_all(
            f"""
            SELECT {TOUCHPOINT_PUBLIC_COLUMNS}, u.full_name AS actor_name
            FROM lead_touchpoints lt
            LEFT JOIN users u ON u.id = lt.actor_id
            WHERE lt.lead_id = %s
            ORDER BY lt.created_at DESC, lt.id DESC
            LIMIT 80
            """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
            (lead_id,),
        )
    emails = query_all(
        "SELECT id, subject, provider, status, sent_at, opened_at, clicked_at, replied_at FROM email_deliveries WHERE lead_id = %s ORDER BY id DESC LIMIT 30",
        (lead_id,),
    )
    proposals = query_all(
        """
        SELECT p.id, p.title, p.total_amount, p.currency, p.status, p.created_at,
               er.status AS esign_status
        FROM proposals p
        LEFT JOIN LATERAL (
            SELECT status FROM esign_requests
            WHERE entity_type = 'proposal' AND entity_id = p.id
            ORDER BY id DESC LIMIT 1
        ) er ON TRUE
        WHERE p.lead_id = %s
        ORDER BY p.id DESC
        """,
        (lead_id,),
    )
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
    lead = query_one("SELECT id, brand_name, lead_name, converted_client_id, owner_id FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    data = json_body()
    ttype = clean_text(data.get("touch_type") or "note", 40, keep_newlines=False)
    title = clean_text(data.get("title"), 200, keep_newlines=False)
    detail = clean_text(data.get("detail"), 1000)
    if not title:
        return jsonify({"error": "Touchpoint title is required"}), 400
    from app.crm_journey import recompute_lead_score, record_touchpoint

    from app.blueprints.calendar_mod import _parse_dt
    from app.utils import utc_now

    st = None
    if data.get("schedule_calendar_at"):
        try:
            st = _parse_dt(clean_text(data["schedule_calendar_at"], 40, keep_newlines=False), utc_now(), strict=True)
        except ValueError:
            return jsonify({"error": "schedule_calendar_at must be an ISO datetime"}), 400
    with db_cursor(commit=True) as cur:
        tid = record_touchpoint(lead_id, lead.get("converted_client_id"), ttype, title, detail, actor_id=g.current_user["id"], cur=cur)
        if st is not None:
            cur.execute(
                """
                INSERT INTO calendar_events (title, category, start_at, end_at, linked_entity_type, linked_entity_id, color, notes, created_by)
                VALUES (%s, 'discovery_call', %s, %s, 'lead', %s, '#a78bfa', %s, %s)
                """,
                (f"{title} — {lead.get('brand_name') or lead['lead_name']}"[:200], st, st + timedelta(minutes=45), lead_id, detail, g.current_user["id"]),
            )
    scored = recompute_lead_score(lead_id)
    return jsonify({"ok": True, "touchpoint_id": tid, "score": scored}), 201


@crm_bp.route("/crm/api/campaigns", methods=["GET", "POST"])
@require_module("crm", "view")
def api_email_campaigns():
    if request.method == "GET":
        rows = query_all("SELECT * FROM email_campaigns ORDER BY id DESC LIMIT 50")
        return jsonify({"ok": True, "campaigns": rows})
    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = json_body()
    name = clean_text(data.get("name"), 160, keep_newlines=False)
    subject = clean_text(data.get("subject"), 200, keep_newlines=False)
    body_text = clean_text(data.get("body_text"), 20000)
    if not name or not subject or not body_text:
        return jsonify({"error": "name, subject, and body_text are required"}), 400
    seg = clean_text(data.get("target_segment") or "all_leads", 40, keep_newlines=False).lower()
    if seg not in CAMPAIGN_SEGMENTS:
        return jsonify({"error": f"target_segment must be one of {', '.join(CAMPAIGN_SEGMENTS)}"}), 400
    prov = clean_text(data.get("email_provider") or "resend", 40, keep_newlines=False).lower()
    if prov not in EMAIL_PROVIDERS or get_connection_raw(prov) is None:
        return jsonify({"error": f"email_provider must be one of {', '.join(EMAIL_PROVIDERS)}"}), 400
    if seg == "active_clients" and not _is_pipeline_admin(g.current_user):
        return jsonify({"error": "Only owner/accounts can target the active_clients segment"}), 403
    raw_target = data.get("target_url")
    target_url = safe_http_url(raw_target) if raw_target not in (None, "") else ""
    if raw_target not in (None, "") and not target_url:
        return jsonify({"error": "target_url must be a valid http(s) URL"}), 400
    if not rate_hit(f"crm_campaign_create:{g.current_user['id']}", CAMPAIGNS_PER_USER_PER_DAY, 86400):
        return jsonify({"error": "Daily campaign creation limit reached"}), 429
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_campaigns (name, subject, preview_text, body_text, target_segment, email_provider, target_url, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name, subject, clean_text(data.get("preview_text"), 200, keep_newlines=False), body_text, seg, prov, target_url, g.current_user["id"]),
        )
        camp = cur.fetchone()
        log_audit("crm_campaign_created", "email_campaign", camp["id"], new_data={"name": name, "segment": seg}, cur=cur)
    return jsonify({"ok": True, "campaign": camp}), 201


@crm_bp.route("/crm/api/campaigns/<int:campaign_id>/send", methods=["POST"])
@require_module("crm", "edit")
def api_send_email_campaign(campaign_id: int):
    from app.crm_journey import dispatch_email_campaign

    data = json_body()
    dry_run = data.get("dry_run") if "dry_run" in data else None
    if dry_run is not None and not isinstance(dry_run, bool):
        return jsonify({"error": "dry_run must be a boolean"}), 400
    if dry_run is True and not has_permission(g.current_user, "crm", "approve"):
        owner_row = query_one("SELECT created_by FROM email_campaigns WHERE id = %s", (campaign_id,))
        if not owner_row:
            return jsonify({"error": "Campaign not found"}), 404
        if owner_row["created_by"] != g.current_user["id"]:
            return jsonify({"error": "Forbidden: dry-run is limited to the campaign creator or crm.approve"}), 403
    if dry_run is not True and not has_permission(g.current_user, "crm", "approve"):
        return jsonify({"error": "Forbidden: live campaign sends need crm.approve (use dry_run to preview)"}), 403
    res = dispatch_email_campaign(campaign_id, actor_id=g.current_user["id"], dry_run=dry_run)
    if not res.get("ok"):
        return jsonify(res), int(res.get("code") or 400)
    log_audit("crm_campaign_dispatched", "email_campaign", campaign_id, new_data={**res, "dry_run": dry_run is True, "actor_role": g.current_user.get("role_code")})
    return jsonify(res)


@crm_bp.route("/crm/api/leads/<int:lead_id>/confirm-consent", methods=["POST"])
@require_module("crm", "edit")
def api_confirm_lead_consent(lead_id: int):
    lead = query_one("SELECT id, owner_id, email_unverified FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    note = clean_text(json_body().get("note"), 300, keep_newlines=False)
    if not note:
        return jsonify({"error": "note is required (how was the e-mail address confirmed?)"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE leads SET consent_confirmed_at = NOW() WHERE id = %s RETURNING id", (lead_id,))
        log_audit("crm_lead_consent_confirmed", "lead", lead_id, new_data={"note": note}, cur=cur)
    return jsonify({"ok": True, "lead_id": lead_id})


@crm_bp.route("/crm/api/sequences", methods=["GET", "POST"])
@require_module("crm", "view")
def api_email_sequences():
    if request.method == "GET":
        seqs = query_all("SELECT * FROM email_sequences ORDER BY id DESC LIMIT 100")
        steps_by_seq: dict[int, list] = {}
        if seqs:
            for st in query_all(
                "SELECT * FROM email_sequence_steps WHERE sequence_id = ANY(%s) ORDER BY sequence_id, step_order ASC",
                ([s["id"] for s in seqs],),
            ):
                steps_by_seq.setdefault(st["sequence_id"], []).append(st)
        for s in seqs:
            s["steps"] = steps_by_seq.get(s["id"], [])
        return jsonify({"ok": True, "sequences": seqs})
    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = json_body()
    name = clean_text(data.get("name"), 160, keep_newlines=False)
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    if not name or not steps or len(steps) > 20:
        return jsonify({"error": "Sequence name and 1-20 steps required"}), 400
    ttype = clean_text(data.get("trigger_type") or "manual", 40, keep_newlines=False)
    if ttype not in ("manual", "lead_created", "proposal_sent", "client_onboarded"):
        ttype = "manual"
    prov = clean_text(data.get("email_provider") or "resend", 40, keep_newlines=False).lower()
    if prov not in EMAIL_PROVIDERS or get_connection_raw(prov) is None:
        return jsonify({"error": f"email_provider must be one of {', '.join(EMAIL_PROVIDERS)}"}), 400
    is_active = has_permission(g.current_user, "crm", "approve")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO email_sequences (name, description, trigger_type, email_provider, is_active, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (name, clean_text(data.get("description"), 300, keep_newlines=False), ttype, prov, is_active, g.current_user["id"]),
        )
        seq = cur.fetchone()
        for idx, st in enumerate(steps, start=1):
            if not isinstance(st, dict):
                raise ValidationError("Each step must be an object")
            raw_turl = st.get("target_url")
            turl = safe_http_url(raw_turl) if raw_turl not in (None, "") else ""
            if raw_turl not in (None, "") and not turl:
                raise ValidationError(f"steps[{idx}].target_url must be a valid http(s) URL")
            cur.execute(
                """
                INSERT INTO email_sequence_steps (sequence_id, step_order, delay_days, subject, body_text, target_url)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    seq["id"],
                    idx,
                    bounded_int(st.get("delay_days") or 0, 0, 365),
                    clean_text(st.get("subject") or f"Step {idx}", 200, keep_newlines=False),
                    clean_text(st.get("body_text"), 20000),
                    turl,
                ),
            )
        log_audit("crm_sequence_created", "email_sequence", seq["id"], new_data={"name": name, "steps": len(steps)}, cur=cur)
    return jsonify({"ok": True, "sequence": seq}), 201


def _email_provider_is_live(provider: str) -> bool:
    conn = get_connection_raw(provider)
    return bool(conn and conn["is_enabled"] and not conn["sandbox_mode"])


@crm_bp.route("/crm/api/sequences/<int:sequence_id>/activate", methods=["POST"])
@require_module("crm", "approve")
def api_activate_sequence(sequence_id: int):
    data = json_body()
    active = True if "is_active" not in data else data.get("is_active")
    if not isinstance(active, bool):
        return jsonify({"error": "is_active must be a boolean"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE email_sequences SET is_active = %s WHERE id = %s RETURNING id, is_active", (active, sequence_id))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Sequence not found"}), 404
        log_audit("crm_sequence_activation", "email_sequence", sequence_id, new_data={"is_active": active}, cur=cur)
    return jsonify({"ok": True, "sequence_id": row["id"], "is_active": row["is_active"]})


@crm_bp.route("/crm/api/sequences/<int:sequence_id>/enroll", methods=["POST"])
@require_module("crm", "edit")
def api_enroll_sequence(sequence_id: int):
    data = json_body()
    raw_ids = data.get("lead_ids") if isinstance(data.get("lead_ids"), list) else ([data.get("lead_id")] if data.get("lead_id") else [])
    clean_ids = [int(x) for x in raw_ids[:500] if ascii_digits(x)]
    if not clean_ids:
        return jsonify({"error": "lead_id or lead_ids required"}), 400
    seq = query_one("SELECT id FROM email_sequences WHERE id = %s", (sequence_id,))
    if not seq:
        return jsonify({"error": "Sequence not found"}), 404
    lead_where, lead_params = _lead_scope("leads")
    enrolled = 0
    with db_cursor(commit=True) as cur:
        for lid in clean_ids:
            cur.execute(
                f"""
                INSERT INTO email_sequence_enrollments (sequence_id, lead_id, current_step, status, next_run_at)
                SELECT %s, id, 0, 'active', NOW()
                FROM leads
                WHERE id = %s AND email_opt_out = FALSE AND position('@' in contact_email) > 1
                  AND stage NOT IN ('won', 'lost')
                  AND (consent_confirmed_at IS NOT NULL OR email_unverified = FALSE)
                  AND NOT EXISTS (SELECT 1 FROM email_suppressions sp WHERE sp.email_lower = lower(leads.contact_email))
                  AND {lead_where}
                ON CONFLICT (sequence_id, lead_id) DO NOTHING
                RETURNING id
                """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
                (sequence_id, lid, *lead_params),
            )
            if cur.fetchone():
                enrolled += 1
    return jsonify({"ok": True, "enrolled": enrolled})


@crm_bp.route("/crm/api/sequences/process", methods=["POST"])
@require_module("crm", "edit")
def api_process_sequences_now():
    from app.crm_journey import process_due_email_sequences

    data = json_body()
    dry_run = data.get("dry_run") is True
    scope_user = None if _is_pipeline_admin(g.current_user) else g.current_user
    if not dry_run and not has_permission(g.current_user, "crm", "approve") and scope_user is not None:
        providers = query_all(
            """
            SELECT DISTINCT s.email_provider
            FROM email_sequence_enrollments en
            JOIN email_sequences s ON s.id = en.sequence_id
            JOIN leads l ON l.id = en.lead_id
            WHERE en.status = 'active' AND s.is_active = TRUE AND en.next_run_at <= NOW()
              AND l.owner_id = %s
            """,
            (g.current_user["id"],),
        )
        if any(_email_provider_is_live(row["email_provider"]) for row in providers):
            return jsonify({"error": "Live sequence sends need crm.approve"}), 403
    res = process_due_email_sequences(actor_id=g.current_user["id"], scope_user=scope_user, dry_run=dry_run)
    return jsonify({"ok": True, **res})


@crm_bp.route("/crm/api/onboarding/<int:item_id>/toggle", methods=["POST"])
@require_login
def api_toggle_onboarding_step(item_id: int):
    if not (has_permission(g.current_user, "crm", "edit") or has_permission(g.current_user, "clients", "edit")):
        return jsonify({"error": "Forbidden: missing crm.edit or clients.edit"}), 403
    client_where, client_params = _client_scope(g.current_user, "cl")
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"""
            UPDATE client_onboarding_checklists coc
            SET is_done = NOT coc.is_done,
                completed_by = CASE WHEN NOT coc.is_done THEN %s ELSE NULL END,
                completed_at = CASE WHEN NOT coc.is_done THEN NOW() ELSE NULL END
            FROM clients cl
            WHERE coc.id = %s AND cl.id = coc.client_id AND {client_where}
            RETURNING coc.*
            """,  # nosec B608  # scope fragment is a fixed literal from a server-side helper; values bound, see docs/security/SQL_REVIEW.md
            (g.current_user["id"], item_id, *client_params),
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
    """Record email open/click engagement (first transition only) and boost lead score."""
    deliv = query_one("SELECT * FROM email_deliveries WHERE tracking_token = %s", (token,))
    if not deliv:
        return jsonify({"ok": False}), 404
    kind = event_kind.strip().lower()
    if kind not in ("open", "click"):
        return jsonify({"ok": False}), 400
    first_transition = False
    with db_cursor(commit=True) as cur:
        if kind == "open":
            cur.execute(
                "UPDATE email_deliveries SET status = CASE WHEN status IN ('sent', 'simulated') THEN 'opened' ELSE status END, opened_at = NOW() WHERE id = %s AND opened_at IS NULL RETURNING id",
                (deliv["id"],),
            )
            first_transition = cur.fetchone() is not None
            if first_transition and deliv.get("campaign_id"):
                cur.execute("UPDATE email_campaigns SET open_count = open_count + 1 WHERE id = %s", (deliv["campaign_id"],))
            new_status = "opened"
        else:
            cur.execute(
                "UPDATE email_deliveries SET status = CASE WHEN status IN ('sent', 'simulated', 'opened') THEN 'clicked' ELSE status END, clicked_at = NOW() WHERE id = %s AND clicked_at IS NULL RETURNING id",
                (deliv["id"],),
            )
            first_transition = cur.fetchone() is not None
            if first_transition and deliv.get("campaign_id"):
                cur.execute("UPDATE email_campaigns SET click_count = click_count + 1 WHERE id = %s", (deliv["campaign_id"],))
            new_status = "clicked"
    if first_transition and deliv.get("lead_id"):
        from app.crm_journey import recompute_lead_score, record_touchpoint

        record_touchpoint(deliv["lead_id"], deliv.get("client_id"), f"email_{new_status}", f"Email {new_status}: {deliv['subject'][:100]}")
        recompute_lead_score(deliv["lead_id"])
    if kind == "click":
        target = safe_http_url(deliv.get("target_url") or "")
        wants_json = request.args.get("json") == "1" or "application/json" in (request.headers.get("Accept") or "")
        if target and not wants_json:
            return redirect(target, code=302)
    wants_pixel = kind == "open" and (
        request.args.get("pixel") == "1"
        or ("image/" in (request.headers.get("Accept") or "") and "application/json" not in (request.headers.get("Accept") or ""))
    )
    if wants_pixel:
        return Response(_TRANSPARENT_GIF, status=200, mimetype="image/gif", headers={"Cache-Control": "no-store, max-age=0"})
    return jsonify({"ok": True, "recorded": new_status})


UNSUBSCRIBE_CONFIRM_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Unsubscribe</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<style>body{font-family:system-ui,sans-serif;max-width:480px;margin:80px auto;padding:0 16px;color:#111}button{padding:10px 18px;font-size:15px;cursor:pointer}</style></head>
<body><h1>Unsubscribe</h1><p>Confirm that you no longer want to receive email from us.</p>
<form method="post" action="/api/v1/webhooks/email/unsubscribe/{token}"><button type="submit">Confirm unsubscribe</button></form></body></html>"""


@crm_bp.route("/crm/email/unsubscribe/<token>", methods=["GET", "POST"])
@crm_bp.route("/api/v1/webhooks/email/unsubscribe/<token>", methods=["GET", "POST"])
def public_email_unsubscribe(token: str):
    """GET shows a confirmation page (prefetch-safe); POST (incl. RFC 8058 one-click) unsubscribes idempotently."""
    deliv = query_one("SELECT * FROM email_deliveries WHERE tracking_token = %s", (token,))
    recipient = deliv["recipient_email"] if deliv else None
    if recipient is None:
        stored = query_one("SELECT email_lower FROM email_unsubscribe_tokens WHERE token_hash = %s", (unsubscribe_token_hash(token),))
        recipient = stored["email_lower"] if stored else None
    if recipient is None:
        return "Invalid unsubscribe link.", 404
    if request.method == "GET":
        return UNSUBSCRIBE_CONFIRM_PAGE.replace("{token}", escape(token)), 200, {"Cache-Control": "no-store", "Content-Type": "text/html; charset=utf-8"}
    with db_cursor(commit=True) as cur:
        if deliv:
            cur.execute(
                "UPDATE email_deliveries SET status = 'unsubscribed' WHERE id = %s AND status <> 'unsubscribed' RETURNING id",
                (deliv["id"],),
            )
            first_time = cur.fetchone() is not None
            if first_time and deliv.get("campaign_id"):
                cur.execute("UPDATE email_campaigns SET unsub_count = unsub_count + 1 WHERE id = %s", (deliv["campaign_id"],))
            if deliv.get("lead_id"):
                cur.execute("UPDATE leads SET email_opt_out = TRUE WHERE id = %s", (deliv["lead_id"],))
                cur.execute("UPDATE email_sequence_enrollments SET status = 'unsubscribed' WHERE lead_id = %s AND status = 'active'", (deliv["lead_id"],))
        suppress_email(cur, recipient)
        if deliv and deliv.get("client_id"):
            cur.execute("UPDATE clients SET email_opt_out = TRUE WHERE id = %s AND email_opt_out = FALSE", (deliv["client_id"],))
        cur.execute(
            "UPDATE clients SET email_opt_out = TRUE WHERE lower(primary_email) = lower(%s) AND email_opt_out = FALSE",
            (recipient,),
        )
        cur.execute(
            """
            UPDATE leads SET email_opt_out = TRUE
            WHERE lower(contact_email) = lower(%s) AND email_opt_out = FALSE
            """,
            (recipient,),
        )
        cur.execute(
            """
            UPDATE email_sequence_enrollments SET status = 'unsubscribed'
            WHERE status = 'active' AND lead_id IN (SELECT id FROM leads WHERE lower(contact_email) = lower(%s))
            """,
            (recipient,),
        )
    return "You have been unsubscribed from email communications.", 200


# ---------------------------------------------------------------------------
# ERP v2.0 Phase 5: Organizations, People, Dedupe, Scoring & Pipeline (4.2.9)
# ---------------------------------------------------------------------------


@crm_bp.route("/crm/organizations")
@require_module("crm", "view")
def crm_organizations_page():
    from app.crm_service import list_dedupe_candidates, list_organizations

    q = (request.args.get("q") or "").strip()
    lifecycle = (request.args.get("lifecycle") or "").strip()
    orgs = list_organizations(g.current_user, q=q, lifecycle=lifecycle)
    dedupe = list_dedupe_candidates("open")
    users = query_all("SELECT id, full_name FROM users WHERE status = 'active' ORDER BY full_name")
    return render_template("crm_organizations.html", organizations=orgs, dedupe_candidates=dedupe, users=users, q=q, lifecycle=lifecycle)


@crm_bp.route("/crm/organizations/<int:org_id>")
@require_module("crm", "view")
def crm_organization_detail_page(org_id: int):
    from app.crm_service import get_organization_detail, get_record_v3, is_crm_v3

    include_fin = has_permission(g.current_user, "accounting", "view")
    detail = get_organization_detail(org_id, include_finance=include_fin)
    if not detail:
        return "Organization not found", 404
    users = query_all("SELECT id, full_name FROM users WHERE status = 'active' ORDER BY full_name")
    record_v3 = get_record_v3(g.current_user, "organization", org_id) if is_crm_v3() else None
    return render_template("crm_org_detail.html", detail=detail, include_finance=include_fin, users=users, record_v3=record_v3)


@crm_bp.route("/crm/api/organizations", methods=["GET", "POST"])
@require_module("crm", "view")
def api_v2_organizations():
    from app.crm_service import DedupeConflictError, create_organization, list_organizations

    if request.method == "GET":
        q = (request.args.get("q") or "").strip()
        lifecycle = (request.args.get("lifecycle") or "").strip()
        return jsonify({"ok": True, "organizations": list_organizations(g.current_user, q=q, lifecycle=lifecycle)})

    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    data = json_body()
    force = str(request.args.get("force") or data.get("force") or "").strip().lower() in ("1", "true", "yes")
    reason = str(data.get("reason") or request.args.get("reason") or "").strip()
    try:
        org = create_organization(g.current_user["id"], data, force=force, reason=reason)
    except DedupeConflictError as exc:
        return jsonify({"error": str(exc), "dedupe_candidates": exc.matches}), 409
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "organization": org}), 201


@crm_bp.route("/crm/api/organizations/<int:org_id>", methods=["PATCH"])
@require_module("crm", "edit")
def api_v2_update_organization(org_id: int):
    from app.crm_service import update_organization

    data = json_body()
    try:
        org = update_organization(org_id, g.current_user["id"], data)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "organization": org})


@crm_bp.route("/crm/api/organizations/<int:org_id>/merge", methods=["POST"])
@require_module("crm", "approve")
@require_recent_auth
def api_v2_merge_organization(org_id: int):
    from app.crm_service import merge_organizations

    data = json_body()
    target_id = bounded_int(data.get("target_id"), 1, 10_000_000)
    reason = clean_text(data.get("reason") or "", 300, keep_newlines=False)
    try:
        target = merge_organizations(org_id, target_id, g.current_user["id"], reason=reason)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "organization": target})


@crm_bp.route("/crm/people")
@require_module("crm", "view")
def crm_people_page():
    from app.crm_service import list_organizations, list_people

    q = (request.args.get("q") or "").strip()
    people = list_people(q=q)
    orgs = list_organizations(g.current_user, limit=200)
    return render_template("crm_people.html", people=people, organizations=orgs, q=q)


@crm_bp.route("/crm/people/<int:person_id>")
@require_module("crm", "view")
def crm_person_detail_page(person_id: int):
    from app.crm_service import get_person_detail, get_record_v3, is_crm_v3

    detail = get_person_detail(person_id)
    if not detail:
        return "Person not found", 404
    record_v3 = get_record_v3(g.current_user, "person", person_id) if is_crm_v3() else None
    return render_template("crm_person_detail.html", detail=detail, record_v3=record_v3)


@crm_bp.route("/crm/api/people", methods=["GET", "POST"])
@require_module("crm", "view")
def api_v2_people():
    from app.crm_service import create_person, list_people

    if request.method == "GET":
        return jsonify({"ok": True, "people": list_people(q=(request.args.get("q") or "").strip())})
    if not has_permission(g.current_user, "crm", "create"):
        return jsonify({"error": "Forbidden"}), 403
    try:
        person = create_person(g.current_user["id"], json_body())
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "person": person}), 201


@crm_bp.route("/crm/api/people/<int:person_id>", methods=["GET", "PATCH"])
@require_module("crm", "view")
def api_v2_person_detail(person_id: int):
    from app.crm_service import get_person_detail, update_person

    if request.method == "GET":
        detail = get_person_detail(person_id)
        if not detail:
            return jsonify({"error": "Person not found"}), 404
        return jsonify({"ok": True, **detail})
    if not has_permission(g.current_user, "crm", "edit"):
        return jsonify({"error": "Forbidden"}), 403
    try:
        person = update_person(person_id, g.current_user["id"], json_body())
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "person": person})


@crm_bp.route("/crm/api/dedupe", methods=["GET"])
@require_module("crm", "view")
def api_v2_dedupe_list():
    from app.crm_service import list_dedupe_candidates

    return jsonify({"ok": True, "candidates": list_dedupe_candidates("open")})


@crm_bp.route("/crm/api/dedupe/<int:candidate_id>/decide", methods=["POST"])
@require_module("crm", "approve")
def api_v2_dedupe_decide(candidate_id: int):
    from app.crm_service import decide_dedupe_candidate

    data = json_body()
    decision = str(data.get("decision") or "").strip().lower()
    try:
        res = decide_dedupe_candidate(candidate_id, decision, g.current_user["id"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "candidate": res})


@crm_bp.route("/crm/pipeline")
@require_module("crm", "view")
def crm_pipeline_page():
    from app.crm_service import get_deal_board_v3, get_pipeline_board, is_crm_v3, list_organizations

    board = get_deal_board_v3(g.current_user) if is_crm_v3() else get_pipeline_board(g.current_user)
    orgs = list_organizations(g.current_user, limit=200)
    users = query_all("SELECT id, full_name FROM users WHERE status = 'active' AND client_id IS NULL ORDER BY full_name")
    return render_template("crm_pipeline.html", board=board, organizations=orgs, users=users)


@crm_bp.route("/crm/api/leads/<int:lead_id>/move", methods=["POST"])
@require_module("crm", "edit")
def api_v2_move_lead(lead_id: int):
    from app.crm_service import move_lead

    lead = query_one("SELECT id, owner_id FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    data = json_body()
    to_stage = str(data.get("stage") or data.get("to_stage") or "").strip()
    if not to_stage:
        return jsonify({"error": "stage is required"}), 400
    updates = data.get("fields") if isinstance(data.get("fields"), dict) else {}
    for k in ("organization_id", "estimated_budget", "lost_reason", "primary_person_id"):
        if k in data and k not in updates:
            updates[k] = data[k]
    try:
        moved = move_lead(
            lead_id,
            to_stage,
            g.current_user["id"],
            next_action=data.get("next_action"),
            next_action_due=data.get("next_action_due"),
            field_updates=updates,
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 422
    return jsonify({"ok": True, "lead": moved})


@crm_bp.route("/crm/api/scoring-rules", methods=["GET", "POST"])
@require_module("crm", "manage_settings")
def api_v2_scoring_rules():
    from app.crm_service import list_scoring_rules, upsert_scoring_rule

    if request.method == "GET":
        return jsonify({"ok": True, "rules": list_scoring_rules()})
    try:
        rule = upsert_scoring_rule(g.current_user["id"], json_body())
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule}), 201


@crm_bp.route("/crm/api/scoring-rules/<int:rule_id>", methods=["PATCH"])
@require_module("crm", "manage_settings")
def api_v2_update_scoring_rule(rule_id: int):
    from app.crm_service import upsert_scoring_rule

    try:
        rule = upsert_scoring_rule(g.current_user["id"], json_body(), rule_id=rule_id)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "rule": rule})


@crm_bp.route("/crm/api/leads/<int:lead_id>/score", methods=["GET", "POST"])
@require_module("crm", "view")
def api_v2_lead_score(lead_id: int):
    from app.crm_service import score_lead

    lead = query_one("SELECT id, owner_id FROM leads WHERE id = %s", (lead_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Lead not found"}), 404
    if request.method == "POST":
        if not has_permission(g.current_user, "crm", "edit"):
            return jsonify({"error": "Forbidden"}), 403
        res = score_lead(lead_id)
        return jsonify({"ok": True, **res})
    snap = query_one(
        "SELECT id, lead_id, score, breakdown_json, rules_sha256, computed_at FROM lead_score_snapshots WHERE lead_id = %s ORDER BY computed_at DESC, id DESC LIMIT 1",
        (lead_id,),
    )
    if not snap:
        res = score_lead(lead_id)
        return jsonify({"ok": True, "lead_id": lead_id, "score": res["score"], "breakdown": res["breakdown"], "rules_sha256": res["rules_sha256"]})
    return jsonify({
        "ok": True,
        "lead_id": lead_id,
        "score": snap["score"],
        "breakdown": snap["breakdown_json"],
        "rules_sha256": snap["rules_sha256"],
        "computed_at": snap["computed_at"],
    })


# ---------------------------------------------------------------------------
# ERP v3 Phase 0: lead assignment rules (QUICK_WINS_V3=on). The Settings UI comes later; the API is live now.
# ---------------------------------------------------------------------------
_ROLE_CODE_RE = _re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_SOURCE_RE = _re.compile(r"^[a-z][a-z0-9_]{1,40}$")


def _v_user_pool(value, _row):
    if isinstance(value, str):
        code = value.strip()
        if not _ROLE_CODE_RE.fullmatch(code) or not query_one("SELECT id FROM roles WHERE code = %s AND archived_at IS NULL", (code,)):
            raise ValidationError("must be an active role code or a list of user ids")
        return code
    if not isinstance(value, list) or not 1 <= len(value) <= 50:
        raise ValidationError("must be a role code or a list of 1 to 50 user ids")
    ids = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise ValidationError("user ids must be positive integers")
        ids.append(item)
    ids = sorted(set(ids))
    rows = query_all("SELECT id FROM users WHERE id = ANY(%s) AND status = 'active' AND client_id IS NULL", (ids,))
    if len(rows) != len(ids):
        raise ValidationError("every user id must be an active staff user")
    return ids


def _v_condition(value, _row):
    if not isinstance(value, dict):
        raise ValidationError("must be a JSON object")
    unknown = sorted(set(value) - {"source"})
    if unknown:
        raise ValidationError(f"unsupported keys: {', '.join(unknown)}")
    if "source" in value and (not isinstance(value["source"], str) or not _SOURCE_RE.fullmatch(value["source"])):
        raise ValidationError("source must be a lowercase key such as website")
    return dict(value)


ASSIGNMENT_RULE_SPEC = EntitySpec(
    entity_type="assignment_rule",
    table="assignment_rules",
    module="crm",
    action="manage_settings",
    response_key="rule",
    fields={
        "name": FieldSpec(v_text(2, 120)),
        "strategy": FieldSpec(v_choice(("round_robin", "load_balance"))),
        "user_pool": FieldSpec(_v_user_pool),
        "condition_json": FieldSpec(_v_condition),
        "is_active": FieldSpec(v_bool),
    },
)


@crm_bp.route("/crm/api/assignment-rules", methods=["GET"])
@require_module("crm", "manage_settings")
@require_quick_wins
def api_list_assignment_rules():
    rows = query_all("SELECT * FROM assignment_rules ORDER BY module, id")
    return jsonify({"ok": True, "rules": [jsonable(r) for r in rows]})


@crm_bp.route("/crm/api/assignment-rules/<int:rule_id>", methods=["PATCH"])
@require_module("crm", "manage_settings")
@require_quick_wins
def api_update_assignment_rule(rule_id: int):
    try:
        body, status = patch_entity(ASSIGNMENT_RULE_SPEC, rule_id, get_json_object(), g.current_user)
    except EditError as exc:
        return exc.response()
    return jsonify(body), status


@crm_bp.route("/crm/meetings")
@require_module("crm", "view")
def crm_meetings_page():
    status_filter = clean_text(request.args.get("status") or "", 30, keep_newlines=False).lower()
    params: list = []
    where_sql = ""
    if status_filter in ("scheduled", "canceled", "no_show", "completed"):
        where_sql = "WHERE m.status = %s"
        params.append(status_filter)
    rows = query_all(
        f"""
        SELECT m.*, p.full_name AS person_name, p.email AS person_email,
               o.name AS org_name, COALESCE(NULLIF(l.brand_name, ''), l.lead_name) AS lead_title, l.stage AS lead_stage,
               u.full_name AS host_name
        FROM meetings m
        LEFT JOIN crm_people p ON p.id = m.person_id
        LEFT JOIN organizations o ON o.id = m.organization_id
        LEFT JOIN leads l ON l.id = m.lead_id
        LEFT JOIN users u ON u.id = m.host_user_id
        {where_sql}
        ORDER BY m.starts_at DESC, m.id DESC
        LIMIT 100
        """,  # nosec B608  # where_sql is a static filter clause matching allowlisted status
        params,
    )
    return render_template("crm_meetings.html", meetings=rows, status_filter=status_filter)


@crm_bp.route("/crm/api/meetings", methods=["GET"])
@require_module("crm", "view")
def api_list_meetings():
    rows = query_all(
        """
        SELECT m.*, p.full_name AS person_name, p.email AS person_email,
               o.name AS org_name, COALESCE(NULLIF(l.brand_name, ''), l.lead_name) AS lead_title, u.full_name AS host_name
        FROM meetings m
        LEFT JOIN crm_people p ON p.id = m.person_id
        LEFT JOIN organizations o ON o.id = m.organization_id
        LEFT JOIN leads l ON l.id = m.lead_id
        LEFT JOIN users u ON u.id = m.host_user_id
        ORDER BY m.starts_at DESC, m.id DESC
        LIMIT 100
        """
    )
    return jsonify({"ok": True, "meetings": [jsonable(r) for r in rows]})


@crm_bp.route("/crm/api/meetings/<int:meeting_id>/outcome", methods=["POST"])
@require_module("crm", "edit")
def api_log_meeting_outcome(meeting_id: int):
    from app.scheduling_service import log_meeting_outcome

    data = get_json_object()
    try:
        updated = log_meeting_outcome(meeting_id, g.current_user["id"], data)
    except ValidationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    return jsonify({"ok": True, "meeting": jsonable(updated)})


# ---------------------------------------------------------------------------
# ERP v3 Phase 5: Unified CRM v3 APIs (Deal Board, 3-Col Records, Views, CSV Import/Export)
# ---------------------------------------------------------------------------

def _csv_cell_safe(val):
    if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
        return val
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@crm_bp.route("/crm/api/v3/deals/board", methods=["GET"])
@require_module("crm", "view")
def api_v3_deals_board():
    from app.crm_service import get_deal_board_v3

    pid = request.args.get("pipeline_id", type=int)
    board = get_deal_board_v3(g.current_user, pipeline_id=pid)
    return jsonify({"ok": True, "pipeline": jsonable(board["pipeline"]), "stages": jsonable(board["stages"]), "deals": jsonable(board["deals"])})


@crm_bp.route("/crm/api/v3/deals/<int:deal_id>/move", methods=["POST"])
@require_module("crm", "edit")
def api_v3_move_deal(deal_id: int):
    from app.crm_service import check_deal_move_requirements, move_lead

    lead = query_one("SELECT id, owner_id FROM leads WHERE id = %s", (deal_id,))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Deal not found"}), 404
    data = get_json_object()
    to_stage = str(data.get("stage") or data.get("to_stage") or "").strip()
    if not to_stage:
        return jsonify({"error": "stage is required"}), 400
    try:
        missing_fields, needs_next = check_deal_move_requirements(deal_id, to_stage, data)
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    if missing_fields or needs_next:
        parts: list[str] = []
        if missing_fields:
            parts.append(f"requires: {', '.join(missing_fields)}")
        if needs_next:
            parts.append("requires next_action")
        return jsonify({
            "ok": False,
            "error": f"Stage '{to_stage}' " + "; ".join(parts),
            "code": "missing_required_fields",
            "missing_fields": missing_fields,
            "requires_next_action": needs_next,
        }), 422

    updates = dict(data.get("fields") if isinstance(data.get("fields"), dict) else {})
    for k in ("organization_id", "estimated_budget", "lost_reason", "primary_person_id"):
        if k in data and k not in updates:
            updates[k] = data[k]
    try:
        moved = move_lead(
            deal_id,
            to_stage,
            g.current_user["id"],
            next_action=data.get("next_action"),
            next_action_due=data.get("next_action_due"),
            field_updates=updates,
        )
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc), "code": "stage_guardrail"}), 422
    return jsonify({"ok": True, "deal": jsonable(moved)})


@crm_bp.route("/crm/api/v3/records/<kind>/<int:record_id>", methods=["GET", "PATCH"])
@require_login
def api_v3_record_detail(kind: str, record_id: int):
    from app.crm_service import get_record_v3, patch_record_v3

    k = (kind or "").strip().lower()
    req_mod = "clients" if k == "client" else "crm"
    if request.method == "GET":
        if not has_permission(g.current_user, req_mod, "view"):
            return jsonify({"error": "Forbidden"}), 403
        try:
            rec = get_record_v3(g.current_user, k, record_id)
        except ValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        if not rec:
            return jsonify({"error": f"{k} not found"}), 404
        return jsonify({"ok": True, **jsonable(rec)})

    if not has_permission(g.current_user, req_mod, "edit"):
        return jsonify({"error": "Forbidden"}), 403
    try:
        updated = patch_record_v3(g.current_user, k, record_id, get_json_object())
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "record": jsonable(updated)})


@crm_bp.route("/crm/api/v3/records/<kind>/<int:record_id>/log-call", methods=["POST"])
@require_module("crm", "edit")
def api_v3_record_log_call(kind: str, record_id: int):
    from app.crm_service import log_record_call

    try:
        act = log_record_call(g.current_user, kind, record_id, get_json_object())
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "activity": jsonable(act)}), 201


@crm_bp.route("/crm/api/v3/contacts", methods=["GET"])
@require_module("crm", "view")
def api_v3_contacts_list():
    from app.crm_service import list_contacts_v3

    kind = (request.args.get("kind") or "lead").strip().lower()
    if kind not in ("lead", "person"):
        return jsonify({"error": "kind must be 'lead' or 'person'"}), 400
    rows = list_contacts_v3(
        g.current_user,
        kind=kind,
        q=request.args.get("q") or "",
        stage=request.args.get("stage") or "",
        owner_id=request.args.get("owner_id", type=int),
        lifecycle=request.args.get("lifecycle") or "",
        logic=request.args.get("logic") or "and",
        limit=request.args.get("limit", type=int) or 200,
    )
    return jsonify({"ok": True, "kind": kind, "rows": jsonable(rows)})


@crm_bp.route("/crm/api/v3/views", methods=["GET", "POST"])
@require_module("crm", "view")
def api_v3_crm_views():
    user = g.current_user
    if request.method == "GET":
        rows = query_all(
            """
            SELECT * FROM saved_views
            WHERE module_key = 'crm'
              AND (owner_user_id = %s OR visibility = 'everyone' OR (visibility = 'role' AND shared_role_id = %s))
              AND COALESCE(config_json ->> 'kind', '') <> 'youtube_search'
            ORDER BY is_default_for_owner DESC, id DESC
            """,
            (user["id"], user.get("role_id")),
        )
        return jsonify({"ok": True, "views": jsonable(rows)})

    data = get_json_object()
    name = clean_text(data.get("name"), 80, keep_newlines=False)
    if not name:
        return jsonify({"error": "name is required"}), 400
    vtype = str(data.get("view_type") or "table").strip().lower()
    if vtype not in ("board", "list", "table"):
        return jsonify({"error": "view_type must be board, list, or table"}), 400
    vis = str(data.get("visibility") or "private").strip().lower()
    if vis not in ("private", "role", "everyone"):
        return jsonify({"error": "Invalid visibility"}), 400
    if vis in ("role", "everyone") and not has_permission(user, "crm", "manage_settings"):
        return jsonify({"error": "Sharing views requires crm.manage_settings"}), 403
    shared_role_id = bounded_int(data.get("shared_role_id"), 1, 10_000_000) if vis == "role" else None
    if vis == "role" and not shared_role_id:
        return jsonify({"error": "shared_role_id required for role visibility"}), 400
    cfg = data.get("config_json") if isinstance(data.get("config_json"), dict) else {}
    is_def = bool(data.get("is_default_for_owner", False))
    with db_cursor(commit=True) as cur:
        if is_def:
            cur.execute("UPDATE saved_views SET is_default_for_owner = FALSE WHERE owner_user_id = %s AND module_key = 'crm' AND view_type = %s", (user["id"], vtype))
        cur.execute(
            """
            INSERT INTO saved_views (module_key, view_type, name, owner_user_id, visibility, shared_role_id, config_json, is_default_for_owner)
            VALUES ('crm', %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (vtype, name, user["id"], vis, shared_role_id, Jsonb(cfg), is_def),
        )
        sv = cur.fetchone()
        log_audit("crm_saved_view_created", "saved_view", sv["id"], new_data={"name": name, "view_type": vtype}, cur=cur)
    return jsonify({"ok": True, "view": jsonable(sv)}), 201


@crm_bp.route("/crm/api/v3/views/<int:view_id>", methods=["DELETE"])
@require_module("crm", "view")
def api_v3_delete_crm_view(view_id: int):
    sv = query_one("SELECT * FROM saved_views WHERE id = %s AND module_key = 'crm'", (view_id,))
    if not sv:
        return jsonify({"error": "Saved view not found"}), 404
    if sv["owner_user_id"] != g.current_user["id"] and not has_permission(g.current_user, "crm", "manage_settings"):
        return jsonify({"error": "Forbidden"}), 403
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM saved_views WHERE id = %s", (view_id,))
    return jsonify({"ok": True})


@crm_bp.route("/crm/api/v3/contacts/import-preview", methods=["POST"])
@require_module("crm", "create")
def api_v3_import_preview():
    from app.crm_service import preview_contacts_csv_import

    try:
        res = preview_contacts_csv_import(get_json_object())
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(res)


@crm_bp.route("/crm/export.csv", methods=["GET"])
@require_module("crm", "export")
def crm_export_csv():
    import csv
    import io

    kind = (request.args.get("kind") or "leads").strip().lower()
    if kind not in ("leads", "people", "organizations"):
        return jsonify({"error": "kind must be leads, people, or organizations"}), 400

    buf = io.StringIO()
    w = csv.writer(buf)
    if kind == "leads":
        lead_where, lead_params = _lead_scope("l")
        rows = query_all(
            f"""
            SELECT l.id, l.lead_name, l.brand_name, l.contact_email, l.stage, l.estimated_budget, l.currency, l.source, l.next_action, u.full_name AS owner_name
            FROM leads l LEFT JOIN users u ON u.id = l.owner_id
            WHERE {lead_where}
            ORDER BY l.id DESC LIMIT 2000
            """,  # nosec B608  # lead_where is a fixed literal from lead_visibility_clause
            lead_params,
        )
        w.writerow(["ID", "Deal Name", "Brand", "Email", "Stage", "Estimated Budget", "Currency", "Source", "Next Action", "Owner"])
        for r in rows:
            w.writerow([_csv_cell_safe(r[k]) for k in ("id", "lead_name", "brand_name", "contact_email", "stage", "estimated_budget", "currency", "source", "next_action", "owner_name")])
    elif kind == "people":
        rows = query_all("SELECT id, full_name, email, phone, role_title, consent_basis FROM crm_people WHERE merged_into_id IS NULL ORDER BY id DESC LIMIT 2000")
        w.writerow(["ID", "Full Name", "Email", "Phone", "Role", "Consent Basis"])
        for r in rows:
            w.writerow([_csv_cell_safe(r[k]) for k in ("id", "full_name", "email", "phone", "role_title", "consent_basis")])
    else:
        from app.crm_service import list_organizations

        rows = list_organizations(g.current_user, limit=500)
        w.writerow(["ID", "Organization", "Kind", "Lifecycle", "Domain", "Niche", "Subscribers", "Owner"])
        for r in rows:
            w.writerow([_csv_cell_safe(r[k]) for k in ("id", "name", "kind", "lifecycle", "primary_domain", "niche", "subscriber_count", "owner_name")])

    with db_cursor(commit=True) as cur:
        log_audit("crm_exported", "crm", 0, new_data={"kind": kind, "rows": len(rows)}, cur=cur)

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=storyzenic-crm-{kind}.csv"},
    )


@crm_bp.route("/crm/api/v3/proposals/<int:proposal_id>/sign", methods=["POST"])
@require_module("crm", "edit")
def api_v3_sign_proposal(proposal_id: int):
    """Record proposal acceptance/signature and fire proposal.signed automation trigger (Chain A)."""
    from app.automation_engine import trigger_automations
    from app.crm_service import is_crm_v3

    prop = query_one("SELECT * FROM proposals WHERE id = %s", (proposal_id,))
    if not prop:
        return jsonify({"error": "Proposal not found"}), 404
    lead = query_one("SELECT id, owner_id, organization_id FROM leads WHERE id = %s", (prop["lead_id"],))
    if not lead or not lead_in_scope(g.current_user, lead):
        return jsonify({"error": "Proposal not found"}), 404
    if prop["status"] == "declined":
        return jsonify({"error": "Declined proposal cannot be signed"}), 409

    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE proposals SET status = CASE WHEN status IN ('draft', 'sent') THEN 'accepted' ELSE status END WHERE id = %s RETURNING *",
            (proposal_id,),
        )
        updated = cur.fetchone()
        log_audit("proposal_signed_v3", "proposal", proposal_id, new_data={"status": updated["status"]}, cur=cur)

    runs: list[int] = []
    if is_crm_v3():
        runs = trigger_automations(
            "proposal.signed",
            {
                "entity_type": "proposal",
                "entity_id": proposal_id,
                "proposal_id": proposal_id,
                "lead_id": prop["lead_id"],
                "billing_type": prop["billing_type"],
                "currency": prop["currency"],
                "proposal": {"id": proposal_id, "title": prop["title"]},
                "lead": {"id": prop["lead_id"]},
            },
            idempotency_key_base=f"proposal.signed:{proposal_id}",
        )
    return jsonify({"ok": True, "proposal": jsonable(updated), "automation_runs": runs})
