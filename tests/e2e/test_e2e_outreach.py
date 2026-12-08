"""Phase 5 E2E Test: AI Command Center -> approve draft into Outreach review -> approve to queued + Unibox a11y."""
from __future__ import annotations

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_e2e_ai_draft_approval_to_outreach_queue_and_unibox(app, e2e_page):
    base = e2e_page._sz_base_url

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO leads (lead_name, brand_name, contact_email, stage)
                VALUES ('E2E AI Creator', 'E2E Channel', 'creator@e2echannel.example', 'discovery')
                RETURNING id
                """
            )
            lead_id = int(cur.fetchone()["id"])

    login_e2e(e2e_page, *OWNER)

    # 1. Queue deterministic AI draft job from /ai UI
    e2e_page.goto(f"{base}/ai", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    e2e_page.select_option('#queue-ai-form select[name="job_type"]', "outreach_draft")
    e2e_page.select_option('#queue-ai-form select[name="entity_id"]', str(lead_id))
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: "/ai/api/jobs" in r.url and r.request.method == "POST"):
            e2e_page.click('#queue-ai-form button[type="submit"]')

    with app.app_context():
        from app.db import query_one

        job = query_one("SELECT id FROM ai_jobs WHERE entity_kind = 'lead' AND entity_id = %s ORDER BY id DESC LIMIT 1", (lead_id,))
        assert job is not None
        job_id = int(job["id"])

    # 2. Open the queued job, check a11y, approve -> redirects to /outreach (draft in pending_review)
    e2e_page.goto(f"{base}/ai?job_id={job_id}", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: f"/ai/api/jobs/{job_id}/approve" in r.url and r.request.method == "POST"):
            e2e_page.click("#ai-approve-btn")

    assert "/outreach" in e2e_page.url
    assert_a11y_and_shell_clean(e2e_page)

    with app.app_context():
        from app.db import query_one

        draft = query_one("SELECT id, status FROM outreach_drafts WHERE ai_job_id = %s", (job_id,))
        assert draft is not None and draft["status"] == "pending_review"
        draft_id = int(draft["id"])

    # 3. Approve in Outreach review queue -> status becomes queued
    with e2e_page.expect_navigation(wait_until="networkidle"):
        with e2e_page.expect_response(lambda r: f"/outreach/api/drafts/{draft_id}/approve" in r.url and r.request.method == "POST"):
            e2e_page.click(f'.draft-approve-btn[data-id="{draft_id}"]')

    row_status = (e2e_page.locator(f'.sz-draft-row[data-draft-id="{draft_id}"] [data-draft-status]').text_content() or "").strip()
    assert row_status == "queued"

    # 4. Visit Unibox cleanly
    e2e_page.goto(f"{base}/outreach/inbox", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)
