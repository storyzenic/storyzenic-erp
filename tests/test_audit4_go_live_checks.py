"""Audit remediation round 4, commit 9 (M6, L4, L5, L7, L9): go-live checks and small hardening."""
from __future__ import annotations

import json
import re
from pathlib import Path

import psycopg

from scripts.check_points_schemes import custom_schemes, main, sakib_problems
from scripts.preflight_env import FEATURE_FLAGS, check_environment, check_flag_combinations
from tests.test_remediation2_e import GOOD_ENV

ROOT = Path(__file__).resolve().parents[1]


def test_preflight_rejects_unknown_flag_values():
    for name, allowed in FEATURE_FLAGS.items():
        for value in (*allowed, "", f" {allowed[-1].upper()} "):
            assert check_environment({**GOOD_ENV, name: value}) == [], (name, value)
        assert check_environment({**GOOD_ENV, name: "enabled"}) == [f"{name} must be one of: {', '.join(allowed)}."]


def test_preflight_knows_every_feature_flag_the_app_reads():
    pattern = re.compile(r"""os\.environ\.get\("((?:[A-Z]+_ENGINE)|QUICK_WINS_V3|BOARD_STATUS_MODEL|CALENDLY_WEBHOOKS|CRM_UI)\"""")
    read = {m for path in (ROOT / "app").rglob("*.py") for m in pattern.findall(path.read_text(encoding="utf-8"))}
    assert read == set(FEATURE_FLAGS)


def test_preflight_warns_about_combinations_without_blocking():
    env = {**GOOD_ENV, "GAMIFICATION_ENGINE": "on", "CALENDLY_WEBHOOKS": "on"}
    assert check_environment(env) == []
    assert len(check_flag_combinations(env)) == 2
    assert check_flag_combinations({**env, "PAYROLL_ENGINE": "v2", "CALENDLY_WEBHOOK_SIGNING_KEY": "x"}) == []


def test_points_scheme_check_names_the_wrong_person(app, test_db_url, monkeypatch, capsys):
    sakib, other = [(200.0, 5000.0), (250.0, 10000.0)], [(40.0, 2000.0)]
    schemes = [("SZ-1", "Sakib A", "s", sakib), ("SZ-2", "Someone", "s", other)]
    assert sakib_problems(schemes, "SZ-1") == []
    assert len(sakib_problems(schemes, "SZ-2")) == 2
    assert len(sakib_problems([], "SZ-1")) == 1

    with psycopg.connect(test_db_url) as conn:
        emp = conn.execute("SELECT id, employee_code FROM employees ORDER BY id LIMIT 1").fetchone()
        scheme = conn.execute(
            "INSERT INTO incentive_schemes (name, employee_id, effective_from) VALUES ('audit4', %s, '1999-01-01') RETURNING id", (emp[0],)
        ).fetchone()[0]
        for number, (points, amount) in enumerate(sakib, start=3):
            conn.execute("INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt) VALUES (%s, %s, 'T', %s, %s)", (scheme, number, points, amount))
        assert sakib_problems(custom_schemes(conn), emp[1]) == []
        conn.rollback()
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    assert main([]) == 0
    assert main(["--sakib-code", "SZ-NOBODY"]) == 1
    assert "SZ-NOBODY has no active scheme" in capsys.readouterr().err


def test_public_site_json_ld_survives_special_characters(app):
    source = (ROOT / "templates" / "public_site.html").read_text(encoding="utf-8")
    block = re.search(r'<script type="application/ld\+json">(.*?)</script>', source, re.S).group(1)
    email = 'a"b</script>@example.test'
    html = app.jinja_env.from_string(block).render(public_site_url="https://example.test", settings={"contact_email": email})
    assert "</script>" not in html
    graph = json.loads(html)["@graph"]
    assert graph[0]["email"] == email and graph[1]["url"] == "https://example.test/site"


def test_lead_scoring_runs_at_most_every_ten_minutes(monkeypatch):
    import app.crm_service as crm

    clock, scored = [50.0], []
    monkeypatch.setattr(crm, "_last_lead_scoring", None)
    monkeypatch.setattr(crm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(crm, "query_all", lambda *a: [{"id": 1}])
    monkeypatch.setattr(crm, "score_lead", lambda lead_id: scored.append(lead_id) or {"changed": True})
    assert crm.run_lead_scoring() == {"scored": 1, "changed": 1}
    clock[0] += crm.LEAD_SCORING_INTERVAL_SECONDS - 1
    assert crm.run_lead_scoring() == {}
    clock[0] += 1
    assert crm.run_lead_scoring()["scored"] == 1 and scored == [1, 1]
