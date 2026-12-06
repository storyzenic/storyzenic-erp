"""Comprehensive tests for Live ZKTeco K40 integration, Calendar External Sync (Google/ClickUp/Outlook/ICS), and CRM Email Marketing & Client Journey."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.calendar_sync import parse_ics_events
from app.db import db_cursor, query_one
from tests.conftest import login_as


class _FakeZKConn:
    def __init__(self):
        self.users = 6
        self.fingers = 12
        self.records = 2

    def disable_device(self):
        pass

    def enable_device(self):
        pass

    def disconnect(self):
        pass

    def read_sizes(self):
        return True

    def get_time(self):
        return datetime(2026, 12, 5, 10, 5, 0)

    def get_device_name(self):
        return "ZKTeco K40 Pro"

    def get_serialnumber(self):
        return "CKPG221160099"

    def get_firmware_version(self):
        return "Ver 6.60 Aug 2024"

    def get_users(self):
        return [
            SimpleNamespace(user_id="101", name="Rafiqul Islam", uid=1),
            SimpleNamespace(user_id="299", name="Tariq Ahmed", uid=2),
        ]

    def get_attendance(self):
        return [
            SimpleNamespace(user_id="101", timestamp=datetime(2026, 12, 5, 10, 2, 0), status=1),
            SimpleNamespace(user_id="101", timestamp=datetime(2026, 12, 5, 19, 10, 0), status=1),
        ]


def test_live_zkteco_device_register_probe_sync_and_rbac(app, client):
    # Editor cannot register or live-sync devices
    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.post("/attendance/api/devices", headers={"X-CSRF-Token": csrf_ed}, json={"name": "Rogue", "ip_address": "10.0.0.1"}).status_code == 403

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_reg = client.post(
        "/attendance/api/devices",
        headers={"X-CSRF-Token": csrf_own},
        json={
            "name": "K40 Studio Live HQ",
            "ip_address": "192.168.0.70",
            "port": 4370,
            "comm_key": 0,
            "transport": "tcp",
            "pulse_bridge_url": "http://127.0.0.1:8080",
        },
    )
    assert r_reg.status_code == 201
    dev_id = r_reg.get_json()["device"]["id"]
    assert r_reg.get_json()["device_token"].startswith("szk40_")

    fake_zk = MagicMock()
    fake_zk.return_value.connect.return_value = _FakeZKConn()
    with patch("sync_agent.zk_pull.ZK", fake_zk):
        r_probe = client.post(f"/attendance/api/devices/{dev_id}/test", headers={"X-CSRF-Token": csrf_own}, json={})
        assert r_probe.status_code == 200
        assert r_probe.get_json()["probe"]["serial_number"] == "CKPG221160099"

        r_sync = client.post(f"/attendance/api/devices/{dev_id}/live-sync", headers={"X-CSRF-Token": csrf_own}, json={})
        assert r_sync.status_code == 200
        assert r_sync.get_json()["inserted"] == 2
        assert r_sync.get_json()["serial_number"] == "CKPG221160099"

    assert client.get("/attendance").status_code == 200


def test_calendar_external_sync_google_clickup_outlook_and_ics(app, client):
    sample_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:ext-ics-991\r\n"
        "SUMMARY:Client Retainer Review Call\r\n"
        "DTSTART:20261210T100000Z\r\n"
        "DTEND:20261210T110000Z\r\n"
        "LOCATION:Google Meet\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    parsed = parse_ics_events(sample_ics)
    assert len(parsed) == 1 and parsed[0]["title"] == "Client Retainer Review Call"

    csrf_own = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")

    # Add external ICS feed & sync via explicit ICS payload
    r_feed = client.post(
        "/calendar/api/feeds",
        headers={"X-CSRF-Token": csrf_own},
        json={"name": "Google Cal Feed", "provider": "google_calendar", "feed_url": "https://calendar.google.com/calendar/ical/demo/basic.ics"},
    )
    assert r_feed.status_code == 201
    fid = r_feed.get_json()["feed"]["id"]
    r_fsync = client.post(f"/calendar/api/feeds/{fid}/sync", headers={"X-CSRF-Token": csrf_own}, json={"ics_content": sample_ics})
    assert r_fsync.status_code == 200 and r_fsync.get_json()["synced"] == 1

    # Enable google_calendar, clickup, outlook_365 in sandbox mode & trigger sync
    for prov in ("google_calendar", "clickup", "outlook_365"):
        client.post(
            f"/integrations/api/connections/{prov}",
            headers={"X-CSRF-Token": csrf_own},
            json={"is_enabled": True, "sandbox_mode": True, "config_json": {"workspace_id": "ws1", "list_id": "list1"}},
        )
        r_ps = client.post(f"/calendar/api/sync/{prov}", headers={"X-CSRF-Token": csrf_own}, json={})
        assert r_ps.status_code == 200 and r_ps.get_json()["synced"] >= 1

    # Create a local Studio Event and push two-way to Google Calendar & ClickUp
    r_ev = client.post(
        "/calendar/api/events",
        headers={"X-CSRF-Token": csrf_own},
        json={"title": "Sync Launch Shoot", "category": "client_shoot", "start_at": "2026-12-11T10:00:00Z", "end_at": "2026-12-11T12:00:00Z"},
    )
    assert r_ev.status_code == 201
    ev_id = r_ev.get_json()["event"]["id"]

    r_pg = client.post(f"/calendar/api/events/{ev_id}/push/google_calendar", headers={"X-CSRF-Token": csrf_own}, json={})
    r_pc = client.post(f"/calendar/api/events/{ev_id}/push/clickup", headers={"X-CSRF-Token": csrf_own}, json={})
    assert r_pg.status_code == 200 and "google_calendar_id" in r_pg.get_json()["external_refs"]
    assert r_pc.status_code == 200 and "clickup_task_id" in r_pc.get_json()["external_refs"]

    # Unified events API returns external layer
    r_all = client.get("/calendar/api/events?start=2026-12-01T00:00:00Z&end=2026-12-30T00:00:00Z&layers=external")
    assert r_all.status_code == 200
    assert any(e["title"] == "Client Retainer Review Call" for e in r_all.get_json()["events"])
    assert client.get("/calendar").status_code == 200


def test_crm_email_marketing_sequences_scoring_and_end_to_end_journey(app, client):
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")

    # 1. Create Drip Sequence
    r_seq = client.post(
        "/crm/api/sequences",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "name": "Creator Nurture Test Seq",
            "trigger_type": "manual",
            "email_provider": "resend",
            "steps": [
                {"delay_days": 0, "subject": "Hello {{lead_name}}", "body_text": "Intro for {{brand_name}}"},
                {"delay_days": 2, "subject": "Follow-up {{brand_name}}", "body_text": "Step 2 body"},
            ],
        },
    )
    assert r_seq.status_code == 201
    seq_id = r_seq.get_json()["sequence"]["id"]
    assert r_seq.get_json()["sequence"]["is_active"] is False
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    assert client.post(f"/crm/api/sequences/{seq_id}/activate", headers={"X-CSRF-Token": csrf_owner}, json={}).status_code == 200
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")

    # 2. Bulk CSV Import with automatic scoring + sequence enrollment
    csv_data = (
        "lead_name,brand_name,contact_email,source,estimated_budget,creator_channel_url\n"
        "Elena Vance,Vance Media,elena@vance.example,YouTube Audit,3500,https://youtube.com/@vancemedia\n"
        "Noah Reed,Reed Clips,noah@reed.example,Cold Email,1200,\n"
    )
    r_imp = client.post(
        "/crm/api/leads/import",
        headers={"X-CSRF-Token": csrf_bd},
        json={"csv_text": csv_data, "sequence_id": seq_id},
    )
    assert r_imp.status_code == 201
    lead_ids = r_imp.get_json()["lead_ids"]
    assert len(lead_ids) == 2
    elena_id, noah_id = lead_ids[0], lead_ids[1]

    # Process sequence Step 1
    r_proc = client.post("/crm/api/sequences/process", headers={"X-CSRF-Token": csrf_bd}, json={})
    assert r_proc.status_code == 200 and r_proc.get_json()["sent_steps"] >= 2

    # Verify GET /journey works cleanly on an unconverted lead (converted_client_id IS NULL)
    r_jr_pre = client.get(f"/crm/api/leads/{noah_id}/journey")
    assert r_jr_pre.status_code == 200 and r_jr_pre.get_json()["ok"] is True

    # 3. Create & Dispatch Email Marketing Campaign
    r_camp = client.post(
        "/crm/api/campaigns",
        headers={"X-CSRF-Token": csrf_bd},
        json={
            "name": "Creator Hook Breakdown",
            "subject": "Hook audit for {{brand_name}}",
            "body_text": "Hi {{lead_name}}, check our hook deck for {{brand_name}}.",
            "target_segment": "all_leads",
            "email_provider": "resend",
        },
    )
    assert r_camp.status_code == 201
    camp_id = r_camp.get_json()["campaign"]["id"]
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_send = client.post(f"/crm/api/campaigns/{camp_id}/send", headers={"X-CSRF-Token": csrf_owner}, json={})
    assert r_send.status_code == 200 and r_send.get_json()["sent"] >= 2
    csrf_bd = login_as(client, "bd@storyzenic.com", "BD!2026")

    # 4. Track Open + Click -> boosts lead score; Unsubscribe -> sets opt-out on Noah
    with app.app_context():
        elena_deliv = query_one("SELECT tracking_token FROM email_deliveries WHERE campaign_id = %s AND lead_id = %s", (camp_id, elena_id))
        noah_deliv = query_one("SELECT tracking_token FROM email_deliveries WHERE campaign_id = %s AND lead_id = %s", (camp_id, noah_id))
        before_score = query_one("SELECT lead_score FROM leads WHERE id = %s", (elena_id,))["lead_score"]

    assert client.get(f"/crm/email/track/open/{elena_deliv['tracking_token']}").status_code == 200
    assert client.get(f"/crm/email/track/click/{elena_deliv['tracking_token']}").status_code == 200
    with app.app_context():
        after_score = query_one("SELECT lead_score FROM leads WHERE id = %s", (elena_id,))["lead_score"]
        assert after_score > before_score

    # Unsubscribe Noah & ensure Noah is excluded from future campaign sends
    assert client.get(f"/crm/email/unsubscribe/{noah_deliv['tracking_token']}").status_code == 200  # confirm page only (D-41)
    with app.app_context():
        assert query_one("SELECT email_opt_out FROM leads WHERE id = %s", (noah_id,))["email_opt_out"] is False
    assert client.post(f"/api/v1/webhooks/email/unsubscribe/{noah_deliv['tracking_token']}").status_code == 200
    with app.app_context():
        assert query_one("SELECT email_opt_out FROM leads WHERE id = %s", (noah_id,))["email_opt_out"] is True

    # 5. Log Discovery Call touchpoint + Proposal -> 1-Click Convert -> Onboarding Checklists generated
    r_tp = client.post(
        f"/crm/api/leads/{elena_id}/touchpoints",
        headers={"X-CSRF-Token": csrf_bd},
        json={"touch_type": "discovery_call", "title": "Discovery Call Completed", "detail": "Agreed 4x monthly edits"},
    )
    assert r_tp.status_code == 201

    r_prop = client.post(
        "/crm/api/proposals",
        headers={"X-CSRF-Token": csrf_bd},
        json={"lead_id": elena_id, "title": "Vance Media Monthly Retainer", "total_amount": 3500, "currency": "USD", "deposit_percent": 50},
    )
    assert r_prop.status_code == 201
    prop_id = r_prop.get_json()["proposal"]["id"]

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE proposals SET status = 'accepted' WHERE id = %s", (prop_id,))
    r_conv = client.post(f"/crm/api/proposals/{prop_id}/convert", headers={"X-CSRF-Token": csrf_bd}, json={})
    assert r_conv.status_code == 201
    assert r_conv.get_json()["client_id"]

    # Check end-to-end Journey API contains email + discovery + conversion + 5 onboarding steps
    r_jr = client.get(f"/crm/api/leads/{elena_id}/journey")
    assert r_jr.status_code == 200
    jr = r_jr.get_json()
    assert jr["lead"]["lead_score"] >= 85
    assert len(jr["onboarding"]) == 5
    ttypes = {t["touch_type"] for t in jr["touchpoints"]}
    assert {"lead_created", "email_sent", "email_opened", "discovery_call", "converted_client", "onboarding_started"}.issubset(ttypes)

    # Toggle onboarding checklist step
    step_id = jr["onboarding"][0]["id"]
    r_tog = client.post(f"/crm/api/onboarding/{step_id}/toggle", headers={"X-CSRF-Token": csrf_bd}, json={})
    assert r_tog.status_code == 200 and r_tog.get_json()["step"]["is_done"] is True

    assert client.get("/crm").status_code == 200
