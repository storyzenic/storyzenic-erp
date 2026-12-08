"""Phase 5 Exit Test: Sequence stop rules on inbound reply, hard bounce, 3-bounce mailbox pause & unsubscribe."""
from __future__ import annotations

from app.outreach_engine import approve_draft, create_draft, process_inbound_message


def test_sequence_stop_rules_reply_bounce_pause_and_unsubscribe(app):
    with app.app_context():
        from app.db import db_cursor, query_one

        with db_cursor(commit=True) as cur:
            uid = int(query_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"])
            cur.execute(
                """
                INSERT INTO outreach_mailboxes (email_address, provider, sending_domain, daily_cap, ramp_target_cap, health, is_enabled, created_by)
                VALUES ('seqstop@storyzenic.example', 'resend', 'storyzenic.example', 20, 40, 'healthy', TRUE, %s)
                RETURNING id
                """,
                (uid,),
            )
            mb_id = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO email_sequences (name, stop_on_reply, stop_on_bounce, is_active) VALUES ('Stop Rules Test Seq', TRUE, TRUE, TRUE) RETURNING id"
            )
            seq_id = int(cur.fetchone()["id"])

            def _mk_lead(name, email):
                cur.execute(
                    "INSERT INTO leads (lead_name, contact_email, stage) VALUES (%s, %s, 'discovery') RETURNING id",
                    (name, email),
                )
                return int(cur.fetchone()["id"])

            l_reply = _mk_lead("Reply Lead", "reply@creator.example")
            l_bounce = _mk_lead("Bounce Lead", "bounced@creator.example")
            l_unsub = _mk_lead("Unsub Lead", "unsub@creator.example")

            for lid in (l_reply, l_bounce, l_unsub):
                cur.execute(
                    "INSERT INTO email_sequence_enrollments (sequence_id, lead_id, status) VALUES (%s, %s, 'active')",
                    (seq_id, lid),
                )

        # Create a pending_review draft for unsubscribe lead -> must cancel on unsubscribe
        unsub_draft = create_draft(uid, subject="Follow up", body_text="Hello", lead_id=l_unsub, mailbox_id=mb_id)
        approve_draft(unsub_draft["id"], uid)

        # 1. Reply stops enrollment with 'replied'
        process_inbound_message(
            mb_id,
            provider_thread_id="th-reply-1",
            rfc_message_id="<reply-1@creator.example>",
            subject="Re: Editing",
            from_email="reply@creator.example",
            body_text="Yes let us chat Tuesday about our videos.",
        )
        e_rep = query_one("SELECT status FROM email_sequence_enrollments WHERE lead_id = %s AND sequence_id = %s", (l_reply, seq_id))
        assert e_rep["status"] == "replied"

        # 2. Unsubscribe stops enrollment, sets opt-out + suppression, and cancels unsent draft
        process_inbound_message(
            mb_id,
            provider_thread_id="th-unsub-1",
            rfc_message_id="<unsub-1@creator.example>",
            subject="Re: Intro",
            from_email="unsub@creator.example",
            body_text="Please unsubscribe me from this list.",
        )
        e_un = query_one("SELECT status FROM email_sequence_enrollments WHERE lead_id = %s AND sequence_id = %s", (l_unsub, seq_id))
        assert e_un["status"] == "unsubscribed"
        assert query_one("SELECT email_opt_out FROM leads WHERE id = %s", (l_unsub,))["email_opt_out"] is True
        assert query_one("SELECT status FROM outreach_drafts WHERE id = %s", (unsub_draft["id"],))["status"] == "cancelled"

        # 3. Hard bounce stops enrollment AND 3 hard bounces in 24h pause the mailbox
        process_inbound_message(
            mb_id,
            provider_thread_id="th-bnc-1",
            rfc_message_id="<bnc-1@mx.example>",
            subject="Delivery Status Notification (Failure)",
            from_email="bounced@creator.example",
            body_text="550 5.1.1 User Unknown undeliverable",
        )
        e_bnc = query_one("SELECT status FROM email_sequence_enrollments WHERE lead_id = %s AND sequence_id = %s", (l_bounce, seq_id))
        assert e_bnc["status"] == "bounced"

        for idx in (2, 3):
            process_inbound_message(
                mb_id,
                provider_thread_id=f"th-bnc-{idx}",
                rfc_message_id=f"<bnc-{idx}@mx.example>",
                subject="Undeliverable Mail",
                from_email="MAILER-DAEMON@mx.example",
                body_text="550 5.1.1 Delivery Status Notification",
            )
        mb_after = query_one("SELECT health, paused_reason FROM outreach_mailboxes WHERE id = %s", (mb_id,))
        assert mb_after["health"] == "paused"
        assert "bounce" in mb_after["paused_reason"].lower()
