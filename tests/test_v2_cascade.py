"""Phase 4 Exit Test: Cascade skips Fridays & holidays; final-delivery items never move."""
from __future__ import annotations

from datetime import date

from tests.conftest import login_as


def test_cascade_skips_fridays_holidays_and_final_delivery(app, client):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")

    with app.app_context():
        from app.db import db_cursor
        from app.utils import utc_now

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, client_id FROM projects LIMIT 1")
            proj = cur.fetchone()
            assert proj is not None
            proj_id = int(proj["id"])
            client_id = int(proj["client_id"])

            # Holiday on Saturday 2026-12-19 (right after Friday 2026-12-18)
            cur.execute(
                "INSERT INTO holidays (holiday_date, name) VALUES ('2026-12-19', 'Cascade Test Holiday') ON CONFLICT (holiday_date) DO NOTHING"
            )

            # Root deliverable due Thu 2026-12-10
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, start_on, due_at, footage_received_at)
                VALUES (%s, %s, 'Root Cut', 'footage_received', '2026-12-09', '2026-12-10 18:00:00+06', %s)
                RETURNING id
                """,
                (proj_id, client_id, utc_now()),
            )
            root_id = int(cur.fetchone()["id"])

            # Successor task starting Sun 2026-12-13 -> should shift past Fri Dec 18 + Hol Dec 19 to Sun Dec 20
            cur.execute(
                """
                INSERT INTO internal_tasks (project_id, title, start_on, due_on)
                VALUES (%s, 'Downstream QC Task', '2026-12-13', '2026-12-14')
                RETURNING id
                """,
                (proj_id,),
            )
            task_id = int(cur.fetchone()["id"])

            # Final-delivery deliverable connected as downstream: must NEVER move
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, start_on, due_at, footage_received_at)
                VALUES (%s, %s, 'Locked Final Cut', 'final_delivery', '2026-12-13', '2026-12-14 18:00:00+06', %s)
                RETURNING id
                """,
                (proj_id, client_id, utc_now()),
            )
            final_id = int(cur.fetchone()["id"])

            cur.execute(
                "INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days) VALUES ('deliverable', %s, 'internal_task', %s, 0)",
                (root_id, task_id),
            )
            cur.execute(
                "INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days) VALUES ('deliverable', %s, 'deliverable', %s, 0)",
                (root_id, final_id),
            )

    # Preview pushing root_id to Thursday 2026-12-17
    prev_resp = client.post(
        "/work/api/dependencies/preview-cascade",
        json={"kind": "deliverable", "id": root_id, "new_due_on": "2026-12-17"},
        headers={"X-CSRF-Token": csrf},
    )
    assert prev_resp.status_code == 200, prev_resp.get_json()
    pdata = prev_resp.get_json()
    assert pdata["needs_confirmation"] is True
    assert any(s["kind"] == "deliverable" and s["id"] == final_id for s in pdata["skipped_final_delivery"])

    task_ch = next(c for c in pdata["changes"] if c["kind"] == "internal_task" and c["id"] == task_id)
    # After Thu 2026-12-17, +1 working day skips Fri 2026-12-18 and holiday Sat 2026-12-19 -> Sun 2026-12-20
    assert task_ch["new_start_on"] == "2026-12-20"
    assert date.fromisoformat(task_ch["new_start_on"]).weekday() != 4

    # Without confirm=true, apply returns 409
    r_unconf = client.post(
        "/work/api/dependencies/apply-cascade",
        json={"kind": "deliverable", "id": root_id, "new_due_on": "2026-12-17", "confirm": False},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_unconf.status_code == 409

    # With confirm=true, apply succeeds and never moves final_delivery
    r_conf = client.post(
        "/work/api/dependencies/apply-cascade",
        json={"kind": "deliverable", "id": root_id, "new_due_on": "2026-12-17", "confirm": True},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_conf.status_code == 200, r_conf.get_json()

    with app.app_context():
        from app.db import query_one

        t_after = query_one("SELECT start_on, due_on FROM internal_tasks WHERE id = %s", (task_id,))
        assert t_after["start_on"].isoformat() == "2026-12-20"
        f_after = query_one("SELECT due_at AT TIME ZONE 'Asia/Dhaka' AS local_due FROM deliverables WHERE id = %s", (final_id,))
        assert f_after["local_due"].date().isoformat() == "2026-12-14"
