"""CRM Email Marketing, Drip Sequences, Lead Scoring & End-to-End Client Journey Engine."""
from __future__ import annotations

from datetime import timedelta
import os
import secrets
from typing import Any

from flask import current_app, has_app_context
from psycopg.types.json import Jsonb

from app.adapters import EmailTransportAdapter, get_connection_raw, record_integration_event
from app.crypto_vault import decrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.utils import utc_now

ONBOARDING_DEFAULT_STEPS = [
    ("drive_folder", "Google Drive Raw Footage & Export Folders Provisioned", 10),
    ("brand_style_memory", "Brand Guidelines, LUTs & Editing Style Memory Captured", 20),
    ("portal_access", "White-Labeled Client Portal Access Sent", 30),
    ("kickoff_call", "Creative Kickoff Call Scheduled on Master Calendar", 40),
    ("deposit_settled", "Deposit Invoice Settled & Producer Assigned", 50),
]

STAGE_TO_JOURNEY = {
    "new": "awareness",
    "discovery": "discovery",
    "proposal": "proposal_sent",
    "negotiation": "negotiation",
    "deposit_paid": "client_active",
    "won": "client_active",
    "lost": "churn_risk",
}


def record_touchpoint(
    lead_id: int | None,
    client_id: int | None,
    touch_type: str,
    title: str,
    detail: str = "",
    metadata: dict[str, Any] | None = None,
    actor_id: int | None = None,
    cur: Any = None,
) -> int | None:
    sql = """
        INSERT INTO lead_touchpoints (lead_id, client_id, touch_type, title, detail, metadata_json, actor_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """
    params = (lead_id, client_id, touch_type, title[:200], (detail or "")[:1000], Jsonb(metadata or {}), actor_id)
    if cur is not None:
        cur.execute(sql, params)
        row = cur.fetchone()
        return row["id"] if row else None
    with db_cursor(commit=True) as _cur:
        _cur.execute(sql, params)
        row = _cur.fetchone()
        return row["id"] if row else None


def recompute_lead_score(lead_id: int, cur: Any = None) -> dict[str, Any] | None:
    def _compute(c) -> dict[str, Any] | None:
        c.execute("SELECT * FROM leads WHERE id = %s", (lead_id,))
        lead = c.fetchone()
        if not lead:
            return None

        stage = lead.get("stage") or "new"
        if stage == "lost":
            score = 0
            temp = "cold"
        else:
            score = 25
            if "@" in (lead.get("contact_email") or ""):
                score += 15
            if (lead.get("creator_channel_url") or "").startswith("http"):
                score += 10
            budget = float(lead.get("estimated_budget") or 0)
            if budget >= 2000:
                score += 15
            elif budget >= 500:
                score += 8
            stage_bonus = {"new": 0, "discovery": 10, "proposal": 20, "negotiation": 30, "deposit_paid": 40, "won": 50}
            score += stage_bonus.get(stage, 0)

            c.execute(
                "SELECT COUNT(*) AS eng FROM email_deliveries WHERE lead_id = %s AND status IN ('opened', 'clicked', 'replied')",
                (lead_id,),
            )
            eng = int((c.fetchone() or {}).get("eng") or 0)
            score += min(15, eng * 5)
            score = max(0, min(100, score))
            temp = "hot" if score >= 70 else ("warm" if score >= 40 else "cold")

        j_stage = STAGE_TO_JOURNEY.get(stage, "awareness")
        if j_stage == "awareness" and score >= 45:
            j_stage = "engaged"
        c.execute(
            "UPDATE leads SET lead_score = %s, temperature = %s, journey_stage = %s WHERE id = %s RETURNING id, lead_score, temperature, journey_stage",
            (score, temp, j_stage, lead_id),
        )
        return c.fetchone()

    if cur is not None:
        return _compute(cur)
    with db_cursor(commit=True) as _cur:
        return _compute(_cur)


def render_personalized_copy(template_text: str, lead: dict[str, Any], owner_name: str, token: str) -> str:
    base_url = os.environ.get("APP_BASE_URL", "http://localhost:5050").rstrip("/")
    unsub_url = f"{base_url}/crm/email/unsubscribe/{token}"
    out = str(template_text or "")
    replacements = {
        "{{lead_name}}": lead.get("lead_name") or "there",
        "{{brand_name}}": lead.get("brand_name") or lead.get("lead_name") or "your channel",
        "{{service_interest}}": lead.get("service_interest") or "post-production retainer",
        "{{owner_name}}": owner_name or "StoryZenic Growth Team",
        "{{unsubscribe_url}}": unsub_url,
    }
    for k, v in replacements.items():
        out = out.replace(k, str(v))
    if "unsubscribe" not in out.lower():
        out += f"\n\n---\nUnsubscribe: {unsub_url}"
    return out


def _dispatch_single_email(
    provider: str,
    to_email: str,
    subject: str,
    body_text: str,
    dry_run_override: bool | None = None,
) -> dict[str, Any]:
    conn = get_connection_raw(provider)
    cfg = (conn.get("config_json") or {}) if conn else {}
    sec = decrypt_credentials(conn["credentials_encrypted"]) if (conn and conn.get("credentials_encrypted")) else {}
    testing = bool(has_app_context() and current_app.config.get("TESTING"))
    is_sandbox = True if (dry_run_override is True or testing) else (
        bool(conn["sandbox_mode"]) if conn else True
    )
    if dry_run_override is False and conn and not conn["sandbox_mode"] and not testing:
        is_sandbox = False

    res = EmailTransportAdapter.send(
        provider=provider,
        to_email=to_email,
        subject=subject,
        body_text=body_text,
        config=cfg,
        secrets_dict=sec,
        dry_run=is_sandbox,
    )
    return {**res, "simulated": bool(res.get("dry_run") or is_sandbox)}


def _select_campaign_recipients(segment: str) -> list[dict[str, Any]]:
    seg = (segment or "all_leads").strip().lower()
    if seg == "active_clients":
        return query_all(
            """
            SELECT NULL::int AS lead_id, c.id AS client_id,
                   COALESCE(NULLIF(c.primary_contact_name, ''), c.company_name) AS lead_name,
                   c.company_name AS brand_name,
                   c.primary_email AS contact_email,
                   'Retainer Partnership' AS service_interest,
                   'StoryZenic Producer' AS owner_name
            FROM clients c
            WHERE c.status = 'active' AND c.primary_email LIKE '%@%'
            ORDER BY c.id DESC
            """
        )

    where_extra = ""
    if seg == "new_cold":
        where_extra = "AND l.stage IN ('new', 'discovery') AND l.temperature IN ('cold', 'warm')"
    elif seg == "warm_hot":
        where_extra = "AND l.stage NOT IN ('won', 'lost') AND (l.temperature IN ('warm', 'hot') OR l.lead_score >= 50)"
    elif seg == "proposal_followup":
        where_extra = "AND l.stage IN ('proposal', 'negotiation')"
    else:
        where_extra = "AND l.stage <> 'lost'"

    return query_all(
        f"""
        SELECT l.id AS lead_id, l.converted_client_id AS client_id, l.lead_name, l.brand_name,
               l.contact_email, l.service_interest, COALESCE(u.full_name, 'StoryZenic Growth') AS owner_name
        FROM leads l
        LEFT JOIN users u ON u.id = l.owner_id
        WHERE l.email_opt_out = FALSE AND l.contact_email LIKE '%@%' {where_extra}
        ORDER BY l.id DESC
        """
    )


def dispatch_email_campaign(campaign_id: int, actor_id: int | None = None, dry_run: bool | None = None) -> dict[str, Any]:
    camp = query_one("SELECT * FROM email_campaigns WHERE id = %s", (campaign_id,))
    if not camp:
        return {"ok": False, "error": "Campaign not found"}

    recipients = _select_campaign_recipients(camp["target_segment"])
    if not recipients:
        return {"ok": False, "error": "No eligible non-opted-out recipients matched this segment"}

    sent_cnt = 0
    failed_cnt = 0
    simulated_cnt = 0

    for r in recipients:
        tok = "szm_" + secrets.token_urlsafe(18)
        subj = render_personalized_copy(camp["subject"], r, r.get("owner_name") or "", tok).split("\n---\n")[0]
        body = render_personalized_copy(camp["body_text"], r, r.get("owner_name") or "", tok)
        res = _dispatch_single_email(camp["email_provider"], r["contact_email"], subj, body, dry_run_override=dry_run)
        ok = bool(res.get("ok"))
        sim = bool(res.get("simulated"))
        deliv_status = ("simulated" if sim else "sent") if ok else "failed"
        err_msg = "" if ok else str(res.get("error") or "Send failed")[:240]

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO email_deliveries
                    (campaign_id, lead_id, client_id, recipient_email, subject, provider, status, tracking_token, sent_at, error_message)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)
                """,
                (campaign_id, r.get("lead_id"), r.get("client_id"), r["contact_email"], subj[:240], camp["email_provider"], deliv_status, tok, err_msg),
            )
            if ok and r.get("lead_id"):
                cur.execute("UPDATE leads SET last_contacted_at = NOW() WHERE id = %s", (r["lead_id"],))
                record_touchpoint(
                    r["lead_id"],
                    r.get("client_id"),
                    "email_sent",
                    f"Campaign: {subj[:120]}",
                    f"Sent via {camp['email_provider']} ({deliv_status})",
                    {"campaign_id": campaign_id, "provider": camp["email_provider"], "tracking_token": tok},
                    actor_id=actor_id,
                    cur=cur,
                )
        if ok:
            sent_cnt += 1
            if sim:
                simulated_cnt += 1
        else:
            failed_cnt += 1

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_campaigns
            SET status = 'sent', sent_at = NOW(), total_recipients = %s, sent_count = sent_count + %s, updated_at = NOW()
            WHERE id = %s
            """,
            (len(recipients), sent_cnt, campaign_id),
        )
    record_integration_event(camp["email_provider"], "crm.campaign_sent", {"campaign_id": campaign_id, "sent": sent_cnt, "simulated": simulated_cnt}, status="simulated" if simulated_cnt == sent_cnt else "sent")
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "total_recipients": len(recipients),
        "sent": sent_cnt,
        "simulated": simulated_cnt,
        "failed": failed_cnt,
    }


def process_due_email_sequences(actor_id: int | None = None) -> dict[str, int]:
    """Advance active drip sequence enrollments whose next_run_at has arrived."""
    due = query_all(
        """
        SELECT en.*, s.name AS sequence_name, s.email_provider,
               l.lead_name, l.brand_name, l.contact_email, l.service_interest, l.email_opt_out,
               l.converted_client_id AS client_id, COALESCE(u.full_name, 'StoryZenic Growth') AS owner_name
        FROM email_sequence_enrollments en
        JOIN email_sequences s ON s.id = en.sequence_id
        JOIN leads l ON l.id = en.lead_id
        LEFT JOIN users u ON u.id = l.owner_id
        WHERE en.status = 'active' AND s.is_active = TRUE AND en.next_run_at <= NOW()
        ORDER BY en.next_run_at ASC
        LIMIT 50
        """
    )
    processed = 0
    sent_steps = 0
    completed = 0

    for row in due:
        if row.get("email_opt_out") or "@" not in (row.get("contact_email") or ""):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET status = 'unsubscribed' WHERE id = %s", (row["id"],))
            continue

        next_order = int(row.get("current_step") or 0) + 1
        step = query_one(
            "SELECT * FROM email_sequence_steps WHERE sequence_id = %s AND step_order = %s",
            (row["sequence_id"], next_order),
        )
        if not step:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET status = 'completed' WHERE id = %s", (row["id"],))
            completed += 1
            continue

        tok = "szs_" + secrets.token_urlsafe(18)
        subj = render_personalized_copy(step["subject"], row, row.get("owner_name") or "", tok).split("\n---\n")[0]
        body = render_personalized_copy(step["body_text"], row, row.get("owner_name") or "", tok)
        res = _dispatch_single_email(row["email_provider"], row["contact_email"], subj, body)
        ok = bool(res.get("ok"))
        deliv_status = ("simulated" if res.get("simulated") else "sent") if ok else "failed"

        after_step = query_one(
            "SELECT delay_days FROM email_sequence_steps WHERE sequence_id = %s AND step_order = %s",
            (row["sequence_id"], next_order + 1),
        )
        new_status = "active" if after_step else "completed"
        delay_d = int(after_step["delay_days"]) if after_step else 0
        next_at = utc_now() + timedelta(days=max(0, delay_d))

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO email_deliveries
                    (sequence_id, step_order, lead_id, client_id, recipient_email, subject, provider, status, tracking_token, sent_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                """,
                (row["sequence_id"], next_order, row["lead_id"], row.get("client_id"), row["contact_email"], subj[:240], row["email_provider"], deliv_status, tok),
            )
            cur.execute(
                """
                UPDATE email_sequence_enrollments
                SET current_step = %s, status = %s, next_run_at = %s, last_sent_at = NOW()
                WHERE id = %s
                """,
                (next_order, new_status, next_at, row["id"]),
            )
            cur.execute("UPDATE leads SET last_contacted_at = NOW() WHERE id = %s", (row["lead_id"],))
            record_touchpoint(
                row["lead_id"],
                row.get("client_id"),
                "email_sent",
                f"Sequence Step {next_order}: {subj[:100]}",
                f"Sequence '{row['sequence_name']}' ({deliv_status})",
                {"sequence_id": row["sequence_id"], "step_order": next_order},
                actor_id=actor_id,
                cur=cur,
            )
        processed += 1
        if ok:
            sent_steps += 1
        if new_status == "completed":
            completed += 1

    return {"processed": processed, "sent_steps": sent_steps, "completed": completed}


def create_client_onboarding_checklist(cur: Any, client_id: int, contract_id: int | None, lead_id: int | None = None, actor_id: int | None = None) -> int:
    created = 0
    for step_key, title, sort_order in ONBOARDING_DEFAULT_STEPS:
        cur.execute(
            """
            INSERT INTO client_onboarding_checklists (client_id, contract_id, step_key, title, sort_order)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (client_id, step_key) DO NOTHING
            RETURNING id
            """,
            (client_id, contract_id, step_key, title, sort_order),
        )
        if cur.fetchone():
            created += 1
    record_touchpoint(
        lead_id,
        client_id,
        "onboarding_started",
        "Client Onboarding Checklist Initialized",
        f"Provisioned {created} onboarding milestones for Client #{client_id}.",
        {"contract_id": contract_id},
        actor_id=actor_id,
        cur=cur,
    )
    return created
