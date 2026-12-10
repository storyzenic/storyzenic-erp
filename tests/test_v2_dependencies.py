"""Phase 4 Exit Test: Dependency cycles rejected in DB, including across kinds."""
from __future__ import annotations

import psycopg
import pytest

from tests.conftest import login_as


def test_dependency_cycles_rejected_in_db_including_cross_kind(app, client, runtime_db_url):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")

    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, client_id FROM projects LIMIT 1")
            proj = cur.fetchone()
            assert proj is not None

            cur.execute("SELECT id FROM deliverables ORDER BY id LIMIT 1")
            deliv = cur.fetchone()
            assert deliv is not None
            d_id = int(deliv["id"])

            cur.execute(
                "INSERT INTO internal_tasks (project_id, title, start_on, due_on) VALUES (%s, 'Cycle Test Task', '2026-12-06', '2026-12-08') RETURNING id",
                (proj["id"],),
            )
            t_id = int(cur.fetchone()["id"])

            cur.execute(
                "INSERT INTO milestones (project_id, title, due_on) VALUES (%s, 'Cycle Test Milestone', '2026-12-10') RETURNING id",
                (proj["id"],),
            )
            m_id = int(cur.fetchone()["id"])

    # Create valid chain across 3 kinds: deliverable -> internal_task -> milestone via API
    r1 = client.post(
        "/work/api/dependencies",
        json={"blocker_kind": "deliverable", "blocker_id": d_id, "blocked_kind": "internal_task", "blocked_id": t_id},
        headers={"X-CSRF-Token": csrf},
    )
    assert r1.status_code == 201, r1.get_json()

    r2 = client.post(
        "/work/api/dependencies",
        json={"blocker_kind": "internal_task", "blocker_id": t_id, "blocked_kind": "milestone", "blocked_id": m_id},
        headers={"X-CSRF-Token": csrf},
    )
    assert r2.status_code == 201, r2.get_json()

    # Closing the cross-kind cycle milestone -> deliverable must fail with 422
    r3 = client.post(
        "/work/api/dependencies",
        json={"blocker_kind": "milestone", "blocker_id": m_id, "blocked_kind": "deliverable", "blocked_id": d_id},
        headers={"X-CSRF-Token": csrf},
    )
    assert r3.status_code == 422
    assert "cycle" in r3.get_json()["error"].lower()

    # Verify DB trigger rejects cycle directly on runtime DB role too
    with psycopg.connect(runtime_db_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute(
                "INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id) VALUES ('milestone', %s, 'deliverable', %s)",
                (m_id, d_id),
            )
        conn.rollback()
        # Self-cycle rejected by DB guard / CHECK constraint
        with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.RaiseException)):
            conn.execute(
                "INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id) VALUES ('internal_task', %s, 'internal_task', %s)",
                (t_id, t_id),
            )
        conn.rollback()
