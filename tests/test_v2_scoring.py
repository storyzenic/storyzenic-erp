"""Phase 5 Exit Test: Deterministic lead scoring breakdown, snapshot idempotency & pipeline move guards."""
from __future__ import annotations

from app.crm_service import score_lead
from tests.conftest import login_as


def test_lead_scoring_reproducible_and_pipeline_won_guard(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO organizations (name, primary_domain, subscriber_count, niche)
                VALUES ('Scoring Creator LLC', 'scoringcreator.example', 550000, 'Documentary')
                RETURNING id
                """
            )
            org_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO crm_people (full_name, email, email_unverified)
                VALUES ('Creator Host', 'host@scoringcreator.example', FALSE)
                RETURNING id
                """
            )
            person_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO leads (lead_name, brand_name, contact_email, estimated_budget, currency, stage, organization_id, primary_person_id, next_action)
                VALUES ('Scoring Lead', 'Scoring Creator LLC', 'host@scoringcreator.example', 3500.00, 'USD', 'discovery', %s, %s, 'Send deck')
                RETURNING id
                """,
                (org_id, person_id),
            )
            lead_id = int(cur.fetchone()["id"])

    r1 = client.get(f"/crm/api/leads/{lead_id}/score")
    assert r1.status_code == 200, r1.get_json()
    d1 = r1.get_json()
    assert d1["score"] == sum(item["points"] for item in d1["breakdown"])
    assert d1["score"] >= 70

    # Calling score_lead again with unchanged inputs writes NO second snapshot row
    with app.app_context():
        res2 = score_lead(lead_id)
        assert res2["score"] == d1["score"]
        assert res2["changed"] is False
        cnt = query_one("SELECT COUNT(*) AS c FROM lead_score_snapshots WHERE lead_id = %s", (lead_id,))
        assert int(cnt["c"]) == 1

    # Pipeline move to 'won' without signed esign or paid deposit invoice must be refused (422)
    r_won = client.post(
        f"/crm/api/leads/{lead_id}/move",
        json={"stage": "won"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_won.status_code == 422
    assert "signed e-sign" in r_won.get_json()["error"].lower()

    # Valid move to 'proposal' works and logs lead_stage_history
    r_prop = client.post(
        f"/crm/api/leads/{lead_id}/move",
        json={"stage": "proposal", "next_action": "Review pricing"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_prop.status_code == 200, r_prop.get_json()
    assert r_prop.get_json()["lead"]["stage"] == "proposal"
