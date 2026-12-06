"""Stage 1 Exit Gate Tests: Auth, CSRF, RBAC for all 6 roles, Audit Log immutability & Dual-Control."""
from __future__ import annotations

import psycopg
import pytest

from app.approvals import DualControlViolation, decide_approval
from app.db import query_one
from tests.conftest import login_as


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok" and data["db"] is True


def test_csrf_enforced_on_post(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Missing X-CSRF-Token must be rejected with 403
    resp = client.post("/admin/api/settings", json={"key": "test_csrf", "value": {"x": 1}})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "email,password,expected_keys,forbidden_keys",
    [
        ("owner@storyzenic.com", "StoryZenic!2026", {"crm", "production", "accounting", "payroll", "attendance", "admin", "audit"}, {"portal"}),
        ("accounts@storyzenic.com", "Accounts!2026", {"accounting", "subscriptions", "payroll", "admin"}, {"crm", "production", "audit", "portal"}),
        ("pm@storyzenic.com", "PM!2026", {"clients", "production", "capacity", "attendance", "admin"}, {"accounting", "payroll", "audit", "portal"}),
        ("editor@storyzenic.com", "Editor!2026", {"production", "attendance", "payroll"}, {"crm", "accounting", "admin", "audit", "portal"}),
        ("bd@storyzenic.com", "BD!2026", {"crm", "clients"}, {"production", "accounting", "payroll", "admin", "audit", "portal"}),
        ("client@creatorhub.example", "Client!2026", {"portal"}, {"crm", "production", "accounting", "payroll", "admin", "audit"}),
    ],
)
def test_rbac_menu_isolation_all_six_roles(client, email, password, expected_keys, forbidden_keys):
    login_as(client, email, password)
    resp = client.get("/api/nav")
    assert resp.status_code == 200
    keys = {item["key"] for item in resp.get_json()["items"]}
    assert expected_keys.issubset(keys), f"{email} missing {expected_keys - keys}"
    assert keys.isdisjoint(forbidden_keys), f"{email} leaked {keys & forbidden_keys}"


def test_editor_forbidden_from_admin_access_and_audit(client):
    login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.get("/admin/access").status_code == 403
    assert client.get("/audit").status_code == 403


def test_audit_log_written_and_immutable(app, client, test_db_url):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        row = query_one("SELECT id FROM audit_log WHERE action = 'login_success' ORDER BY id DESC LIMIT 1")
        assert row is not None
        aid = row["id"]

    # Database trigger must reject UPDATE and DELETE on audit_log
    with psycopg.connect(test_db_url) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException):
                cur.execute("UPDATE audit_log SET action = 'tampered' WHERE id = %s", (aid,))
            conn.rollback()
            with pytest.raises(psycopg.errors.RaiseException):
                cur.execute("DELETE FROM audit_log WHERE id = %s", (aid,))
            conn.rollback()


def test_dual_control_approval_rejects_self_approval(app, client):
    csrf_editor = login_as(client, "editor@storyzenic.com", "Editor!2026")
    resp = client.post(
        "/admin/api/profile/bank-change",
        headers={"X-CSRF-Token": csrf_editor},
        json={"bank_name": "BRAC Bank", "bank_account_number": "1234567890", "reason": "New salary account"},
    )
    assert resp.status_code == 201
    approval_id = resp.get_json()["approval_id"]

    # Self-approval via service layer raises DualControlViolation
    with app.app_context():
        editor = query_one("SELECT id FROM users WHERE email = 'editor@storyzenic.com'")
        with pytest.raises(DualControlViolation):
            decide_approval(approval_id, editor["id"], "approved", "Trying self approve")

        # Also verify direct DB constraint prevents creator_id == approver_id
        with pytest.raises(psycopg.errors.CheckViolation, match="chk_approvals_dual_control"):
            from app.db import db_cursor
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE approvals SET approver_id = creator_id, status = 'approved' WHERE id = %s", (approval_id,))

    # Different approver (owner) succeeds via API
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    dec = client.post(
        f"/admin/api/approvals/{approval_id}/decide",
        headers={"X-CSRF-Token": csrf_owner},
        json={"decision": "approved", "decision_note": "Verified by owner"},
    )
    assert dec.status_code == 200
    assert dec.get_json()["approval"]["status"] == "approved"

    with app.app_context():
        emp = query_one("SELECT bank_name, bank_account_number FROM employees WHERE work_email = 'editor@storyzenic.com'")
        assert emp["bank_name"] == "BRAC Bank"
        assert emp["bank_account_number"] == "1234567890"
