"""Audit remediation round 4, commit 2 (M3): only the Owner, with a fresh password, changes a live integration."""
from __future__ import annotations

import psycopg
import pytest

from app import adapters as ad
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")
LIVE_KEY = "live-owner-key-0123456789abcdef"
NEW_KEY = "replacement-key-0123456789abcdef"
SECRET_FIELD = {"calendly": "webhook_signing_key", "slack": "signing_secret", "clickup": "client_secret"}


@pytest.fixture
def live(app, test_db_url, monkeypatch):
    """PM holds integrations.edit; calendly, slack and clickup are live."""
    for var in ("CALENDLY_WEBHOOK_SIGNING_KEY", "SLACK_SIGNING_SECRET", "CLICKUP_CLIENT_ID", "CLICKUP_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        saved = conn.execute("SELECT * FROM integration_connections WHERE provider = ANY(%s)", (list(SECRET_FIELD),)).fetchall()
        conn.execute("DELETE FROM integration_connections WHERE provider = ANY(%s)", (list(SECRET_FIELD),))
        role = conn.execute("SELECT role_id FROM users WHERE email = %s", (PM[0],)).fetchone()[0]
        for action in ("view", "edit"):
            conn.execute("INSERT INTO role_permissions (role_id, module_key, action, data_scope) VALUES (%s, 'integrations', %s, 'all') ON CONFLICT DO NOTHING", (role, action))
    with app.app_context():
        for provider, field in SECRET_FIELD.items():
            ad.upsert_connection(provider, True, False, {"client_id": "cid"} if provider == "clickup" else {}, {field: LIVE_KEY}, None)
    yield
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("DELETE FROM role_permissions WHERE role_id = %s AND module_key = 'integrations'", (role,))
        conn.execute("DELETE FROM integration_connections WHERE provider = ANY(%s)", (list(SECRET_FIELD),))
        for row in saved:
            conn.execute(f"INSERT INTO integration_connections VALUES ({', '.join(['%s'] * len(row))})", [psycopg.types.json.Jsonb(v) if isinstance(v, dict) else v for v in row])


def _state(app, provider):
    with app.app_context():
        row = ad.get_connection_raw(provider)
        return row["is_enabled"], row["sandbox_mode"], ad.decrypt_credentials_strict(row["credentials_encrypted"])[SECRET_FIELD[provider]]


def _bodies(provider, **extra):
    if provider == "calendly":
        return "/integrations/api/calendly/connect", {"sandbox_mode": True, "webhook_signing_key": NEW_KEY, **extra}
    return f"/integrations/api/connections/{provider}", {"sandbox_mode": True, "is_enabled": True, "secrets": {SECRET_FIELD[provider]: NEW_KEY}, **extra}


@pytest.mark.parametrize("provider", ["calendly", "slack"])
def test_sandbox_downgrade_cannot_replace_live_secrets(app, client, live, provider):
    url, body = _bodies(provider)
    csrf = login_as(client, *PM)
    assert client.post(url, headers={"X-CSRF-Token": csrf}, json=body).status_code == 403
    assert _state(app, provider) == (True, False, LIVE_KEY)

    csrf = login_as(client, *OWNER)
    res = client.post(url, headers={"X-CSRF-Token": csrf}, json=body)
    assert res.status_code == 403 and res.get_json()["confirm_password_required"] is True
    assert _state(app, provider) == (True, False, LIVE_KEY)
    url, body = _bodies(provider, confirm_password=OWNER[1])
    assert client.post(url, headers={"X-CSRF-Token": csrf}, json=body).status_code == 200
    assert _state(app, provider) == (True, True, NEW_KEY)


def test_kill_switch_stays_open_but_keeps_the_connection_live(app, client, live):
    csrf = login_as(client, *PM)
    res = client.post("/integrations/api/connections/slack", headers={"X-CSRF-Token": csrf}, json={"is_enabled": False, "config_json": {}, "secrets": {}})
    assert res.status_code == 200
    assert _state(app, "slack") == (False, False, LIVE_KEY)
    url, body = _bodies("slack")
    assert client.post(url, headers={"X-CSRF-Token": csrf}, json=body).status_code == 403


def test_oauth_cannot_replace_a_live_account_without_owner_and_recent_login(app, client, live, monkeypatch):
    from app.blueprints import integrations as integ

    monkeypatch.setattr(integ, "exchange_oauth_code", lambda **k: {"access_token": "other-account"})
    login_as(client, *PM)
    assert client.get("/integrations/oauth/clickup/start").status_code == 403
    assert client.get("/integrations/oauth/clickup/start?mode=live").status_code == 403
    assert client.get("/integrations/oauth/clickup/callback?code=abc&state=xyz").status_code == 403

    login_as(client, *OWNER)
    assert client.get("/integrations/oauth/clickup/start?check=1").get_json() == {"ok": True}
    assert client.get("/integrations/oauth/clickup/start?mode=live").status_code == 302
    monkeypatch.setattr("app.auth.recent_auth_ok", lambda: False)
    for url in ("start", "start?mode=live", "callback?code=abc&state=xyz"):
        res = client.get(f"/integrations/oauth/clickup/{url}")
        assert res.status_code == 403 and res.get_json()["reauth_required"] is True
