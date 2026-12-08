"""Phase 5 Exit Test: CRM dedupe by domain, YouTube channel ID & URL normalization, force-create, and merge."""
from __future__ import annotations

from app.crm_service import extract_youtube_channel_id, normalize_channel_url, normalize_domain
from tests.conftest import login_as


def test_normalization_and_organization_dedupe_merge(app, client):
    assert normalize_domain("HTTPS://WWW.Northline.Studio/videos") == "northline.studio"
    assert extract_youtube_channel_id("https://www.youtube.com/channel/UC1234567890abcdefghij12") == "UC1234567890abcdefghij12"
    assert normalize_channel_url("http://www.youtube.com/@NorthlineMedia/") == "https://youtube.com/@northlinemedia"

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    r1 = client.post(
        "/crm/api/organizations",
        json={
            "name": "Northline Studio",
            "primary_domain": "WWW.Northline.Studio",
            "youtube_channel_id": "UC1234567890abcdefghij12",
            "channel_url": "https://www.youtube.com/@NorthlineMedia/",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r1.status_code == 201, r1.get_json()
    org1 = r1.get_json()["organization"]

    # 1. Domain collision returns 409 with dedupe_candidates
    r_dom = client.post(
        "/crm/api/organizations",
        json={"name": "Northline Duplicate Domain", "primary_domain": "northline.studio"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_dom.status_code == 409
    assert any(m["match_key"] == "domain" and m["id"] == org1["id"] for m in r_dom.get_json()["dedupe_candidates"])

    # 2. YouTube channel ID collision returns 409
    r_yt = client.post(
        "/crm/api/organizations",
        json={"name": "Northline Dup YT", "youtube_channel_id": "UC1234567890abcdefghij12"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_yt.status_code == 409
    assert any(m["match_key"] == "youtube_channel_id" for m in r_yt.get_json()["dedupe_candidates"])

    # 3. Normalized channel URL collision (http://www vs https://, trailing slash, case) returns 409
    r_url = client.post(
        "/crm/api/organizations",
        json={"name": "Northline Dup URL", "channel_url": "http://youtube.com/@northlinemedia"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_url.status_code == 409
    assert any(m["match_key"] == "channel_url" for m in r_url.get_json()["dedupe_candidates"])

    # 4. ?force=1 requires a reason
    r_no_reason = client.post(
        "/crm/api/organizations?force=1",
        json={"name": "Northline Force No Reason", "channel_url": "http://youtube.com/@northlinemedia"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_no_reason.status_code == 400

    # 5. ?force=1 with reason succeeds, logs crm_dedupe_candidates, and merges cleanly
    r_force = client.post(
        "/crm/api/organizations?force=1",
        json={"name": "Northline Subteam", "channel_url": "http://youtube.com/@northlinemedia", "reason": "Confirmed separate channel unit"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_force.status_code == 201, r_force.get_json()
    org2 = r_force.get_json()["organization"]

    r_merge = client.post(
        f"/crm/api/organizations/{org2['id']}/merge",
        json={"target_id": org1["id"], "reason": "Consolidating duplicate creator org"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_merge.status_code == 200, r_merge.get_json()

    with app.app_context():
        from app.db import query_one

        src = query_one("SELECT merged_into_id FROM organizations WHERE id = %s", (org2["id"],))
        assert src["merged_into_id"] == org1["id"]
        cand = query_one(
            "SELECT status FROM crm_dedupe_candidates WHERE entity_kind = 'organization' AND left_id = %s AND right_id = %s",
            (org1["id"], org2["id"]),
        )
        assert cand and cand["status"] == "merged"
