"""Phase 5 E2E Test: CRM Organizations (dedupe prompt + Attio detail), People, and Sales Pipeline required-field move."""
from __future__ import annotations

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_e2e_crm_org_dedupe_attio_detail_and_pipeline_move(app, e2e_page):
    base = e2e_page._sz_base_url

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO leads (lead_name, brand_name, contact_email, stage, estimated_budget, currency)
                VALUES ('E2E Deal Card', 'E2E Studio', 'deal@e2estudio.example', 'new', 0, 'USD')
                RETURNING id
                """
            )
            lead_id = int(cur.fetchone()["id"])
        qorg = query_one("SELECT id FROM organizations WHERE primary_domain = 'quantalpha.example' LIMIT 1")
        org_id = int(qorg["id"])

    login_e2e(e2e_page, *OWNER)

    # 1. Organizations list + dedupe prompt + ?force=1 -> Attio 3-column detail page
    e2e_page.goto(f"{base}/crm/organizations", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    e2e_page.click("#open-new-org-btn")
    e2e_page.fill("#org-name-in", "Quant Alpha Duplicate E2E")
    e2e_page.fill("#org-domain-in", "quantalpha.example")
    with e2e_page.expect_response(lambda r: "/crm/api/organizations" in r.url and r.request.method == "POST"):
        e2e_page.click('#new-org-form button[type="submit"]')

    e2e_page.wait_for_selector("#org-dedupe-box:not([hidden])", timeout=10000)
    e2e_page._sz_console_errors[:] = [m for m in e2e_page._sz_console_errors if "409" not in m]
    e2e_page.fill("#org-force-reason", "Separate creator studio division")
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/crm/api/organizations?force=1" in r.url and r.request.method == "POST"):
            e2e_page.click("#org-force-submit")
    assert_a11y_and_shell_clean(e2e_page)

    # 2. People list & detail
    e2e_page.goto(f"{base}/crm/people", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    # 3. Pipeline Kanban -> try move to 'proposal' without budget -> inline error -> supply fields -> succeeds
    e2e_page.goto(f"{base}/crm/pipeline", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    e2e_page.click(f'.move-deal-btn[data-id="{lead_id}"]')
    e2e_page.select_option("#move-stage-sel", "proposal")
    with e2e_page.expect_response(lambda r: f"/crm/api/leads/{lead_id}/move" in r.url and r.request.method == "POST"):
        e2e_page.click('#move-deal-form button[type="submit"]')
    e2e_page.wait_for_function(
        "() => (document.getElementById('move-deal-error').textContent || '').toLowerCase().includes('requires')",
        timeout=10000,
    )
    e2e_page._sz_console_errors[:] = [m for m in e2e_page._sz_console_errors if "422" not in m]

    e2e_page.select_option("#move-org-sel", str(org_id))
    e2e_page.fill("#move-budget-in", "4200")
    e2e_page.fill("#move-next-in", "Send proposal deck")
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: f"/crm/api/leads/{lead_id}/move" in r.url and r.request.method == "POST"):
            e2e_page.click('#move-deal-form button[type="submit"]')

    with app.app_context():
        from app.db import query_one

        moved = query_one("SELECT stage, organization_id FROM leads WHERE id = %s", (lead_id,))
        assert moved["stage"] == "proposal"
        assert moved["organization_id"] == org_id
