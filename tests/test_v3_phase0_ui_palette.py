"""ERP v3 Phase 0B: Ctrl/Cmd+K palette search. 404 while QUICK_WINS_V3 is off; never returns a record the caller
cannot open (every row passes can_access_entity); parameterised SQL with escaped wildcards; per-user rate limit."""
from __future__ import annotations

import uuid

import pytest

from tests.conftest import login_as
from tests.v3p0_support import ACCOUNTS, BD, EDITOR, EDITOR2, OWNER, PM, connect, employee_id, one, user_id

URL = "/api/v3/palette/search"
ENTITY_OF = {"deliverable": "deliverable", "client": "client", "goal": "goal", "employee": "employee", "deal": "lead", "contact": "person"}


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


@pytest.fixture()
def token() -> str:
    return "pal" + uuid.uuid4().hex[:8]


@pytest.fixture()
def records(test_db_url, token):
    """One record of each searchable kind, all titled with a unique token so searches are isolated."""
    dsn = test_db_url
    client_id = int(one(dsn, "INSERT INTO clients (company_name, primary_contact_name, primary_email) VALUES (%s, 'Ada', 'ada@client.test') RETURNING id", (f"{token} Client",))["id"])
    project_id = int(one(dsn, "INSERT INTO projects (client_id, title, pm_id) VALUES (%s, %s, %s) RETURNING id", (client_id, f"{token} Project", user_id(dsn, PM[0])))["id"])
    mine = int(one(
        dsn,
        "INSERT INTO deliverables (project_id, client_id, title, stage, assigned_editor_id, due_at) VALUES (%s, %s, %s, 'rough_cut', %s, NOW() + INTERVAL '2 days') RETURNING id",
        (project_id, client_id, f"{token} editor one video", employee_id(dsn, EDITOR[0])),
    )["id"])
    theirs = int(one(
        dsn,
        "INSERT INTO deliverables (project_id, client_id, title, stage, assigned_editor_id, due_at) VALUES (%s, %s, %s, 'rough_cut', %s, NOW() + INTERVAL '2 days') RETURNING id",
        (project_id, client_id, f"{token} editor two video", employee_id(dsn, EDITOR2[0])),
    )["id"])
    period = int(one(dsn, "SELECT id FROM goal_periods ORDER BY starts_on DESC LIMIT 1")["id"])
    owner = user_id(dsn, OWNER[0])
    public_goal = int(one(
        dsn,
        "INSERT INTO goals (period_id, category, title, owner_user_id, visibility, status, created_by) VALUES (%s, 'department', %s, %s, 'company', 'active', %s) RETURNING id",
        (period, f"{token} public goal", owner, owner),
    )["id"])
    private_goal = int(one(
        dsn,
        "INSERT INTO goals (period_id, category, title, owner_user_id, visibility, status, created_by) VALUES (%s, 'department', %s, %s, 'private', 'active', %s) RETURNING id",
        (period, f"{token} private goal", owner, owner),
    )["id"])
    bd_deal = int(one(dsn, "INSERT INTO leads (lead_name, brand_name, source, stage, owner_id) VALUES (%s, %s, 'manual', 'new', %s) RETURNING id", (f"{token} bd lead", f"{token} BD Brand", user_id(dsn, BD[0])))["id"])
    owner_deal = int(one(dsn, "INSERT INTO leads (lead_name, brand_name, source, stage, owner_id) VALUES (%s, %s, 'manual', 'new', %s) RETURNING id", (f"{token} owner lead", f"{token} Owner Brand", owner))["id"])
    person = int(one(dsn, "INSERT INTO crm_people (full_name) VALUES (%s) RETURNING id", (f"{token} Contact Person",))["id"])
    return {
        "client": client_id, "mine": mine, "theirs": theirs, "public_goal": public_goal, "private_goal": private_goal,
        "bd_deal": bd_deal, "owner_deal": owner_deal, "person": person,
    }


def _search(client, q: str):
    resp = client.get(URL, query_string={"q": q})
    assert resp.status_code == 200, (resp.status_code, resp.get_data(as_text=True)[:200])
    return resp.get_json()


def _ids(data, kind: str) -> set[int]:
    return {r["id"] for r in data["records"] if r["type"] == kind}


def test_404_when_flag_off(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    login_as(client, *OWNER)
    resp = client.get(URL, query_string={"q": "video"})
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "not_found"


def test_login_required(client, qw_on):
    client.get("/logout")
    resp = client.get(URL, query_string={"q": "video"})
    assert resp.status_code == 401


def test_owner_finds_every_kind(client, qw_on, records, token):
    login_as(client, *OWNER)
    data = _search(client, token)
    assert {records["mine"], records["theirs"]} <= _ids(data, "deliverable")
    assert records["client"] in _ids(data, "client")
    assert {records["public_goal"], records["private_goal"]} <= _ids(data, "goal")
    assert {records["bd_deal"], records["owner_deal"]} <= _ids(data, "deal")
    assert records["person"] in _ids(data, "contact")
    for r in data["records"]:
        assert r["href"].startswith("/") and not r["href"].startswith("//")


def test_editor_sees_only_own_deliverables(client, qw_on, records, token):
    login_as(client, *EDITOR)
    data = _search(client, token)
    assert _ids(data, "deliverable") == {records["mine"]}
    assert not _ids(data, "deal") and not _ids(data, "contact") and not _ids(data, "client")
    login_as(client, *EDITOR2)
    assert _ids(_search(client, token), "deliverable") == {records["theirs"]}


def test_private_goal_is_hidden_from_other_users(client, qw_on, records, token):
    login_as(client, *PM)
    goals = _ids(_search(client, token), "goal")
    assert records["public_goal"] in goals and records["private_goal"] not in goals


def test_bd_sees_own_deals_and_no_production_or_staff(client, qw_on, records, token):
    login_as(client, *BD)
    data = _search(client, token)
    assert records["bd_deal"] in _ids(data, "deal")
    assert records["owner_deal"] not in _ids(data, "deal")
    assert not _ids(data, "deliverable") and not _ids(data, "employee")


@pytest.mark.parametrize("who", [OWNER, ACCOUNTS, PM, EDITOR, EDITOR2, BD])
def test_every_returned_record_passes_can_access_entity(app, client, qw_on, records, token, who, test_db_url):
    from app.entity_access import can_access_entity

    login_as(client, *who)
    seen: list[tuple[str, int]] = []
    for q in (token, "video", "an", "er", "Client", "lead", "goal", "Rafiqul", "Sadia"):
        for r in _search(client, q)["records"]:
            seen.append((ENTITY_OF[r["type"]], r["id"]))
    assert seen, who[0]
    with connect(test_db_url) as conn:
        # Same shape as g.current_user (app/__init__.py load_user_and_verify_csrf).
        user = conn.execute(
            """
            SELECT u.*, d.name AS designation_name, r.code AS role_code, r.name AS role_name, r.is_superadmin,
                   r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at, r.updated_at AS role_updated_at
            FROM users u JOIN designations d ON d.id = u.designation_id LEFT JOIN roles r ON r.id = u.role_id
            WHERE u.email = %s
            """,
            (who[0],),
        ).fetchone()
    with app.test_request_context():
        for entity_type, entity_id in seen:
            assert can_access_entity(user, entity_type, entity_id), (who[0], entity_type, entity_id)


def test_pages_and_actions_follow_rights(client, qw_on):
    login_as(client, *EDITOR)
    data = _search(client, "")
    hrefs = {p["href"] for p in data["pages"]}
    assert "/production" in hrefs and "/accounting" not in hrefs and "/crm/pipeline" not in hrefs
    labels = {a["label"] for a in data["actions"]}
    assert "Review approvals" not in labels and "Log call" not in labels
    login_as(client, *OWNER)
    labels = {a["label"] for a in _search(client, "")["actions"]}
    assert {"New task", "Start timer", "Log call", "Review approvals"} <= labels


def test_short_query_returns_no_records(client, qw_on, records):
    login_as(client, *OWNER)
    assert _search(client, "p")["records"] == []


def test_like_wildcards_are_escaped(client, qw_on, records):
    login_as(client, *OWNER)
    for q in ("%%", "__", "%_", "\\%"):
        assert _search(client, q)["records"] == [], q


def test_long_and_odd_queries_are_trimmed_not_errors(client, qw_on):
    login_as(client, *OWNER)
    data = _search(client, "x" * 500 + "\x00\n")
    assert len(data["query"]) <= 80
    assert _search(client, "'; DROP TABLE clients; --")["records"] == []


def test_rate_limited_per_user(client, qw_on, monkeypatch, test_db_url):
    from app.blueprints import shell_v3

    uid = user_id(test_db_url, PM[0])
    with connect(test_db_url) as conn:
        conn.execute("DELETE FROM rate_limit_events WHERE bucket = %s", (f"palette:{uid}",))
    monkeypatch.setattr(shell_v3, "PALETTE_RATE_LIMIT", 2)
    login_as(client, *PM)
    assert client.get(URL, query_string={"q": "a"}).status_code == 200
    assert client.get(URL, query_string={"q": "b"}).status_code == 200
    resp = client.get(URL, query_string={"q": "c"})
    assert resp.status_code == 429 and resp.get_json()["code"] == "rate_limited"
    with connect(test_db_url) as conn:
        conn.execute("DELETE FROM rate_limit_events WHERE bucket = %s", (f"palette:{uid}",))
