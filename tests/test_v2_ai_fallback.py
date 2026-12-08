"""Phase 5 Exit Test: AI Command Center deterministic fallback without keys & monthly budget cap enforcement."""
from __future__ import annotations

from app.ai_center import process_one_ai_job
from tests.conftest import login_as


def test_ai_fallback_done_without_key_and_budget_cap_blocks_new_jobs(app, client, monkeypatch):
    monkeypatch.delenv("CLAUDE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    monkeypatch.setenv("AI_GATEWAY_ENABLED", "0")

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        from app.db import db_cursor, query_one

        lid = int(query_one("SELECT id FROM leads ORDER BY id LIMIT 1")["id"])

    # 1. With no provider key configured, queued job completes as fallback_done with template output and $0 cost
    r_job = client.post(
        "/ai/api/jobs",
        json={"job_type": "outreach_draft", "entity_kind": "lead", "entity_id": lid},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_job.status_code == 201, r_job.get_json()
    jid = int(r_job.get_json()["job"]["id"])

    with app.app_context():
        done = process_one_ai_job(jid)
        assert done["status"] == "fallback_done"
        assert done["provider"] == "template"
        assert int(done["cost_usd_micros"]) == 0
        assert "subject" in done["output_json"] and "body_text" in done["output_json"]

        # 2. Saturate monthly budget ($25 default = 25_000_000 micros) -> new job requests fail closed (402)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO ai_jobs (job_type, entity_kind, entity_id, status, prompt_template_key, input_sha256, cost_usd_micros, reviewed_by, reviewed_at)
                VALUES ('channel_audit', 'lead', %s, 'approved', 'channel_audit', %s, 25000000, 1, NOW())
                """,
                (lid, "f" * 64),
            )

    r_over = client.post(
        "/ai/api/jobs",
        json={"job_type": "lead_enrichment", "entity_kind": "lead", "entity_id": lid},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_over.status_code == 402
    assert "budget" in r_over.get_json()["error"].lower()

    # Clean up synthetic cost row so subsequent tests still have budget
    with app.app_context():
        from app.db import db_cursor

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE ai_jobs SET cost_usd_micros = 0 WHERE input_sha256 = %s", ("f" * 64,))
