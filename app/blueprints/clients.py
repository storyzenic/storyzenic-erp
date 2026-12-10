"""Clients & Versioned Contracts blueprint."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import uuid
from typing import Any

from flask import Blueprint, g, jsonify, render_template

from app.approvals import create_approval_request
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission, is_superadmin_user, require_module
from app.settings_engine import get_setting
from app.safe_input import (
    bounded_int,
    clean_email,
    clean_text,
    json_body,
    register_input_error_handlers,
)
from app.utils import d2, get_json_object
from app.edit_framework import (
    EditError,
    EntitySpec,
    FieldSpec,
    editable_fields,
    field_history,
    jsonable,
    patch_entity,
    v_choice,
    v_int,
    v_text,
)
from app.entity_access import can_access_entity
from app.quick_wins import require_quick_wins
from app.safe_input import ValidationError

clients_bp = Blueprint("clients", __name__)
register_input_error_handlers(clients_bp)
LIST_LIMIT = 500


@clients_bp.route("/clients")
@require_module("clients", "view")
def clients_home():
    clients = query_all("SELECT * FROM clients ORDER BY company_name LIMIT %s", (LIST_LIMIT,))
    contracts = query_all(
        """
        SELECT c.*, cl.company_name,
               cv.id AS version_id, cv.version_number, cv.billing_type, cv.monthly_fee, cv.currency,
               cv.monthly_deliverables, cv.included_revisions, cv.extra_revision_fee,
               cv.sla_turnaround_hours, cv.rollover_rule, cv.retainer_credits_remaining
        FROM contracts c
        JOIN clients cl ON cl.id = c.client_id
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        ORDER BY c.id DESC
        LIMIT %s
        """,
        (LIST_LIMIT,),
    )
    versions_history = query_all(
        """
        SELECT cv.*, c.contract_code
        FROM contract_versions cv
        JOIN contracts c ON c.id = cv.contract_id
        ORDER BY cv.contract_id DESC, cv.version_number DESC
        LIMIT %s
        """,
        (LIST_LIMIT * 4,),
    )
    from app.analytics_service import compute_retainer_health
    retainer_burn = {r["contract_code"]: r for r in compute_retainer_health()["retainer_health"]}
    style_memory = query_all(
        """
        SELECT csm.*, cl.company_name, u.full_name AS author_name
        FROM client_style_memory csm
        JOIN clients cl ON cl.id = csm.client_id
        LEFT JOIN users u ON u.id = csm.created_by
        WHERE csm.is_active = TRUE AND csm.review_status <> 'rejected'
        ORDER BY cl.company_name, csm.id DESC
        """
    )
    client_comms = query_all(
        """
        SELECT cm.*, u.full_name AS author_name
        FROM chatter_messages cm
        LEFT JOIN users u ON u.id = cm.author_id
        WHERE cm.entity_type IN ('client', 'contract')
        ORDER BY cm.created_at DESC
        LIMIT 30
        """
    )
    return render_template(
        "clients.html",
        clients=clients,
        contracts=contracts,
        versions_history=versions_history,
        retainer_burn=retainer_burn,
        style_memory=style_memory,
        client_comms=client_comms,
    )


@clients_bp.route("/clients/api/clients", methods=["POST"])
@require_module("clients", "create")
def api_create_client():
    data = json_body()
    company = clean_text(data.get("company_name"), 200, keep_newlines=False)
    if not company:
        return jsonify({"error": "company_name is required"}), 400
    email = clean_email(data.get("primary_email"))
    if email is None:
        return jsonify({"error": "primary_email must be a single valid e-mail address"}), 400
    currency = clean_text(data.get("billing_currency") or "USD", 3, keep_newlines=False).upper()
    if currency not in ALLOWED_CONTRACT_CURRENCIES:
        return jsonify({"error": "billing_currency must be one of USD, EUR, GBP, BDT"}), 400
    terms_days = bounded_int(data.get("payment_terms_days"), 0, 365, default=7)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO clients (company_name, primary_contact_name, primary_email, primary_phone, billing_currency, payment_terms_days, hide_editor_names)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                company,
                clean_text(data.get("primary_contact_name"), 200, keep_newlines=False),
                email,
                clean_text(data.get("primary_phone"), 40, keep_newlines=False),
                currency,
                terms_days,
                bool(data.get("hide_editor_names", get_setting("clients", "hide_editor_names_default", True))),
            ),
        )
        client = cur.fetchone()
        log_audit("client_created", "client", client["id"], new_data={"company_name": company}, cur=cur)
    return jsonify({"ok": True, "client": client}), 201


@clients_bp.route("/clients/api/contracts", methods=["POST"])
@require_module("clients", "create")
def api_create_contract():
    """Direct contract creation is Super Admin / accounts / clients.approve only; everyone else converts a client-accepted proposal."""
    if not (is_superadmin_user(g.current_user) or has_permission(g.current_user, "clients", "approve") or has_permission(g.current_user, "accounting", "view")):
        return jsonify({"error": "Only owner/accounts can create contracts directly; convert an accepted proposal instead"}), 403
    data = json_body()
    client_id = bounded_int(data.get("client_id"), 1, 2_147_483_647)
    if not query_one("SELECT id FROM clients WHERE id = %s", (client_id,)):
        return jsonify({"error": "Client not found"}), 404

    code = clean_text(data.get("contract_code"), 60, keep_newlines=False) or f"CTR-{client_id}-{uuid.uuid4().hex[:4].upper()}"
    title = clean_text(data.get("title"), 200, keep_newlines=False) or "Production Retainer"
    try:
        vals = _contract_version_values(
            {
                "billing_type": data.get("billing_type", "retainer"),
                "monthly_fee": data.get("monthly_fee", 2000),
                "currency": data.get("currency", "USD"),
                "monthly_deliverables": data.get("monthly_deliverables", 4),
                "included_revisions": data.get("included_revisions", 2),
                "extra_revision_fee": data.get("extra_revision_fee", 150),
                "sla_turnaround_hours": data.get("sla_turnaround_hours", 48),
                "rollover_rule": data.get("rollover_rule", "none"),
                "terms_notes": data.get("terms_notes"),
            },
            None,
        )
    except (ValueError, TypeError, InvalidOperation) as exc:
        return jsonify({"error": f"Invalid contract values: {exc}"}), 400
    if query_one("SELECT id FROM contracts WHERE contract_code = %s", (code,)):
        return jsonify({"error": "contract_code already exists"}), 409
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO contracts (client_id, contract_code, title, current_version, status) VALUES (%s, %s, %s, 1, 'active') RETURNING id",
            (client_id, code, title),
        )
        cid = cur.fetchone()["id"]
        cur.execute(
            """
            INSERT INTO contract_versions
                (contract_id, version_number, billing_type, monthly_fee, currency, monthly_deliverables,
                 included_revisions, extra_revision_fee, sla_turnaround_hours, rollover_rule, retainer_credits_remaining, terms_notes, created_by)
            VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                cid, vals["billing_type"], vals["monthly_fee"], vals["currency"], vals["monthly_deliverables"],
                vals["included_revisions"], vals["extra_revision_fee"], vals["sla_turnaround_hours"], vals["rollover_rule"],
                vals["retainer_credits_remaining"], vals["terms_notes"], g.current_user["id"],
            ),
        )
        ver = cur.fetchone()
        log_audit("contract_created", "contract", cid, new_data={"code": code, "version": 1, "monthly_fee": str(vals["monthly_fee"])}, cur=cur)
    return jsonify({"ok": True, "contract_id": cid, "version": ver}), 201


COMMERCIAL_TERM_FIELDS = (
    "billing_type", "monthly_fee", "currency", "extra_revision_fee",
    "included_revisions", "monthly_deliverables", "sla_turnaround_hours", "rollover_rule",
)
CONTRACT_BILLING_TYPES = ("retainer", "package")
CONTRACT_ROLLOVER_RULES = ("none", "cap_2", "full")
MAX_CONTRACT_MONEY = Decimal("10000000")
ALLOWED_CONTRACT_CURRENCIES = ("USD", "EUR", "GBP", "BDT")


def _contract_version_values(data: dict, prev: dict | None) -> dict:
    """Build the next contract version's values; retainer credits are always carried forward, never client-supplied."""
    def pick(key, default):
        return data.get(key) if data.get(key) is not None else (prev[key] if prev else default)

    def whole(key, default, lo, hi):
        return bounded_int(pick(key, default), lo, hi)

    vals = {
        "billing_type": str(pick("billing_type", "retainer")),
        "monthly_fee": d2(pick("monthly_fee", 0)),
        "currency": str(pick("currency", "USD")).strip().upper(),
        "monthly_deliverables": whole("monthly_deliverables", 4, 0, 1000),
        "included_revisions": whole("included_revisions", 2, 0, 50),
        "extra_revision_fee": d2(pick("extra_revision_fee", 150)),
        "sla_turnaround_hours": whole("sla_turnaround_hours", 48, 1, 24 * 60),
        "rollover_rule": str(pick("rollover_rule", "none")),
        "terms_notes": clean_text(data.get("terms_notes"), 2000),
    }
    vals["retainer_credits_remaining"] = int(prev["retainer_credits_remaining"]) if prev else vals["monthly_deliverables"]
    if vals["currency"] not in ALLOWED_CONTRACT_CURRENCIES:
        raise ValueError("currency must be one of USD, EUR, GBP, BDT")
    if vals["billing_type"] not in CONTRACT_BILLING_TYPES:
        raise ValueError("billing_type must be retainer or package")
    if vals["rollover_rule"] not in CONTRACT_ROLLOVER_RULES:
        raise ValueError("rollover_rule must be none, cap_2 or full")
    if vals["monthly_fee"] < 0 or vals["extra_revision_fee"] < 0:
        raise ValueError("monthly_fee and extra_revision_fee must not be negative")
    if vals["monthly_fee"] > MAX_CONTRACT_MONEY or vals["extra_revision_fee"] > MAX_CONTRACT_MONEY:
        raise ValueError("monthly_fee and extra_revision_fee are out of range")
    return vals


def execute_contract_version(cur, contract_id: int, vals: dict, created_by: int | None) -> dict:
    """Insert the next immutable contract version while holding the contract row lock."""
    cur.execute("SELECT * FROM contracts WHERE id = %s FOR UPDATE", (contract_id,))
    ctr = cur.fetchone()
    if not ctr:
        raise ValueError("Contract not found")
    next_ver = ctr["current_version"] + 1
    cur.execute(
        """
        INSERT INTO contract_versions
            (contract_id, version_number, billing_type, monthly_fee, currency, monthly_deliverables,
             included_revisions, extra_revision_fee, sla_turnaround_hours, rollover_rule,
             retainer_credits_remaining, terms_notes, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            contract_id, next_ver, vals["billing_type"], vals["monthly_fee"], vals["currency"], vals["monthly_deliverables"],
            vals["included_revisions"], vals["extra_revision_fee"], vals["sla_turnaround_hours"], vals["rollover_rule"],
            vals["retainer_credits_remaining"], vals["terms_notes"], created_by,
        ),
    )
    ver = cur.fetchone()
    cur.execute("UPDATE contracts SET current_version = %s WHERE id = %s", (next_ver, contract_id))
    return ver


@clients_bp.route("/clients/api/contracts/<int:contract_id>/versions", methods=["POST"])
@require_module("clients", "edit")
def api_add_contract_version(contract_id: int):
    """Add an immutable new contract version; commercial-term changes need dual-control approval."""
    data = json_body()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM contracts WHERE id = %s FOR UPDATE", (contract_id,))
        ctr = cur.fetchone()
        if not ctr:
            return jsonify({"error": "Contract not found"}), 404
        cur.execute(
            "SELECT * FROM contract_versions WHERE contract_id = %s AND version_number = %s",
            (contract_id, ctr["current_version"]),
        )
        prev = cur.fetchone()
        try:
            vals = _contract_version_values(data, prev)
        except (ValueError, TypeError, InvalidOperation) as exc:
            return jsonify({"error": f"Invalid contract version values: {exc}"}), 400
        commercial_change = prev is None or any(
            (d2(prev[k]) != vals[k]) if k in ("monthly_fee", "extra_revision_fee") else (prev[k] != vals[k])
            for k in COMMERCIAL_TERM_FIELDS
        )
        if commercial_change and prev is not None:
            reason = clean_text(data.get("reason"), 500, keep_newlines=False)
            if not reason:
                return jsonify({"error": "A reason is required: changing commercial terms (fees, billing, revisions, deliverables, SLA, rollover) needs dual-control approval"}), 400
            approval_id = create_approval_request(
                entity_type="contract_version",
                entity_id=contract_id,
                action_type="contract_terms_change",
                payload={k: (str(v) if isinstance(v, Decimal) else v) for k, v in vals.items()},
                reason=reason,
                creator_id=g.current_user["id"],
                cur=cur,
            )
            return jsonify({"ok": True, "approval_required": True, "approval_id": approval_id, "status": "pending"}), 202
        ver = execute_contract_version(cur, contract_id, vals, g.current_user["id"])
        log_audit(
            "contract_version_added", "contract", contract_id,
            old_data={"version": ctr["current_version"]}, new_data={"version": ver["version_number"]}, cur=cur,
        )
    return jsonify({"ok": True, "version": ver}), 201


@clients_bp.route("/clients/api/contract-versions/<int:version_id>/retainer-adjust", methods=["POST"])
@require_module("clients", "edit")
def api_request_retainer_adjustment(version_id: int):
    """Retainer credit adjustment requires Dual-Control approval."""
    data = json_body()
    try:
        delta = int(data.get("delta_credits", 0))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "delta_credits must be an integer"}), 400
    reason = clean_text(data.get("reason"), 500, keep_newlines=False)
    if delta == 0 or not reason:
        return jsonify({"error": "Non-zero delta_credits and reason are required"}), 400
    if abs(delta) > 1000:
        return jsonify({"error": "delta_credits must be between -1000 and 1000"}), 400
    ver = query_one(
        """
        SELECT cv.id, cv.retainer_credits_remaining, cv.version_number, c.current_version
        FROM contract_versions cv JOIN contracts c ON c.id = cv.contract_id WHERE cv.id = %s
        """,
        (version_id,),
    )
    if not ver:
        return jsonify({"error": "Contract version not found"}), 404
    if ver["version_number"] != ver["current_version"]:
        return jsonify({"error": "Only the current contract version can be adjusted"}), 409
    if int(ver["retainer_credits_remaining"]) + delta < 0:
        return jsonify({"error": "Adjustment would drive remaining credits below zero"}), 400

    approval_id = create_approval_request(
        entity_type="retainer_adjustment",
        entity_id=version_id,
        action_type="retainer_credit_adjustment",
        payload={"delta_credits": delta},
        reason=reason,
        creator_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "approval_id": approval_id, "status": "pending"}), 201


@clients_bp.route("/clients/api/<int:client_id>/style-memory", methods=["GET"])
@require_module("clients", "view")
def api_get_style_memory(client_id: int):
    rules = query_all(
        "SELECT id, category, rule_title, content, source, review_status, updated_at FROM client_style_memory WHERE client_id = %s AND is_active = TRUE AND review_status <> 'rejected' ORDER BY id DESC",
        (client_id,),
    )
    return jsonify({"client_id": client_id, "rules": rules})


@clients_bp.route("/clients/api/<int:client_id>/style-memory", methods=["POST"])
@require_module("clients", "edit")
def api_add_style_memory(client_id: int):
    if not query_one("SELECT id FROM clients WHERE id = %s", (client_id,)):
        return jsonify({"error": "Client not found"}), 404
    data = json_body()
    title = clean_text(data.get("rule_title"), 200, keep_newlines=False)
    content = clean_text(data.get("content"), 2000)
    cat = clean_text(data.get("category") or "editing", 40, keep_newlines=False).lower()
    if cat not in ("hook", "pacing", "fonts", "color", "audio", "brand_do_dont", "editing"):
        cat = "editing"
    if not title or not content:
        return jsonify({"error": "rule_title and content are required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO client_style_memory (client_id, category, rule_title, content, source, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (client_id, cat, title, content, "manual", g.current_user["id"]),
        )
        rule = cur.fetchone()
        log_audit("style_memory_added", "client", client_id, new_data={"category": cat, "rule_title": title}, cur=cur)
    return jsonify({"ok": True, "rule": rule}), 201


@clients_bp.route("/clients/api/style-memory/<int:rule_id>/review", methods=["POST"])
@require_module("clients", "edit")
def api_review_style_memory(rule_id: int):
    """Human approval gate for agent-proposed style rules (never reachable with an MCP bearer token)."""
    decision = clean_text(json_body().get("decision"), 10, keep_newlines=False).lower()
    if decision not in ("approve", "reject"):
        return jsonify({"error": "decision must be approve or reject"}), 400
    new_status = "approved" if decision == "approve" else "rejected"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE client_style_memory
            SET review_status = %s, reviewed_by = %s, reviewed_at = NOW(), updated_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND review_status = 'pending' AND is_active = TRUE
            RETURNING id, client_id
            """,
            (new_status, g.current_user["id"], rule_id),
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Pending rule not found"}), 404
        log_audit("style_memory_reviewed", "client", row["client_id"], new_data={"rule_id": rule_id, "decision": new_status}, cur=cur)
    return jsonify({"ok": True, "review_status": new_status})


@clients_bp.route("/clients/api/style-memory/<int:rule_id>/delete", methods=["POST"])
@require_module("clients", "edit")
def api_archive_style_memory(rule_id: int):
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE client_style_memory SET is_active = FALSE, updated_at = (NOW() AT TIME ZONE 'UTC') WHERE id = %s RETURNING id", (rule_id,))
        row = cur.fetchone()
        if row:
            log_audit("style_memory_archived", "style_memory", rule_id, cur=cur)
    if not row:
        return jsonify({"error": "Rule not found"}), 404
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# ERP v3 Phase 0: client inline edit (QUICK_WINS_V3=on). Billing fields need accounting.edit on top of clients.edit.
# Clients hold no bank details; contract terms stay versioned through the contract_version approval.
# ---------------------------------------------------------------------------

def _v_client_email(value: Any, _row: dict) -> str:
    email = clean_email(value) if isinstance(value, str) else None
    if not email:
        raise ValidationError("must be a single valid e-mail address")
    return email


CLIENT_SPEC = EntitySpec(
    entity_type="client",
    table="clients",
    module="clients",
    access_type="client",
    response_key="client",
    fields={
        "company_name": FieldSpec(v_text(1, 200)),
        "primary_contact_name": FieldSpec(v_text(0, 200)),
        "primary_email": FieldSpec(_v_client_email),
        "primary_phone": FieldSpec(v_text(0, 40)),
        "status": FieldSpec(v_choice(("active", "paused", "churned"))),
        "billing_currency": FieldSpec(lambda v, _r: v_choice(("usd", "eur", "gbp", "bdt"))(v, _r).upper(), permission=("accounting", "edit")),
        "payment_terms_days": FieldSpec(v_int(0, 365), permission=("accounting", "edit")),
    },
)


@clients_bp.route("/clients/api/clients/<int:client_id>", methods=["GET"])
@require_module("clients", "view")
@require_quick_wins
def api_get_client(client_id: int):
    client = query_one("SELECT * FROM clients WHERE id = %s", (client_id,))
    if not client:
        return jsonify({"error": "Client not found", "code": "not_found"}), 404
    if not can_access_entity(g.current_user, "client", client_id):
        return jsonify({"error": "Forbidden: record is outside your assigned scope", "code": "forbidden_scope"}), 403
    return jsonify({
        "ok": True,
        "client": jsonable(client),
        "editable_fields": editable_fields(CLIENT_SPEC, client, client_id, g.current_user),
        "history": field_history("client", client_id),
    })


@clients_bp.route("/clients/api/clients/<int:client_id>", methods=["PATCH"])
@require_module("clients", "edit")
@require_quick_wins
def api_update_client(client_id: int):
    try:
        body, status = patch_entity(CLIENT_SPEC, client_id, get_json_object(), g.current_user)
    except EditError as exc:
        return exc.response()
    return jsonify(body), status
