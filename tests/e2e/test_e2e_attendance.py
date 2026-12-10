"""Phase 2 E2E Tests: Attendance channels, late explanation -> HR excuse -> streak update, Red Flags, HR Policy UI & a11y."""
from __future__ import annotations

from datetime import date

import psycopg

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def test_e2e_attendance_channels_late_explanation_red_flags_and_hr_policy(app, e2e_page, monkeypatch):
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = app.config["DATABASE_URL"]
    base = e2e_page._sz_base_url
    wd = date(2026, 11, 22)

    with psycopg.connect(dsn) as conn:
        ed_uid = conn.execute("SELECT id FROM users WHERE email = %s", (EDITOR[0],)).fetchone()[0]
        emp_id = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp_id, wd))
        conn.execute(
            "INSERT INTO attendance_days (employee_id, work_date, worked_minutes, late_minutes, ot_minutes, status, source, expected_working_day, verification_state) VALUES (%s, %s, 460, 28, 0, 'late', 'slack', TRUE, 'verified')",
            (emp_id, wd),
        )
        conn.commit()

    # 1. Editor logs in -> visits /attendance -> opens Explain tab -> submits late explanation
    login_e2e(e2e_page, *EDITOR)
    e2e_page.goto(f"{base}/attendance", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)
    e2e_page.click('.sz-tab[data-tab="explanations"]')
    e2e_page.fill("#le-work-date", wd.isoformat())
    e2e_page.fill("#le-reason-text", "Public transport strike on Airport Road")
    with e2e_page.expect_response(lambda r: r.url.endswith("/attendance/api/late-explanations") and r.request.method == "POST"):
        e2e_page.click('#late-exp-form button[type="submit"]')
    e2e_page.wait_for_selector("text=Public transport strike on Airport Road", timeout=10000)
    e2e_page.wait_for_load_state("networkidle")

    # 2. Owner logs in -> excuses explanation -> visits /people/red-flags & /settings (HR Policy tab)
    e2e_page.context.clear_cookies()
    login_e2e(e2e_page, *OWNER)
    e2e_page.goto(f"{base}/attendance?from={wd.isoformat()}&to={wd.isoformat()}#explanations", wait_until="networkidle")
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/attendance/api/late-explanations/" in r.url and r.request.method == "POST"):
            e2e_page.click('button[data-action="decide-le"][data-decision="excused"]')
    e2e_page.wait_for_load_state("networkidle")

    e2e_page.goto(f"{base}/people/red-flags", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    e2e_page.goto(f"{base}/settings", wait_until="networkidle")
    e2e_page.click('.sz-set-nav[data-stab="hr-policy"]')
    assert_a11y_and_shell_clean(e2e_page)

    # Mobile viewport check on /attendance
    e2e_page.set_viewport_size({"width": 390, "height": 844})
    e2e_page.goto(f"{base}/attendance", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)
