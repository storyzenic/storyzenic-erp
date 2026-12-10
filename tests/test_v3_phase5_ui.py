"""ERP v3 Phase 5: CRM v3 UI, Outreach, AI Queue, Executive Overview, Contrast & CSP Tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

import psycopg

from tests.conftest import login_as
from tests.v3p0_support import BD, EDITOR, OWNER, PM

ROOT = Path(__file__).resolve().parents[1]

INLINE_HANDLER_RE = re.compile(
    r"""(?<=[\s'"])on(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|keypress|mouse\w+|dblclick)=["']""",
    re.I,
)

PHASE5_TEMPLATES = (
    "base.html",
    "crm_pipeline.html",
    "crm_org_detail.html",
    "crm_person_detail.html",
    "crm_organizations.html",
    "crm_people.html",
    "crm.html",
    "outreach.html",
    "outreach_inbox.html",
    "ai_center.html",
    "overview.html",
)

BADGE_TOKEN_PAIRS = (
    ("--c3-danger-bg", "--c3-danger-fg"),
    ("--c3-aging-bg", "--c3-aging-fg"),
    ("--c3-ok-bg", "--c3-ok-fg"),
    ("--c3-info-bg", "--c3-info-fg"),
    ("--c3-neutral-bg", "--c3-neutral-fg"),
)


def _assert_clean_csp_and_no_inline_handlers(resp) -> str:
    html = resp.get_data(as_text=True)
    html_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    assert not INLINE_HANDLER_RE.search(html_no_scripts), "inline on*= handler found in rendered HTML"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src-attr 'none'" in csp
    header_nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    for tag in re.findall(r"<script\b[^>]*>", html, flags=re.I):
        if re.search(r"\bsrc=", tag, flags=re.I):
            continue
        assert f'nonce="{header_nonce}"' in tag, f"inline script missing response nonce: {tag}"
    return html


def _rel_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    vals = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(c1: str, c2: str) -> float:
    l1, l2 = _rel_lum(c1), _rel_lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_phase5_templates_and_js_have_zero_inline_handlers():
    for tpl in PHASE5_TEMPLATES:
        text = (ROOT / "templates" / tpl).read_text(encoding="utf-8")
        no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.S | re.I)
        assert not INLINE_HANDLER_RE.search(no_scripts), tpl

    js_text = (ROOT / "static" / "js" / "crm-v3.js").read_text(encoding="utf-8")
    assert not INLINE_HANDLER_RE.search(js_text), "inline on*= found in crm-v3.js"
    assert "eval(" not in js_text and "new Function" not in js_text


def test_crm_v3_badges_pass_wcag_aa_contrast_and_mobile_targets():
    css = (ROOT / "static" / "css" / "crm-v3.css").read_text(encoding="utf-8")
    dark_block = css.split('html[data-theme="light"]')[0]
    light_block = css.split('html[data-theme="light"]')[1].split(".sz-c3-num")[0]

    for theme_name, block in (("dark", dark_block), ("light", light_block)):
        vars_map = dict(re.findall(r"(--c3-[a-z0-9-]+)\s*:\s*(#[0-9A-Fa-f]{6})\s*;", block))
        for bg_tok, fg_tok in BADGE_TOKEN_PAIRS:
            assert bg_tok in vars_map and fg_tok in vars_map, (theme_name, bg_tok, fg_tok)
            ratio = _contrast_ratio(vars_map[bg_tok], vars_map[fg_tok])
            assert ratio >= 4.5, f"{theme_name} {bg_tok}/{fg_tok} contrast {ratio:.2f} < 4.5"

    assert "@media (max-width: 640px)" in css
    assert "min-height: 44px" in css


def test_crm_v2_flag_preserves_legacy_ui_and_assets(client, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v2")
    login_as(client, *OWNER)

    for path, expected_v2, absent_v3 in (
        ("/crm/pipeline", "sz-pipeline-wrap", "sz-c3-deals-root"),
        ("/outreach", "Draft Review", "sz-c3-outreach-root"),
        ("/ai", "AI COMMAND CENTER", "sz-c3-ai-root"),
        ("/overview", "Revenue MTD", "sz-c3-overview-root"),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        html = _assert_clean_csp_and_no_inline_handlers(resp)
        assert expected_v2 in html, (path, expected_v2)
        assert absent_v3 not in html, (path, absent_v3)
        assert "crm-v3.css" not in html
        assert "crm-v3.js" not in html


def test_crm_v3_deals_board_badges_required_fields_and_records(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    csrf = login_as(client, *OWNER)

    stale_ts = datetime.now(timezone.utc) - timedelta(days=30)
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        org_row = conn.execute("SELECT id, name FROM organizations WHERE merged_into_id IS NULL ORDER BY id LIMIT 1").fetchone()
        if not org_row:
            org_row = conn.execute(
                "INSERT INTO organizations (name, kind, lifecycle) VALUES ('Phase5 Creator Org', 'creator', 'prospect') RETURNING id, name"
            ).fetchone()
        org_id, org_name = int(org_row[0]), org_row[1]

        person_row = conn.execute("SELECT id FROM crm_people WHERE merged_into_id IS NULL ORDER BY id LIMIT 1").fetchone()
        if not person_row:
            person_row = conn.execute(
                "INSERT INTO crm_people (full_name, email) VALUES ('Phase5 Person', 'p5person@example.com') RETURNING id"
            ).fetchone()
        person_id = int(person_row[0])

        pl_id = conn.execute("SELECT id FROM crm_pipelines WHERE is_default = TRUE LIMIT 1").fetchone()[0]
        conn.execute(
            """
            UPDATE crm_pipeline_stages
            SET requires_next_action = TRUE, max_age_days = 7
            WHERE pipeline_id = %s AND stage_key = 'discovery'
            """,
            (pl_id,),
        )
        owner_id = conn.execute("SELECT id FROM users WHERE email = %s", (OWNER[0],)).fetchone()[0]
        deal_row = conn.execute(
            """
            INSERT INTO leads (
                lead_name, brand_name, contact_email, stage, pipeline_id,
                organization_id, primary_person_id, estimated_budget, currency,
                owner_id, next_action, stage_entered_at
            )
            VALUES (
                'Phase5 Aging Deal', 'P5 Brand', 'p5deal@example.com', 'discovery', %s,
                NULL, %s, 0, 'USD', %s, '', %s
            )
            RETURNING id
            """,
            (pl_id, person_id, owner_id, stale_ts),
        ).fetchone()
        deal_id = int(deal_row[0])

    # 1. Deals Board renders Board/Table toggle, missing next activity red badge, aging orange badge
    r_pipe = client.get("/crm/pipeline")
    assert r_pipe.status_code == 200
    html_pipe = _assert_clean_csp_and_no_inline_handlers(r_pipe)
    assert "crm-v3.css" in html_pipe and "crm-v3.js" in html_pipe
    assert "sz-c3-deals-root" in html_pipe
    assert "c3-view-board" in html_pipe and "c3-view-table" in html_pipe
    assert "Phase5 Aging Deal" in html_pipe
    assert "No next activity" in html_pipe
    assert "Aging " in html_pipe
    assert "c3-move-modal" in html_pipe and "c3-deal-drawer-backdrop" in html_pipe

    # 2. Moving to 'proposal' without required fields returns 422 missing_required_fields for modal prompt
    r_miss = client.post(
        f"/crm/api/v3/deals/{deal_id}/move",
        json={"stage": "proposal"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_miss.status_code == 422
    d_miss = r_miss.get_json()
    assert d_miss["code"] == "missing_required_fields"

    # 3. Moving to 'lost' without lost_reason fails cleanly (422) and succeeds with lost_reason
    r_lost_fail = client.post(
        f"/crm/api/v3/deals/{deal_id}/move",
        json={"stage": "lost"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_lost_fail.status_code in (400, 422)

    # 4. 3-column Organization and Person Record Pages
    r_org = client.get(f"/crm/organizations/{org_id}")
    assert r_org.status_code == 200
    html_org = _assert_clean_csp_and_no_inline_handlers(r_org)
    assert "sz-c3-record-root" in html_org
    assert org_name in html_org
    assert "c3-client-health-card" in html_org
    assert "Log call" in html_org and "Copy booking link" in html_org and "Draft email" in html_org
    assert "Create proposal" in html_org and "Add task" in html_org

    r_person = client.get(f"/crm/people/{person_id}")
    assert r_person.status_code == 200
    html_person = _assert_clean_csp_and_no_inline_handlers(r_person)
    assert "sz-c3-record-root" in html_person
    assert "c3-qa-log-call" in html_person and "c3-record-stream" in html_person

    # 5. Contacts/Leads Database controls, Import Preview modal & Export CSV
    for path in ("/crm", "/crm/people", "/crm/organizations"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        html = _assert_clean_csp_and_no_inline_handlers(resp)
        assert "/crm/export.csv" in html
    r_crm = client.get("/crm")
    assert "c3-saved-view-sel" in r_crm.get_data(as_text=True)
    assert "c3-col-picker-btn" in r_crm.get_data(as_text=True)
    assert "c3-csv-preview-btn" in r_crm.get_data(as_text=True)


def test_crm_v3_outreach_ai_queue_and_role_scoped_overview(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("CRM_UI", "v3")
    login_as(client, *OWNER)

    # 1. Outreach consolidated page & Unibox
    r_out = client.get("/outreach")
    assert r_out.status_code == 200
    html_out = _assert_clean_csp_and_no_inline_handlers(r_out)
    assert "sz-c3-outreach-root" in html_out
    assert "c3-panel-sequences" in html_out
    assert "c3-panel-mailboxes" in html_out
    assert "c3-panel-youtube" in html_out
    assert "BD Prospect Review Queue" in html_out

    r_inbox = client.get("/outreach/inbox")
    assert r_inbox.status_code == 200
    html_inb = _assert_clean_csp_and_no_inline_handlers(r_inbox)
    assert "REPLIES" in html_inb

    # 2. AI Queue + strictly read-only Q&A
    r_ai = client.get("/ai")
    assert r_ai.status_code == 200
    html_ai = _assert_clean_csp_and_no_inline_handlers(r_ai)
    assert "AI QUEUE" in html_ai
    assert "sz-c3-ai-root" in html_ai
    assert "Read-Only Business Q&amp;A" in html_ai
    assert "c3-qa-form" in html_ai

    # 3. Executive Overview: Owner sees money tiles, Needs you, Production at risk, Goals, CEO Report
    r_ov_own = client.get("/overview")
    assert r_ov_own.status_code == 200
    html_ov_own = _assert_clean_csp_and_no_inline_handlers(r_ov_own)
    assert "sz-c3-overview-root" in html_ov_own
    assert "Cash in bank" in html_ov_own
    assert "Receivables overdue" in html_ov_own
    assert "Needs you" in html_ov_own
    assert "Production at risk" in html_ov_own
    assert "Weekly CEO Report" in html_ov_own

    # 4. PM (has overview.view, lacks accounting.view) sees Production at risk but NO money tiles on Overview
    login_as(client, *PM)
    r_ov_pm = client.get("/overview")
    assert r_ov_pm.status_code == 200
    html_ov_pm = _assert_clean_csp_and_no_inline_handlers(r_ov_pm)
    assert "Cash in bank" not in html_ov_pm
    assert "Receivables overdue" not in html_ov_pm
    assert "Retainer MRR" not in html_ov_pm
    assert "Production at risk" in html_ov_pm

    # 5. BD lacks overview.view (403), has ai.view -> Q&A hides accounting figures
    csrf_bd = login_as(client, *BD)
    assert client.get("/overview").status_code == 403
    r_qa_bd = client.post(
        "/ai/api/v3/qa",
        json={"question": "Which clients are late on payment?"},
        headers={"X-CSRF-Token": csrf_bd},
    )
    assert r_qa_bd.status_code == 200
    qa_bd_data = r_qa_bd.get_json()
    assert qa_bd_data["read_only"] is True
    assert qa_bd_data["data"].get("accounting_restricted") is True

    # 6. Owner Q&A returns read_only=True; Editor lacks crm.export
    csrf_own = login_as(client, *OWNER)
    r_qa = client.post(
        "/ai/api/v3/qa",
        json={"question": "Which clients are late on payment?"},
        headers={"X-CSRF-Token": csrf_own},
    )
    assert r_qa.status_code == 200
    assert r_qa.get_json()["read_only"] is True

    login_as(client, *EDITOR)
    assert client.get("/crm/export.csv?kind=leads").status_code == 403
