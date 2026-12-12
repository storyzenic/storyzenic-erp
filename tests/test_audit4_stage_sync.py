"""Audit remediation round 4, commit 7 (H3): stage follows status in v3, and rejected work is never counted as delivered."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.db import db_cursor, query_one
from app.utils import today_dhaka
from tests.test_v3_phase1_status import _make_deliverable, _seed_context

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "064_deliverable_stage_resync.sql"


@pytest.fixture(params=["legacy", "v3"])
def board(request, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", request.param)
    monkeypatch.setenv("GAMIFICATION_ENGINE", "off")
    return request.param


def _move(did: int, *statuses: str) -> None:
    from app.blueprints.production import execute_v3_transition

    owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")["id"]
    for status in statuses:
        res, code = execute_v3_transition(did, status, owner, reason="audit4 stage sync", link_url="https://drive.google.com/file/d/audit4/view")
        assert code == 200, (status, res)


def _stage(did: int) -> str:
    return query_one("SELECT stage FROM deliverables WHERE id = %s", (did,))["stage"]


def test_stage_follows_every_status_in_both_board_models(app, board):
    did = _make_deliverable(app, stage="footage_received", status="to_do", assigned_editor_id=_seed_context(app)["editor_emp_id"])
    with app.test_request_context("/"):
        for status, stage in (
            ("in_progress", "rough_cut"), ("on_hold", "rough_cut"), ("in_progress", "rough_cut"), ("in_review", "internal_qc"), ("delivered", "client_review"),
            ("client_feedback", "client_review"), ("in_revision", "revisions"), ("in_review", "internal_qc"), ("completed", "final_delivery"),
        ):
            _move(did, status)
            assert _stage(did) == stage, status


def test_completed_work_leaves_sla_alerts_and_rejected_work_is_not_delivered(app, board):
    from app.analytics_service import compute_bi_analytics
    from app.goal_metrics import compute_metric_value

    emp = _seed_context(app)["editor_emp_id"]
    with app.test_request_context("/"):
        name = query_one("SELECT full_name FROM employees WHERE id = %s", (emp,))["full_name"]

        def figures():
            today = today_dhaka()
            with db_cursor() as cur:
                goal = compute_metric_value(cur, "ops.videos_delivered", {}, today, today)
            row = next(e for e in compute_bi_analytics()["editor_leaderboard"] if e["name"] == name)
            return int(goal), row["delivered"]

        before = figures()
        rejected, completed = (_make_deliverable(app, status="to_do", assigned_editor_id=emp) for _ in range(2))
        _move(rejected, "in_progress", "in_review", "delivered", "completed", "rejected")
        _move(completed, "in_progress", "in_review", "delivered", "completed")
        assert _stage(rejected) == _stage(completed) == "final_delivery"
        assert figures() == (before[0] + 1, before[1] + 1)


def test_client_feedback_does_not_auto_confirm_points(app, monkeypatch):
    from app.gamification import run_gamification_auto_confirm

    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")
    emp = _seed_context(app)["editor_emp_id"]
    with app.test_request_context("/"):
        states = {}
        for status in ("client_feedback", "delivered"):
            did = _make_deliverable(app, stage="client_review", status=status, assigned_editor_id=emp)
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO point_awards (employee_id, source_kind, source_id, deliverable_id, points, state, delivered_at, created_engine_mode)
                    VALUES (%s, 'deliverable', %s, %s, 1, 'provisional', NOW() - INTERVAL '30 days', 'shadow') RETURNING id
                    """,
                    (emp, did, did),
                )
                states[status] = cur.fetchone()["id"]
        run_gamification_auto_confirm()
        got = {k: query_one("SELECT state FROM point_awards WHERE id = %s", (v,))["state"] for k, v in states.items()}
        assert got == {"client_feedback": "provisional", "delivered": "confirmed"}


def test_migration_repairs_only_rows_with_evidence(app):
    def history(cur, did, *moves):
        for i, (stage, status) in enumerate(moves):
            cur.execute(
                "INSERT INTO deliverable_stages (deliverable_id, from_stage, to_stage, to_status, created_at) VALUES (%s, NULL, %s, %s, NOW() + make_interval(secs => %s))",
                (did, stage, status, i))

    with app.app_context():
        drifted = _make_deliverable(app, stage="footage_received", status="completed")
        held = _make_deliverable(app, stage="footage_received", status="on_hold")
        no_history = _make_deliverable(app, stage="internal_qc", status="to_do")
        disagrees = _make_deliverable(app, stage="internal_qc", status="in_review")
        with db_cursor(commit=True) as cur:
            history(cur, drifted, ("rough_cut", "in_progress"), ("final_delivery", "completed"))
            history(cur, held, ("revisions", "in_revision"), ("footage_received", "on_hold"))
            history(cur, disagrees, ("rough_cut", "in_progress"))
            for _ in range(2):
                cur.execute(MIGRATION.read_text(encoding="utf-8"))
        assert [_stage(d) for d in (drifted, held, no_history, disagrees)] == ["final_delivery", "revisions", "internal_qc", "internal_qc"]
