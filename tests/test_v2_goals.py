"""Phase 4 Exit Test: Goal roll-up math for increase, decrease, maintain + API tree roll-up."""
from __future__ import annotations

import pytest

from app.goal_metrics import compute_kr_progress, run_goal_rollups
from tests.conftest import login_as


def test_goal_kr_progress_math_all_three_directions():
    # Increase: 100 -> 200; at 150 => 0.5, at 250 => 1.0, at 50 => 0.0
    assert compute_kr_progress("increase", 100, 200, 150) == pytest.approx(0.5)
    assert compute_kr_progress("increase", 100, 200, 250) == pytest.approx(1.0)
    assert compute_kr_progress("increase", 100, 200, 50) == pytest.approx(0.0)
    assert compute_kr_progress("increase", 100, 200, None) == pytest.approx(0.0)

    # Decrease: baseline 4.0 -> target 1.0; at 2.5 => 0.5, at 1.0 => 1.0, at 5.0 => 0.0
    assert compute_kr_progress("decrease", 4.0, 1.0, 2.5) == pytest.approx(0.5)
    assert compute_kr_progress("decrease", 4.0, 1.0, 1.0) == pytest.approx(1.0)
    assert compute_kr_progress("decrease", 4.0, 1.0, 5.0) == pytest.approx(0.0)

    # Maintain: target 95 within default 5% tolerance (4.75) -> 1.0; outside -> 0.0
    assert compute_kr_progress("maintain", 95, 95, 92) == pytest.approx(1.0)
    assert compute_kr_progress("maintain", 95, 95, 88) == pytest.approx(0.0)
    assert compute_kr_progress("maintain", 95, 95, 94, {"tolerance": 1.0}) == pytest.approx(1.0)
    assert compute_kr_progress("maintain", 95, 95, 93, {"tolerance": 1.0}) == pytest.approx(0.0)


def test_goals_api_tree_rollup_and_auto_metrics(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    r_goal = client.post(
        "/goals/api/goals",
        json={"title": "Q4 Studio Reliability", "category": "operations", "visibility": "company"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_goal.status_code == 201, r_goal.get_json()
    goal_id = int(r_goal.get_json()["goal"]["id"])

    r_kr_manual = client.post(
        f"/goals/api/goals/{goal_id}/key-results",
        json={
            "title": "Manual Checklist Target",
            "metric_key": "manual",
            "unit": "count",
            "direction": "increase",
            "baseline_value": 0,
            "target_value": 100,
            "weight": 1,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_kr_manual.status_code == 201, r_kr_manual.get_json()
    kr_id = int(r_kr_manual.get_json()["key_result"]["id"])

    r_ci = client.post(
        f"/goals/api/key-results/{kr_id}/checkins",
        json={"value": 50, "note": "Mid-quarter manual update", "confidence": 8},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_ci.status_code == 201, r_ci.get_json()

    r_kr_auto = client.post(
        f"/goals/api/goals/{goal_id}/key-results",
        json={
            "title": "Retainer MRR",
            "metric_key": "sales.mrr_usd",
            "unit": "usd",
            "direction": "increase",
            "baseline_value": 0,
            "target_value": 50000,
            "weight": 1,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_kr_auto.status_code == 201, r_kr_auto.get_json()

    with app.app_context():
        roll_res = run_goal_rollups()
        assert roll_res["updated"] >= 1

    r_tree = client.get("/goals?format=json")
    assert r_tree.status_code == 200
    g_node = next(g for g in r_tree.get_json()["goals"] if g["id"] == goal_id)
    assert g_node["progress_pct"] > 0
