"""ERP v3 Phase 0: goal and key result edits through decide(goals, edit) with scope (spec 06 section 6.5, 08 section 8.4)."""
from __future__ import annotations

import uuid

import pytest

from tests.conftest import login_as
from tests.v3p0_support import BD, EDITOR, OWNER, PM, audit_rows, grant, manager_link, one, run, user_id


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _period(dsn: str, label: str = "Q4 2026") -> int:
    return int(one(dsn, "SELECT id FROM goal_periods WHERE label = %s", (label,))["id"])


def _next_period(dsn: str) -> int:
    run(
        dsn,
        "INSERT INTO goal_periods (label, starts_on, ends_on, status) VALUES ('Q1 2027', '2027-01-01', '2027-03-31', 'planned') ON CONFLICT (label) DO NOTHING",
    )
    return _period(dsn, "Q1 2027")


def _goal(dsn: str, owner_email: str, *, visibility: str = "company", title: str | None = None) -> dict:
    owner = user_id(dsn, owner_email)
    return one(
        dsn,
        """
        INSERT INTO goals (period_id, category, title, owner_user_id, visibility, status, created_by)
        VALUES (%s, 'department', %s, %s, %s, 'active', %s)
        RETURNING *
        """,
        (_period(dsn), title or f"V3P0 goal {uuid.uuid4().hex[:6]}", owner, visibility, owner),
    )


def _kr(dsn: str, goal_id: int, target: str = "50") -> dict:
    return one(
        dsn,
        """
        INSERT INTO goal_key_results (goal_id, title, metric_key, unit, direction, baseline_value, target_value, current_value)
        VALUES (%s, 'Videos shipped', 'manual', 'count', 'increase', 0, %s, 10)
        RETURNING *
        """,
        (goal_id, target),
    )


def _version(dsn: str, table: str, row_id: int) -> str:
    assert table in ("goals", "goal_key_results")
    return one(dsn, f"SELECT updated_at FROM {table} WHERE id = %s", (row_id,))["updated_at"].isoformat()  # noqa: S608 - literal table


# ---------------------------------------------------------------------------
# Flag off keeps the v2 rules
# ---------------------------------------------------------------------------

def test_flag_off_keeps_v2_goal_rules_and_hides_new_routes(client, test_db_url, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    goal = _goal(test_db_url, EDITOR[0])
    kr = _kr(test_db_url, goal["id"])
    with manager_link(test_db_url, EDITOR[0], PM[0]), grant(test_db_url, PM[0], "goals", ("view", "edit"), "team"):
        csrf = login_as(client, *PM)
        # v2: only the goal owner or Super Admin, whatever the Role Builder scope says.
        r = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "PM rename"})
        assert r.status_code == 403
        assert client.get(f"/goals/api/goals/{goal['id']}").status_code == 404
        assert client.patch(f"/goals/api/key-results/{kr['id']}", headers=_h(csrf), json={"title": "x"}).status_code == 404
        assert client.post(f"/goals/api/goals/{goal['id']}/archive", headers=_h(csrf), json={}).status_code == 404
        # The permission check runs before the flag gate: no goals.create here, so 403 (the Owner gets 404, see test_v3_phase0_flag).
        assert client.post(f"/goals/api/goals/{goal['id']}/copy", headers=_h(csrf), json={}).status_code == 403
    csrf = login_as(client, *OWNER)
    # v2 PATCH contract: no updated_at needed, title/status/owner only.
    ok = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "Owner rename v2"})
    assert ok.status_code == 200 and ok.get_json()["goal"]["title"] == "Owner rename v2"


# ---------------------------------------------------------------------------
# decide(goals, edit) with scope
# ---------------------------------------------------------------------------

def test_manager_with_team_scope_edits_team_goal(client, test_db_url, qw_on):
    goal = _goal(test_db_url, EDITOR[0], visibility="private")
    outsider_goal = _goal(test_db_url, BD[0])
    with manager_link(test_db_url, EDITOR[0], PM[0]), grant(test_db_url, PM[0], "goals", ("view", "edit"), "team"):
        login_as(client, *PM)
        view = client.get(f"/goals/api/goals/{goal['id']}").get_json()
        assert "title" in view["editable_fields"]
        csrf = login_as(client, *PM)
        r = client.patch(
            f"/goals/api/goals/{goal['id']}",
            headers=_h(csrf),
            json={"title": "Team goal renamed by manager", "description": "Why this matters", "updated_at": view["goal"]["updated_at"]},
        )
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["goal"]["description"] == "Why this matters"
        outside = client.patch(f"/goals/api/goals/{outsider_goal['id']}", headers=_h(csrf), json={"title": "Not my team", "updated_at": _version(test_db_url, "goals", outsider_goal["id"])})
        assert outside.status_code == 403
    audit = audit_rows(test_db_url, "goal", goal["id"], "goal_updated")
    assert len(audit) == 1 and audit[0]["new_data"]["title"] == "Team goal renamed by manager"


def test_editor_cannot_edit_team_goal(client, test_db_url, qw_on):
    goal = _goal(test_db_url, PM[0])
    version = _version(test_db_url, "goals", goal["id"])
    csrf = login_as(client, *EDITOR)  # seeded editor role: no goals rights at all
    assert client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "Editor try", "updated_at": version}).status_code == 403
    with grant(test_db_url, EDITOR[0], "goals", ("view", "edit"), "own"):
        csrf = login_as(client, *EDITOR)
        r = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "Editor try", "updated_at": version})
        assert r.status_code == 403
        own_goal = _goal(test_db_url, EDITOR[0])
        mine = client.patch(f"/goals/api/goals/{own_goal['id']}", headers=_h(csrf), json={"title": "My own goal", "updated_at": _version(test_db_url, "goals", own_goal["id"])})
        assert mine.status_code == 200, mine.get_json()
    assert one(test_db_url, "SELECT title FROM goals WHERE id = %s", (goal["id"],))["title"] == goal["title"]


def test_full_goal_edit_unknown_field_and_stale(client, test_db_url, qw_on):
    goal = _goal(test_db_url, OWNER[0], visibility="company")
    parent = _goal(test_db_url, OWNER[0], visibility="company")
    period = _next_period(test_db_url)
    csrf = login_as(client, *OWNER)
    version = _version(test_db_url, "goals", goal["id"])
    r = client.patch(
        f"/goals/api/goals/{goal['id']}",
        headers=_h(csrf),
        json={
            "title": "Company revenue",
            "description": "Line one\nLine two",
            "owner_user_id": user_id(test_db_url, PM[0]),
            "period_id": period,
            "parent_goal_id": parent["id"],
            "status": "draft",
            "updated_at": version,
        },
    )
    assert r.status_code == 200, r.get_json()
    assert set(r.get_json()["changed"]) == {"title", "description", "owner_user_id", "period_id", "parent_goal_id", "status"}
    new_version = r.get_json()["goal"]["updated_at"]
    cycle = client.patch(f"/goals/api/goals/{parent['id']}", headers=_h(csrf), json={"parent_goal_id": goal["id"], "updated_at": _version(test_db_url, "goals", parent["id"])})
    assert cycle.status_code == 400 and "parent_goal_id" in cycle.get_json()["fields"]
    unknown = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"created_by": 1, "updated_at": new_version})
    assert unknown.status_code == 400 and unknown.get_json()["code"] == "unknown_fields"
    stale = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "Late writer", "updated_at": version})
    assert stale.status_code == 409 and stale.get_json()["current"]["title"] == "Company revenue"


def test_archive_restore_goal_and_archived_is_read_only(client, test_db_url, qw_on):
    goal = _goal(test_db_url, OWNER[0])
    csrf = login_as(client, *OWNER)
    arch = client.post(f"/goals/api/goals/{goal['id']}/archive", headers=_h(csrf), json={"reason": "Dropped this quarter"})
    assert arch.status_code == 200 and arch.get_json()["goal"]["archived_at"]
    assert client.post(f"/goals/api/goals/{goal['id']}/archive", headers=_h(csrf), json={}).status_code == 409
    listing = client.get(f"/goals?format=json&period_id={goal['period_id']}").get_json()
    assert goal["id"] not in [n["id"] for n in listing["goals"]]
    edit = client.patch(f"/goals/api/goals/{goal['id']}", headers=_h(csrf), json={"title": "Edit archived", "updated_at": arch.get_json()["goal"]["updated_at"]})
    assert edit.status_code == 409 and edit.get_json()["code"] == "archived"
    restore = client.post(f"/goals/api/goals/{goal['id']}/restore", headers=_h(csrf), json={})
    assert restore.status_code == 200 and restore.get_json()["goal"]["archived_at"] is None
    actions = [a["action"] for a in audit_rows(test_db_url, "goal", goal["id"])]
    assert actions == ["goal_archived", "goal_restored"]


# ---------------------------------------------------------------------------
# Key results
# ---------------------------------------------------------------------------

def test_kr_edit_fields_and_target_change_is_logged(client, test_db_url, qw_on):
    goal = _goal(test_db_url, OWNER[0])
    kr = _kr(test_db_url, goal["id"], target="50")
    csrf = login_as(client, *OWNER)
    version = _version(test_db_url, "goal_key_results", kr["id"])
    no_reason = client.patch(f"/goals/api/key-results/{kr['id']}", headers=_h(csrf), json={"target_value": 60, "updated_at": version})
    assert no_reason.status_code == 400 and no_reason.get_json()["code"] == "reason_required"
    r = client.patch(
        f"/goals/api/key-results/{kr['id']}",
        headers=_h(csrf),
        json={"target_value": 60, "reason": "Two new clients signed", "updated_at": version},
    )
    assert r.status_code == 200, r.get_json()
    hist = r.get_json()["target_history"]
    assert hist[0]["from"] == "50.0000" and hist[0]["to"] == "60.0000" and hist[0]["reason"] == "Two new clients signed"
    assert hist[0]["by"] == "Hasan Rizvee"
    logged = audit_rows(test_db_url, "key_result", kr["id"], "key_result_target_changed")
    assert len(logged) == 1

    version = r.get_json()["key_result"]["updated_at"]
    pm_uid = user_id(test_db_url, PM[0])
    r2 = client.patch(
        f"/goals/api/key-results/{kr['id']}",
        headers=_h(csrf),
        json={
            "title": "Followers gained",
            "metric_key": "social.followers_delta",
            "metric_params": {"platform": "youtube"},
            "baseline_value": 5,
            "unit": "count",
            "direction": "increase",
            "owner_user_id": pm_uid,
            "updated_at": version,
        },
    )
    assert r2.status_code == 200, r2.get_json()
    body = r2.get_json()["key_result"]
    assert body["metric_key"] == "social.followers_delta" and body["metric_params"] == {"platform": "youtube"}
    assert body["owner_user_id"] == pm_uid and body["baseline_value"] == "5.0000"
    view = client.get(f"/goals/api/key-results/{kr['id']}").get_json()
    assert len(view["target_history"]) == 1 and "target_value" in view["editable_fields"]

    bad_metric = client.patch(f"/goals/api/key-results/{kr['id']}", headers=_h(csrf), json={"metric_params": {"nope": 1}, "updated_at": body["updated_at"]})
    assert bad_metric.status_code == 400 and "metric_params" in bad_metric.get_json()["fields"]
    same_as_start = client.patch(f"/goals/api/key-results/{kr['id']}", headers=_h(csrf), json={"baseline_value": 60, "updated_at": body["updated_at"]})
    assert same_as_start.status_code == 400 and "target_value" in same_as_start.get_json()["fields"]


def test_kr_owner_with_own_scope_and_archive(client, test_db_url, qw_on):
    goal = _goal(test_db_url, OWNER[0])
    kr = _kr(test_db_url, goal["id"])
    run(test_db_url, "UPDATE goal_key_results SET owner_user_id = %s WHERE id = %s", (user_id(test_db_url, BD[0]), kr["id"]))
    other_kr = _kr(test_db_url, goal["id"])
    with grant(test_db_url, BD[0], "goals", ("edit",), "own"):
        csrf = login_as(client, *BD)
        mine = client.patch(f"/goals/api/key-results/{kr['id']}", headers=_h(csrf), json={"title": "BD owned KR", "updated_at": _version(test_db_url, "goal_key_results", kr["id"])})
        assert mine.status_code == 200, mine.get_json()
        theirs = client.patch(f"/goals/api/key-results/{other_kr['id']}", headers=_h(csrf), json={"title": "Not mine", "updated_at": _version(test_db_url, "goal_key_results", other_kr["id"])})
        assert theirs.status_code == 403
        checkin = client.post(f"/goals/api/key-results/{other_kr['id']}/checkins", headers=_h(csrf), json={"value": 20})
        assert checkin.status_code == 403
        arch = client.post(f"/goals/api/key-results/{kr['id']}/archive", headers=_h(csrf), json={})
        assert arch.status_code == 200, arch.get_json()
        locked = client.post(f"/goals/api/key-results/{kr['id']}/checkins", headers=_h(csrf), json={"value": 20})
        assert locked.status_code == 409
        assert client.post(f"/goals/api/key-results/{kr['id']}/restore", headers=_h(csrf), json={}).status_code == 200


def test_copy_goal_to_next_period(client, test_db_url, qw_on):
    goal = _goal(test_db_url, OWNER[0], visibility="company", title="Copy me to next quarter")
    kr = _kr(test_db_url, goal["id"])
    archived_kr = _kr(test_db_url, goal["id"])
    run(test_db_url, "UPDATE goal_key_results SET archived_at = NOW() WHERE id = %s", (archived_kr["id"],))
    nxt = _next_period(test_db_url)
    csrf = login_as(client, *OWNER)
    r = client.post(f"/goals/api/goals/{goal['id']}/copy", headers=_h(csrf), json={})
    assert r.status_code == 201, r.get_json()
    new_goal = r.get_json()["goal"]
    assert new_goal["period_id"] == nxt and new_goal["title"] == goal["title"]
    assert r.get_json()["key_results_copied"] == 1
    copied = one(test_db_url, "SELECT * FROM goal_key_results WHERE goal_id = %s", (new_goal["id"],))
    assert copied["title"] == kr["title"] and copied["current_value"] is None and copied["target_value"] == kr["target_value"]
    same = client.post(f"/goals/api/goals/{goal['id']}/copy", headers=_h(csrf), json={"period_id": goal["period_id"]})
    assert same.status_code == 400
    assert client.post(f"/goals/api/goals/{goal['id']}/copy", headers=_h(csrf), json={"bogus": 1}).status_code == 400


def test_add_key_result_with_owner_and_owner_checks_in(client, test_db_url, monkeypatch):
    goal = _goal(test_db_url, OWNER[0])
    bd_uid = user_id(test_db_url, BD[0])
    payload = {"title": "Calls booked", "metric_key": "manual", "target_value": 12, "owner_user_id": bd_uid}
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    csrf = login_as(client, *OWNER)
    v2 = client.post(f"/goals/api/goals/{goal['id']}/key-results", headers=_h(csrf), json=payload)
    assert v2.status_code == 201 and v2.get_json()["key_result"]["owner_user_id"] is None  # v2 ignores the field
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    created = client.post(f"/goals/api/goals/{goal['id']}/key-results", headers=_h(csrf), json=payload)
    assert created.status_code == 201, created.get_json()
    kr_id = created.get_json()["key_result"]["id"]
    assert created.get_json()["key_result"]["owner_user_id"] == bd_uid
    bad_owner = client.post(f"/goals/api/goals/{goal['id']}/key-results", headers=_h(csrf), json={**payload, "owner_user_id": 999999})
    assert bad_owner.status_code == 400
    with grant(test_db_url, BD[0], "goals", ("edit",), "own"):
        csrf = login_as(client, *BD)
        checkin = client.post(f"/goals/api/key-results/{kr_id}/checkins", headers=_h(csrf), json={"value": 5})
        assert checkin.status_code == 201, checkin.get_json()
        # A KR owner with own scope cannot add key results to someone else's goal.
        assert client.post(f"/goals/api/goals/{goal['id']}/key-results", headers=_h(csrf), json=payload).status_code == 403
