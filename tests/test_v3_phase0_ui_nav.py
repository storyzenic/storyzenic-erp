"""ERP v3 Phase 0B: grouped sidebar and "+ New" menu (spec 06 section 6.2), live only while QUICK_WINS_V3=on."""
from __future__ import annotations

import contextlib
from typing import Iterator

import pytest

from tests.conftest import login_as
from tests.v3p0_support import ACCOUNTS, BD, EDITOR, OWNER, PM, connect, user_id

V3_ASSETS = ("css/v3-ui.css", "js/shell-v3.js", "js/inline-edit.js")


@contextlib.contextmanager
def deny(dsn: str, email: str, module: str, action: str) -> Iterator[None]:
    uid = user_id(dsn, email)
    with connect(dsn) as conn:
        conn.execute(
            """
            INSERT INTO user_permission_overrides (user_id, module_key, action, effect, data_scope, reason)
            VALUES (%s, %s, %s, 'deny', 'own', 'v3 phase 0b nav test')
            ON CONFLICT (user_id, module_key, action) DO UPDATE SET effect = 'deny'
            """,
            (uid, module, action),
        )
        conn.execute("UPDATE users SET permissions_version = permissions_version + 1 WHERE id = %s", (uid,))
    try:
        yield
    finally:
        with connect(dsn) as conn:
            conn.execute(
                "DELETE FROM user_permission_overrides WHERE user_id = %s AND module_key = %s AND action = %s",
                (uid, module, action),
            )
            conn.execute("UPDATE users SET permissions_version = permissions_version + 1 WHERE id = %s", (uid,))


def _nav(client, who):
    login_as(client, *who)
    resp = client.get("/api/nav")
    assert resp.status_code == 200
    return resp.get_json()


def _links(data) -> dict[str, str]:
    return {it["link"]: grp["group"] for grp in data.get("groups", []) for it in grp["items"]}


@pytest.mark.parametrize("who", [OWNER, ACCOUNTS, PM, EDITOR, BD])
def test_flag_off_keeps_the_v2_nav_payload_and_no_v3_assets(client, monkeypatch, who):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    data = _nav(client, who)
    assert "nav_version" not in data and "groups" not in data and "create_menu" not in data
    assert data["items"], "the v2 flat item list is still served"
    html = client.get("/overview").get_data(as_text=True) if who != EDITOR else client.get("/").get_data(as_text=True)
    for asset in V3_ASSETS:
        assert asset not in html


def test_flag_on_groups_follow_the_spec_order(client, monkeypatch):
    from app.nav_v3 import GROUP_ORDER

    monkeypatch.setenv("QUICK_WINS_V3", "on")
    data = _nav(client, OWNER)
    assert data["nav_version"] == "v3"
    names = [g["group"] for g in data["groups"]]
    assert names == list(GROUP_ORDER)
    links = _links(data)
    # Accounting, Payroll, Attendance and People were hard to reach in v2; they now sit in Money and Team.
    assert links["/accounting"] == "Money" and links["/payroll"] == "Money"
    assert links["/attendance"] == "Team" and links["/people"] == "Team" and links["/leave-calendar"] == "Team"
    assert links["/crm/pipeline"] == "Sales" and links["/production"] == "Work" and links["/settings"] == "System"
    assert data["items"], "the flat list stays for the v2 palette and the page title lookup"
    html = client.get("/overview").get_data(as_text=True)
    for asset in V3_ASSETS:
        assert asset in html


@pytest.mark.parametrize("who", [ACCOUNTS, PM, EDITOR, BD])
def test_flag_on_items_honour_view_rights(client, monkeypatch, who):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    data = _nav(client, who)
    v2_modules = {it["key"] for it in data["items"]}
    for grp in data["groups"]:
        for it in grp["items"]:
            if it["key"] == "settings":
                assert data["can_settings"], it
                continue
            assert it["module"] in v2_modules, (who[0], it)


def test_role_specific_sections(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    accounts = _links(_nav(client, ACCOUNTS))
    assert {"/accounting", "/payroll", "/attendance", "/people"} <= set(accounts)
    assert "/crm/pipeline" not in accounts and "/goals" not in accounts
    assert "/people/red-flags" in accounts  # people.approve

    editor = _links(_nav(client, EDITOR))
    assert "/production" in editor and "/attendance" in editor
    assert "/accounting" not in editor and "/crm" not in editor and "/settings" not in editor
    assert "/people/red-flags" not in editor and "/automations" not in editor

    bd = _links(_nav(client, BD))
    assert {"/crm/pipeline", "/crm", "/crm/people", "/website"} <= set(bd)
    assert "/people" not in bd and "/payroll" not in bd and "/production" not in bd


def test_denied_view_hides_the_item(client, monkeypatch, test_db_url):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    assert "/attendance" in _links(_nav(client, ACCOUNTS))
    with deny(test_db_url, ACCOUNTS[0], "attendance", "view"):
        links = _links(_nav(client, ACCOUNTS))
        assert "/attendance" not in links and "/leave-calendar" not in links


def test_create_menu_honours_create_rights(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    owner = {c["label"] for c in _nav(client, OWNER)["create_menu"]}
    assert {"Task or deliverable", "Deal", "Client", "Goal", "Expense"} <= owner
    bd = {c["label"] for c in _nav(client, BD)["create_menu"]}
    assert "Deal" in bd and "Expense" not in bd and "Task or deliverable" not in bd
    editor = {c["label"] for c in _nav(client, EDITOR)["create_menu"]}
    assert "Deal" not in editor and "Expense" not in editor and "Client" not in editor
    for item in _nav(client, EDITOR)["create_menu"]:
        assert item["href"].startswith("/") and not item["href"].startswith("//")


def test_shell_script_has_no_inline_handlers_and_is_loaded_with_the_flag_only(client, monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("static/js/shell-v3.js", "static/js/inline-edit.js"):
        text = (root / name).read_text(encoding="utf-8")
        assert "innerHTML" in text  # built with escaped strings; handlers are bound with addEventListener
        assert " onclick=" not in text and " onchange=" not in text and " oninput=" not in text
        assert "eval(" not in text and "new Function" not in text
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    login_as(client, *EDITOR)
    html = client.get("/").get_data(as_text=True)
    assert "js/shell-v3.js" in html
