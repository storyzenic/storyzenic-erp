"""Dual-Control Approvals Engine (creator_id != approver_id enforced in app + DB)."""
from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one


class DualControlViolation(ValueError):
    """Raised when a creator attempts to approve or reject their own request."""


_SENSITIVE_AUDIT_KEYS = {"bank_account_number", "bank_routing_number", "wallet_number"}


def _redact_sensitive_fields(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in payload.items():
        if k in _SENSITIVE_AUDIT_KEYS and v:
            s = str(v).strip()
            out[k] = ("****" + s[-4:]) if len(s) > 4 else "****"
        else:
            out[k] = v
    return out


def create_approval_request(
    entity_type: str,
    entity_id: int | None,
    action_type: str,
    payload: dict[str, Any],
    reason: str,
    creator_id: int,
    commit: bool = True,
) -> int:
    with db_cursor(commit=commit) as cur:
        cur.execute(
            """
            INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, reason, creator_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (entity_type, entity_id, action_type, Jsonb(payload), reason, creator_id),
        )
        approval_id = cur.fetchone()["id"]

    log_audit(
        action="approval_requested",
        entity_type=entity_type,
        entity_id=entity_id or approval_id,
        new_data={
            "approval_id": approval_id,
            "action_type": action_type,
            "reason": reason,
            "payload": _redact_sensitive_fields(payload),
        },
        actor_id=creator_id,
        commit=commit,
    )
    push_notification(
        title=f"Approval Needed: {action_type.replace('_', ' ').title()}",
        body=reason or f"{entity_type} #{entity_id}",
        link="/admin#approvals",
        severity="warn",
        role_code="owner",
        commit=commit,
    )
    return approval_id


def decide_approval(
    approval_id: int,
    approver_id: int,
    decision: str,
    decision_note: str = "",
) -> dict[str, Any]:
    if decision not in ("approved", "rejected"):
        raise ValueError("Decision must be 'approved' or 'rejected'")

    row = query_one("SELECT * FROM approvals WHERE id = %s", (approval_id,))
    if not row:
        raise ValueError("Approval request not found")
    if row["status"] != "pending":
        raise ValueError(f"Approval already {row['status']}")
    if row["creator_id"] == approver_id:
        raise DualControlViolation("Dual-control violation: creator cannot approve or reject their own change")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE approvals
            SET status = %s, approver_id = %s, decision_note = %s, decided_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND status = 'pending' AND creator_id <> %s
            RETURNING *
            """,
            (decision, approver_id, decision_note, approval_id, approver_id),
        )
        updated = cur.fetchone()
        if not updated:
            raise DualControlViolation("Unable to decide approval (dual-control or concurrency conflict)")

        if decision == "approved":
            _apply_approved_payload(cur, updated, approver_id)
        elif decision == "rejected":
            _apply_rejected_payload(cur, updated, approver_id)

        log_audit(
            action=f"approval_{decision}",
            entity_type=updated["entity_type"],
            entity_id=updated["entity_id"] or approval_id,
            old_data={"status": "pending"},
            new_data={"status": decision, "approver_id": approver_id, "decision_note": decision_note},
            actor_id=approver_id,
            cur=cur,
        )
    return updated


def _apply_rejected_payload(cur: Any, approval: dict[str, Any], approver_id: int) -> None:
    """Propagate rejection to underlying dual-control entities so direct endpoints cannot bypass it."""
    etype = approval["entity_type"]
    eid = approval["entity_id"]
    if etype == "pay_item" and eid:
        cur.execute(
            """
            UPDATE pay_items
            SET status = 'voided', approver_id = %s, approved_at = NOW()
            WHERE id = %s AND status = 'pending'
            """,
            (approver_id, eid),
        )
    elif etype == "punch_correction" and eid:
        cur.execute(
            """
            UPDATE punch_corrections
            SET status = 'rejected', approver_id = %s, decided_at = NOW()
            WHERE id = %s AND status = 'pending'
            """,
            (approver_id, eid),
        )
    elif etype == "pay_profile" and eid:
        cur.execute(
            "UPDATE pay_profiles SET status = 'rejected', approved_by = %s WHERE id = %s AND status = 'pending'",
            (approver_id, eid),
        )


def _apply_approved_payload(cur: Any, approval: dict[str, Any], approver_id: int) -> None:
    """Apply payload when an approval is granted for supported dual-control entities."""
    etype = approval["entity_type"]
    eid = approval["entity_id"]
    payload = approval["payload_json"] or {}

    if etype == "employee_bank" and eid:
        from app.crypto_vault import encrypt_sensitive_field

        cur.execute(
            """
            UPDATE employees
            SET bank_name = COALESCE(%s, bank_name),
                bank_account_name = COALESCE(%s, bank_account_name),
                bank_account_number = COALESCE(%s, bank_account_number),
                bank_routing_number = COALESCE(%s, bank_routing_number),
                wallet_provider = COALESCE(%s, wallet_provider),
                wallet_number = COALESCE(%s, wallet_number),
                updated_at = NOW()
            WHERE id = %s
            """,
            (
                payload.get("bank_name"),
                payload.get("bank_account_name"),
                encrypt_sensitive_field(payload.get("bank_account_number")),
                encrypt_sensitive_field(payload.get("bank_routing_number")),
                payload.get("wallet_provider"),
                encrypt_sensitive_field(payload.get("wallet_number")),
                eid,
            ),
        )
    elif etype == "pay_profile" and eid:
        cur.execute(
            """
            UPDATE pay_profiles
            SET status = 'superseded', effective_to = CURRENT_DATE
            WHERE employee_id = %s AND status = 'active' AND id <> %s
            """,
            (payload.get("employee_id"), eid),
        )
        cur.execute(
            "UPDATE pay_profiles SET status = 'active', approved_by = %s WHERE id = %s",
            (approver_id, eid),
        )
    elif etype == "pay_item" and eid:
        cur.execute(
            """
            UPDATE pay_items
            SET status = 'approved', approver_id = %s, approved_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND status = 'pending'
            """,
            (approver_id, eid),
        )
    elif etype == "punch_correction" and eid:
        cur.execute(
            """
            UPDATE punch_corrections
            SET status = 'approved', approver_id = %s, decided_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND status = 'pending'
            RETURNING *
            """,
            (approver_id, eid),
        )
        pc = cur.fetchone()
        if pc:
            cur.execute(
                """
                INSERT INTO attendance_days (employee_id, work_date, first_in_utc, last_out_utc, worked_minutes, status, source)
                VALUES (
                    %s, %s, %s, %s,
                    GREATEST(0, EXTRACT(EPOCH FROM (COALESCE(%s, %s) - %s))::int / 60),
                    'present',
                    %s
                )
                ON CONFLICT (employee_id, work_date) DO UPDATE SET
                    first_in_utc = COALESCE(EXCLUDED.first_in_utc, attendance_days.first_in_utc),
                    last_out_utc = COALESCE(EXCLUDED.last_out_utc, attendance_days.last_out_utc),
                    worked_minutes = GREATEST(0, EXTRACT(EPOCH FROM (COALESCE(EXCLUDED.last_out_utc, attendance_days.last_out_utc) - COALESCE(EXCLUDED.first_in_utc, attendance_days.first_in_utc)))::int / 60),
                    status = 'present',
                    source = EXCLUDED.source,
                    updated_at = (NOW() AT TIME ZONE 'UTC')
                """,
                (
                    pc["employee_id"],
                    pc["work_date"],
                    pc["requested_in_utc"],
                    pc["requested_out_utc"],
                    pc["requested_out_utc"],
                    pc["requested_in_utc"],
                    pc["requested_in_utc"],
                    pc["correction_type"],
                ),
            )
    elif etype == "retainer_adjustment" and eid:
        delta = int(payload.get("delta_credits", 0))
        cur.execute(
            """
            UPDATE contract_versions
            SET retainer_credits_remaining = GREATEST(0, retainer_credits_remaining + %s)
            WHERE id = %s
            """,
            (delta, eid),
        )
    elif etype == "invoice_void" and eid:
        # Handled through accounting void helper on approval or flagged here
        from app.blueprints.accounting import execute_invoice_void

        execute_invoice_void(cur, eid, approver_id, approval["reason"] or payload.get("reason", "Approved void"))
    elif etype == "fx_settlement_override" and eid:
        from datetime import date
        from app.blueprints.accounting import execute_invoice_settlement
        from app.utils import d2

        amt_fx_raw = payload.get("amount_received_fx")
        res_payload, code = execute_invoice_settlement(
            cur,
            invoice_id=eid,
            channel=str(payload.get("channel") or "Wise"),
            pay_date=date.fromisoformat(str(payload.get("payment_date") or date.today().isoformat())),
            actual_bdt=d2(payload.get("actual_bdt_received")),
            fee_bdt=d2(payload.get("gateway_fee_bdt", 0)),
            amount_fx_input=d2(amt_fx_raw) if amt_fx_raw is not None else None,
            reference_code=str(payload.get("reference_code") or ""),
            actor_user_id=approver_id,
            allow_fx_variance_override=True,
        )
        if code >= 400:
            raise ValueError(res_payload.get("error") or "Unable to apply approved FX settlement override")


def list_pending_approvals() -> list[dict[str, Any]]:
    return query_all(
        """
        SELECT a.*, u.full_name AS creator_name, u.email AS creator_email
        FROM approvals a
        JOIN users u ON u.id = a.creator_id
        WHERE a.status = 'pending'
        ORDER BY a.created_at DESC
        """
    )
