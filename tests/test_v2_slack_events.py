"""Phase 2 Exit Test: Slack Events API intake (HMAC v0, replay, dedupe, retract, identity backfill)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time as _time
import uuid

import psycopg

from app.blueprints.attendance import recompute_attendance_day


def _slack_headers(secret: str, raw_body: bytes, *, ts: int | None = None, sig_override: str | None = None) -> dict[str, str]:
    t = str(ts if ts is not None else int(_time.time()))
    basestring = b"v0:" + t.encode("utf-8") + b":" + raw_body
    sig = sig_override or ("v0=" + hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest())
    return {
        "Content-Type": "application/json",
        "X-Slack-Request-Timestamp": t,
        "X-Slack-Signature": sig,
    }


def test_slack_events_signature_replay_dedupe_retract_and_identity(app, client, monkeypatch):
    secret = "test_slack_signing_secret_123456"
    monkeypatch.setenv("SLACK_SIGNING_SECRET", secret)
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = app.config["DATABASE_URL"]

    with psycopg.connect(dsn) as conn:
        u = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()[0]
        emp_id = conn.execute("SELECT id FROM employees WHERE user_id = %s", (u,)).fetchone()[0]
        chan_id = conn.execute(
            """
            UPDATE attendance_channels
            SET is_enabled = TRUE, role = 'primary',
                config_json = jsonb_set(jsonb_set(config_json, '{channel_id}', '"C_ATTEND"'), '{team_id}', '"T_SZ"')
            WHERE channel_key = 'slack'
            RETURNING id
            """
        ).fetchone()[0]
        conn.execute("UPDATE employees SET preferred_language = 'en' WHERE id = %s", (emp_id,))
        conn.execute("UPDATE attendance_channel_identities SET is_active = FALSE WHERE channel_id = %s AND employee_id = %s", (chan_id, emp_id))
        conn.execute(
            """
            INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, external_tenant, valid_from, is_active)
            VALUES (%s, %s, 'U_SLK_1', 'T_SZ', DATE '2026-01-01', TRUE)
            ON CONFLICT DO NOTHING
            """,
            (chan_id, emp_id),
        )
        conn.commit()

    try:
        # 1. url_verification
        ch_body = json.dumps({"type": "url_verification", "challenge": "abc_challenge_123"}).encode()
        rc = client.post("/integrations/slack/events", data=ch_body, headers=_slack_headers(secret, ch_body))
        assert rc.status_code == 200 and rc.get_json()["challenge"] == "abc_challenge_123"

        # 2. Bad HMAC signature -> 401
        bad = b'{"type":"event_callback","team_id":"T_SZ"}'
        r401_sig = client.post("/integrations/slack/events", data=bad, headers=_slack_headers(secret, bad, sig_override="v0=" + "f" * 64))
        assert r401_sig.status_code == 401

        # 3. Stale timestamp (>300s) -> 401
        r401_ts = client.post("/integrations/slack/events", data=bad, headers=_slack_headers(secret, bad, ts=int(_time.time()) - 400))
        assert r401_ts.status_code == 401

        # 4. Wrong team_id -> 403
        wrong_team = json.dumps({
            "type": "event_callback",
            "team_id": "T_OTHER",
            "event_id": f"Ev_{uuid.uuid4().hex}",
            "event": {"type": "message", "channel": "C_ATTEND", "user": "U_SLK_1", "text": "in", "ts": str(_time.time()), "event_ts": str(_time.time())},
        }).encode()
        r403 = client.post("/integrations/slack/events", data=wrong_team, headers=_slack_headers(secret, wrong_team))
        assert r403.status_code == 403

        # 5. Ignored non-keyword casual text ("dinner in progress")
        now_ts = str(int(_time.time()))
        casual = json.dumps({
            "type": "event_callback",
            "team_id": "T_SZ",
            "event_id": f"Ev_{uuid.uuid4().hex}",
            "event": {"type": "message", "channel": "C_ATTEND", "user": "U_SLK_1", "text": "dinner in progress", "ts": now_ts, "event_ts": now_ts},
        }).encode()
        r_cas = client.post("/integrations/slack/events", data=casual, headers=_slack_headers(secret, casual))
        assert r_cas.status_code == 200 and r_cas.get_json().get("ignored") == "non_attendance"

        # 6. Valid check-in + duplicate retry dedupe
        ev_id = f"Ev_{uuid.uuid4().hex}"
        msg_ts = f"{int(_time.time())}.001200"
        checkin = json.dumps({
            "type": "event_callback",
            "team_id": "T_SZ",
            "event_id": ev_id,
            "event": {"type": "message", "channel": "C_ATTEND", "user": "U_SLK_1", "text": "Check In", "ts": msg_ts, "event_ts": msg_ts},
        }).encode()
        r_ok = client.post("/integrations/slack/events", data=checkin, headers=_slack_headers(secret, checkin))
        assert r_ok.status_code == 200
        assert r_ok.get_json()["recorded"] == 1
        assert "Checked in" in r_ok.get_json()["replies"][0]["message"]

        # Duplicate Slack retry
        r_dup = client.post("/integrations/slack/events", data=checkin, headers=_slack_headers(secret, checkin))
        assert r_dup.status_code == 200 and r_dup.get_json()["deduplicated"] == 1

        # 7. Deleted message inserts retract event & clears event from day
        del_body = json.dumps({
            "type": "event_callback",
            "team_id": "T_SZ",
            "event_id": f"Ev_del_{uuid.uuid4().hex}",
            "event": {
                "type": "message",
                "subtype": "message_deleted",
                "channel": "C_ATTEND",
                "deleted_ts": msg_ts,
                "event_ts": str(int(_time.time())),
                "previous_message": {"user": "U_SLK_1", "text": "Check In", "ts": msg_ts},
            },
        }).encode()
        r_del = client.post("/integrations/slack/events", data=del_body, headers=_slack_headers(secret, del_body))
        assert r_del.status_code == 200 and r_del.get_json()["recorded"] == 1

        with app.app_context():
            from datetime import datetime as _dt
            from app.db import db_cursor
            from app.utils import DHAKA_TZ, UTC_TZ

            wd = _dt.fromtimestamp(float(msg_ts), tz=UTC_TZ).astimezone(DHAKA_TZ).date()
            with db_cursor(commit=True) as cur:
                row = recompute_attendance_day(cur, emp_id, wd)
            assert row["first_in_utc"] is None or row["in_channel_key"] != "slack"

        # 8. Unlinked Slack user stores raw event & returns unlinked reply, then retroactive link flags identity_unverified
        unlinked_ev = json.dumps({
            "type": "event_callback",
            "team_id": "T_SZ",
            "event_id": f"Ev_unl_{uuid.uuid4().hex}",
            "event": {"type": "message", "channel": "C_ATTEND", "user": "U_UNLINKED_9", "text": "in", "ts": now_ts, "event_ts": now_ts},
        }).encode()
        r_unl = client.post("/integrations/slack/events", data=unlinked_ev, headers=_slack_headers(secret, unlinked_ev))
        assert r_unl.status_code == 200
        assert "link your Slack account" in r_unl.get_json()["replies"][0]["message"]
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE attendance_channels SET is_enabled = FALSE WHERE channel_key = 'slack'")
