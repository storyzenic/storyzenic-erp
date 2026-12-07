"""Phase 1 Exit Test: Last Super Admin DB trigger + Role Builder API guardrails."""
from __future__ import annotations

import psycopg
import pytest

from app.db import query_one
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")


def test_db_prevents_removing_or_deactivating_last_superadmin(test_db_url):
    with psycopg.connect(test_db_url) as conn:
        sa_role = conn.execute("SELECT id FROM roles WHERE is_superadmin = TRUE AND archived_at IS NULL LIMIT 1").fetchone()
        other_role = conn.execute("SELECT id FROM roles WHERE is_superadmin = FALSE AND archived_at IS NULL LIMIT 1").fetchone()
        active_sas = conn.execute(
            "SELECT u.id FROM users u JOIN roles r ON r.id = u.role_id WHERE r.is_superadmin = TRUE AND u.status = 'active' ORDER BY u.id"
        ).fetchall()
        assert sa_role and other_role and len(active_sas) == 1
        last_sa_id = active_sas[0][0]

        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE roles SET is_superadmin = FALSE WHERE id = %s", (sa_role[0],))
            conn.commit()
        conn.rollback()

        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE users SET status = 'inactive' WHERE id = %s", (last_sa_id,))
            conn.commit()
        conn.rollback()

        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE users SET role_id = %s WHERE id = %s", (other_role[0], last_sa_id))
            conn.commit()
        conn.rollback()

        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE roles SET archived_at = NOW() WHERE id = %s", (sa_role[0],))
            conn.commit()
        conn.rollback()


def test_role_builder_blocks_non_superadmin_and_self_edit_and_demoting_last_superadmin(app, client):
    csrf_pm = login_as(client, *PM)
    assert client.get("/settings/roles").status_code == 403
    assert client.post("/settings/api/roles", headers={"X-CSRF-Token": csrf_pm}, json={"code": "rogue", "name": "Rogue"}).status_code == 403

    csrf_owner = login_as(client, *OWNER)
    with app.app_context():
        sa_role = query_one("SELECT id FROM roles WHERE is_superadmin = TRUE LIMIT 1")
        pm_role = query_one("SELECT id FROM roles WHERE code = 'project_manager' LIMIT 1")
        owner_u = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))

    # Self-role permission edit and self-role assignment are refused
    r_self_perm = client.put(
        f"/settings/api/roles/{sa_role['id']}/permissions",
        headers={"X-CSRF-Token": csrf_owner},
        json={"grants": [{"module_key": "crm", "action": "view", "data_scope": "all"}], "confirm_sensitive": True},
    )
    assert r_self_perm.status_code == 403

    r_self_role = client.put(
        f"/settings/api/users/{owner_u['id']}/role",
        headers={"X-CSRF-Token": csrf_owner},
        json={"role_id": pm_role["id"]},
    )
    assert r_self_role.status_code in (403, 409)

    r_self_ovr = client.put(
        f"/settings/api/users/{owner_u['id']}/overrides",
        headers={"X-CSRF-Token": csrf_owner},
        json={"overrides": [{"module_key": "crm", "action": "view", "effect": "grant", "reason": "self edit test blocked"}]},
    )
    assert r_self_ovr.status_code == 403

    r_arch = client.post(
        f"/settings/api/roles/{sa_role['id']}/archive",
        headers={"X-CSRF-Token": csrf_owner},
        json={},
    )
    assert r_arch.status_code in (400, 403, 409)
