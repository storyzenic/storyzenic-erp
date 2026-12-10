"""ERP v3 audit remediation (ADR-051), Medium and Low findings.

M1 playbooks off by default; M2 CEO report GET has no side effects and POST needs CSRF + bi.edit; M3 client auto-send
happens after commit and is audited; M5 incentive scheme history is superseded, never deleted; M6 no self-requested
points adjustments. Low: leaderboard scheme fields, Q&A attendance scope, root service worker.
(M4, ClickUp attachments on the allow-list, is covered in tests/test_v3_phase4_clickup_import.py.)
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import psycopg
import pytest

from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _user(email: str) -> dict:
    from app.db import query_one

    return query_one(
        "SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at "
        "FROM users u LEFT JOIN roles r ON r.id = u.role_id WHERE u.email = %s",
        (email,),
    )


# ---------------------------------------------------------------------------------------------------------------- M1
def test_m1_playbooks_ship_disabled(app):
    from app.playbooks_v3 import is_playbook_enabled, run_chain_b_nudges
    from app.settings_engine import MODULE_DEFAULTS

    assert set(MODULE_DEFAULTS["automations"]["playbooks_enabled"].values()) == {False}
    with app.app_context():
        for chain in ("chain_a", "chain_b", "chain_c", "chain_d"):
            assert is_playbook_enabled(chain) is False
        assert run_chain_b_nudges() == {"stale_nudges": 0, "review_nudges": 0, "feedback_drafts": 0, "feedback_confirm_prompts": 0}


# ---------------------------------------------------------------------------------------------------------------- M2
def _ceo_events() -> int:
    from app.db import query_one

    return int(query_one("SELECT COUNT(*) AS c FROM integration_events WHERE provider = 'weekly_ceo_report'")["c"])


def test_m2_ceo_report_get_is_read_only_and_post_needs_csrf_and_bi_edit(app, client):
    with app.app_context():
        before = _ceo_events()

    login_as(client, *OWNER)
    for url in ("/overview/api/v3/ceo-report", "/overview/api/v3/ceo-report?refresh=1"):
        r = client.get(url)
        assert r.status_code == 200 and r.get_json()["report"]["week_key"]
    with app.app_context():
        assert _ceo_events() == before

    # POST without a CSRF token is refused before any work happens.
    assert client.post("/overview/api/v3/ceo-report", json={}).status_code in (400, 403)
    with app.app_context():
        assert _ceo_events() == before

    # bi.view alone (project_manager) cannot store and send the report.
    csrf_pm = login_as(client, *PM)
    assert client.post("/overview/api/v3/ceo-report", headers=_h(csrf_pm), json={}).status_code == 403
    page = client.get("/overview")
    assert page.status_code == 200 and b"c3-ceo-refresh-btn" not in page.data

    csrf_own = login_as(client, *OWNER)
    r_ok = client.post("/overview/api/v3/ceo-report", headers=_h(csrf_own), json={})
    assert r_ok.status_code == 200
    with app.app_context():
        assert _ceo_events() == before + 1


# ---------------------------------------------------------------------------------------------------------------- M3
def test_m3_client_auto_send_runs_after_commit_and_is_audited(app, monkeypatch):
    import app.db as db_mod
    import app.playbooks_v3 as pb
    from app.adapters import EmailTransportAdapter

    sent: list[dict] = []

    def _fake_send(provider, to_addr, subject, body, *args, **kwargs):
        conn = db_mod.get_conn()
        sent.append({"to": to_addr, "subject": subject, "tx_depth": db_mod._CONN_TX_DEPTH.get(id(conn), 0)})
        return {"ok": True, "provider": provider, "dry_run": True}

    monkeypatch.setattr(EmailTransportAdapter, "send", staticmethod(_fake_send))
    monkeypatch.setattr(pb, "is_client_auto_send", lambda client_id: True)

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO clients (company_name, primary_email, billing_currency) VALUES ('M3 Auto Client', 'm3.auto@client.example', 'USD') RETURNING id"
            )
            cid = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO projects (client_id, title, status) VALUES (%s, 'M3 Project', 'active') RETURNING id", (cid,))
            pid = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO deliverables (project_id, client_id, title, stage, status, due_at) VALUES (%s, %s, 'M3 Cut', 'client_review', 'delivered', NOW() + INTERVAL '2 days') RETURNING id",
                (pid, cid),
            )
            did = int(cur.fetchone()["id"])

        res = pb.action_email_draft({"template_kind": "feedback_followup", "allow_client_auto_send": True}, {"deliverable_id": did})
        assert res["auto_sent"] is True and res["client_id"] == cid
        assert len(sent) == 1 and sent[0]["to"] == "m3.auto@client.example"
        assert sent[0]["tx_depth"] == 0, "email must be sent outside any open db_cursor transaction"
        audit = query_one(
            "SELECT new_data FROM audit_log WHERE action = 'playbook_client_email_auto_sent' AND entity_type = 'client' AND entity_id = %s",
            (str(cid),),
        )
        assert audit is not None and audit["new_data"]["template_kind"] == "feedback_followup"
        # No AI draft is queued for an auto-sent email.
        assert query_one("SELECT 1 AS x FROM ai_jobs WHERE entity_kind = 'deliverable' AND entity_id = %s", (did,)) is None


# ---------------------------------------------------------------------------------------------------------------- M5
def test_m5_incentive_scheme_reapproval_supersedes_and_history_cannot_be_deleted(app, test_db_url):
    with app.app_context():
        from app.db import db_cursor, query_all, query_one
        from app.gamification import apply_approved_incentive_scheme_change, resolve_employee_scheme

        owner_id = int(_user(OWNER[0])["id"])
        acc_id = int(_user(ACCOUNTS[0])["id"])
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO employees (employee_code, full_name, work_email, status) VALUES ('SZ-M5', 'M5 Scheme', 'm5.scheme@storyzenic.com', 'active') RETURNING id"
            )
            emp_id = int(cur.fetchone()["id"])

        def _approve(name: str, tiers: list[dict]) -> int:
            with db_cursor(commit=True) as cur:
                return apply_approved_incentive_scheme_change(
                    cur,
                    {"id": 0, "creator_id": acc_id, "payload_json": {"employee_id": emp_id, "name": name, "effective_from": "2035-01-01", "tiers": tiers}},
                    owner_id,
                )

        first = _approve("M5 v1", [{"tier_number": 1, "label": "T1", "min_points": 40, "amount_bdt": 2000}])
        second = _approve("M5 v2", [{"tier_number": 1, "label": "T1", "min_points": 45, "amount_bdt": 2500}])
        assert first != second

        old = query_one("SELECT is_active, superseded_at, superseded_by_id FROM incentive_schemes WHERE id = %s", (first,))
        assert old["is_active"] is False and old["superseded_at"] is not None and old["superseded_by_id"] == second
        # The superseded scheme keeps its original tiers as pay history.
        assert [(t["min_points"], t["amount_bdt"]) for t in query_all("SELECT min_points, amount_bdt FROM incentive_tiers WHERE scheme_id = %s", (first,))] == [
            (Decimal("40.00"), Decimal("2000.00"))
        ]
        with db_cursor() as cur:
            scheme, tiers = resolve_employee_scheme(cur, emp_id, date(2035, 6, 1))
        assert scheme["id"] == second and [t["min_points"] for t in tiers] == [Decimal("45.00")]

    match: str | None
    with psycopg.connect(test_db_url) as conn:
        for sql, match in (
            ("DELETE FROM incentive_tiers WHERE scheme_id = %s", "does not allow DELETE"),
            ("DELETE FROM incentive_schemes WHERE id = %s", "does not allow DELETE"),
            ("UPDATE incentive_tiers SET amount_bdt = 1 WHERE scheme_id = %s", None),
            ("UPDATE incentive_schemes SET name = 'rewrite' WHERE id = %s", "superseded history"),
        ):
            with pytest.raises(psycopg.errors.RaiseException, match=match):
                conn.execute(sql, (first,))
            conn.rollback()


# ---------------------------------------------------------------------------------------------------------------- M6
def test_m6_points_adjustment_cannot_be_self_requested(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    with app.app_context():
        from app.db import query_one

        pm_emp = int(query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (PM[0],))["id"])
        ed_emp = int(query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))["id"])

    csrf_pm = login_as(client, *PM)
    own = client.post("/points/api/adjustments", headers=_h(csrf_pm), json={"employee_id": pm_emp, "points": "10", "reason": "Boost my own month"})
    assert own.status_code == 403 and own.get_json()["code"] == "self_request"
    other = client.post("/points/api/adjustments", headers=_h(csrf_pm), json={"employee_id": ed_emp, "points": "3", "reason": "Extra rush delivery"})
    assert other.status_code == 202

    # Apply-time guard: an approval whose creator is the beneficiary never pays, whoever approves it.
    with app.app_context():
        from app.approvals import DualControlViolation
        from app.db import db_cursor
        from app.gamification import apply_approved_points_adjustment

        pm_uid = int(_user(PM[0])["id"])
        owner_uid = int(_user(OWNER[0])["id"])
        with pytest.raises(DualControlViolation), db_cursor(commit=False) as cur:
            apply_approved_points_adjustment(
                cur, {"id": 0, "creator_id": pm_uid, "payload_json": {"employee_id": pm_emp, "points": "10"}, "reason": "self"}, owner_uid
            )


# --------------------------------------------------------------------------------------------------------------- Low
def test_low_leaderboard_hides_other_peoples_scheme(app, client, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    login_as(client, *EDITOR)
    board = client.get("/points/api/leaderboard?month=2035-03").get_json()
    mine = [r for r in board["rows"] if r["is_self"]]
    others = [r for r in board["rows"] if not r["is_self"]]
    assert mine and others
    assert "scheme_name" in mine[0]
    assert all("scheme_name" not in r and "is_custom_scheme" not in r for r in others)


def test_low_qa_attendance_counts_follow_attendance_scope(app):
    with app.app_context():
        from app.ai_center import answer_readonly_qa
        from app.db import db_cursor, query_one
        from app.utils import today_dhaka

        ed_emp = int(query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))["id"])
        other_emp = int(query_one("SELECT id FROM employees WHERE id <> %s AND status = 'active' ORDER BY id LIMIT 1", (ed_emp,))["id"])
        with db_cursor(commit=True) as cur:
            for emp, status in ((ed_emp, "present"), (other_emp, "absent")):
                cur.execute(
                    """
                    INSERT INTO attendance_days (employee_id, work_date, status) VALUES (%s, %s, %s)
                    ON CONFLICT (employee_id, work_date) DO UPDATE SET status = EXCLUDED.status
                    """,
                    (emp, today_dhaka(), status),
                )

        mine = answer_readonly_qa(_user(EDITOR[0]), "How is attendance today?")["data"]["attendance_today"]
        assert mine == {"present": 1, "late": 0, "absent": 0}
        everyone = answer_readonly_qa(_user(OWNER[0]), "How is attendance today?")["data"]["attendance_today"]
        assert everyone["present"] >= 1 and everyone["absent"] >= 1


def test_low_service_worker_served_from_root_scope(client):
    root = client.get("/sw.js")
    assert root.status_code == 200
    assert root.mimetype == "application/javascript"
    assert root.headers.get("Service-Worker-Allowed") == "/"
    assert "no-cache" in root.headers.get("Cache-Control", "")
    assert root.get_data() == client.get("/static/sw.js").get_data()
    js = client.get("/static/js/v3-mobile.js").get_data(as_text=True)
    assert "register('/sw.js', { scope: '/' })" in js
