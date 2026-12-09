"""ERP v3 Phase 0B: UI wiring, inline edit options/controls, CSP, and flag-off parity tests."""
from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from tests.conftest import login_as
from tests.v3p0_support import ACCOUNTS, BD, EDITOR, OWNER, PM, employee_id, grant, manager_link, one, user_id

V3_ASSETS = ("css/v3-ui.css", "js/shell-v3.js", "js/inline-edit.js", "js/v3-phase0-pages.js")
INLINE_HANDLER_RE = re.compile(
    r"""(?<=[\s'"])on(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|keypress|mouse\w+|dblclick)=["']""",
    re.I,
)


@pytest.fixture()
def qw_on(monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")


def _h(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _assert_clean_csp_and_no_inline_handlers(resp) -> str:
    html = resp.get_data(as_text=True)
    assert not INLINE_HANDLER_RE.search(html), "inline on*= handler found in rendered HTML"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src-attr 'none'" in csp
    header_nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    for tag in re.findall(r"<script\b[^>]*>", html, flags=re.I):
        if re.search(r"\bsrc=", tag, flags=re.I):
            continue
        assert f'nonce="{header_nonce}"' in tag, f"inline script missing response nonce: {tag}"
    return html


def _period_id(dsn: str) -> int:
    return int(one(dsn, "SELECT id FROM goal_periods ORDER BY starts_on DESC LIMIT 1")["id"])


def _make_goal(dsn: str, owner_email: str, *, visibility: str = "company", title: str | None = None) -> dict:
    uid = user_id(dsn, owner_email)
    return one(
        dsn,
        """
        INSERT INTO goals (period_id, category, title, description, owner_user_id, visibility, status, created_by)
        VALUES (%s, 'department', %s, 'Goal description text', %s, %s, 'active', %s)
        RETURNING *
        """,
        (_period_id(dsn), title or f"UI Goal {uuid.uuid4().hex[:6]}", uid, visibility, uid),
    )


def _make_kr(dsn: str, goal_id: int, target: str = "50") -> dict:
    return one(
        dsn,
        """
        INSERT INTO goal_key_results (goal_id, title, metric_key, unit, direction, baseline_value, target_value, current_value)
        VALUES (%s, %s, 'manual', 'count', 'increase', 0, %s, 10)
        RETURNING *
        """,
        (goal_id, f"UI KR {uuid.uuid4().hex[:6]}", target),
    )


def _make_deliverable(dsn: str, editor_email: str = EDITOR[0], stage: str = "rough_cut") -> dict:
    cid = int(one(dsn, "INSERT INTO clients (company_name, primary_contact_name, primary_email) VALUES (%s, 'Ada', 'ada@ui.test') RETURNING id", (f"UI Client {uuid.uuid4().hex[:6]}",))["id"])
    pid = int(one(dsn, "INSERT INTO projects (client_id, title, pm_id) VALUES (%s, %s, %s) RETURNING id", (cid, f"UI Project {uuid.uuid4().hex[:6]}", user_id(dsn, PM[0])))["id"])
    eid = employee_id(dsn, editor_email)
    return one(
        dsn,
        """
        INSERT INTO deliverables (project_id, client_id, title, stage, assigned_editor_id, due_at, delivered_at)
        VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '2 days', CASE WHEN %s = 'final_delivery' THEN NOW() END)
        RETURNING *
        """,
        (pid, cid, f"UI Deliv {uuid.uuid4().hex[:6]}", stage, eid, stage),
    )


# ---------------------------------------------------------------------------
# Flag OFF parity + static CSP checks
# ---------------------------------------------------------------------------

def test_flag_off_keeps_exact_v2_pages_without_v3_controls(client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    login_as(client, *OWNER)

    for path in ("/goals", "/clients", "/production", "/website", "/settings"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        html = _assert_clean_csp_and_no_inline_handlers(resp)
        for asset in V3_ASSETS:
            assert asset not in html, (path, asset)

    goals_html = client.get("/goals").get_data(as_text=True)
    assert 'name="include_archived"' not in goals_html
    assert 'data-v3-action="edit-goal"' not in goals_html
    assert "Copy to next period" not in goals_html

    clients_html = client.get("/clients").get_data(as_text=True)
    assert 'data-v3-action="edit-client"' not in clients_html

    prod_html = client.get("/production").get_data(as_text=True)
    assert "drawer-edit-mount" not in prod_html
    assert "SZEdit.mount" not in prod_html

    web_html = client.get("/website").get_data(as_text=True)
    assert "sz-intake" not in web_html

    set_html = client.get("/settings").get_data(as_text=True)
    assert "hr-rule-values-form" not in set_html
    assert "crm-assignment-rules-root" not in set_html
    assert "sz-settings-shell" not in set_html


def test_v3_page_script_and_templates_have_zero_inline_handlers():
    root = Path(__file__).resolve().parents[1]
    js_text = (root / "static" / "js" / "v3-phase0-pages.js").read_text(encoding="utf-8")
    assert not INLINE_HANDLER_RE.search(js_text)
    assert "eval(" not in js_text and "new Function" not in js_text
    for tpl in ("goals.html", "clients.html", "production.html", "website.html", "settings.html", "base.html"):
        text = (root / "templates" / tpl).read_text(encoding="utf-8")
        assert not INLINE_HANDLER_RE.search(text), tpl


# ---------------------------------------------------------------------------
# Goals UI + options + scope + target history + archive toggle
# ---------------------------------------------------------------------------

def test_goals_page_renders_edit_archive_copy_target_history_and_scope(client, test_db_url, qw_on):
    pm_goal = _make_goal(test_db_url, EDITOR[0], visibility="private", title="Team Private Goal")
    outsider_goal = _make_goal(test_db_url, BD[0], visibility="company", title="Outsider Company Goal")
    kr = _make_kr(test_db_url, pm_goal["id"], target="50")

    # Record a controlled KR target change so history displays under the KR.
    csrf_owner = login_as(client, *OWNER)
    kr_ver = one(test_db_url, "SELECT updated_at FROM goal_key_results WHERE id = %s", (kr["id"],))["updated_at"].isoformat()
    r_patch = client.patch(
        f"/goals/api/key-results/{kr['id']}",
        headers=_h(csrf_owner),
        json={"target_value": 60, "reason": "Scope increased for Q4", "updated_at": kr_ver},
    )
    assert r_patch.status_code == 200, r_patch.get_json()

    # Manager with team scope sees Edit Goal / Archive / KR Edit on report's private goal, NOT on outsider goal.
    with manager_link(test_db_url, EDITOR[0], PM[0]), grant(test_db_url, PM[0], "goals", ("view", "edit"), "team"):
        login_as(client, *PM)
        resp = client.get(f"/goals?period_id={pm_goal['period_id']}")
        assert resp.status_code == 200
        html = _assert_clean_csp_and_no_inline_handlers(resp)
        for asset in V3_ASSETS:
            assert asset in html
        assert f'id="goal-{pm_goal["id"]}"' in html
        assert "Team Private Goal" in html
        assert f'data-v3-action="edit-goal" data-id="{pm_goal["id"]}"' in html
        assert f'data-v3-action="archive-goal" data-id="{pm_goal["id"]}"' in html
        assert f'data-v3-action="edit-kr" data-id="{kr["id"]}"' in html
        assert "Target changed from 50.0000 to 60.0000 by Hasan Rizvee" in html
        assert f'data-v3-action="edit-goal" data-id="{outsider_goal["id"]}"' not in html

    # Options & labels for SZEdit goal / KR forms.
    login_as(client, *OWNER)
    g_data = client.get(f"/goals/api/goals/{pm_goal['id']}").get_json()
    assert {"owner_user_id", "period_id", "parent_goal_id", "department_id"} <= set(g_data["options"])
    assert g_data["labels"]["owner_user_id"]
    kr_data = client.get(f"/goals/api/key-results/{kr['id']}").get_json()
    assert {"metric_key", "owner_user_id"} <= set(kr_data["options"])
    assert "manual" in {o["value"] for o in kr_data["options"]["metric_key"]}

    # Archive hides goal by default, include_archived=1 reveals it with Restore button.
    csrf_owner = login_as(client, *OWNER)
    assert client.post(f"/goals/api/goals/{pm_goal['id']}/archive", headers=_h(csrf_owner), json={}).status_code == 200
    default_html = client.get(f"/goals?period_id={pm_goal['period_id']}").get_data(as_text=True)
    assert f'id="goal-{pm_goal["id"]}"' not in default_html
    with_arch_html = client.get(f"/goals?period_id={pm_goal['period_id']}&include_archived=1").get_data(as_text=True)
    assert f'id="goal-{pm_goal["id"]}"' in with_arch_html
    assert f'data-v3-action="restore-goal" data-id="{pm_goal["id"]}"' in with_arch_html
    assert client.post(f"/goals/api/goals/{pm_goal['id']}/restore", headers=_h(csrf_owner), json={}).status_code == 200


# ---------------------------------------------------------------------------
# Clients UI + accounting.edit field gating
# ---------------------------------------------------------------------------

def test_clients_page_edit_button_and_billing_field_gating(client, test_db_url, qw_on):
    cid = int(one(test_db_url, "INSERT INTO clients (company_name, primary_contact_name, primary_email) VALUES ('UI Client Co', 'Sam', 'sam@uiclient.test') RETURNING id")["id"])

    login_as(client, *PM)
    resp = client.get("/clients")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert f'id="client-{cid}"' in html
    assert f'data-v3-action="edit-client" data-id="{cid}"' in html
    pm_payload = client.get(f"/clients/api/clients/{cid}").get_json()
    assert "company_name" in pm_payload["editable_fields"]
    assert "billing_currency" not in pm_payload["editable_fields"]
    assert "payment_terms_days" not in pm_payload["editable_fields"]

    login_as(client, *OWNER)
    owner_payload = client.get(f"/clients/api/clients/{cid}").get_json()
    assert {"billing_currency", "payment_terms_days"} <= set(owner_payload["editable_fields"])

    # Read-only viewer (ACCOUNTS has clients.view without clients.edit) sees no Edit button.
    login_as(client, *ACCOUNTS)
    acc_html = client.get("/clients").get_data(as_text=True)
    assert 'data-v3-action="edit-client"' not in acc_html


# ---------------------------------------------------------------------------
# Production drawer SZEdit.mount + deliverable options
# ---------------------------------------------------------------------------

def test_production_drawer_mount_and_deliverable_options(client, test_db_url, qw_on):
    deliv = _make_deliverable(test_db_url, EDITOR[0], stage="final_delivery")

    login_as(client, *PM)
    resp = client.get("/production")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert "drawer-edit-mount" in html
    assert "SZEdit.mount" in html

    pm_view = client.get(f"/production/api/deliverables/{deliv['id']}").get_json()
    assert {"project_id", "assigned_editor_id"} <= set(pm_view["options"])
    assert "due_at" in pm_view["editable_fields"] and "sla_hours" in pm_view["editable_fields"]
    assert pm_view["labels"]["project_id"] and pm_view["labels"]["assigned_editor_id"]

    # Editor (own scope) sees labels as plain text; planning fields omitted from editable_fields and options.
    login_as(client, *EDITOR)
    ed_view = client.get(f"/production/api/deliverables/{deliv['id']}").get_json()
    assert "title" in ed_view["editable_fields"]
    assert "due_at" not in ed_view["editable_fields"] and "sla_hours" not in ed_view["editable_fields"]
    assert ed_view["options"] == {}
    assert ed_view["labels"]["project_id"]

    # Context wiki links endpoint used by the deliverable drawer must succeed with nullable params.
    wiki_ctx = client.get("/wiki/api/context-links?stage_key=rough_cut")
    assert wiki_ctx.status_code == 200 and wiki_ctx.get_json()["ok"] is True


# ---------------------------------------------------------------------------
# Website inbox intake_status chips + deal/person links + manual convert
# ---------------------------------------------------------------------------

def test_website_inbox_shows_intake_chips_links_and_manual_convert(client, test_db_url, qw_on):
    client.get("/logout")
    # Good submission -> auto converted with deal + person
    ok_res = client.post(
        "/api/public/v1/website/contact",
        json={"name": "Website UI Lead", "email": f"lead-{uuid.uuid4().hex[:6]}@agencyui.example", "brief": "Need weekly documentary edits for our channel."},
    )
    assert ok_res.status_code == 201
    ok_id = int(ok_res.get_json()["submission_id"])
    ok_sub = one(test_db_url, "SELECT converted_lead_id FROM website_submissions WHERE id = %s", (ok_id,))
    lead = one(test_db_url, "SELECT id, primary_person_id FROM leads WHERE id = %s", (ok_sub["converted_lead_id"],))

    # Spam/quality hit -> needs_review with manual Convert button
    rev_res = client.post(
        "/api/public/v1/website/contact",
        json={"name": "Check http://spam.example", "email": f"rev-{uuid.uuid4().hex[:6]}@agencyui.example", "brief": "Valid length brief text here."},
    )
    assert rev_res.status_code == 201
    rev_id = int(rev_res.get_json()["submission_id"])

    # Pending submission
    pend_id = int(
        one(
            test_db_url,
            "INSERT INTO website_submissions (name, email, brief, intake_status) VALUES ('Pending UI', 'pend@agencyui.example', 'Waiting for worker pickup.', 'pending') RETURNING id",
        )["id"]
    )

    login_as(client, *OWNER)
    resp = client.get("/website")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert "sz-intake" in html
    assert ">converted<" in html
    assert ">needs_review<" in html
    assert ">pending<" in html
    assert f"Deal #{lead['id']}" in html
    assert f'/crm/people/{lead["primary_person_id"]}' in html
    assert f'convertLead({rev_id})' in html
    assert f'convertLead({pend_id})' in html


# ---------------------------------------------------------------------------
# Settings: HR Rule Values + CRM Assignment Rules UI
# ---------------------------------------------------------------------------

def _future_effective(dsn: str) -> str:
    row = one(dsn, "SELECT COALESCE(MAX(month_key), '2026-01') AS mk FROM payroll_runs WHERE status IN ('finalized', 'paid')")
    year = max(2099, int(row["mk"][:4]) + 1)
    ver = one(dsn, "SELECT MAX(effective_from) AS ef FROM hr_policy_versions")
    if ver and ver["ef"]:
        year = max(year, int(ver["ef"].year) + 1)
    return f"{year}-06-01"


def test_settings_renders_hr_rule_values_and_assignment_rules_ui(client, test_db_url, qw_on):
    csrf = login_as(client, *OWNER)
    eff = _future_effective(test_db_url)
    sub = client.post(
        "/settings/api/hr/rule-values",
        headers=_h(csrf),
        json={"late_grace_minutes": 18, "friday_lunch_bdt": 300, "effective_from": eff, "reason": "UI test policy update"},
    )
    assert sub.status_code == 202, sub.get_json()
    aid = int(sub.get_json()["approval_id"])
    try:
        resp = client.get("/settings?tab=assignment-rules")
        assert resp.status_code == 200
        html = _assert_clean_csp_and_no_inline_handlers(resp)
        assert 'id="hr-rule-values-form"' in html
        assert 'name="late_grace_minutes"' in html
        assert 'name="friday_lunch_bdt"' in html
        assert f"Approval #{aid}" in html
        assert 'id="crm-assignment-rules-root"' in html
        assert "business_development" in html

        rules_resp = client.get("/crm/api/assignment-rules")
        assert rules_resp.status_code == 200 and rules_resp.get_json()["rules"]
    finally:
        client.post(f"/admin/api/approvals/{aid}/cancel", headers=_h(csrf), json={"note": "test cleanup"})
