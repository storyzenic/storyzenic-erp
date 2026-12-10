"""ERP v3 Phase 0: editable-field framework on deliverables and clients (spec 08 section 8.4, 06 section 6.4)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import login_as
from tests.v3p0_support import ACCOUNTS, BD, EDITOR, OWNER, PM, audit_rows, employee_id, one, run


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _new_client(dsn: str, name: str | None = None) -> int:
    row = one(
        dsn,
        "INSERT INTO clients (company_name, primary_contact_name, primary_email) VALUES (%s, 'Ada', 'ada@client.test') RETURNING id",
        (name or f"V3P0 Client {uuid.uuid4().hex[:6]}",),
    )
    return int(row["id"])


def _new_project(dsn: str, client_id: int, pm_email: str = PM[0]) -> int:
    row = one(
        dsn,
        "INSERT INTO projects (client_id, title, pm_id) VALUES (%s, %s, (SELECT id FROM users WHERE email = %s)) RETURNING id",
        (client_id, f"V3P0 Project {uuid.uuid4().hex[:6]}", pm_email),
    )
    return int(row["id"])


def _new_deliverable(dsn: str, editor_email: str | None = EDITOR[0], stage: str = "rough_cut") -> dict:
    client_id = _new_client(dsn)
    project_id = _new_project(dsn, client_id)
    editor = employee_id(dsn, editor_email) if editor_email else None
    row = one(
        dsn,
        """
        INSERT INTO deliverables (project_id, client_id, title, stage, assigned_editor_id, due_at, delivered_at)
        VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '2 days', CASE WHEN %s = 'final_delivery' THEN NOW() END)
        RETURNING *
        """,
        (project_id, client_id, f"V3P0 Video {uuid.uuid4().hex[:6]}", stage, editor, stage),
    )
    return row


def _get(client, path: str) -> dict:
    resp = client.get(path)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


# ---------------------------------------------------------------------------
# Flag off keeps v2
# ---------------------------------------------------------------------------

def test_flag_off_edit_endpoints_answer_404(client, test_db_url, monkeypatch):
    monkeypatch.delenv("QUICK_WINS_V3", raising=False)
    deliv = _new_deliverable(test_db_url)
    csrf = login_as(client, *OWNER)
    assert client.get(f"/production/api/deliverables/{deliv['id']}").status_code == 404
    r = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "New", "updated_at": "2026-01-01T00:00:00+00:00"})
    assert r.status_code == 404
    assert client.patch(f"/clients/api/clients/{deliv['client_id']}", headers=_h(csrf), json={"status": "paused"}).status_code == 404
    assert one(test_db_url, "SELECT title FROM deliverables WHERE id = %s", (deliv["id"],))["title"] == deliv["title"]


def test_flag_off_unauthenticated_gets_the_login_answer_first(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    client.get("/logout")
    # Authentication runs before the flag gate, so anonymous callers never learn more than on any other route.
    assert client.get("/production/api/deliverables/1").status_code in (302, 401)


# ---------------------------------------------------------------------------
# Deliverable PATCH: each editable field, allowed role saves
# ---------------------------------------------------------------------------

FIELD_CASES = [
    ("title", "Renamed by PM", "Renamed by PM"),
    ("brief_notes", "New brief\nwith two lines", "New brief\nwith two lines"),
    ("deliverable_type", "Shorts Pack", "Shorts Pack"),
    ("estimated_hours", "7.5", "7.50"),
    ("priority", 1, 1),
    ("sla_hours", 72, 72),
    ("assigned_editor_id", "EDITOR2", "EDITOR2"),
    ("due_at", "2027-01-15T15:00:00+06:00", "2027-01-15T09:00:00+00:00"),
]


@pytest.mark.parametrize("field,value,expected", FIELD_CASES, ids=[c[0] for c in FIELD_CASES])
def test_pm_saves_each_deliverable_field_with_audit(client, test_db_url, qw_on, field, value, expected):
    deliv = _new_deliverable(test_db_url)
    if value == "EDITOR2":
        value = expected = employee_id(test_db_url, "editor2@storyzenic.com")
    login_as(client, *PM)
    view = _get(client, f"/production/api/deliverables/{deliv['id']}")
    assert field in view["editable_fields"]
    csrf = login_as(client, *PM)
    r = client.patch(
        f"/production/api/deliverables/{deliv['id']}",
        headers=_h(csrf),
        json={field: value, "updated_at": view["deliverable"]["updated_at"]},
    )
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert field in body["changed"]
    got = body["deliverable"][field]
    if field == "due_at":
        assert datetime.fromisoformat(got) == datetime.fromisoformat(expected)
    else:
        assert got == expected
    audits = audit_rows(test_db_url, "deliverable", deliv["id"], "deliverable_updated")
    assert len(audits) == 1
    assert field in audits[0]["new_data"] and field in audits[0]["old_data"]
    assert audits[0]["actor_email"] == PM[0]


def test_project_change_moves_client_and_mismatch_is_refused(client, test_db_url, qw_on):
    deliv = _new_deliverable(test_db_url)
    other_client = _new_client(test_db_url)
    other_project = _new_project(test_db_url, other_client)
    login_as(client, *PM)
    version = _get(client, f"/production/api/deliverables/{deliv['id']}")["deliverable"]["updated_at"]
    csrf = login_as(client, *PM)
    bad = client.patch(
        f"/production/api/deliverables/{deliv['id']}",
        headers=_h(csrf),
        json={"project_id": other_project, "client_id": deliv["client_id"], "updated_at": version},
    )
    assert bad.status_code == 400 and bad.get_json()["fields"].keys() == {"client_id"}
    ok = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"project_id": other_project, "updated_at": version})
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["deliverable"]["client_id"] == other_client
    assert set(ok.get_json()["changed"]) == {"project_id", "client_id"}


def test_sla_hours_change_shifts_due_date(client, test_db_url, qw_on):
    deliv = _new_deliverable(test_db_url)
    login_as(client, *PM)
    view = _get(client, f"/production/api/deliverables/{deliv['id']}")["deliverable"]
    csrf = login_as(client, *PM)
    r = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"sla_hours": deliv["sla_hours"] + 24, "updated_at": view["updated_at"]})
    assert r.status_code == 200, r.get_json()
    new_due = datetime.fromisoformat(r.get_json()["deliverable"]["due_at"])
    assert new_due - deliv["due_at"] == timedelta(hours=24)


# ---------------------------------------------------------------------------
# Scope, unknown field, stale version, controlled field, same-transaction audit
# ---------------------------------------------------------------------------

def test_editor_own_scope_edits_own_but_not_others_or_planning_fields(client, test_db_url, qw_on):
    own = _new_deliverable(test_db_url, EDITOR[0])
    other = _new_deliverable(test_db_url, "editor2@storyzenic.com")
    login_as(client, *EDITOR)
    view = _get(client, f"/production/api/deliverables/{own['id']}")
    assert "title" in view["editable_fields"] and "due_at" not in view["editable_fields"]
    csrf = login_as(client, *EDITOR)
    ok = client.patch(f"/production/api/deliverables/{own['id']}", headers=_h(csrf), json={"title": "Editor fixed typo", "updated_at": view["deliverable"]["updated_at"]})
    assert ok.status_code == 200, ok.get_json()
    version = ok.get_json()["deliverable"]["updated_at"]
    planning = client.patch(f"/production/api/deliverables/{own['id']}", headers=_h(csrf), json={"due_at": "2027-02-01", "updated_at": version})
    assert planning.status_code == 403 and planning.get_json()["code"] == "field_forbidden"
    foreign = client.patch(f"/production/api/deliverables/{other['id']}", headers=_h(csrf), json={"title": "Not mine", "updated_at": other["updated_at"].isoformat()})
    assert foreign.status_code == 403
    assert client.get(f"/production/api/deliverables/{other['id']}").status_code == 403
    assert one(test_db_url, "SELECT title FROM deliverables WHERE id = %s", (other["id"],))["title"] == other["title"]


def test_unknown_and_financial_fields_answer_400(client, test_db_url, qw_on):
    deliv = _new_deliverable(test_db_url)
    csrf = login_as(client, *OWNER)
    for field in ("extra_revision_fee_applied", "stage", "finished_minutes", "is_billable", "nonsense"):
        r = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={field: 1, "updated_at": deliv["updated_at"].isoformat()})
        assert r.status_code == 400, field
        assert r.get_json()["code"] == "unknown_fields" and r.get_json()["fields"] == [field]
    assert audit_rows(test_db_url, "deliverable", deliv["id"]) == []


def test_missing_and_stale_updated_at(client, test_db_url, qw_on):
    deliv = _new_deliverable(test_db_url)
    csrf = login_as(client, *PM)
    missing = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "No version"})
    assert missing.status_code == 400 and missing.get_json()["code"] == "updated_at_required"
    old_version = deliv["updated_at"].isoformat()
    first = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "First writer", "updated_at": old_version})
    assert first.status_code == 200, first.get_json()
    stale = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "Second writer", "updated_at": old_version})
    assert stale.status_code == 409
    assert stale.get_json()["code"] == "stale" and stale.get_json()["current"]["title"] == "First writer"
    # Flask's own date format (second precision) is accepted as a version too.
    http_date = first.get_json()["deliverable"]["updated_at"]
    as_http = datetime.fromisoformat(http_date).astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    again = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "Third writer", "updated_at": as_http})
    assert again.status_code == 200, again.get_json()


def test_due_date_after_delivery_is_controlled(client, test_db_url, qw_on):
    deliv = _new_deliverable(test_db_url, stage="final_delivery")
    csrf = login_as(client, *PM)
    version = deliv["updated_at"].isoformat()
    no_reason = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"due_at": "2027-03-03", "updated_at": version})
    assert no_reason.status_code == 400 and no_reason.get_json()["code"] == "reason_required"
    with_reason = client.patch(
        f"/production/api/deliverables/{deliv['id']}",
        headers=_h(csrf),
        json={"due_at": "2027-03-03", "updated_at": version, "reason": "Client agreed a later publish date"},
    )
    assert with_reason.status_code == 200, with_reason.get_json()
    audit = audit_rows(test_db_url, "deliverable", deliv["id"], "deliverable_updated")[-1]
    assert audit["new_data"]["_reason"] == "Client agreed a later publish date"
    assert audit["new_data"]["_controlled"] == ["due_at"]


def test_audit_row_is_written_in_the_same_transaction(client, test_db_url, qw_on, monkeypatch):
    import app.edit_framework as ef

    deliv = _new_deliverable(test_db_url)
    seen = {}

    def failing_audit(*args, **kwargs):
        seen["cur"] = kwargs.get("cur")
        raise RuntimeError("audit store down")

    monkeypatch.setattr(ef, "log_audit", failing_audit)
    csrf = login_as(client, *PM)
    try:
        resp = client.patch(f"/production/api/deliverables/{deliv['id']}", headers=_h(csrf), json={"title": "Must roll back", "updated_at": deliv["updated_at"].isoformat()})
        assert resp.status_code >= 500
    except RuntimeError:
        pass
    assert seen["cur"] is not None
    assert one(test_db_url, "SELECT title FROM deliverables WHERE id = %s", (deliv["id"],))["title"] == deliv["title"]


# ---------------------------------------------------------------------------
# Client edit
# ---------------------------------------------------------------------------

def test_client_edit_by_role_and_billing_needs_accounting_edit(client, test_db_url, qw_on):
    cid = _new_client(test_db_url)
    login_as(client, *PM)
    view = _get(client, f"/clients/api/clients/{cid}")
    assert {"company_name", "primary_contact_name", "primary_email", "primary_phone", "status"} <= set(view["editable_fields"])
    assert "payment_terms_days" not in view["editable_fields"]
    csrf = login_as(client, *PM)
    ok = client.patch(
        f"/clients/api/clients/{cid}",
        headers=_h(csrf),
        json={"company_name": "Renamed Studio", "primary_email": "owner@renamed.test", "status": "paused", "updated_at": view["client"]["updated_at"]},
    )
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["client"]["status"] == "paused"
    version = ok.get_json()["client"]["updated_at"]
    billing = client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf), json={"payment_terms_days": 30, "updated_at": version})
    assert billing.status_code == 403 and billing.get_json()["fields"] == ["payment_terms_days"]

    csrf_owner = login_as(client, *OWNER)
    owner_billing = client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf_owner), json={"payment_terms_days": 30, "billing_currency": "gbp", "updated_at": version})
    assert owner_billing.status_code == 200, owner_billing.get_json()
    assert owner_billing.get_json()["client"]["billing_currency"] == "GBP"
    actions = [a["action"] for a in audit_rows(test_db_url, "client", cid)]
    assert actions.count("client_updated") == 2


def test_client_edit_refusals(client, test_db_url, qw_on):
    cid = _new_client(test_db_url)
    version = one(test_db_url, "SELECT updated_at FROM clients WHERE id = %s", (cid,))["updated_at"].isoformat()
    for who in (ACCOUNTS, BD):  # clients.view without clients.edit, or no edit right at all
        csrf = login_as(client, *who)
        assert client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf), json={"status": "paused", "updated_at": version}).status_code == 403
    csrf = login_as(client, *OWNER)
    bank = client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf), json={"bank_account_number": "123", "updated_at": version})
    assert bank.status_code == 400 and bank.get_json()["code"] == "unknown_fields"
    bad_email = client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf), json={"primary_email": "a@b.test, c@d.test", "updated_at": version})
    assert bad_email.status_code == 400 and "primary_email" in bad_email.get_json()["fields"]
    stale = client.patch(f"/clients/api/clients/{cid}", headers=_h(csrf), json={"status": "churned", "updated_at": "2020-01-01T00:00:00.000001+00:00"})
    assert stale.status_code == 409 and stale.get_json()["current"]["id"] == cid
    assert audit_rows(test_db_url, "client", cid) == []


def test_csrf_is_required_for_patch(client, test_db_url, qw_on):
    cid = _new_client(test_db_url)
    login_as(client, *OWNER)
    r = client.patch(f"/clients/api/clients/{cid}", json={"status": "paused", "updated_at": "2026-01-01T00:00:00+00:00"})
    assert r.status_code in (400, 403)
    run(test_db_url, "SELECT 1")
