"""ERP v3 Phase 0: HR rule values as plain fields through the dual-control policy version path (08 section 8.4)."""
from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest

from tests.conftest import login_as
from tests.v3p0_support import ACCOUNTS, EDITOR, OWNER, PM, one, user_id

PATH = "/settings/api/hr/rule-values"


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _future_effective(dsn: str) -> str:
    row = one(dsn, "SELECT COALESCE(MAX(month_key), '2026-01') AS mk FROM payroll_runs WHERE status IN ('finalized', 'paid')")
    return f"{max(2099, int(row['mk'][:4]) + 1)}-03-01"


def _cancel_pending(dsn: str) -> None:
    from app.approvals import cancel_approval

    rows = psycopg.connect(dsn, autocommit=True).execute(
        "SELECT id, creator_id FROM approvals WHERE entity_type = 'hr_policy_version' AND status = 'pending'"
    ).fetchall()
    for aid, creator in rows:
        cancel_approval(aid, creator, "v3p0 test cleanup")


def test_flag_off_rule_values_404(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    csrf = login_as(client, *OWNER)
    assert client.get(PATH).status_code == 404
    assert client.post(PATH, headers=_h(csrf), json={"late_grace_minutes": 18, "reason": "Owner decision"}).status_code == 404


def test_get_shows_current_values_without_inventing_any(client, test_db_url, qw_on):
    login_as(client, *ACCOUNTS)
    body = client.get(PATH).get_json()
    from app.policy import DEFAULT_POLICY_JSON

    assert body["values"]["late_grace_minutes"] == DEFAULT_POLICY_JSON["late"]["grace_minutes"]
    assert body["values"]["friday_lunch_bdt"] is DEFAULT_POLICY_JSON["off_day"]["lunch_amount_bdt"] is None
    assert body["fields"]["late_grace_minutes"]["min"] == 15 and body["fields"]["late_grace_minutes"]["max"] == 20
    assert body["fields"]["friday_lunch_bdt"]["min"] == 0
    # Same read right as the existing policy-versions list (payroll.view).
    login_as(client, *EDITOR)
    assert client.get(PATH).status_code == 200
    client.get("/logout")
    assert client.get(PATH).status_code in (302, 401)


def test_validation_and_rbac(client, test_db_url, qw_on):
    eff = _future_effective(test_db_url)
    for who in (PM, EDITOR):
        csrf = login_as(client, *who)
        assert client.post(PATH, headers=_h(csrf), json={"late_grace_minutes": 18, "reason": "Not my call", "effective_from": eff}).status_code == 403
    csrf = login_as(client, *OWNER)
    assert client.post(PATH, json={"late_grace_minutes": 18, "reason": "No CSRF", "effective_from": eff}).status_code in (400, 403)
    bad_cases = [
        {"late_grace_minutes": 14},
        {"late_grace_minutes": 21},
        {"late_grace_minutes": 17.5},
        {"late_grace_minutes": True},
        {"late_grace_minutes": "abc"},
        {"friday_lunch_bdt": -1},
        {"friday_lunch_bdt": "lots"},
        {"friday_lunch_bdt": 10001},
        {"late_grace_minutes": 18, "effective_from": "next week"},
    ]
    for case in bad_cases:
        r = client.post(PATH, headers=_h(csrf), json={"reason": "Owner decision", "effective_from": eff, **case})
        assert r.status_code == 400 and r.get_json()["code"] == "validation_error", case
    unknown = client.post(PATH, headers=_h(csrf), json={"late_grace_minutes": 18, "overtime_multiplier": 1.5, "reason": "Owner decision"})
    assert unknown.status_code == 400 and unknown.get_json()["fields"] == ["overtime_multiplier"]
    nothing = client.post(PATH, headers=_h(csrf), json={"reason": "Owner decision", "effective_from": eff})
    assert nothing.status_code == 400 and nothing.get_json()["code"] == "no_changes"
    short_reason = client.post(PATH, headers=_h(csrf), json={"late_grace_minutes": 18, "reason": "ok", "effective_from": eff})
    assert short_reason.status_code == 400
    same = client.post(PATH, headers=_h(csrf), json={"late_grace_minutes": 15, "reason": "Same as today", "effective_from": eff})
    assert same.status_code == 400 and "No changes" in same.get_json()["error"]
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM approvals WHERE entity_type = 'hr_policy_version' AND status = 'pending'")["c"] == 0


def test_submit_is_202_for_owner_and_needs_a_second_person(app, client, test_db_url, qw_on):
    eff = _future_effective(test_db_url)
    owner_id = user_id(test_db_url, OWNER[0])
    before = one(test_db_url, "SELECT COUNT(*) AS c FROM hr_policy_versions")["c"]
    try:
        csrf_owner = login_as(client, *OWNER)
        owner_submit = client.post(PATH, headers=_h(csrf_owner), json={"late_grace_minutes": 20, "reason": "Owner tries alone", "effective_from": eff})
        assert owner_submit.status_code == 202, owner_submit.get_json()
        owner_aid = owner_submit.get_json()["approval_id"]
        # The Owner cannot approve their own request; it stays pending and changes nothing.
        self_approve = client.post(f"/admin/api/approvals/{owner_aid}/decide", headers=_h(csrf_owner), json={"decision": "approved", "decision_note": "self"})
        assert self_approve.status_code in (400, 403)
        assert one(test_db_url, "SELECT COUNT(*) AS c FROM hr_policy_versions")["c"] == before
        assert client.post(f"/admin/api/approvals/{owner_aid}/cancel", headers=_h(csrf_owner), json={"note": "withdrawn"}).status_code == 200

        csrf_acc = login_as(client, *ACCOUNTS)
        r = client.post(
            PATH,
            headers=_h(csrf_acc),
            json={"late_grace_minutes": "18", "friday_lunch_bdt": 250, "reason": "Owner decided grace and Friday lunch", "effective_from": eff},
        )
        assert r.status_code == 202, r.get_json()
        body = r.get_json()
        assert body["pending_approval"] is True and body["effective_from"] == eff
        changed_paths = {d.get("path") or d.get("key") or str(d) for d in body["diff"]}
        assert any("grace_minutes" in p for p in changed_paths) and any("lunch_amount_bdt" in p for p in changed_paths)
        approval = one(test_db_url, "SELECT * FROM approvals WHERE id = %s", (body["approval_id"],))
        assert approval["entity_type"] == "hr_policy_version" and approval["status"] == "pending"
        listing = client.get(PATH).get_json()
        assert any(p["approval_id"] == body["approval_id"] for p in listing["pending"])
        assert listing["values"]["late_grace_minutes"] == 15  # unchanged until a second person approves
        login_as(client, *EDITOR)
        assert client.get(PATH).get_json()["pending"] == []  # staff see the values, not pending requests

        csrf_owner = login_as(client, *OWNER)
        conflict = client.post(PATH, headers=_h(csrf_owner), json={"late_grace_minutes": 16, "reason": "Competing request", "effective_from": eff})
        assert conflict.status_code == 409
        decided = client.post(f"/admin/api/approvals/{body['approval_id']}/decide", headers=_h(csrf_owner), json={"decision": "approved", "decision_note": "Agreed"})
        assert decided.status_code == 200, decided.get_json()
        version = one(test_db_url, "SELECT * FROM hr_policy_versions WHERE effective_from = %s::date", (eff,))
        assert version is not None
        assert version["policy_json"]["late"]["grace_minutes"] == 18
        assert Decimal(str(version["policy_json"]["off_day"]["lunch_amount_bdt"])) == Decimal("250")
        assert approval["creator_id"] != owner_id
    finally:
        with app.app_context():
            _cancel_pending(test_db_url)
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute("ALTER TABLE hr_policy_versions DISABLE TRIGGER trg_hr_policy_versions_no_delete")
            conn.execute("DELETE FROM hr_policy_versions WHERE effective_from = %s::date", (eff,))
            conn.execute("ALTER TABLE hr_policy_versions ENABLE TRIGGER trg_hr_policy_versions_no_delete")
