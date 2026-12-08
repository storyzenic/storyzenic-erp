"""Phase 5 Exit Test: Draft re-approval trigger on edit & sender refusal on approved_content_sha256 mismatch."""
from __future__ import annotations

import psycopg
import pytest

from app.adapters import EmailTransportAdapter
from app.outreach_engine import send_due_outreach_drafts
from tests.conftest import login_as


def test_outreach_draft_edit_resets_approval_and_hash_mismatch_refuses_send(app, client, monkeypatch):
    sent_calls = []
    monkeypatch.setattr(
        EmailTransportAdapter,
        "send",
        staticmethod(lambda *a, **kw: (sent_calls.append(a) or {"ok": True, "simulated": True})),
    )

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    with app.app_context():
        from app.db import db_cursor, query_one

        lid = int(query_one("SELECT id FROM leads WHERE email_opt_out = FALSE ORDER BY id LIMIT 1")["id"])
        uid = int(query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")["id"])
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO outreach_mailboxes (email_address, provider, sending_domain, daily_cap, ramp_target_cap, health, is_enabled, created_by)
                VALUES ('approvaltest@storyzenic.example', 'resend', 'storyzenic.example', 20, 40, 'healthy', TRUE, %s)
                RETURNING id
                """,
                (uid,),
            )
            mb_id = int(cur.fetchone()["id"])

    # 1. Create and approve draft -> status='queued' with sha256
    r_cr = client.post(
        "/outreach/api/drafts",
        json={"lead_id": lid, "mailbox_id": mb_id, "subject": "Original Subject", "body_text": "Original body text"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_cr.status_code == 201
    did = int(r_cr.get_json()["draft"]["id"])

    r_app = client.post(f"/outreach/api/drafts/{did}/approve", json={}, headers={"X-CSRF-Token": csrf})
    assert r_app.status_code == 200
    d_app = r_app.get_json()["draft"]
    assert d_app["status"] == "queued"
    assert d_app["approved_content_sha256"]

    # 2. Edit subject -> DB trigger resets status to pending_review and clears approval columns
    r_ed = client.patch(
        f"/outreach/api/drafts/{did}",
        json={"subject": "Edited Subject After Approval"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_ed.status_code == 200
    d_ed = r_ed.get_json()["draft"]
    assert d_ed["status"] == "pending_review"
    assert d_ed["approved_by"] is None
    assert d_ed["approved_at"] is None
    assert d_ed["approved_content_sha256"] is None

    # 3. Re-approve, then corrupt approved_content_sha256 in DB -> sender refuses to send!
    r_app2 = client.post(f"/outreach/api/drafts/{did}/approve", json={}, headers={"X-CSRF-Token": csrf})
    assert r_app2.status_code == 200

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE outreach_drafts SET status = 'cancelled' WHERE id <> %s AND status IN ('approved', 'queued')", (did,))
            cur.execute("UPDATE outreach_drafts SET approved_content_sha256 = %s WHERE id = %s", ("0" * 64, did))
        res = send_due_outreach_drafts(batch_size=10, ignore_window=True)
        assert res["sent"] == 0
        assert res["failed"] >= 1
        assert sent_calls == []
        row = query_one("SELECT status FROM outreach_drafts WHERE id = %s", (did,))
        assert row["status"] == "failed"

        # 4. Closed draft (rejected) refuses content edits in DB trigger
        r_rej_cr = client.post(
            "/outreach/api/drafts",
            json={"lead_id": lid, "subject": "Reject me", "body_text": "Closed body"},
            headers={"X-CSRF-Token": csrf},
        )
        rej_id = int(r_rej_cr.get_json()["draft"]["id"])
        client.post(f"/outreach/api/drafts/{rej_id}/reject", json={"reason": "No"}, headers={"X-CSRF-Token": csrf})
        with pytest.raises(psycopg.errors.RaiseException):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE outreach_drafts SET body_text = 'Mutated closed draft' WHERE id = %s", (rej_id,))
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE outreach_mailboxes SET is_enabled = FALSE WHERE id = %s", (mb_id,))
