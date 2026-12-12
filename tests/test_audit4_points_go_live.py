"""Audit remediation round 4, commit 8 (H2, H4): shadow work completed after go-live pays once; no early month close."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

import app.gamification as gam
from app.db import db_cursor, query_all, query_one
from app.utils import today_dhaka
from tests.test_v3_phase2_points import _ctx, _make_deliverable, _make_subtask


@pytest.fixture
def go(app, monkeypatch):
    """Helpers bound to a fresh deliverable delivered during the dry run."""
    from app.blueprints.production import execute_v3_transition

    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    ctx = _ctx(app)

    class Go:
        emp, emp2 = ctx["ed1_emp_id"], ctx["ed2_emp_id"]
        month = today_dhaka().strftime("%Y-%m")

        @staticmethod
        def mode(value):
            monkeypatch.setenv("GAMIFICATION_ENGINE", value)

        @staticmethod
        def make(**kw):
            return _make_deliverable(app, editor_emp_id=ctx["ed1_emp_id"], work_type_key=ctx["wt_key"], **kw)

        @staticmethod
        def subtask(did):
            return _make_subtask(app, did, assignee_emp_id=ctx["ed2_emp_id"], subtask_type_key=ctx["st_key"], status="done")

        @staticmethod
        def move(did, *statuses, **kw):
            pm = query_one("SELECT id FROM users WHERE email = 'pm@storyzenic.com'")["id"]
            for status in statuses:
                res, code = execute_v3_transition(did, status, pm, reason="audit4 go live", **kw)
                assert code == 200, (status, res)

        @staticmethod
        def awards(did):
            rows = query_all("SELECT created_engine_mode AS c, confirmed_engine_mode AS f, state FROM point_awards WHERE deliverable_id = %s ORDER BY id", (did,))
            return [(r["c"], r["f"], r["state"]) for r in rows]

        def payable(self, emp=None):
            with db_cursor() as cur:
                res = gam.get_employee_month_points_for_payroll(cur, emp or self.emp, self.month)
            return float(res["total_points"]) if res else 0.0

    with app.test_request_context("/"):
        yield Go()


def test_shadow_delivery_completed_after_go_live_pays_once(go):
    go.mode("shadow")
    did = go.make()
    go.subtask(did)
    go.move(did, "delivered")
    go.mode("on")
    before, before2 = go.payable(), go.payable(go.emp2)
    board = {r["employee_id"]: r for r in gam.get_leaderboard(go.month, None)["rows"]}[go.emp]

    go.move(did, "completed")
    assert sorted(go.awards(did)) == [("on", "on", "confirmed")] * 2 + [("shadow", "on", "confirmed")] * 2
    earned, earned2 = go.payable() - before, go.payable(go.emp2) - before2
    assert earned > 0 and earned2 > 0

    # Reopening and completing again never pays a second time.
    go.move(did, "in_revision", "in_review", "delivered", "completed")
    assert go.payable() == before + earned and len(go.awards(did)) == 4

    after = {r["employee_id"]: r for r in gam.get_leaderboard(go.month, None)["rows"]}[go.emp]
    assert after["confirmed_points"] == board["confirmed_points"] + earned
    assert after["deliveries_count"] == board["deliveries_count"]  # it moved from provisional to confirmed, once
    assert after["confirmed_points"] == go.payable()
    visible = query_all("SELECT source_kind, created_engine_mode AS c FROM v_point_awards_visible WHERE deliverable_id = %s ORDER BY source_kind", (did,))
    assert [(r["source_kind"], r["c"]) for r in visible] == [("deliverable", "on"), ("subtask", "on")]
    assert gam.get_employee_points_profile(go.emp, None)["summary"]["confirmed_points"] == go.payable()


def test_work_finished_during_the_dry_run_never_pays(go):
    go.mode("shadow")
    did = go.make()
    go.move(did, "delivered", "completed")
    go.mode("on")
    before = go.payable()
    go.move(did, "in_revision", "in_review", "delivered", "completed")
    assert go.awards(did) == [("shadow", "shadow", "confirmed")] and go.payable() == before


def test_auto_confirmed_shadow_award_pays_at_first_completion_after_go_live(go):
    go.mode("shadow")
    did = go.make()
    go.move(did, "delivered")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE point_awards SET delivered_at = NOW() - INTERVAL '9 days' WHERE deliverable_id = %s", (did,))
    gam.run_gamification_auto_confirm()
    assert go.awards(did) == [("shadow", "shadow", "confirmed")]
    go.mode("on")
    gam.run_gamification_auto_confirm()
    assert len(go.awards(did)) == 1
    go.move(did, "completed")
    assert go.awards(did) == [("shadow", "shadow", "confirmed"), ("on", "on", "confirmed")]


def test_shadow_delivery_auto_confirmed_after_go_live_pays_once(go):
    go.mode("shadow")
    did = go.make()
    go.move(did, "delivered")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE point_awards SET delivered_at = NOW() - INTERVAL '9 days' WHERE deliverable_id = %s", (did,))
    go.mode("on")
    before = go.payable()
    gam.run_gamification_auto_confirm()
    earned = go.payable() - before
    assert earned > 0 and go.awards(did) == [("shadow", "on", "confirmed"), ("on", "on", "confirmed")]
    go.move(did, "completed")
    gam.run_gamification_auto_confirm()
    assert go.payable() == before + earned and len(go.awards(did)) == 2


def test_forfeited_shadow_award_stays_forfeited(go):
    go.mode("shadow")
    did = go.make()
    go.move(did, "delivered")
    go.mode("on")
    go.move(did, "in_revision", revision_cause="editor_error")
    go.move(did, "in_review", "delivered", "completed")
    assert go.awards(did) == [("shadow", None, "forfeited")]


@pytest.mark.parametrize("finished_in,copies", [("on", 1), ("shadow", 0)])
def test_won_dispute_pays_only_work_completed_after_go_live(go, finished_in, copies):
    go.mode("on")
    go.move(go.make(), "delivered")  # the first payable award marks the go-live
    go.mode("shadow")
    did = go.make()
    go.move(did, "delivered")
    go.move(did, "in_revision", revision_cause="editor_error")
    go.mode(finished_in)
    go.move(did, "in_review", "delivered", "completed")
    if finished_in == "shadow":
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET delivered_at = NOW() - INTERVAL '400 days' WHERE id = %s", (did,))
    go.mode("on")
    users = {r["email"]: r["id"] for r in query_all("SELECT id, email FROM users")}
    editor = query_one("SELECT user_id FROM employees WHERE id = %s", (go.emp,))["user_id"]
    dispute = gam.contest_deliverable_cause(did, editor, "The client changed the brief")
    gam.decide_points_dispute(int(dispute["id"]), "reinstated", users["owner@storyzenic.com"], "Agreed, client change")
    assert go.awards(did) == [("shadow", "on", "confirmed")] + [("on", "on", "confirmed")] * copies


def test_switching_back_to_shadow_does_not_show_the_work_twice(go):
    go.mode("shadow")
    base = {r["employee_id"]: r for r in gam.get_leaderboard(go.month, None)["rows"]}[go.emp]["confirmed_points"]
    did = go.make()
    go.move(did, "delivered")
    go.mode("on")
    go.move(did, "completed")
    points = float(query_one("SELECT points FROM point_awards WHERE deliverable_id = %s LIMIT 1", (did,))["points"])
    go.mode("shadow")
    assert {r["employee_id"]: r for r in gam.get_leaderboard(go.month, None)["rows"]}[go.emp]["confirmed_points"] == base + points


def test_points_payroll_refuses_to_finalize_an_unfinished_month(app, test_db_url, monkeypatch):
    from app.payroll_engine import PayrollDraftConflict, create_or_rebuild_draft_run, finalize_verified_run, verify_draft_run

    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    monkeypatch.setenv("GAMIFICATION_ENGINE", "on")
    last = date(2047, 4, 30)
    with app.app_context():
        ids = {r["email"]: r["id"] for r in query_all("SELECT id, email FROM users WHERE email IN ('owner@storyzenic.com', 'accounts@storyzenic.com')")}

        def finalize(today):
            monkeypatch.setattr("app.payroll_engine.today_dhaka", lambda: today)
            with db_cursor() as cur:
                try:
                    run, _, _ = create_or_rebuild_draft_run(cur, "2047-04", origin="autodraft", actor_id=None)
                    run = verify_draft_run(cur, run["id"], ids["accounts@storyzenic.com"])
                    return finalize_verified_run(cur, run["id"], ids["owner@storyzenic.com"])
                finally:
                    cur.connection.rollback()

        for today in (date(2047, 3, 20), date(2047, 4, 10), last):
            with pytest.raises(PayrollDraftConflict, match="2047-04 can be finalized only after 2047-04-30"):
                finalize(today)
        assert finalize(last + timedelta(days=1))["status"] == "finalized"
        monkeypatch.setenv("GAMIFICATION_ENGINE", "shadow")
        assert finalize(date(2047, 4, 10))["status"] == "finalized"
