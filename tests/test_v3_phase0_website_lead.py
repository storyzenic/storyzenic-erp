"""ERP v3 Phase 0: website contact to deal with no copy-paste (spec 05 section 5.1, 08 section 8.4)."""
from __future__ import annotations

import contextlib
import uuid
from datetime import date, datetime, time
from typing import Iterator

import pytest
from psycopg.types.json import Jsonb

from tests.conftest import login_as
from tests.v3p0_support import EDITOR, OWNER, PM, all_rows, employee_id, one, run, user_id

BD_EMAIL = "bd@storyzenic.com"


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _rule(dsn: str) -> dict:
    return one(dsn, "SELECT * FROM assignment_rules WHERE module = 'crm' AND lower(name) = 'website leads'")


@contextlib.contextmanager
def rule_state(dsn: str, **changes) -> Iterator[dict]:
    """Temporarily reshape the seeded website rule; the seeded state is restored afterwards."""
    before = _rule(dsn)
    sets = {"last_assigned_user_id": None, **changes}
    cols = sorted(sets)
    values = [Jsonb(sets[c]) if c in ("user_pool", "condition_json") else sets[c] for c in cols]
    assignments = ", ".join(f"{c} = %s" for c in cols)
    run(dsn, f"UPDATE assignment_rules SET {assignments} WHERE id = %s", (*values, before["id"]))  # noqa: S608 - test column names
    try:
        yield _rule(dsn)
    finally:
        run(
            dsn,
            """
            UPDATE assignment_rules
            SET name = %s, strategy = %s, user_pool = %s, condition_json = %s, is_active = %s, last_assigned_user_id = %s
            WHERE id = %s
            """,
            (before["name"], before["strategy"], Jsonb(before["user_pool"]), Jsonb(before["condition_json"]), before["is_active"],
             before["last_assigned_user_id"], before["id"]),
        )


@contextlib.contextmanager
def on_leave(dsn: str, email: str, day: date) -> Iterator[None]:
    row = one(
        dsn,
        "INSERT INTO leave_requests (employee_id, leave_date, leave_type, status, reason) VALUES (%s, %s, 'casual', 'approved', 'v3p0 test') RETURNING id",
        (employee_id(dsn, email), day),
    )
    try:
        yield
    finally:
        run(dsn, "DELETE FROM leave_requests WHERE id = %s", (row["id"],))


def _contact(client, email: str, name: str = "Nadia Rahman", brief: str = "We need an editor for weekly long-form YouTube videos.", **extra) -> int:
    client.get("/logout")
    resp = client.post("/api/public/v1/website/contact", json={"name": name, "email": email, "brief": brief, **extra})
    assert resp.status_code == 201, resp.get_json()
    return int(resp.get_json()["submission_id"])


def _sub(dsn: str, sub_id: int) -> dict:
    return one(dsn, "SELECT * FROM website_submissions WHERE id = %s", (sub_id,))


def _lead(dsn: str, lead_id: int) -> dict:
    return one(dsn, "SELECT * FROM leads WHERE id = %s", (lead_id,))


def _domain() -> str:
    return f"v3p0-{uuid.uuid4().hex[:8]}.example"


# ---------------------------------------------------------------------------
# Flag off keeps manual conversion
# ---------------------------------------------------------------------------

def test_flag_off_contact_stays_manual(client, app, test_db_url, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    email = f"nadia@{_domain()}"
    sub_id = _contact(client, email)
    sub = _sub(test_db_url, sub_id)
    assert sub["status"] == "new" and sub["intake_status"] is None and sub["converted_lead_id"] is None
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM leads WHERE lower(contact_email) = lower(%s)", (email,))["c"] == 0
    from app.lead_intake import process_website_submission, run_website_lead_intake

    with app.app_context():
        assert process_website_submission(sub_id) == {"status": "disabled"}
        assert run_website_lead_intake() == {"processed": 0}
    csrf = login_as(client, *OWNER)
    conv = client.post(f"/website/api/submissions/{sub_id}/convert-lead", headers=_h(csrf), json={})
    assert conv.status_code in (200, 201), conv.get_json()
    assert _sub(test_db_url, sub_id)["status"] == "converted"
    assert client.get("/crm/api/assignment-rules").status_code == 404


# ---------------------------------------------------------------------------
# New e-mail: person, organization, deal, owner, first-response task
# ---------------------------------------------------------------------------

def test_new_email_creates_person_org_deal_owner_and_task(client, test_db_url, qw_on):
    domain = _domain()
    email = f"Nadia@{domain}"
    bd = user_id(test_db_url, BD_EMAIL)
    with rule_state(test_db_url, strategy="round_robin", user_pool="business_development"):
        sub_id = _contact(client, email, attribution={"utm_source": "youtube", "utm_campaign": "q4"})
    sub = _sub(test_db_url, sub_id)
    assert sub["status"] == "converted" and sub["intake_status"] == "done"
    lead = _lead(test_db_url, sub["converted_lead_id"])
    assert lead["source"] == "website" and lead["stage"] == "new" and lead["owner_id"] == bd
    assert lead["utm_source"] == "youtube" and lead["utm_campaign"] == "q4"
    assert lead["idempotency_key"] == f"websub:{sub_id}"
    person = one(test_db_url, "SELECT * FROM crm_people WHERE id = %s", (lead["primary_person_id"],))
    assert person["email_lower"] == email.lower() and person["full_name"] == "Nadia Rahman"
    org = one(test_db_url, "SELECT * FROM organizations WHERE id = %s", (lead["organization_id"],))
    assert org["primary_domain"] == domain and org["source"] == "website"
    assert one(test_db_url, "SELECT is_primary FROM organization_people WHERE organization_id = %s AND person_id = %s", (org["id"], person["id"]))["is_primary"]
    task = one(test_db_url, "SELECT * FROM internal_tasks WHERE lead_id = %s", (lead["id"],))
    assert task["title"] == "Reply to Nadia Rahman" and task["status"] == "todo"
    assert task["assignee_employee_id"] == employee_id(test_db_url, BD_EMAIL)
    assert task["due_at"] > sub["created_at"]
    from app.utils import DHAKA_TZ

    local_due = task["due_at"].astimezone(DHAKA_TZ)
    assert local_due.strftime("%A") != "Friday" and time(10, 0) <= local_due.time() <= time(19, 0)
    assert task["due_on"] == local_due.date()
    note = one(test_db_url, "SELECT * FROM notifications WHERE user_id = %s AND title = 'New website lead: Nadia Rahman' ORDER BY id DESC LIMIT 1", (bd,))
    assert note is not None
    audit = one(test_db_url, "SELECT new_data FROM audit_log WHERE action = 'website_submission_auto_intake' AND entity_id = %s", (str(sub_id),))
    assert audit["new_data"]["person_created"] is True and audit["new_data"]["organization_created"] is True
    touch = one(test_db_url, "SELECT touch_type FROM lead_touchpoints WHERE lead_id = %s ORDER BY id LIMIT 1", (lead["id"],))
    assert touch["touch_type"] == "lead_created"
    # A colleague from the same company domain joins the same organization.
    sub2 = _contact(client, f"rafi@{domain}", name="Rafi Ahmed")
    lead2 = _lead(test_db_url, _sub(test_db_url, sub2)["converted_lead_id"])
    assert lead2["id"] != lead["id"] and lead2["organization_id"] == org["id"]


def test_repeat_email_reuses_person_and_open_deal(client, test_db_url, qw_on):
    email = f"repeat@{_domain()}"
    first = _sub(test_db_url, _contact(client, email, name="Repeat Client"))
    second = _sub(test_db_url, _contact(client, email.upper(), name="Repeat Client", brief="Following up on my earlier message about edits."))
    assert second["converted_lead_id"] == first["converted_lead_id"]
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM crm_people WHERE email_lower = %s", (email.lower(),))["c"] == 1
    lead_id = first["converted_lead_id"]
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM leads WHERE primary_person_id = (SELECT primary_person_id FROM leads WHERE id = %s)", (lead_id,))["c"] == 1
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM internal_tasks WHERE lead_id = %s", (lead_id,))["c"] == 1
    touches = [r["touch_type"] for r in all_rows(test_db_url, "SELECT touch_type FROM lead_touchpoints WHERE lead_id = %s ORDER BY id", (lead_id,))]
    assert touches[-1] == "website_inquiry"
    # A closed deal is not reused: the next inquiry opens a new deal for the same person.
    run(test_db_url, "UPDATE leads SET stage = 'lost' WHERE id = %s", (lead_id,))
    third = _sub(test_db_url, _contact(client, email, name="Repeat Client"))
    assert third["converted_lead_id"] != lead_id
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM crm_people WHERE email_lower = %s", (email.lower(),))["c"] == 1


def test_free_mail_domain_makes_no_org_unless_company_given(client, test_db_url, qw_on):
    tag = uuid.uuid4().hex[:8]
    plain = _sub(test_db_url, _contact(client, f"creator.{tag}@gmail.com", name="Solo Creator"))
    lead = _lead(test_db_url, plain["converted_lead_id"])
    assert lead["organization_id"] is None
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM organizations WHERE primary_domain = 'gmail.com' OR name = 'gmail.com'")["c"] == 0
    company = f"Rahman Studio {tag}"
    with_company = _sub(test_db_url, _contact(client, f"studio.{tag}@gmail.com", name="Studio Lead", company=company))
    org = one(test_db_url, "SELECT * FROM organizations WHERE id = %s", (_lead(test_db_url, with_company["converted_lead_id"])["organization_id"],))
    assert org["name"] == company and org["primary_domain"] is None


def test_spam_and_honeypot_create_no_deal(client, test_db_url, qw_on):
    email = f"bot@{_domain()}"
    client.get("/logout")
    hp = client.post("/api/public/v1/website/contact", json={"name": "Bot", "email": email, "brief": "I want your services please.", "website_hp": "x"})
    assert hp.status_code == 201 and hp.get_json()["submission_id"] == 0
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM website_submissions WHERE email = %s", (email,))["c"] == 0
    sub_id = _contact(client, email, name="Cheap SEO http://spam.example")
    links = _contact(client, f"links@{_domain()}", brief="see http://a.example http://b.example http://c.example http://d.example now")
    for sid in (sub_id, links):
        sub = _sub(test_db_url, sid)
        assert sub["status"] == "needs_review" and sub["intake_status"] == "needs_review" and sub["converted_lead_id"] is None
        assert sub["intake_note"]
    assert one(test_db_url, "SELECT COUNT(*) AS c FROM leads WHERE lower(contact_email) = lower(%s)", (email,))["c"] == 0
    # The manual path still works for a reviewed submission.
    csrf = login_as(client, *OWNER)
    assert client.post(f"/website/api/submissions/{sub_id}/convert-lead", headers=_h(csrf), json={}).status_code in (200, 201)


# ---------------------------------------------------------------------------
# Assignment rule: round robin skips approved leave, load balance, worker retry
# ---------------------------------------------------------------------------

def test_round_robin_skips_user_on_approved_leave(client, test_db_url, qw_on):
    from app.utils import today_dhaka

    pm, bd = user_id(test_db_url, PM[0]), user_id(test_db_url, BD_EMAIL)
    first_in_line, other = sorted((pm, bd))
    away_email = PM[0] if first_in_line == pm else BD_EMAIL
    with rule_state(test_db_url, strategy="round_robin", user_pool=[pm, bd]):
        with on_leave(test_db_url, away_email, today_dhaka()):
            owners = [_lead(test_db_url, _sub(test_db_url, _contact(client, f"rr{i}@{_domain()}"))["converted_lead_id"])["owner_id"] for i in range(2)]
            assert owners == [other, other]
        back = [_lead(test_db_url, _sub(test_db_url, _contact(client, f"rr-back{i}@{_domain()}"))["converted_lead_id"])["owner_id"] for i in range(2)]
        assert back == [first_in_line, other]


def test_load_balance_picks_fewest_open_deals(client, test_db_url, qw_on):
    pm, bd = user_id(test_db_url, PM[0]), user_id(test_db_url, BD_EMAIL)

    def open_deals(uid: int) -> int:
        return one(
            test_db_url,
            """
            SELECT COUNT(*) AS c FROM leads l JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
            WHERE s.outcome = 'open' AND l.owner_id = %s
            """,
            (uid,),
        )["c"]

    extra = open_deals(bd) - open_deals(pm) + 1
    for i in range(max(extra, 0)):
        run(test_db_url, "INSERT INTO leads (lead_name, contact_email, source, stage, owner_id) VALUES (%s, %s, 'manual', 'new', %s)", (f"Load {i}", f"load{i}@{_domain()}", pm))
    assert open_deals(pm) > open_deals(bd)
    with rule_state(test_db_url, strategy="load_balance", user_pool=[pm, bd]):
        lead = _lead(test_db_url, _sub(test_db_url, _contact(client, f"lb@{_domain()}"))["converted_lead_id"])
        assert lead["owner_id"] == bd


def test_no_available_owner_leaves_deal_unassigned_and_warns_bd(client, test_db_url, qw_on):
    with rule_state(test_db_url, is_active=False):
        sub = _sub(test_db_url, _contact(client, f"noowner@{_domain()}", name="Unowned Lead"))
    lead = _lead(test_db_url, sub["converted_lead_id"])
    assert lead["owner_id"] is None
    assert one(test_db_url, "SELECT assignee_employee_id FROM internal_tasks WHERE lead_id = %s", (lead["id"],))["assignee_employee_id"] is None
    warn = one(test_db_url, "SELECT * FROM notifications WHERE role_code = 'bd' AND title = 'Website lead has no owner' AND body LIKE %s", (f"Deal #{lead['id']}:%",))
    assert warn is not None


def test_worker_retries_pending_rows_and_leaves_legacy_rows(app, test_db_url, qw_on):
    from app.lead_intake import run_website_lead_intake

    pending = one(
        test_db_url,
        "INSERT INTO website_submissions (name, email, brief, intake_status) VALUES ('Retry Me', %s, 'Inline intake crashed, worker retries this one.', 'pending') RETURNING id",
        (f"retry@{_domain()}",),
    )["id"]
    legacy = one(
        test_db_url,
        "INSERT INTO website_submissions (name, email, brief) VALUES ('Legacy Row', %s, 'Submitted before the v3 flag was switched on.') RETURNING id",
        (f"legacy@{_domain()}",),
    )["id"]
    with app.app_context():
        result = run_website_lead_intake()
    assert result["processed"] >= 1 and result["failed"] == 0
    assert _sub(test_db_url, pending)["intake_status"] == "done"
    legacy_row = _sub(test_db_url, legacy)
    assert legacy_row["intake_status"] is None and legacy_row["status"] == "new"


def test_working_hours_due_time_skips_friday_and_holidays():
    from app.lead_intake import add_working_hours
    from app.utils import DHAKA_TZ

    def dhaka(y, m, d, hh, mm=0):
        return datetime(y, m, d, hh, mm, tzinfo=DHAKA_TZ)

    thursday_evening = dhaka(2026, 12, 10, 18)
    assert thursday_evening.strftime("%A") == "Thursday"
    due = add_working_hours(thursday_evening, 2, set(), time(10), time(19), "Friday").astimezone(DHAKA_TZ)
    assert due == dhaka(2026, 12, 12, 11)  # 1h Thursday, Friday off, 1h Saturday
    early = add_working_hours(dhaka(2026, 12, 13, 8), 2, set(), time(10), time(19), "Friday").astimezone(DHAKA_TZ)
    assert early == dhaka(2026, 12, 13, 12)
    holiday = add_working_hours(thursday_evening, 2, {date(2026, 12, 12)}, time(10), time(19), "Friday").astimezone(DHAKA_TZ)
    assert holiday == dhaka(2026, 12, 13, 11)


# ---------------------------------------------------------------------------
# Assignment rule API
# ---------------------------------------------------------------------------

def test_assignment_rule_api(client, test_db_url, qw_on):
    rule = _rule(test_db_url)
    pm, bd = user_id(test_db_url, PM[0]), user_id(test_db_url, BD_EMAIL)
    with rule_state(test_db_url):
        csrf = login_as(client, *EDITOR)
        assert client.get("/crm/api/assignment-rules").status_code == 403
        assert client.patch(f"/crm/api/assignment-rules/{rule['id']}", headers=_h(csrf), json={"strategy": "round_robin", "updated_at": rule["updated_at"].isoformat()}).status_code == 403
        csrf = login_as(client, *OWNER)
        listing = client.get("/crm/api/assignment-rules")
        assert listing.status_code == 200
        seeded = next(r for r in listing.get_json()["rules"] if r["id"] == rule["id"])
        assert seeded["strategy"] == "load_balance" and seeded["user_pool"] == "business_development"
        assert seeded["condition_json"] == {"source": "website"}
        version = seeded["updated_at"]
        assert client.patch(f"/crm/api/assignment-rules/{rule['id']}", json={"strategy": "round_robin", "updated_at": version}).status_code in (400, 403)
        for bad in ({"user_pool": [999999]}, {"user_pool": "no_such_role"}, {"user_pool": []}, {"condition_json": {"source": "Web Site!"}},
                    {"condition_json": {"country": "BD"}}, {"strategy": "random"}):
            r = client.patch(f"/crm/api/assignment-rules/{rule['id']}", headers=_h(csrf), json={**bad, "updated_at": version})
            assert r.status_code == 400, bad
        unknown = client.patch(f"/crm/api/assignment-rules/{rule['id']}", headers=_h(csrf), json={"last_assigned_user_id": pm, "updated_at": version})
        assert unknown.status_code == 400 and unknown.get_json()["code"] == "unknown_fields"
        ok = client.patch(
            f"/crm/api/assignment-rules/{rule['id']}",
            headers=_h(csrf),
            json={"strategy": "round_robin", "user_pool": [bd, pm, bd], "updated_at": version},
        )
        assert ok.status_code == 200, ok.get_json()
        assert ok.get_json()["rule"]["user_pool"] == sorted({pm, bd})
        stale = client.patch(f"/crm/api/assignment-rules/{rule['id']}", headers=_h(csrf), json={"name": "Late", "updated_at": version})
        assert stale.status_code == 409
        audit = one(test_db_url, "SELECT * FROM audit_log WHERE action = 'assignment_rule_updated' AND entity_id = %s ORDER BY id DESC LIMIT 1", (str(rule["id"]),))
        assert audit["new_data"]["strategy"] == "round_robin"
