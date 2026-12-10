"""ERP v3 Phase 2 UI & security tests: /points leaderboard stripping, Profile Points tab, widgets & CSP."""
from __future__ import annotations

from pathlib import Path
import re

import psycopg

from tests.conftest import login_as

ROOT = Path(__file__).resolve().parents[1]
OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
EDITOR2 = ("editor2@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")


def test_leaderboard_strips_bdt_and_fault_counts_for_non_payroll_viewers(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    month_key = "2034-05"

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        ed1_id = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]
        ed2_id = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-005'").fetchone()[0]
        conn.execute(
            """
            INSERT INTO point_awards (employee_id, source_kind, source_id, work_type_key, points, state, delivered_at, confirmed_at,
                                      created_engine_mode, confirmed_engine_mode)
            VALUES
                (%s, 'adjustment', 920001, 'adjustment', 45.00, 'confirmed', '2034-05-05T10:00:00Z', '2034-05-05T10:00:00Z', 'on', 'on'),
                (%s, 'adjustment', 920002, 'adjustment', 85.00, 'confirmed', '2034-05-06T10:00:00Z', '2034-05-06T10:00:00Z', 'on', 'on'),
                (%s, 'adjustment', 920003, 'adjustment', 6.00,  'forfeited', '2034-05-07T10:00:00Z', NULL, 'on', NULL)
            """,
            (ed1_id, ed2_id, ed2_id),
        )
        forf_id = conn.execute("SELECT id FROM point_awards WHERE source_id = 920003").fetchone()[0]
        conn.execute(
            """
            INSERT INTO point_award_events (point_award_id, event_type, from_state, to_state, revision_cause, reason, created_at)
            VALUES (%s, 'forfeited', 'provisional', 'forfeited', 'editor_error', 'Missed color pass', '2034-05-07T11:00:00Z')
            """,
            (forf_id,),
        )

    # 1. Editor1 sees own amount_bdt ONLY, NEVER ed2's amount_bdt (10,000), and NEVER editor_fault_count
    login_as(client, *EDITOR)
    r_ed = client.get(f"/points/api/leaderboard?month={month_key}")
    assert r_ed.status_code == 200
    data_ed = r_ed.get_json()
    assert data_ed["can_view_all_amounts"] is False
    assert data_ed["can_view_fault_counts"] is False
    by_emp_ed = {r["employee_id"]: r for r in data_ed["rows"]}
    assert by_emp_ed[ed1_id]["amount_bdt"] == 2000.0
    assert "amount_bdt" not in by_emp_ed[ed2_id]
    assert "next_tier_amount_bdt" not in by_emp_ed[ed2_id]
    assert all("editor_fault_count" not in r for r in data_ed["rows"])

    # HTML /points must also omit ed2's 10,000 BDT amount for Editor1
    r_html_ed = client.get(f"/points?month={month_key}")
    assert r_html_ed.status_code == 200
    html_ed = r_html_ed.get_data(as_text=True)
    assert "10,000 BDT" not in html_ed
    assert "Sadia Karim" in html_ed

    # 2. BD sees NO BDT amounts for anyone (except self = 0 -> none of ed1/ed2) and NO fault counts
    login_as(client, *BD)
    r_bd = client.get(f"/points/api/leaderboard?month={month_key}")
    assert r_bd.status_code == 200
    by_emp_bd = {r["employee_id"]: r for r in r_bd.get_json()["rows"]}
    assert "amount_bdt" not in by_emp_bd[ed1_id]
    assert "amount_bdt" not in by_emp_bd[ed2_id]

    # 3. Accounts (payroll.view:all) & Owner see all amounts; Owner sees fault counts too
    login_as(client, *OWNER)
    r_own = client.get(f"/points/api/leaderboard?month={month_key}")
    assert r_own.status_code == 200
    by_emp_own = {r["employee_id"]: r for r in r_own.get_json()["rows"]}
    assert by_emp_own[ed1_id]["amount_bdt"] == 2000.0
    assert by_emp_own[ed2_id]["amount_bdt"] == 10000.0
    assert by_emp_own[ed2_id]["editor_fault_count"] == 1


def test_profile_points_tab_overview_and_inbox_widgets(app, client, test_db_url, monkeypatch):
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        ed1_id = conn.execute("SELECT id FROM employees WHERE employee_code = 'SZ-004'").fetchone()[0]

    login_as(client, *EDITOR)
    r_prof = client.get(f"/people/{ed1_id}?tab=points")
    assert r_prof.status_code == 200
    body = r_prof.get_data(as_text=True)
    assert "Monthly History" in body
    assert "Point Awards (" in body

    r_inb = client.get("/inbox")
    assert r_inb.status_code == 200
    assert "Points Leaderboard" in r_inb.get_data(as_text=True)

    login_as(client, *OWNER)
    r_ov = client.get("/overview")
    assert r_ov.status_code == 200
    assert "Points Leaderboard" in r_ov.get_data(as_text=True)


def test_phase2_templates_have_zero_inline_handlers_and_csp_nonces():
    for rel in ("templates/points.html", "templates/people_profile.html", "templates/production.html", "templates/overview.html", "templates/inbox.html"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert re.search(r"\son[a-z]+\s*=", text, re.IGNORECASE) is None, f"Inline event handler found in {rel}"
        for match in re.finditer(r'<script(?![^>]*\bnonce="\{\{\s*csp_nonce\s*\}\}")[^>]*>', text, re.IGNORECASE):
            # External static script tags in base blocks might omit or include nonce; inline scripts MUST have nonce
            tag = match.group(0)
            if "src=" not in tag:
                raise AssertionError(f"Inline <script> missing CSP nonce in {rel}: {tag}")
