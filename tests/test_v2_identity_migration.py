"""Phase 1 Exit Test: Identity encryption migration, reveal audit, dual-control payout methods & manager cycles."""
from __future__ import annotations

import uuid

from app.crypto_vault import decrypt_sensitive_field
from app.db import db_cursor, query_one
from app.people_service import migrate_legacy_identity
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def test_legacy_nid_and_emergency_contact_migration_and_reveal_audit(app):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO employees (employee_code, full_name, work_email, nid, emergency_contact, status)
                VALUES (%s, 'Identity Mig Test', %s, '1990123456789', 'Mother +8801711009988', 'active')
                RETURNING id
                """,
                (f"IDM-{uuid.uuid4().hex[:5]}", f"idm_{uuid.uuid4().hex[:6]}@example.test"),
            )
            emp_id = cur.fetchone()["id"]

        stats = migrate_legacy_identity()
        assert stats["nids_migrated"] >= 1
        assert stats["emergency_contacts_migrated"] >= 1

        emp = query_one("SELECT nid, emergency_contact FROM employees WHERE id = %s", (emp_id,))
        assert emp["nid"] == "" and emp["emergency_contact"] == ""

        idoc = query_one("SELECT * FROM employee_identity_docs WHERE employee_id = %s AND doc_type = 'nid'", (emp_id,))
        assert idoc is not None and idoc["number_last4"] == "6789"
        assert decrypt_sensitive_field(idoc["number_encrypted"], strict=True) == "1990123456789"

        ec = query_one("SELECT * FROM employee_emergency_contacts WHERE employee_id = %s", (emp_id,))
        assert ec is not None and ec["phone_last4"] == "9988"
        assert decrypt_sensitive_field(ec["phone_encrypted"], strict=True) == "+8801711009988"

    c = app.test_client()
    login_as(c, *OWNER)
    r_rev = c.get(f"/people/api/{emp_id}/identity-docs/{idoc['id']}/reveal")
    assert r_rev.status_code == 200
    assert r_rev.get_json()["number"] == "1990123456789"
    assert "no-store" in r_rev.headers.get("Cache-Control", "")
    with app.app_context():
        aud = query_one(
            "SELECT id FROM audit_log WHERE action = 'identity_doc_revealed' AND entity_id = %s",
            (str(idoc["id"]),),
        )
        assert aud is not None


def test_payout_method_dual_control_and_manager_cycle_guard(app):
    with app.app_context():
        ed = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))
        assert ed

    c_ed = app.test_client()
    csrf_ed = login_as(c_ed, *EDITOR)
    idem = f"pm-{uuid.uuid4().hex[:8]}"
    payload = {
        "method": "bkash",
        "account_name": "Editor Wallet",
        "provider_name": "bKash",
        "account_number": "01711223344",
        "is_primary": True,
        "reason": "Update bKash wallet",
    }
    r_req = c_ed.post(
        f"/people/api/{ed['id']}/payout-methods",
        headers={"X-CSRF-Token": csrf_ed, "Idempotency-Key": idem},
        json=payload,
    )
    assert r_req.status_code == 202, r_req.get_json()
    appr_id = r_req.get_json()["approval_id"]
    pm_id = r_req.get_json()["payout_method"]["id"]

    # Idempotency retry returns same approval_id without duplicate
    r_dup = c_ed.post(
        f"/people/api/{ed['id']}/payout-methods",
        headers={"X-CSRF-Token": csrf_ed, "Idempotency-Key": idem},
        json=payload,
    )
    assert r_dup.status_code == 202 and r_dup.get_json().get("deduplicated") is True

    # Self-approval rejected even if attempted
    assert c_ed.post(f"/admin/api/approvals/{appr_id}/decide", headers={"X-CSRF-Token": csrf_ed}, json={"decision": "approved"}).status_code == 403

    # Second maker/checker (ACCOUNTS / OWNER) approves -> activates row
    c_acc = app.test_client()
    csrf_acc = login_as(c_acc, *ACCOUNTS)
    r_app = c_acc.post(f"/admin/api/approvals/{appr_id}/decide", headers={"X-CSRF-Token": csrf_acc}, json={"decision": "approved", "comment": "Verified"})
    assert r_app.status_code == 200, r_app.get_json()

    with app.app_context():
        pm_row = query_one("SELECT status, approved_by, account_last4 FROM employee_payout_methods WHERE id = %s", (pm_id,))
        assert pm_row["status"] == "active" and pm_row["approved_by"] is not None and pm_row["account_last4"] == "3344"

    # Self manager cycle guard -> 422
    c_own = app.test_client()
    csrf_own = login_as(c_own, *OWNER)
    r_cyc = c_own.patch(f"/people/api/{ed['id']}", headers={"X-CSRF-Token": csrf_own}, json={"manager_employee_id": ed["id"]})
    assert r_cyc.status_code == 422
