"""Comprehensive pytest verification for Phases 0-4: Industry ERP, Markdown Wiki, Analytics, Webhooks & MCP."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db import db_cursor, query_one
from tests.conftest import login_as
from worker import run_sla_check


def test_markdown_wiki_renders_clean_and_sanitizes_xss(client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    payload = {
        "title": "Security XSS Probe",
        "slug": "xss-probe-sop",
        "category": "SOP",
        "lang": "en",
        "content_md": "## Section One\n\n<script>alert('xss')</script>\n<img src=x onerror=\"alert(1)\">\n\n```python\nprint('safe')\n```",
    }
    res = client.post("/wiki/api/pages", headers={"X-CSRF-Token": csrf}, json=payload)
    assert res.status_code == 201

    page = client.get("/wiki?page=xss-probe-sop")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    rendered_part = html.split('id="wiki-rendered-body"', 1)[1].split("</article>", 1)[0]
    assert "On This Page" in html
    assert "Section One" in rendered_part
    assert "sz-code-wrap" in rendered_part
    assert "<script" not in rendered_part
    assert "onerror=" not in rendered_part

    prev = client.post("/wiki/api/preview", headers={"X-CSRF-Token": csrf}, json={"content_md": "## Preview Heading\n- [x] Done"})
    assert prev.status_code == 200
    assert 'id="sop-preview-heading"' in prev.get_json()["html"]


def test_dashboard_launcher_uses_svg_icons_no_numeric_index(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "sz-icon-badge" in html
    assert 'data-sz-icon="' in html


def test_recreview_client_wait_sla_pause_and_resume(app, client):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        proj = query_one("SELECT id FROM projects LIMIT 1")
    d_res = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf},
        json={"project_id": proj["id"], "title": "SLA Pause Test Cut", "sla_hours": 48},
    )
    assert d_res.status_code == 201
    did = d_res.get_json()["deliverable"]["id"]
    with app.app_context():
        orig_due = query_one("SELECT due_at FROM deliverables WHERE id = %s", (did,))["due_at"]

    t1 = client.post(f"/production/api/deliverables/{did}/transition", headers={"X-CSRF-Token": csrf}, json={"to_stage": "client_review"})
    assert t1.status_code == 200
    with app.app_context():
        paused_row = query_one("SELECT sla_paused_at, stage FROM deliverables WHERE id = %s", (did,))
        assert paused_row["stage"] == "client_review"
        assert paused_row["sla_paused_at"] is not None

        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE deliverables SET sla_paused_at = (NOW() AT TIME ZONE 'UTC') - INTERVAL '2 hours' WHERE id = %s",
                (did,),
            )
        run_sla_check()
        after_worker = query_one("SELECT sla_status FROM deliverables WHERE id = %s", (did,))
        assert after_worker["sla_status"] == "on_track"

    t2 = client.post(f"/production/api/deliverables/{did}/transition", headers={"X-CSRF-Token": csrf}, json={"to_stage": "rough_cut"})
    assert t2.status_code == 200
    with app.app_context():
        resumed = query_one("SELECT sla_paused_at, sla_paused_seconds, due_at FROM deliverables WHERE id = %s", (did,))
        assert resumed["sla_paused_at"] is None
        assert int(resumed["sla_paused_seconds"]) >= 7000
        assert resumed["due_at"] > orig_due


def test_hardware_booking_conflict_prevention(app, client):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        hw = query_one("SELECT id FROM hardware_assets LIMIT 1")
        emp = query_one("SELECT id FROM employees WHERE status = 'active' LIMIT 1")
    t0 = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0)
    t1 = t0 + timedelta(hours=4)

    ok_res = client.post(
        "/assets/api/bookings",
        headers={"X-CSRF-Token": csrf},
        json={"asset_id": hw["id"], "employee_id": emp["id"], "start_at": t0.isoformat(), "end_at": t1.isoformat(), "notes": "Primary pass"},
    )
    assert ok_res.status_code == 201

    overlap_res = client.post(
        "/assets/api/bookings",
        headers={"X-CSRF-Token": csrf},
        json={"asset_id": hw["id"], "employee_id": emp["id"], "start_at": (t0 + timedelta(hours=1)).isoformat(), "end_at": (t1 + timedelta(hours=1)).isoformat()},
    )
    assert overlap_res.status_code == 409
    assert "conflict" in overlap_res.get_json()["error"].lower()


def test_timecode_review_comments_and_convert_to_revision(app, client):
    csrf = login_as(client, "pm@storyzenic.com", "PM!2026")
    with app.app_context():
        proj = query_one("SELECT id FROM projects LIMIT 1")
    d_res = client.post(
        "/production/api/deliverables",
        headers={"X-CSRF-Token": csrf},
        json={"project_id": proj["id"], "title": "Timecode Review Cut"},
    )
    assert d_res.status_code == 201
    did = d_res.get_json()["deliverable"]["id"]
    client.post(f"/production/api/deliverables/{did}/transition", headers={"X-CSRF-Token": csrf}, json={"to_stage": "client_review"})

    c_res = client.post(
        f"/production/api/deliverables/{did}/review-comments",
        headers={"X-CSRF-Token": csrf},
        json={"timecode": "01:45", "category": "color", "body": "Warm up skin tones in interview segment"},
    )
    assert c_res.status_code == 201
    comment = c_res.get_json()["comment"]
    assert comment["timecode_label"] == "01:45"

    conv = client.post(f"/production/api/deliverables/{did}/convert-comments-revision", headers={"X-CSRF-Token": csrf}, json={})
    assert conv.status_code == 200
    body = conv.get_json()
    assert body["converted_comments"] >= 1
    assert body["deliverable"]["stage"] == "revisions"
    assert body["deliverable"]["revision_count"] == 1


def test_analytics_bi_usd_range_and_csv_export(client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    page = client.get("/bi?range=30d&currency=USD")
    assert page.status_code == 200
    assert "USD" in page.get_data(as_text=True)

    summary = client.get("/bi/api/summary?range=all&currency=BDT")
    assert summary.status_code == 200
    data = summary.get_json()
    assert "client_profitability" in data
    assert "retainer_health" in data
    assert "editor_leaderboard" in data

    csv_res = client.get("/bi/export.csv?range=90d&currency=USD")
    assert csv_res.status_code == 200
    assert "CLIENT_PROFITABILITY" in csv_res.get_data(as_text=True)


def test_client_style_memory_webhooks_and_mcp_bridge(app, client):
    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        cl = query_one("SELECT id FROM clients LIMIT 1")
        deliv = query_one("SELECT id FROM deliverables ORDER BY id DESC LIMIT 1")
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")

    sm_res = client.post(
        f"/clients/api/{cl['id']}/style-memory",
        headers={"X-CSRF-Token": csrf},
        json={"category": "pacing", "rule_title": "B-Roll Rhythm", "content": "Cut every 3-4 seconds during narration."},
    )
    assert sm_res.status_code == 201

    wb_payload = {
        "event_id": "fio-evt-9001",
        "event_type": "comment_created",
        "deliverable_id": deliv["id"],
        "timecode": "02:10",
        "category": "vfx",
        "author_name": "Client Producer",
        "comment": "Animate stat card on beat.",
    }
    import hashlib
    import hmac
    import json as _json
    import os
    import time
    os.environ["FRAMEIO_WEBHOOK_SECRET"] = "test-review-secret"
    os.environ["SLACK_SIGNING_SECRET"] = "test-slack-secret"

    def _signed_review(payload):
        raw = _json.dumps(payload).encode()
        ts = str(int(time.time()))
        sig = hmac.new(b"test-review-secret", ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return client.post("/api/v1/webhooks/review", data=raw, content_type="application/json",
                           headers={"X-Review-Timestamp": ts, "X-Review-Signature": sig})

    w1 = _signed_review(wb_payload)
    assert w1.status_code == 201
    w2 = _signed_review(wb_payload)
    assert w2.status_code == 200
    assert w2.get_json().get("deduplicated") is True

    with app.app_context():
        from app.db import db_cursor
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO slack_user_links (user_id, slack_user_id) VALUES (%s, 'U_TEST_OWNER') ON CONFLICT (user_id) DO NOTHING", (owner["id"],))
    slack_raw = _json.dumps({"action": "sla_status", "slack_user_id": "U_TEST_OWNER"}).encode()
    s_ts = str(int(time.time()))
    s_sig = "v0=" + hmac.new(b"test-slack-secret", f"v0:{s_ts}:".encode() + slack_raw, hashlib.sha256).hexdigest()
    sl_res = client.post("/api/v1/webhooks/slack/actions", data=slack_raw, content_type="application/json",
                         headers={"X-Slack-Request-Timestamp": s_ts, "X-Slack-Signature": s_sig})
    assert sl_res.status_code == 200
    assert "at_risk_count" in sl_res.get_json()

    tok_res = client.post("/integrations/api/mcp-tokens", headers={"X-CSRF-Token": csrf}, json={"label": "Grok Studio Bot", "user_id": owner["id"], "current_password": "StoryZenic!2026", "allowed_tools": list(__import__("app.mcp_server", fromlist=["MCP_TOOLS"]).MCP_TOOLS)})
    assert tok_res.status_code == 201
    raw_tok = tok_res.get_json()["token"]
    headers = {"Authorization": f"Bearer {raw_tok}"}

    list_res = client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers)
    names = {t["name"] for t in list_res.get_json()["result"]["tools"]}
    for expected_tool in (
        "attach_deliverable_link",
        "get_client_style_memory",
        "append_client_style_memory",
        "get_editor_availability",
        "advance_deliverable_stage",
        "log_review_comment",
        "get_analytics_summary",
    ):
        assert expected_tool in names

    call_mem = client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_client_style_memory", "arguments": {"client_id": cl["id"]}}},
        headers=headers,
    )
    assert call_mem.status_code == 200
    assert len(call_mem.get_json()["result"]["content"][0]["json"]["rules"]) >= 1

    call_bi = client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_analytics_summary", "arguments": {"currency": "USD"}}},
        headers=headers,
    )
    assert call_bi.status_code == 200
    assert call_bi.get_json()["result"]["content"][0]["json"]["currency"] == "USD"

    call_ed = client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_editor_availability", "arguments": {}}},
        headers=headers,
    )
    assert call_ed.status_code == 200
    assert len(call_ed.get_json()["result"]["content"][0]["json"]["editors"]) >= 1

