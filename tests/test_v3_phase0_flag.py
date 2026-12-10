"""ERP v3 Phase 0: QUICK_WINS_V3 flag. Off (the default) must be exact v2 behaviour; every new route is gated."""
from __future__ import annotations

import re

import pytest

from tests.conftest import login_as
from tests.v3p0_support import OWNER


def _quick_win_rules(app):
    rules = []
    for rule in app.url_map.iter_rules():
        view = app.view_functions.get(rule.endpoint)
        if getattr(view, "_sz_quick_wins", False):
            rules.append(rule)
    return rules


# Read-only routes that span modules: login is the route gate and every section and row is re-checked inside
# (module `view` through decide(), each record through can_access_entity). See ADR-044 and test_v3_phase0_ui_palette.
SESSION_ONLY = {"/api/v3/palette/search"}


def _concrete(rule) -> str:
    return re.sub(r"<(?:int:)?[^>]+>", "1", rule.rule)


@pytest.mark.parametrize(
    "raw,expected",
    [(None, "off"), ("", "off"), ("off", "off"), ("on", "on"), (" ON ", "on"), ("yes", "off"), ("1", "off"), ("true", "off")],
)
def test_flag_parsing_defaults_to_off(monkeypatch, raw, expected):
    from app.quick_wins import quick_wins_enabled, quick_wins_mode

    if raw is None:
        monkeypatch.delenv("QUICK_WINS_V3", raising=False)
    else:
        monkeypatch.setenv("QUICK_WINS_V3", raw)
    assert quick_wins_mode() == expected
    assert quick_wins_enabled() is (expected == "on")


def test_env_example_documents_flag_off():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^QUICK_WINS_V3=off$", text, re.MULTILINE)


def test_every_new_route_is_gated_permissioned_and_404_when_off(app, client, monkeypatch):
    rules = _quick_win_rules(app)
    expected = {
        "/goals/api/goals/<int:goal_id>",
        "/goals/api/goals/<int:goal_id>/archive",
        "/goals/api/goals/<int:goal_id>/restore",
        "/goals/api/goals/<int:goal_id>/copy",
        "/goals/api/key-results/<int:kr_id>",
        "/goals/api/key-results/<int:kr_id>/archive",
        "/goals/api/key-results/<int:kr_id>/restore",
        "/production/api/deliverables/<int:deliv_id>",
        "/clients/api/clients/<int:client_id>",
        "/crm/api/assignment-rules",
        "/crm/api/assignment-rules/<int:rule_id>",
        "/settings/api/hr/rule-values",
        "/api/v3/palette/search",
    }
    assert expected <= {r.rule for r in rules}
    for rule in rules:
        view = app.view_functions[rule.endpoint]
        if rule.rule in SESSION_ONLY:
            assert rule.methods - {"HEAD", "OPTIONS"} == {"GET"}, rule.rule
            continue
        # Server-side RBAC marker set by require_module somewhere in the decorator chain.
        fn, has_permission = view, False
        while fn is not None:
            has_permission = has_permission or hasattr(fn, "_sz_permission")
            fn = getattr(fn, "__wrapped__", None)
        assert has_permission, rule.rule
    monkeypatch.setenv("QUICK_WINS_V3", "off")
    csrf = login_as(client, *OWNER)
    for rule in rules:
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            if rule.rule == "/goals/api/goals/<int:goal_id>" and method == "PATCH":
                continue  # the v2 goal PATCH stays live when the flag is off (covered in test_v3_phase0_goals)
            resp = client.open(_concrete(rule), method=method, headers={"X-CSRF-Token": csrf}, json={})
            assert resp.status_code == 404, (method, rule.rule, resp.status_code)


def test_new_state_changing_routes_need_csrf(app, client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    login_as(client, *OWNER)
    for rule in _quick_win_rules(app):
        for method in sorted(rule.methods - {"GET", "HEAD", "OPTIONS"}):
            resp = client.open(_concrete(rule), method=method, json={"updated_at": "2026-01-01T00:00:00+00:00"})
            assert resp.status_code == 403, (method, rule.rule, resp.status_code)
            assert "CSRF" in resp.get_data(as_text=True), rule.rule


def test_session_only_routes_refuse_anonymous_callers(app, client, monkeypatch):
    monkeypatch.setenv("QUICK_WINS_V3", "on")
    client.get("/logout")
    for rule in _quick_win_rules(app):
        if rule.rule in SESSION_ONLY:
            assert client.get(_concrete(rule)).status_code == 401, rule.rule
