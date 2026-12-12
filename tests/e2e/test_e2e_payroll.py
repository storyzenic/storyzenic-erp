"""Phase 3 E2E Test: Autodraft appears, CFO verifies, CEO approves (MFA/recent auth), Editor downloads English payslip."""
from __future__ import annotations

import psycopg

from app.payroll_engine import create_or_rebuild_draft_run
from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")


def test_e2e_payroll_autodraft_verify_approve_and_english_payslip(app, e2e_page, test_db_url, monkeypatch):
    monkeypatch.setenv("PAYROLL_ENGINE", "v2")
    month_key = "2033-03"  # finalized for good in the shared database, so no other test may use this month
    base = e2e_page._sz_base_url

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        ed_uid = conn.execute("SELECT id FROM users WHERE email = %s", (EDITOR[0],)).fetchone()[0]
        ed_emp = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        conn.execute("UPDATE employees SET preferred_language = 'bn' WHERE id = %s", (ed_emp,))

    try:
        with app.app_context():
            from app.db import db_cursor

            with db_cursor(commit=True) as cur:
                run, _, _ = create_or_rebuild_draft_run(cur, month_key, origin="autodraft", actor_id=None)
                run_id = run["id"]

        # 1. CFO logs in -> /payroll -> Monthly Payroll Runs shows draft -> Verify
        login_e2e(e2e_page, *ACCOUNTS)
        e2e_page.goto(f"{base}/payroll", wait_until="networkidle")
        assert_a11y_and_shell_clean(e2e_page)
        e2e_page.click('.sz-tab[data-tab="runs"]')
        e2e_page.wait_for_selector("#active-draft-card", timeout=10000)

        with e2e_page.expect_navigation(wait_until="networkidle"):
            with e2e_page.expect_response(lambda r: f"/payroll/api/runs/{run_id}/verify" in r.url and r.request.method == "POST"):
                e2e_page.click(f'button[data-action="verify-run"][data-id="{run_id}"]')

        # 2. CEO (Owner) logs in -> finalizes run
        e2e_page.context.clear_cookies()
        login_e2e(e2e_page, *OWNER)
        e2e_page.goto(f"{base}/payroll", wait_until="networkidle")
        e2e_page.click('.sz-tab[data-tab="runs"]')
        with e2e_page.expect_navigation(wait_until="networkidle"):
            with e2e_page.expect_response(lambda r: f"/payroll/api/runs/{run_id}/approve" in r.url and r.request.method == "POST"):
                e2e_page.click(f'button[data-action="approve-run"][data-id="{run_id}"]')

        # 3. Editor logs in -> opens /payroll -> Payslip Archive -> verifies English PDF link returns 200 application/pdf + no-store
        e2e_page.context.clear_cookies()
        login_e2e(e2e_page, *EDITOR)
        e2e_page.goto(f"{base}/payroll", wait_until="networkidle")
        assert_a11y_and_shell_clean(e2e_page)
        e2e_page.click('.sz-tab[data-tab="payslips"]')

        with psycopg.connect(test_db_url) as conn:
            ps_id, doc_lang = conn.execute(
                "SELECT id, document_language FROM payslips WHERE payroll_run_id = %s AND employee_id = %s",
                (run_id, ed_emp),
            ).fetchone()
        assert doc_lang == "en"
        pdf_resp = e2e_page.request.get(f"{base}/payroll/payslips/{ps_id}.pdf")
        assert pdf_resp.status == 200
        assert "application/pdf" in pdf_resp.headers.get("content-type", "")
        assert pdf_resp.headers.get("cache-control") == "no-store"
        assert pdf_resp.body().startswith(b"%PDF")
    finally:
        with psycopg.connect(test_db_url, autocommit=True) as conn:
            conn.execute("UPDATE employees SET preferred_language = 'en' WHERE id = %s", (ed_emp,))
