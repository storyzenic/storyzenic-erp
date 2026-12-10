"""Phase 5 Exit Test: Concurrent outreach senders never exceed mailbox daily_cap and always set List-Unsubscribe."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app.adapters import EmailTransportAdapter
from app.outreach_engine import approve_draft, create_draft, send_due_outreach_drafts


def test_concurrent_outreach_senders_respect_mailbox_cap_and_headers(app, monkeypatch):
    sent_calls: list[dict] = []

    def _fake_send(provider, to_email, subject, body_text, **kwargs):
        sent_calls.append({"provider": provider, "to_email": to_email, "headers": kwargs.get("extra_headers") or {}})
        return {"ok": True, "simulated": True}

    monkeypatch.setattr(EmailTransportAdapter, "send", staticmethod(_fake_send))

    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM users ORDER BY id LIMIT 1")
            uid = int(cur.fetchone()["id"])
            cur.execute("SELECT id FROM leads WHERE email_opt_out = FALSE ORDER BY id LIMIT 1")
            lid = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO outreach_mailboxes (email_address, provider, sending_domain, daily_cap, ramp_target_cap, health, is_enabled, min_gap_seconds, created_by)
                VALUES ('captest@storyzenic.example', 'resend', 'storyzenic.example', 3, 20, 'healthy', TRUE, 30, %s)
                RETURNING id
                """,
                (uid,),
            )
            mb_id = int(cur.fetchone()["id"])
            # Pre-seed sent_count=2 with last_sent_at 10 minutes ago so exactly 1 slot remains under daily_cap=3
            cur.execute(
                """
                INSERT INTO outreach_send_counters (mailbox_id, send_date, sent_count, last_sent_at)
                VALUES (%s, CURRENT_DATE, 2, NOW() - INTERVAL '10 minutes')
                """,
                (mb_id,),
            )

        for i in range(4):
            d = create_draft(
                uid,
                subject=f"Cap Probe #{i}",
                body_text="Checking atomic cap behavior",
                origin="human",
                lead_id=lid,
                mailbox_id=mb_id,
            )
            approve_draft(d["id"], uid)

    def _run_worker():
        with app.app_context():
            return send_due_outreach_drafts(batch_size=10, ignore_window=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_worker)
        f2 = pool.submit(_run_worker)
        r1 = f1.result()
        r2 = f2.result()

    assert (r1["sent"] + r2["sent"]) == 1
    assert len(sent_calls) == 1
    assert "List-Unsubscribe" in sent_calls[0]["headers"]
    assert "List-Unsubscribe-Post" in sent_calls[0]["headers"]

    with app.app_context():
        from app.db import db_cursor, query_one

        ctr = query_one("SELECT sent_count FROM outreach_send_counters WHERE mailbox_id = %s AND send_date = CURRENT_DATE", (mb_id,))
        assert int(ctr["sent_count"]) == 3
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE outreach_drafts SET status = 'cancelled' WHERE mailbox_id = %s AND status IN ('approved', 'queued')", (mb_id,))
            cur.execute("UPDATE outreach_mailboxes SET is_enabled = FALSE WHERE id = %s", (mb_id,))
