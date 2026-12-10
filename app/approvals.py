"""Dual-Control Approvals Engine (creator_id != approver_id enforced in app + DB)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import timedelta
from typing import Any

from flask import current_app, has_app_context

from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all
from app.utils import today_dhaka, utc_now

APPROVAL_TTL_DAYS = 14
SETTINGS_ENTITY_TYPES = frozenset({"system_setting", "module_settings"})
SETTINGS_PENDING_CAP = 8


class DualControlViolation(ValueError):
    """Raised when a creator attempts to approve or reject their own request."""


class PendingApprovalConflict(Exception):
    """Another user already has a pending request with different content for the same entity/action.

    Accepts either the id of the blocking approval (a standard message is built) or a free-text message; `approval_id`
    is None when only a message is given.
    """

    def __init__(self, approval_or_message: int | str | None = None, approval_id: int | None = None):
        if isinstance(approval_or_message, int) and not isinstance(approval_or_message, bool):
            approval_id = approval_id if approval_id is not None else approval_or_message
            message = (
                f"A different request for this item is already pending approval (#{approval_id}); "
                "wait for it to be decided or ask its creator to cancel it"
            )
        else:
            message = approval_or_message or (
                "A different pending approval already exists for this item; wait for it to be decided or ask an approver to reject it."
            )
        super().__init__(message)
        self.approval_id = approval_id


_SENSITIVE_AUDIT_KEYS = {"bank_account_number", "bank_routing_number", "wallet_number"}

APPROVAL_ENTITY_MODULE = {
    "invoice": "accounting",
    "invoice_void": "accounting",
    "payment": "accounting",
    "pay_profile": "payroll",
    "pay_item": "payroll",
    "payroll_run": "payroll",
    "contract": "clients",
    "contract_version": "clients",
    "credit_adjustment": "clients",
    "attendance_day": "attendance",
    "attendance_correction": "attendance",
    "deliverable": "production",
    "revision_overage": "production",
    "employee": "people",
    "employee_bank": "people",
    "employee_payout_method": "people",
    "punch_correction": "attendance",
    "device_user_map": "attendance",
    "retainer_adjustment": "clients",
    "fx_settlement_override": "accounting",
    "system_setting": "admin",
    "module_settings": "admin",
    "credit_note": "accounting",
    "fx_rate_change": "accounting",
    "payroll_run_void": "payroll",
    "tds_remittance": "payroll",
    "subscription_change": "subscriptions",
    "hr_policy_version": "payroll",
    "attendance_channel": "attendance",
    "time_entry_edit": "time",
    "work_type_points": "production",
    "subtask_type_points": "people",
    "points_adjustment": "people",
    "incentive_scheme_change": "people",
}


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


def _digest_key() -> bytes:
    secret = current_app.config.get("SECRET_KEY") if has_app_context() else None
    return str(secret or os.getenv("SECRET_KEY") or "").encode("utf-8")


def payload_digest(payload: dict[str, Any] | None, reason: str) -> str:
    """Keyed digest of the plaintext request, so dedupe works for payloads whose stored form is ciphertext."""
    canonical = json.dumps({"p": payload, "r": reason}, sort_keys=True, default=str, separators=(",", ":"))
    return hmac.new(_digest_key(), b"approval-payload:" + canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def reap_expired_approvals(cur: Any) -> int:
    """Drop bank/wallet ciphertext from pending requests past their TTL (they can no longer be approved)."""
    cur.execute(
        """
        UPDATE approvals
        SET payload_json = payload_json - %s::text[]
        WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < NOW()
          AND jsonb_typeof(payload_json) = 'object' AND payload_json ?| %s::text[]
        """,
        (sorted(_SENSITIVE_AUDIT_KEYS), sorted(_SENSITIVE_AUDIT_KEYS)),
    )
    return cur.rowcount or 0


def protect_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Encrypt bank/wallet numbers before they are persisted in approvals.payload_json."""
    from app.crypto_vault import encrypt_sensitive_field

    if not isinstance(payload, dict):
        return {}
    out = dict(payload)
    for key in _SENSITIVE_AUDIT_KEYS:
        if out.get(key):
            out[key] = encrypt_sensitive_field(str(out[key]), force=True)
    return out


def sanitize_payload_for_display(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Mask sensitive values (last 4 only), decrypting stored ciphertext first."""
    from app.crypto_vault import decrypt_sensitive_field

    if not isinstance(payload, dict):
        return payload  # type: ignore[return-value]
    clear = {
        k: (decrypt_sensitive_field(str(v)) if k in _SENSITIVE_AUDIT_KEYS and v else v)
        for k, v in payload.items()
    }
    return _redact_sensitive_fields(clear)


def create_approval_request(
    entity_type: str,
    entity_id: int | None,
    action_type: str,
    payload: dict[str, Any],
    reason: str,
    creator_id: int,
    commit: bool = True,
    cur: Any = None,
    fingerprint: str | None = None,
) -> int:
    """Insert approval + audit row + owner notification in ONE transaction; dedupes pending requests per entity/action.

    `fingerprint` distinguishes legitimately concurrent requests for one entity (e.g. two different payments needing an
    FX override on the same invoice). A different pending request from another creator is never auto-rejected:
    PendingApprovalConflict (HTTP 409) is raised instead.
    """
    if cur is not None:
        return _insert_approval(cur, entity_type, entity_id, action_type, payload, reason, creator_id, fingerprint)
    with db_cursor(commit=commit) as own_cur:
        return _insert_approval(own_cur, entity_type, entity_id, action_type, payload, reason, creator_id, fingerprint)


def request_fingerprint(*parts: Any) -> str:
    """Caller-supplied discriminator for legitimately concurrent requests on one entity/action (see create_approval_request)."""
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


def expire_stale_approvals(cur: Any, entity_type: str | None = None, entity_id: int | None = None, action_type: str | None = None) -> int:
    """Mark pending approvals past their expiry as 'expired' (frees the one-pending-per-entity slot) and drop their ciphertext."""
    cur.execute(
        """
        UPDATE approvals SET status = 'expired', decision_note = 'Expired without a decision',
               decided_at = (NOW() AT TIME ZONE 'UTC'),
               payload_json = CASE WHEN jsonb_typeof(payload_json) = 'object' THEN payload_json - %s::text[] ELSE payload_json END
        WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < (NOW() AT TIME ZONE 'UTC')
          AND (%s::text IS NULL OR entity_type = %s::text)
          AND (%s::int IS NULL OR entity_id = %s::int)
          AND (%s::text IS NULL OR action_type = %s::text)
        """,
        (sorted(_SENSITIVE_AUDIT_KEYS), entity_type, entity_type, entity_id, entity_id, action_type, action_type),
    )
    return cur.rowcount or 0


def settings_request_identity(entity_type: str, payload: dict[str, Any] | None) -> tuple[int, str] | None:
    """Stable non-null identity for a settings approval: (synthetic entity_id, key fingerprint)."""
    payload = payload or {}
    if entity_type == "system_setting":
        key = str(payload.get("key") or "").strip()
        if not key:
            return None
        fp = f"sys:{key}"
    elif entity_type == "module_settings":
        module = str(payload.get("module_key") or "").strip()
        settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
        keys = [str(k) for k in settings.keys()]
        if not module or not keys:
            return None
        fp = "mod:" + module + ":" + ",".join(sorted(keys))
    else:
        return None
    raw = int(hashlib.sha256(fp.encode("utf-8")).hexdigest()[:8], 16) & 0x7FFFFFFF
    return (raw or 1, fp)


def _settings_keys(entity_type: str, payload: dict[str, Any] | None) -> set[str]:
    payload = payload or {}
    if entity_type == "system_setting":
        key = str(payload.get("key") or "").strip()
        return {f"system:{key}"} if key else set()
    if entity_type == "module_settings":
        module = str(payload.get("module_key") or "").strip()
        settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
        return {f"{module}:{k}" for k in settings} if module else set()
    return set()


def _assert_settings_request_is_latest(cur: Any, approval: dict[str, Any]) -> None:
    """Refuse to apply a settings row when a newer pending or approved request covers the same key."""
    keys = _settings_keys(approval["entity_type"], approval.get("payload_json"))
    if not keys:
        return
    cur.execute(
        """
        SELECT id, entity_type, payload_json, status
        FROM approvals
        WHERE entity_type = %s AND status IN ('pending', 'approved') AND id <> %s
          AND (created_at, id) > (%s, %s)
        """,
        (approval["entity_type"], approval["id"], approval["created_at"], approval["id"]),
    )
    for other in cur.fetchall():
        if keys & _settings_keys(other["entity_type"], other.get("payload_json")):
            raise ValueError(
                f"A newer {other['status']} settings request (#{other['id']}) covers the same key; this request is stale"
            )


def _same_pending_payload(existing: dict[str, Any], digest: str, payload: dict[str, Any], reason: str) -> bool:
    if existing["payload_digest"]:
        return existing["payload_digest"] == digest
    return existing["payload_json"] == json.loads(json.dumps(payload, default=str)) and existing["reason"] == reason


def _supersede_pending(cur: Any, approval_id: int) -> None:
    cur.execute(
        """
        UPDATE approvals SET status = 'rejected', decision_note = 'Superseded by a newer request',
               decided_at = (NOW() AT TIME ZONE 'UTC'),
               payload_json = CASE WHEN jsonb_typeof(payload_json) = 'object' THEN payload_json - %s::text[] ELSE payload_json END
        WHERE id = %s
        """,
        (sorted(_SENSITIVE_AUDIT_KEYS), approval_id),
    )


def _lock_approval_slot(cur: Any, entity_type: str, entity_id: int, action_type: str, fp: str) -> None:
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
        (f"{entity_type}:{entity_id}:{action_type}", fp),
    )


def _load_pending(cur: Any, entity_type: str, entity_id: int, action_type: str, fp: str):
    cur.execute(
        """
        SELECT id, payload_json, reason, creator_id, payload_digest FROM approvals
        WHERE entity_type = %s AND entity_id = %s AND action_type = %s AND status = 'pending'
          AND COALESCE(request_fingerprint, '') = %s
        FOR UPDATE
        """,
        (entity_type, entity_id, action_type, fp),
    )
    return cur.fetchone()


def _enforce_settings_cap(cur: Any, creator_id: int, entity_type: str) -> None:
    if entity_type not in SETTINGS_ENTITY_TYPES:
        return
    cur.execute(
        """
        SELECT COUNT(*) AS c FROM approvals
        WHERE creator_id = %s AND status = 'pending' AND entity_type = ANY(%s)
        """,
        (creator_id, list(SETTINGS_ENTITY_TYPES)),
    )
    if int(cur.fetchone()["c"] or 0) >= SETTINGS_PENDING_CAP:
        raise PendingApprovalConflict(
            f"Too many pending settings changes (limit {SETTINGS_PENDING_CAP}); cancel one or wait for a decision"
        )


def _resolve_existing_pending(
    cur: Any, existing: dict[str, Any] | None, digest: str, payload: dict[str, Any], reason: str, creator_id: int,
) -> int | None:
    """Return the current pending id when the payload matches. Otherwise supersede or raise. None means insert."""
    if existing is None:
        return None
    if _same_pending_payload(existing, digest, payload, reason):
        return existing["id"]
    if existing["creator_id"] != creator_id:
        raise PendingApprovalConflict(existing["id"])
    _supersede_pending(cur, existing["id"])
    return None


def _load_pending_null(cur: Any, entity_type: str, action_type: str, fp: str):
    """Pending row whose entity_id is null. A fingerprint is the dedupe key (FX date, TDS challan)."""
    cur.execute(
        """
        SELECT id, payload_json, reason, creator_id, payload_digest FROM approvals
        WHERE entity_type = %s AND entity_id IS NULL AND action_type = %s AND status = 'pending'
          AND request_fingerprint = %s
        FOR UPDATE
        """,
        (entity_type, action_type, fp),
    )
    return cur.fetchone()


def _insert_pending_row(
    cur: Any, entity_type: str, entity_id: int | None, action_type: str, payload: dict[str, Any], reason: str,
    creator_id: int, digest: str, fp: str,
) -> int | None:
    try:
        cur.execute("SAVEPOINT sz_approval_insert")
        cur.execute(
            """
            INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, reason, creator_id, expires_at, payload_digest, request_fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                entity_type, entity_id, action_type, Jsonb(protect_payload(payload)), reason, creator_id,
                utc_now() + timedelta(days=APPROVAL_TTL_DAYS), digest, fp or None,
            ),
        )
        approval_id = cur.fetchone()["id"]
        cur.execute("RELEASE SAVEPOINT sz_approval_insert")
        return approval_id
    except pg_errors.UniqueViolation:
        cur.execute("ROLLBACK TO SAVEPOINT sz_approval_insert")
        return None


def _insert_approval(
    cur: Any, entity_type: str, entity_id: int | None, action_type: str, payload: dict[str, Any], reason: str, creator_id: int,
    fingerprint: str | None = None,
) -> int:
    bound = settings_request_identity(entity_type, payload)
    if bound is not None:
        entity_id, fp = bound
    else:
        fp = fingerprint or ""
    digest = payload_digest(payload, reason)
    reap_expired_approvals(cur)
    if entity_id is not None:
        _lock_approval_slot(cur, entity_type, entity_id, action_type, fp)
        expire_stale_approvals(cur, entity_type, entity_id, action_type)
        reused = _resolve_existing_pending(
            cur, _load_pending(cur, entity_type, entity_id, action_type, fp), digest, payload, reason, creator_id,
        )
        if reused is not None:
            return reused
        _enforce_settings_cap(cur, creator_id, entity_type)
    elif fp:
        # Null entity_id is not covered by uq_approvals_pending_entity_action_fp (NULLs are distinct).
        # A fingerprint (FX currency+date, TDS challan) is the dedupe key. A second different request
        # conflicts even for the same creator; it is not superseded and not queued beside the first.
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
            (f"{entity_type}:null:{action_type}", fp),
        )
        existing = _load_pending_null(cur, entity_type, action_type, fp)
        if existing is not None:
            if _same_pending_payload(existing, digest, payload, reason):
                return existing["id"]
            raise PendingApprovalConflict(existing["id"])
    approval_id = _insert_pending_row(cur, entity_type, entity_id, action_type, payload, reason, creator_id, digest, fp)
    if approval_id is None and entity_id is not None:
        reused = _resolve_existing_pending(
            cur, _load_pending(cur, entity_type, entity_id, action_type, fp), digest, payload, reason, creator_id,
        )
        if reused is not None:
            return reused
        _enforce_settings_cap(cur, creator_id, entity_type)
        approval_id = _insert_pending_row(cur, entity_type, entity_id, action_type, payload, reason, creator_id, digest, fp)
    if approval_id is None and entity_id is None and fp:
        raced = _load_pending_null(cur, entity_type, action_type, fp)
        if raced is None:
            raise pg_errors.UniqueViolation("duplicate approval insert did not leave a pending row")
        if raced["payload_digest"] and raced["payload_digest"] != digest:
            raise PendingApprovalConflict(raced["id"]) from None
        return raced["id"]
    if approval_id is None:
        raise PendingApprovalConflict("A conflicting approval was filed at the same time; retry the request")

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
        cur=cur,
    )
    cur.execute(
        """
        INSERT INTO notifications (user_id, role_code, title, body, link, severity)
        VALUES (NULL, 'owner', %s, %s, '/admin#approvals', 'warn')
        """,
        (f"Approval Needed: {action_type.replace('_', ' ').title()}", reason or f"{entity_type} #{entity_id}"),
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

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM approvals WHERE id = %s FOR UPDATE", (approval_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Approval request not found")
        if row["status"] != "pending":
            raise ValueError(f"Approval already {row['status']}")
        if row["creator_id"] == approver_id:
            raise DualControlViolation("Dual-control violation: creator cannot approve or reject their own change")
        if decision == "approved" and row.get("expires_at") and row["expires_at"] < utc_now():
            raise ValueError("Approval request expired; the requester must submit a new request")
        if decision == "approved" and row["entity_type"] in SETTINGS_ENTITY_TYPES:
            _assert_settings_request_is_latest(cur, row)

        cur.execute(
            """
            UPDATE approvals
            SET status = %s, approver_id = %s, decision_note = %s, decided_at = NOW()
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

        cur.execute(
            "UPDATE approvals SET payload_json = payload_json - %s::text[] WHERE id = %s AND jsonb_typeof(payload_json) = 'object'",
            (sorted(_SENSITIVE_AUDIT_KEYS), approval_id),
        )

        log_audit(
            action=f"approval_{decision}",
            entity_type=updated["entity_type"],
            entity_id=updated["entity_id"] or approval_id,
            old_data={"status": "pending"},
            new_data={"status": decision, "approver_id": approver_id, "decision_note": decision_note},
            actor_id=approver_id,
            cur=cur,
        )
    updated["payload_json"] = sanitize_payload_for_display(updated.get("payload_json"))
    return updated


def _is_owner(cur: Any, user_id: int | None) -> bool:
    if user_id is None:
        return False
    cur.execute(
        """
        SELECT d.code, r.is_superadmin
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.id = %s AND u.status = 'active'
        """,
        (user_id,),
    )
    row = cur.fetchone()
    return bool(row and (row.get("is_superadmin") or row["code"] == "owner"))


def _require_owner_in_pair(cur: Any, approval: dict[str, Any], approver_id: int, what: str) -> None:
    """Control-parameter changes need an Owner on one side of the pair: the Owner approves, or the Owner requested it."""
    if _is_owner(cur, approver_id) or _is_owner(cur, approval.get("creator_id")):
        return
    raise ValueError(f"{what} require Owner approval")


def employee_user_id(cur: Any, employee_id: int | None) -> int | None:
    if employee_id is None:
        return None
    cur.execute("SELECT user_id FROM employees WHERE id = %s", (employee_id,))
    row = cur.fetchone()
    return row["user_id"] if row else None


def forbid_beneficiary_approval(cur: Any, employee_id: int | None, approver_id: int, what: str) -> None:
    """The payee of a pay change/item must not be the approver (collusion of two people is the remaining risk)."""
    if employee_id is not None and employee_user_id(cur, employee_id) == approver_id:
        raise DualControlViolation(f"Dual-control violation: you cannot approve {what} for your own employee record")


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
    elif etype == "employee_payout_method" and eid:
        cur.execute(
            "UPDATE employee_payout_methods SET status = 'rejected', approved_by = %s WHERE id = %s AND status = 'pending'",
            (approver_id, eid),
        )


def _apply_approved_payload(cur: Any, approval: dict[str, Any], approver_id: int) -> None:
    """Apply payload when an approval is granted for supported dual-control entities."""
    etype = approval["entity_type"]
    eid = approval["entity_id"]
    payload = approval["payload_json"] or {}

    if etype == "system_setting":
        from app.settings_engine import apply_system_setting

        _require_owner_in_pair(cur, approval, approver_id, "Financial system setting changes")
        apply_system_setting(cur, str(payload.get("key") or ""), payload.get("value"), approver_id)
    elif etype == "module_settings":
        from app.settings_engine import OWNER_ONLY_MODULE_SETTINGS, write_module_settings

        module_key = str(payload.get("module_key") or "")
        if any((module_key, k) in OWNER_ONLY_MODULE_SETTINGS for k in (payload.get("settings") or {})):
            _require_owner_in_pair(cur, approval, approver_id, "Changes to approval thresholds, FX tolerances and payment-channel fees")
        write_module_settings(cur, str(payload.get("module_key") or ""), payload.get("settings") or {}, approver_id)
    elif etype == "employee_bank" and eid:
        from app.crypto_vault import decrypt_sensitive_field, encrypt_sensitive_field

        payload = {
            k: (decrypt_sensitive_field(str(v), strict=True) if k in _SENSITIVE_AUDIT_KEYS and v else v)
            for k, v in payload.items()
        }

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
                encrypt_sensitive_field(payload.get("bank_account_number")) or None,
                encrypt_sensitive_field(payload.get("bank_routing_number")) or None,
                payload.get("wallet_provider"),
                encrypt_sensitive_field(payload.get("wallet_number")) or None,
                eid,
            ),
        )
    elif etype == "employee_payout_method" and eid:
        cur.execute("SELECT * FROM employee_payout_methods WHERE id = %s AND status = 'pending' FOR UPDATE", (eid,))
        pm = cur.fetchone()
        if not pm:
            raise ValueError("Payout method is no longer pending")
        forbid_beneficiary_approval(cur, pm["employee_id"], approver_id, "a payout method change")
        if pm["is_primary"]:
            cur.execute(
                "UPDATE employee_payout_methods SET is_primary = FALSE WHERE employee_id = %s AND is_primary AND status = 'active' AND id <> %s",
                (pm["employee_id"], eid),
            )
        cur.execute(
            "UPDATE employee_payout_methods SET status = 'active', approved_by = %s WHERE id = %s AND status = 'pending'",
            (approver_id, eid),
        )
        if pm["is_primary"]:
            if pm["method"] == "bank":
                cur.execute(
                    """
                    UPDATE employees
                    SET bank_name = %s, bank_account_name = %s, bank_account_number = %s,
                        bank_routing_number = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    (
                        pm["provider_name"],
                        pm["account_name"],
                        pm["account_number_encrypted"],
                        pm["routing_number_encrypted"],
                        pm["employee_id"],
                    ),
                )
            elif pm["method"] in ("bkash", "nagad", "rocket"):
                cur.execute(
                    "UPDATE employees SET wallet_provider = %s, wallet_number = %s, updated_at = NOW() WHERE id = %s",
                    (pm["method"], pm["account_number_encrypted"], pm["employee_id"]),
                )
    elif etype == "pay_profile" and eid:
        cur.execute("SELECT employee_id, effective_from FROM pay_profiles WHERE id = %s AND status = 'pending' FOR UPDATE", (eid,))
        prof = cur.fetchone()
        if not prof:
            raise ValueError("Pay profile is no longer pending")
        forbid_beneficiary_approval(cur, prof["employee_id"], approver_id, "a pay profile")
        cur.execute(
            "SELECT MAX(effective_from) AS latest FROM pay_profiles WHERE employee_id = %s AND status IN ('active', 'superseded') AND id <> %s",
            (prof["employee_id"], eid),
        )
        latest = cur.fetchone()["latest"]
        if latest is not None and prof["effective_from"] < latest:
            raise ValueError(f"Pay profile effective_from cannot be earlier than the latest existing profile start ({latest})")
        cur.execute(
            """
            UPDATE pay_profiles
            SET status = 'superseded', effective_to = GREATEST(effective_from, %s::date - 1)
            WHERE employee_id = %s AND status = 'active' AND id <> %s
            """,
            (prof["effective_from"], prof["employee_id"], eid),
        )
        cur.execute(
            "UPDATE pay_profiles SET status = 'active', approved_by = %s WHERE id = %s",
            (approver_id, eid),
        )
    elif etype == "pay_item" and eid:
        cur.execute("SELECT employee_id FROM pay_items WHERE id = %s", (eid,))
        pitem = cur.fetchone()
        if pitem:
            forbid_beneficiary_approval(cur, pitem["employee_id"], approver_id, "a pay item")
        cur.execute(
            """
            UPDATE pay_items
            SET status = 'approved', approver_id = %s, approved_at = (NOW() AT TIME ZONE 'UTC')
            WHERE id = %s AND status = 'pending'
            """,
            (approver_id, eid),
        )
    elif etype == "punch_correction" and eid:
        from app.blueprints.attendance import recompute_attendance_day

        cur.execute("SELECT employee_id, work_date FROM punch_corrections WHERE id = %s", (eid,))
        target = cur.fetchone()
        if target:
            cur.execute(
                "SELECT locked_by_payroll FROM attendance_days WHERE employee_id = %s AND work_date = %s FOR UPDATE",
                (target["employee_id"], target["work_date"]),
            )
            day = cur.fetchone()
            if day and day["locked_by_payroll"]:
                raise ValueError("Attendance day is locked by payroll; the correction cannot be applied")
        cur.execute(
            """
            UPDATE punch_corrections
            SET status = 'approved', approver_id = %s, decided_at = NOW()
            WHERE id = %s AND status = 'pending'
            RETURNING *
            """,
            (approver_id, eid),
        )
        pc = cur.fetchone()
        if pc:
            recompute_attendance_day(cur, pc["employee_id"], pc["work_date"])
    elif etype == "device_user_map" and eid:
        from app.blueprints.attendance import apply_device_user_mapping

        apply_device_user_mapping(
            cur,
            int(payload.get("employee_id") or eid),
            str(payload.get("device_user_id") or ""),
            int(payload["device_id"]) if payload.get("device_id") is not None else None,
            approver_id,
        )
    elif etype == "retainer_adjustment" and eid:
        try:
            delta = int(payload.get("delta_credits", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid delta_credits in approval payload") from exc
        cur.execute(
            """
            SELECT cv.id, cv.retainer_credits_remaining, cv.version_number, c.current_version
            FROM contract_versions cv JOIN contracts c ON c.id = cv.contract_id
            WHERE cv.id = %s FOR UPDATE OF cv
            """,
            (eid,),
        )
        ver = cur.fetchone()
        if not ver or ver["version_number"] != ver["current_version"]:
            raise ValueError("Retainer adjustment target is not the current contract version")
        if int(ver["retainer_credits_remaining"]) + delta < 0:
            raise ValueError("Retainer adjustment would drive remaining credits below zero")
        cur.execute(
            "UPDATE contract_versions SET retainer_credits_remaining = retainer_credits_remaining + %s WHERE id = %s",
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
        snapshot_raw = payload.get("settled_fx_before")
        if amt_fx_raw is None or snapshot_raw is None:
            raise ValueError("This FX override request does not pin the invoice balance it was reviewed against; submit a new request")
        res_payload, code = execute_invoice_settlement(
            cur,
            invoice_id=eid,
            channel=str(payload.get("channel") or "Wise"),
            pay_date=date.fromisoformat(str(payload.get("payment_date") or today_dhaka().isoformat())),
            actual_bdt=d2(payload.get("actual_bdt_received")),
            fee_bdt=d2(payload.get("gateway_fee_bdt", 0)),
            amount_fx_input=d2(amt_fx_raw),
            reference_code=str(payload.get("reference_code") or ""),
            actor_user_id=approver_id,
            allow_fx_variance_override=True,
            requested_by_user_id=approval["creator_id"],
            expected_settled_fx=d2(snapshot_raw),
        )
        if code >= 400:
            raise ValueError(res_payload.get("error") or "Unable to apply approved FX settlement override")
    elif etype == "credit_note":
        from app.blueprints.accounting import execute_credit_note
        from app.utils import d2

        res_payload, code = execute_credit_note(
            cur,
            invoice_id=int(payload.get("invoice_id")),
            amount_fx=d2(payload.get("amount_fx")),
            refund_channel=str(payload.get("refund_channel") or "ar_credit"),
            reason=str(approval["reason"] or payload.get("reason") or ""),
            refund_reference=str(payload.get("refund_reference") or ""),
            creator_id=approval["creator_id"],
            poster_id=approver_id,
            approved_by=approver_id,
            actual_bdt_refunded=d2(payload["actual_bdt_refunded"]) if payload.get("actual_bdt_refunded") not in (None, "") else None,
        )
        if code >= 400:
            raise ValueError(res_payload.get("error") or "Unable to apply approved credit note")
    elif etype == "fx_rate_change":
        from datetime import date
        from decimal import Decimal
        from app.blueprints.accounting import apply_fx_rate_change, guard_approved_fx_rate
        from app.utils import d4

        _require_owner_in_pair(cur, approval, approver_id, "FX rate changes beyond tolerance")
        eff = date.fromisoformat(str(payload.get("effective_date")))
        if eff > today_dhaka():
            raise ValueError("FX rate effective date is in the future")
        rate = d4(payload.get("rate_to_bdt"))
        if rate <= Decimal("0"):
            raise ValueError("Invalid FX rate in approval payload")
        guard_approved_fx_rate(cur, str(payload.get("currency") or ""), rate, eff, payload)
        apply_fx_rate_change(cur, str(payload.get("currency")), rate, eff, approval["creator_id"], supersede=bool(payload.get("supersede")))
    elif etype == "contract_version" and eid:
        from decimal import Decimal
        from app.blueprints.clients import ALLOWED_CONTRACT_CURRENCIES, execute_contract_version

        if payload.get("currency") not in ALLOWED_CONTRACT_CURRENCIES:
            raise ValueError("Invalid currency in contract terms payload")
        vals = dict(payload)
        for fee_key in ("monthly_fee", "extra_revision_fee"):
            vals[fee_key] = Decimal(str(vals[fee_key]))
        cur.execute(
            """
            SELECT cv.retainer_credits_remaining FROM contracts c
            JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.id = %s
            """,
            (eid,),
        )
        current = cur.fetchone()
        if current:
            vals["retainer_credits_remaining"] = int(current["retainer_credits_remaining"])
        execute_contract_version(cur, eid, vals, approval["creator_id"])
    elif etype == "tds_remittance":
        from app.blueprints.payroll import execute_tds_remittance
        from app.utils import d2

        res_payload, code = execute_tds_remittance(
            cur,
            amount=d2(payload.get("amount_bdt")),
            reference=str(payload.get("reference") or ""),
            cash_code=str(payload.get("account_code") or "1010"),
            actor_id=approver_id,
            requested_by=approval["creator_id"],
        )
        if code >= 400:
            raise ValueError(res_payload.get("error") or "Unable to apply approved TDS remittance")
    elif etype == "subscription_change" and eid:
        if approval.get("action_type") == "subscription_payment":
            from app.blueprints.accounting import execute_subscription_payment

            execute_subscription_payment(cur, eid, payload, approver_id, approval["creator_id"])
        else:
            from app.blueprints.accounting import execute_subscription_change

            execute_subscription_change(cur, eid, payload, approver_id)
    elif etype == "payroll_run_void" and eid:
        from app.blueprints.payroll import execute_payroll_run_void

        execute_payroll_run_void(cur, eid, approver_id, approval["reason"] or "Approved payroll run void")
    elif etype == "hr_policy_version":
        from app.policy import apply_approved_hr_policy_version, policy_change_requires_owner, get_policy

        proposed_pol = payload.get("policy_json") or {}
        eff_str = str(payload.get("effective_from") or "")
        from datetime import date as _date

        baseline = get_policy(cur, _date.fromisoformat(eff_str))["policy"]
        if policy_change_requires_owner(baseline, proposed_pol):
            _require_owner_in_pair(cur, approval, approver_id, "OT multiplier below 2.00 or late penalty mode changes")
        apply_approved_hr_policy_version(cur, payload, approval["creator_id"], approver_id, approval["id"])
    elif etype == "attendance_channel" and eid:
        from app.attendance_engine import apply_approved_channel_change

        apply_approved_channel_change(cur, eid, payload, approver_id, approval["id"])
    elif etype == "time_entry_edit" and eid:
        from datetime import datetime
        from app.work_service import execute_time_entry_replace

        cur.execute("SELECT * FROM time_entries WHERE id = %s FOR UPDATE", (eid,))
        old_entry = cur.fetchone()
        if not old_entry or old_entry["status"] != "active" or old_entry["ended_at"] is None:
            raise ValueError("Target time entry is no longer active or editable")
        forbid_beneficiary_approval(cur, old_entry["employee_id"], approver_id, "a time entry edit")
        st = datetime.fromisoformat(str(payload["started_at"]))
        en = datetime.fromisoformat(str(payload["ended_at"]))
        execute_time_entry_replace(
            cur,
            old_entry,
            started_at=st,
            ended_at=en,
            deliverable_id=payload.get("deliverable_id"),
            internal_task_id=payload.get("internal_task_id"),
            subtask_id=payload.get("subtask_id"),
            is_billable=bool(payload.get("is_billable", True)),
            note=str(payload.get("note") or ""),
            reason=str(approval.get("reason") or payload.get("reason") or "Approved time entry edit"),
            actor_id=approver_id,
        )
    elif etype == "work_type_points":
        from decimal import Decimal

        _require_owner_in_pair(cur, approval, approver_id, "Work type points changes")
        wt_key = str(payload.get("key") or "")
        pts = Decimal(str(payload.get("points")))
        cur.execute("UPDATE work_types SET points = %s, updated_at = NOW() WHERE key = %s", (pts, wt_key))
    elif etype == "subtask_type_points":
        from decimal import Decimal

        _require_owner_in_pair(cur, approval, approver_id, "Subtask type points changes")
        st_key = str(payload.get("key") or "")
        pts = Decimal(str(payload.get("points")))
        cur.execute("UPDATE subtask_types SET points = %s, updated_at = NOW() WHERE key = %s", (pts, st_key))
    elif etype == "points_adjustment":
        from app.gamification import apply_approved_points_adjustment

        apply_approved_points_adjustment(cur, approval, approver_id)
    elif etype == "incentive_scheme_change":
        from app.gamification import apply_approved_incentive_scheme_change

        _require_owner_in_pair(cur, approval, approver_id, "Incentive scheme changes")
        apply_approved_incentive_scheme_change(cur, approval, approver_id)
    else:
        raise ValueError(f"No apply handler for approval entity_type '{etype}'")


def cancel_approval(approval_id: int, user_id: int, note: str = "") -> dict[str, Any]:
    """Let the creator withdraw their own pending request (underlying pending rows are released, never deleted)."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM approvals WHERE id = %s FOR UPDATE", (approval_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Approval request not found")
        if row["status"] != "pending":
            raise ValueError(f"Approval already {row['status']}")
        if row["creator_id"] != user_id:
            raise DualControlViolation("Only the creator can cancel a pending request")
        cur.execute(
            """
            UPDATE approvals SET status = 'cancelled', decision_note = %s, decided_at = (NOW() AT TIME ZONE 'UTC'),
                   payload_json = CASE WHEN jsonb_typeof(payload_json) = 'object' THEN payload_json - %s::text[] ELSE payload_json END
            WHERE id = %s AND status = 'pending' RETURNING *
            """,
            (note or "Cancelled by creator", sorted(_SENSITIVE_AUDIT_KEYS), approval_id),
        )
        updated = cur.fetchone()
        etype, eid = row["entity_type"], row["entity_id"]
        if eid and etype == "pay_item":
            cur.execute("UPDATE pay_items SET status = 'voided' WHERE id = %s AND status = 'pending'", (eid,))
        elif eid and etype == "pay_profile":
            cur.execute("UPDATE pay_profiles SET status = 'rejected' WHERE id = %s AND status = 'pending'", (eid,))
        elif eid and etype == "punch_correction":
            cur.execute("UPDATE punch_corrections SET status = 'rejected' WHERE id = %s AND status = 'pending'", (eid,))
        elif eid and etype == "employee_payout_method":
            cur.execute("UPDATE employee_payout_methods SET status = 'rejected' WHERE id = %s AND status = 'pending'", (eid,))
        log_audit(
            action="approval_cancelled",
            entity_type=etype,
            entity_id=eid or approval_id,
            old_data={"status": "pending"},
            new_data={"status": "cancelled", "note": note},
            actor_id=user_id,
            cur=cur,
        )
    updated["payload_json"] = sanitize_payload_for_display(updated.get("payload_json"))
    return updated


def list_pending_approvals(viewer: dict[str, Any] | None = None, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
    """Pending approvals with sensitive payload values masked.

    When `viewer` is given, rows are limited to entity modules the viewer may view or approve.
    """
    from app.rbac import has_permission, is_superadmin_user

    with db_cursor(commit=True) as reap_cur:
        reap_expired_approvals(reap_cur)
    rows = query_all(
        """
        SELECT a.*, u.full_name AS creator_name, u.email AS creator_email
        FROM approvals a
        JOIN users u ON u.id = a.creator_id
        WHERE a.status = 'pending' AND (a.expires_at IS NULL OR a.expires_at > (NOW() AT TIME ZONE 'UTC'))
        ORDER BY a.created_at DESC
        LIMIT %s OFFSET %s
        """,
        (max(1, min(int(limit), 500)), max(0, int(offset))),
    )
    out = []
    for row in rows:
        if viewer is not None and not is_superadmin_user(viewer):
            mod = APPROVAL_ENTITY_MODULE.get(row["entity_type"], "admin")
            if not (has_permission(viewer, mod, "view") or has_permission(viewer, mod, "approve")):
                continue
        row["payload_json"] = sanitize_payload_for_display(row.get("payload_json"))
        out.append(row)
    return out
