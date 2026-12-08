"""Phase 4 E2E Test: Board keyboard drag, Gantt reschedule with cascade preview, Palette -> Timer, Overview/Inbox/Goals/Wiki a11y."""
from __future__ import annotations

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_e2e_work_keyboard_drag_gantt_cascade_and_palette_timer(app, e2e_page):
    base = e2e_page._sz_base_url

    with app.app_context():
        from app.db import db_cursor
        from app.utils import utc_now

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, client_id FROM projects LIMIT 1")
            proj = cur.fetchone()
            cur.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, stage, start_on, due_at, footage_received_at)
                VALUES (%s, %s, 'E2E Keyboard Drag Cut', 'footage_received', '2026-12-10', '2026-12-13 18:00:00+06', %s)
                RETURNING id
                """,
                (proj["id"], proj["client_id"], utc_now()),
            )
            deliv_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO internal_tasks (project_id, title, start_on, due_on)
                VALUES (%s, 'E2E Dependent Task', '2026-12-14', '2026-12-15')
                RETURNING id
                """,
                (proj["id"],),
            )
            task_id = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days) VALUES ('deliverable', %s, 'internal_task', %s, 0)",
                (deliv_id, task_id),
            )

    # 1. PM logs in -> /production -> keyboard drag (Space -> ArrowRight -> Space)
    login_e2e(e2e_page, *PM)
    e2e_page.goto(f"{base}/production", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    card = e2e_page.locator(f'.sz-kanban-card[data-deliv-id="{deliv_id}"]')
    card.focus()
    e2e_page.keyboard.press("Space")
    assert "Picked up" in (e2e_page.locator("#kanban-live-status").text_content() or "")
    e2e_page.keyboard.press("ArrowRight")
    assert "rough_cut" in (e2e_page.locator("#kanban-live-status").text_content() or "")

    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: f"/production/api/deliverables/{deliv_id}/transition" in r.url and r.request.method == "POST"):
            e2e_page.keyboard.press("Space")

    with app.app_context():
        from app.db import query_one

        moved = query_one("SELECT stage FROM deliverables WHERE id = %s", (deliv_id,))
        assert moved["stage"] == "rough_cut"

    # 2. Switch to Gantt tab -> trigger reschedule preview -> confirm cascade modal -> apply
    e2e_page.click('.sz-tab[data-tab="gantt"]')
    e2e_page.wait_for_selector("#gantt-container svg", timeout=10000)

    def _on_dialog(dialog):
        dialog.accept("2026-12-17")

    e2e_page.once("dialog", _on_dialog)
    with e2e_page.expect_response(lambda r: "/work/api/dependencies/preview-cascade" in r.url and r.request.method == "POST"):
        e2e_page.locator(f'#gantt-container svg rect[data-kind="deliverable"][data-id="{deliv_id}"]').dblclick(force=True)

    e2e_page.wait_for_selector("#cascade-modal.open", timeout=10000)
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/work/api/dependencies/apply-cascade" in r.url and r.request.method == "POST"):
            e2e_page.click("#cascade-apply-btn")

    with app.app_context():
        from app.db import query_one

        shifted_task = query_one("SELECT start_on FROM internal_tasks WHERE id = %s", (task_id,))
        assert shifted_task["start_on"].isoformat() >= "2026-12-19"
        assert shifted_task["start_on"].weekday() != 4

    # 3. Editor logs in -> Command palette -> ">Timer" -> /time -> Start & Stop Timer
    e2e_page.context.clear_cookies()
    login_e2e(e2e_page, *EDITOR)
    e2e_page.click("#sz-cmd-open")
    e2e_page.fill("#sz-cmd-input", ">Timer")
    e2e_page.wait_for_selector('#sz-cmd-results a[href="/time"]', timeout=10000)
    with e2e_page.expect_navigation(wait_until="networkidle"):
        e2e_page.click('#sz-cmd-results a[href="/time"]')
    assert_a11y_and_shell_clean(e2e_page)

    e2e_page.select_option("#timer-deliv-select", str(deliv_id))
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/work/api/timer/start" in r.url and r.request.method == "POST"):
            e2e_page.click("#start-timer-btn")

    e2e_page.wait_for_selector("#stop-timer-btn", timeout=10000)
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/work/api/timer/stop" in r.url and r.request.method == "POST"):
            e2e_page.click("#stop-timer-btn")

    # 4. Owner visits /overview, /inbox, /goals, /wiki, /automations cleanly
    e2e_page.context.clear_cookies()
    login_e2e(e2e_page, *OWNER)
    for route in ("/overview", "/inbox", "/goals", "/wiki", "/automations"):
        e2e_page.goto(f"{base}{route}", wait_until="networkidle")
        assert_a11y_and_shell_clean(e2e_page)
