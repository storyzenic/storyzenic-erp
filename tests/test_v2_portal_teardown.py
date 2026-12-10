"""Phase 1 Exit Test: Client Portal full teardown (410 stub, retired client accounts, clean codebase)."""
from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from app.db import query_one
from tests.conftest import login_as

ROOT = Path(__file__).resolve().parents[1]


def test_portal_routes_return_410_and_templates_removed(app, client):
    assert not (ROOT / "app" / "blueprints" / "portal.py").exists()
    assert not (ROOT / "templates" / "portal.html").exists()

    for path in ("/portal", "/portal/briefs", "/portal/api/briefs"):
        assert client.get(path).status_code == 410

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        resp = client.open("/portal/api/briefs", method=method, headers={"X-CSRF-Token": csrf}, json={})
        assert resp.status_code == 410, (method, resp.status_code)


def test_portal_removed_from_rbac_and_settings_metadata(app):
    from app.settings_engine import MODULE_DEFAULTS

    assert "portal" not in MODULE_DEFAULTS
    assert "hide_editor_names_default" in MODULE_DEFAULTS["clients"]
    with app.app_context():
        assert query_one("SELECT 1 FROM app_modules WHERE module_key = 'portal'") is None
        assert query_one("SELECT 1 FROM access_rules WHERE module_key = 'portal'") is None
        client_des = query_one("SELECT id, retired_at FROM designations WHERE code = 'client'")
        assert client_des is not None and client_des["retired_at"] is not None
        active_clients = query_one(
            """
            SELECT COUNT(*) AS c FROM users u
            JOIN designations d ON d.id = u.designation_id
            WHERE d.code = 'client' AND u.status = 'active'
            """
        )["c"]
        assert active_clients == 0


def test_retired_client_user_cannot_reactivate_in_db(test_db_url):
    with psycopg.connect(test_db_url) as conn:
        des = conn.execute("SELECT id FROM designations WHERE code = 'client'").fetchone()
        assert des is not None
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute(
                """
                INSERT INTO users (email, password_hash, full_name, designation_id, status)
                VALUES ('client_retry_v2@example.test', 'x', 'Blocked Client', %s, 'active')
                """,
                (des[0],),
            )
        conn.rollback()


def test_no_stray_portal_references_in_app_or_templates():
    allowed_hits = {
        "portal_id", "portal_gone", '"/portal"', '"/portal/<path:rest>"',
        "Client Portal retired", "Client portal module is retired", 'module_key == "portal"', "portal retired", "module_key <> 'portal'",
    }
    for folder in ("app", "templates"):
        for f in (ROOT / folder).rglob("*"):
            if f.is_file() and f.suffix in {".py", ".html"}:
                for lineno, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if "portal" in line.lower():
                        assert any(tok in line for tok in allowed_hits), f"Stray portal ref {f}:{lineno}: {line}"
