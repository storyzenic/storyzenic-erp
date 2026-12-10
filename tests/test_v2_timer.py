"""Phase 4 Exit Test: One running timer per employee under concurrent starts + 12h guard."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from app.work_service import TimerConflictError, run_time_entry_guard, start_timer, stop_timer
from tests.conftest import login_as


def test_one_running_timer_concurrent_and_guard(app, client):
    with app.app_context():
        from app.db import db_cursor, query_one
        from app.utils import utc_now

        emp = query_one("SELECT id, user_id FROM employees WHERE employee_code = 'SZ-004'")
        emp_id, uid = int(emp["id"]), int(emp["user_id"])
        deliv = query_one("SELECT id FROM deliverables WHERE assigned_editor_id = %s ORDER BY id LIMIT 1", (emp_id,))
        assert deliv is not None
        deliv_id = int(deliv["id"])

        def _try_start(_i: int):
            with app.app_context():
                try:
                    row = start_timer(emp_id, uid, deliverable_id=deliv_id, note="concurrent start")
                    return ("ok", int(row["id"]))
                except TimerConflictError:
                    return ("conflict", None)

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_try_start, range(4)))

        successes = [o for o in outcomes if o[0] == "ok"]
        conflicts = [o for o in outcomes if o[0] == "conflict"]
        assert len(successes) == 1
        assert len(conflicts) == 3

        running_cnt = query_one(
            "SELECT COUNT(*) AS c FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active'",
            (emp_id,),
        )["c"]
        assert running_cnt == 1

        # Backdate started_at by 5s so duration_seconds >= 1 deterministically
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE time_entries SET started_at = started_at - INTERVAL '5 seconds' WHERE id = %s", (successes[0][1],))
        stopped = stop_timer(emp_id, uid, entry_id=successes[0][1])
        assert stopped["ended_at"] is not None
        assert int(stopped["duration_seconds"]) >= 1

        # Simulate >12h runaway timer -> run_time_entry_guard closes it and notifies user
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO time_entries (employee_id, deliverable_id, started_at, source, note, status, created_by)
                VALUES (%s, %s, %s, 'timer', 'forgot to stop', 'active', %s)
                RETURNING id
                """,
                (emp_id, deliv_id, utc_now() - timedelta(hours=13), uid),
            )
            runaway_id = int(cur.fetchone()["id"])

        guard_res = run_time_entry_guard()
        assert guard_res["stopped"] >= 1
        after = query_one("SELECT ended_at FROM time_entries WHERE id = %s", (runaway_id,))
        assert after["ended_at"] is not None

    # Verify legacy log-hours writes a time_entries row with source='legacy_log_hours'
    csrf = login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_leg = client.post(
        f"/production/api/deliverables/{deliv_id}/log-hours",
        json={"hours": "1.5"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_leg.status_code == 200
    with app.app_context():
        from app.db import query_one

        leg_row = query_one(
            "SELECT duration_seconds FROM time_entries WHERE employee_id = %s AND deliverable_id = %s AND source = 'legacy_log_hours' ORDER BY id DESC LIMIT 1",
            (emp_id, deliv_id),
        )
        assert leg_row is not None
        assert int(leg_row["duration_seconds"]) == 5400
