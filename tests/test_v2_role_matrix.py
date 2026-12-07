"""Phase 1 Exit Test: Role Builder lifecycle, diff audit, confirmation gate, and scoped People access."""
from __future__ import annotations

import uuid

from app.db import db_cursor, query_one
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")


def test_role_builder_create_clone_edit_assign_override_and_archive(app, client):
    csrf = login_as(client, *OWNER)
    h = {"X-CSRF-Token": csrf}
    code = f"qa_lead_{uuid.uuid4().hex[:6]}"

    with app.app_context():
        pm_role = query_one("SELECT id FROM roles WHERE code = 'project_manager'")
        assert pm_role

    r_create = client.post(
        "/settings/api/roles",
        headers=h,
        json={"code": code, "name": f"QA Lead {code}", "description": "Created by Role Builder test", "clone_from_role_id": pm_role["id"]},
    )
    assert r_create.status_code == 201, r_create.get_json()
    role_id = r_create.get_json()["role"]["id"]

    # Sensitive grant (people.approve) requires confirm_sensitive=True
    grants = [
        {"module_key": "people", "action": "view", "data_scope": "all"},
        {"module_key": "people", "action": "approve", "data_scope": "all"},
    ]
    r_need_confirm = client.put(f"/settings/api/roles/{role_id}/permissions", headers=h, json={"grants": grants})
    assert r_need_confirm.status_code == 400 and r_need_confirm.get_json()["code"] == "confirmation_required"

    r_ok = client.put(
        f"/settings/api/roles/{role_id}/permissions",
        headers=h,
        json={"grants": grants, "confirm_sensitive": True},
    )
    assert r_ok.status_code == 200, r_ok.get_json()

    r_prev = client.get(f"/settings/api/roles/{role_id}/preview")
    assert r_prev.status_code == 200
    assert any(g["module_key"] == "people" and g["action"] == "approve" for g in r_prev.get_json()["grants"])

    # Assign role to a fresh test user -> verify session_version bumped & archive blocked (409) while held
    test_email = f"role_test_{uuid.uuid4().hex[:6]}@example.test"
    with app.app_context():
        des = query_one("SELECT id FROM designations WHERE code = 'editor'")
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO users (email, password_hash, full_name, designation_id, role_id, status)
                VALUES (%s, 'x', 'Temp Role User', %s, %s, 'active')
                RETURNING id, session_version
                """,
                (test_email, des["id"], pm_role["id"]),
            )
            u_row = cur.fetchone()

    try:
        r_assign = client.put(f"/settings/api/users/{u_row['id']}/role", headers=h, json={"role_id": role_id})
        assert r_assign.status_code == 200
        assert r_assign.get_json()["user"]["session_version"] == u_row["session_version"] + 1

        r_arch_busy = client.post(f"/settings/api/roles/{role_id}/archive", headers=h, json={})
        assert r_arch_busy.status_code == 409

        r_ovr = client.put(
            f"/settings/api/users/{u_row['id']}/overrides",
            headers=h,
            json={"overrides": [{"module_key": "crm", "action": "view", "effect": "grant", "reason": "Temporary CRM assist"}]},
        )
        assert r_ovr.status_code == 200
        with app.app_context():
            assert query_one("SELECT 1 FROM audit_log WHERE action = 'role_permissions_updated' AND entity_id = %s", (str(role_id),))

        # Reassign back to PM and archive custom role cleanly
        assert client.put(f"/settings/api/users/{u_row['id']}/role", headers=h, json={"role_id": pm_role["id"]}).status_code == 200
        assert client.post(f"/settings/api/roles/{role_id}/archive", headers=h, json={}).status_code == 200
    finally:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM user_permission_overrides WHERE user_id = %s", (u_row["id"],))
                cur.execute("UPDATE users SET status = 'inactive' WHERE id = %s", (u_row["id"],))


def test_people_scope_matrix_across_roles(app):
    with app.app_context():
        ed_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))
        pm_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (PM[0],))
        acc_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (ACCOUNTS[0],))
        assert ed_emp and pm_emp and acc_emp

    c_bd = app.test_client()
    login_as(c_bd, *BD)
    assert c_bd.get("/people").status_code == 403

    c_ed = app.test_client()
    login_as(c_ed, *EDITOR)
    assert c_ed.get("/people").status_code == 200
    assert c_ed.get(f"/people/{ed_emp['id']}").status_code == 200
    # Other employee out of editor's own scope -> 404 (not 403)
    assert c_ed.get(f"/people/{acc_emp['id']}").status_code == 404

    c_acc = app.test_client()
    login_as(c_acc, *ACCOUNTS)
    assert c_acc.get("/people").status_code == 200
    r_prof = c_acc.get(f"/people/{ed_emp['id']}?tab=compensation")
    assert r_prof.status_code == 200
