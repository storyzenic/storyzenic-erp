"""CRM Email Marketing, Drip Sequences, Lead Scoring & End-to-End Client Journey Engine."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import html as _html
import logging
import os
import re
import secrets
from typing import Any

from flask import current_app, has_app_context
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.adapters import EmailTransportAdapter, get_connection_raw, record_integration_event
from app.crypto_vault import decrypt_credentials
from app.db import db_cursor, query_all, query_one
from app.safe_input import clean_email, safe_http_url, sql_identifier, strip_control
from app.site_urls import app_base_url
from app.utils import utc_now

logger = logging.getLogger("storyzenic.crm_journey")

ONBOARDING_DEFAULT_STEPS = [
    ("drive_folder", "Google Drive Raw Footage & Export Folders Provisioned", 10),
    ("brand_style_memory", "Brand Guidelines, LUTs & Editing Style Memory Captured", 20),
    ("review_channel", "Client Review Channel & Drive Access Shared", 30),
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


def lead_visibility_clause(user: dict[str, Any] | None, alias: str = "l") -> tuple[str, tuple]:
    """Sales users see only their own and unassigned leads; pipeline admins see the whole pipeline."""
    from app.rbac import is_pipeline_admin_user

    alias = sql_identifier(alias)
    if is_pipeline_admin_user(user):
        return "TRUE", ()
    return f"({alias}.owner_id = %s OR {alias}.owner_id IS NULL)", (int((user or {}).get("id") or 0),)


def lead_in_scope(user: dict[str, Any] | None, lead: dict[str, Any] | None) -> bool:
    from app.rbac import is_pipeline_admin_user

    if not lead:
        return False
    if is_pipeline_admin_user(user):
        return True
    return lead.get("owner_id") in (None, (user or {}).get("id"))


def is_email_suppressed(email: str, cur: Any = None) -> bool:
    key = (email or "").strip().lower()
    if not key:
        return False
    sql = "SELECT 1 AS hit FROM email_suppressions WHERE email_lower = %s"
    if cur is not None:
        cur.execute(sql, (key,))
        return cur.fetchone() is not None
    return query_one(sql, (key,)) is not None


def suppress_email(cur: Any, email: str, reason: str = "unsubscribed", source: str = "unsubscribe_link") -> None:
    key = (email or "").strip().lower()
    if not key:
        return
    cur.execute(
        "INSERT INTO email_suppressions (email_lower, reason, source) VALUES (%s, %s, %s) ON CONFLICT (email_lower) DO NOTHING",
        (key, reason, source),
    )


def email_daily_cap() -> int:
    try:
        return max(0, int(os.environ.get("CRM_EMAIL_DAILY_CAP", "1000")))
    except ValueError:
        return 1000


def email_batch_size() -> int:
    try:
        return max(1, int(os.environ.get("CRM_CAMPAIGN_BATCH_SIZE", "100")))
    except ValueError:
        return 100


def emails_sent_today(cur: Any = None) -> int:
    sql = (
        "SELECT COUNT(*) AS c FROM email_deliveries "
        "WHERE status IN ('sent', 'opened', 'clicked', 'replied', 'bounced', 'unsubscribed') "
        "AND sent_at > NOW() - INTERVAL '24 hours'"
    )
    if cur is not None:
        cur.execute(sql)
        row = cur.fetchone()
    else:
        row = query_one(sql)
    return int((row or {}).get("c") or 0)


def unsubscribe_token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def register_unsubscribe_token(cur: Any, token: str, email: str) -> None:
    """Persist a hashed, never-purged unsubscribe token so opt-out links outlive delivery retention."""
    key = (email or "").strip().lower()
    if not token or not key:
        return
    cur.execute(
        "INSERT INTO email_unsubscribe_tokens (token_hash, email_lower) VALUES (%s, %s) ON CONFLICT (token_hash) DO NOTHING",
        (unsubscribe_token_hash(token), key),
    )


def unsubscribe_url(token: str) -> str:
    return f"{app_base_url()}/crm/email/unsubscribe/{token}"


def one_click_unsubscribe_url(token: str) -> str:
    """RFC 8058 endpoint: lives under the CSRF-exempt webhook prefix and is authenticated by the token."""
    return f"{app_base_url()}/api/v1/webhooks/email/unsubscribe/{token}"


def _no_urls(text: str) -> str:
    return _URL_IN_TEXT_RE.sub("", text).strip()


def render_personalized_copy(
    template_text: str,
    lead: dict[str, Any],
    owner_name: str,
    token: str,
    footer: bool = True,
    target_url: str = "",
) -> str:
    base_url = app_base_url()
    unsub_url = unsubscribe_url(token)
    click_url = f"{base_url}/crm/email/track/click/{token}" if target_url else ""
    out = str(template_text or "")
    replacements = {
        "{{lead_name}}": _no_urls(strip_control(lead.get("lead_name"), 120)) or "there",
        "{{brand_name}}": _no_urls(strip_control(lead.get("brand_name") or lead.get("lead_name"), 120)) or "your channel",
        "{{service_interest}}": strip_control(lead.get("service_interest"), 160) or "post-production retainer",
        "{{owner_name}}": strip_control(owner_name, 120) or "StoryZenic Growth Team",
        "{{unsubscribe_url}}": unsub_url,
        "{{cta_url}}": click_url or base_url,
    }
    for k, v in replacements.items():
        out = out.replace(k, str(v))
    if target_url and click_url not in out:
        out += f"\n\nView Details: {click_url}"
    if footer and unsub_url not in out:
        out += f"\n\n---\nUnsubscribe: {unsub_url}"
    if footer:
        postal = strip_control(os.environ.get("EMAIL_POSTAL_ADDRESS", ""), 300)
        if postal:
            out += f"\n{postal}"
    return out


def render_personalized_html(
    template_text: str,
    lead: dict[str, Any],
    owner_name: str,
    token: str,
    target_url: str = "",
) -> str:
    base_url = app_base_url()
    unsub_url = unsubscribe_url(token)
    click_url = f"{base_url}/crm/email/track/click/{token}" if target_url else ""
    out = str(template_text or "")
    replacements = {
        "{{lead_name}}": _no_urls(strip_control(lead.get("lead_name"), 120)) or "there",
        "{{brand_name}}": _no_urls(strip_control(lead.get("brand_name") or lead.get("lead_name"), 120)) or "your channel",
        "{{service_interest}}": strip_control(lead.get("service_interest"), 160) or "post-production retainer",
        "{{owner_name}}": strip_control(owner_name, 120) or "StoryZenic Growth Team",
        "{{unsubscribe_url}}": unsub_url,
        "{{cta_url}}": click_url or base_url,
    }
    for k, v in replacements.items():
        out = out.replace(k, str(v))
    safe_body = _html.escape(out).replace("\n", "<br>")
    cta_html = ""
    if target_url and click_url:
        cta_href = _html.escape(click_url, quote=True)
        cta_html = (
            f'<p style="margin:16px 0;"><a href="{cta_href}" '
            'style="display:inline-block;padding:10px 16px;background:#11161f;color:#fff33e;'
            'text-decoration:none;border-radius:8px;font-weight:700;">View Details</a></p>'
        )
    unsub_href = _html.escape(unsub_url, quote=True)
    open_src = _html.escape(f"{base_url}/crm/email/track/open/{token}?pixel=1", quote=True)
    postal = strip_control(os.environ.get("EMAIL_POSTAL_ADDRESS", ""), 300)
    postal_html = f'<p style="font-size:11px;color:#64748b;">{_html.escape(postal)}</p>' if postal else ""
    return (
        '<div style="font-family:Inter,Arial,sans-serif;font-size:14px;line-height:1.6;color:#11161f;">'
        f"<div>{safe_body}</div>"
        f"{cta_html}"
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:20px 0;">'
        f'<p style="font-size:12px;color:#64748b;">Unsubscribe anytime: <a href="{unsub_href}">{unsub_href}</a></p>'
        f"{postal_html}"
        f'<img src="{open_src}" width="1" height="1" alt="" style="display:none;" />'
        "</div>"
    )


def _personalized_subject(template_text: str, lead: dict[str, Any], owner_name: str, token: str) -> str:
    return strip_control(render_personalized_copy(template_text, lead, owner_name, token, footer=False), 200)


def _dispatch_single_email(
    provider: str,
    to_email: str,
    subject: str,
    body_text: str,
    dry_run_override: bool | None = None,
    token: str = "",
    html_body: str = "",
) -> dict[str, Any]:
    addr = clean_email(to_email)
    if not addr:
        return {"ok": False, "error": "Invalid recipient address", "simulated": False}
    if is_email_suppressed(addr):
        return {"ok": False, "error": "Recipient is on the suppression list", "simulated": False, "suppressed": True}
    conn = get_connection_raw(provider)
    cfg = (conn.get("config_json") or {}) if conn else {}
    sec = decrypt_credentials(conn["credentials_encrypted"]) if (conn and conn.get("credentials_encrypted")) else {}
    testing = bool(has_app_context() and current_app.config.get("TESTING"))
    conn_sandbox = bool(conn["sandbox_mode"]) if conn else True
    if dry_run_override is not True:
        if conn is None:
            return {"ok": False, "error": f"Email provider '{provider}' is not configured", "simulated": False, "blocked": True}
        if not conn["is_enabled"] and not conn_sandbox:
            return {"ok": False, "error": f"Email connection '{provider}' is disabled", "simulated": False, "blocked": True}
    is_sandbox = True if (dry_run_override is True or testing) else conn_sandbox

    headers: dict[str, str] = {}
    if token:
        headers = {
            "List-Unsubscribe": f"<{one_click_unsubscribe_url(token)}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    try:
        res = EmailTransportAdapter.send(
            provider=provider,
            to_email=addr,
            subject=subject,
            body_text=body_text,
            config=cfg,
            secrets_dict=sec,
            dry_run=is_sandbox,
            extra_headers=headers,
            html_body=html_body,
        )
    except Exception as exc:  # noqa: BLE001 - one bad recipient/provider error must not abort a campaign
        logger.warning("Email dispatch to a single recipient failed: %s", exc.__class__.__name__)
        return {"ok": False, "error": f"{exc.__class__.__name__}: {str(exc)[:200]}", "simulated": False}
    return {**res, "simulated": bool(res.get("dry_run") or is_sandbox)}


CAMPAIGN_SEGMENTS = ("all_leads", "new_cold", "warm_hot", "proposal_followup", "active_clients")
CAMPAIGN_CLAIM_LEASE_MIN = 3


CAMPAIGN_MAX_ATTEMPTS = 3
PIPELINE_ADMIN_ROLES = ("owner", "accounts")
_URL_IN_TEXT_RE = re.compile(r"(?i)(?:https?://|www\.)\S+")
# Mailable only with a recorded consent time or an explicit staff-sourced flag.
# email_unverified defaults TRUE, so an omitted flag is not consent.
CONSENT_OK_SQL = "(l.consent_confirmed_at IS NOT NULL OR l.email_unverified = FALSE)"


def load_campaign_creator(user_id: int | None) -> dict[str, Any]:
    """Scope identity for a campaign: the creating user's role (unknown creators get the narrowest scope)."""
    if user_id:
        row = query_one(
            """
            SELECT u.id, u.role_id, u.designation_id, u.status, u.totp_enabled,
                   r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
                   r.archived_at AS role_archived_at
            FROM users u
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE u.id = %s AND u.status = 'active'
            """,
            (user_id,),
        )
        if row:
            return dict(row)
    return {"id": 0, "role_id": None}


def _recipient_base_query(segment: str, campaign_id: int | None, creator: dict[str, Any] | None) -> tuple[str, tuple]:
    seg = (segment or "all_leads").strip().lower()
    not_suppressed = "NOT EXISTS (SELECT 1 FROM email_suppressions sp WHERE sp.email_lower = lower({col}))"
    already = (
        "AND NOT EXISTS (SELECT 1 FROM email_deliveries ed WHERE ed.campaign_id = %s AND lower(ed.recipient_email) = lower({col}) AND ed.status <> 'failed') "
        "AND (SELECT COUNT(*) FROM email_deliveries ef WHERE ef.campaign_id = %s AND lower(ef.recipient_email) = lower({col}) AND ef.status = 'failed') < %s"
        if campaign_id is not None
        else ""
    )
    from app.rbac import is_pipeline_admin_user

    already_params: tuple = (campaign_id, campaign_id, CAMPAIGN_MAX_ATTEMPTS) if campaign_id is not None else ()
    is_admin = creator is None or is_pipeline_admin_user(creator)
    if seg == "active_clients":
        if not is_admin:
            return (
                "SELECT NULL::int AS lead_id, NULL::int AS client_id, ''::text AS lead_name, ''::text AS brand_name, "
                "''::text AS contact_email, ''::text AS service_interest, ''::text AS owner_name, 0 AS sort_id WHERE FALSE",
                (),
            )
        return (
            f"""
            SELECT NULL::int AS lead_id, c.id AS client_id,
                   COALESCE(NULLIF(c.primary_contact_name, ''), c.company_name) AS lead_name,
                   c.company_name AS brand_name,
                   c.primary_email AS contact_email,
                   'Retainer Partnership' AS service_interest,
                   'StoryZenic Producer' AS owner_name,
                   c.id AS sort_id
            FROM clients c
            WHERE c.status = 'active' AND c.email_opt_out = FALSE AND position('@' in c.primary_email) > 1
              AND {not_suppressed.format(col='c.primary_email')}
              {already.format(col='c.primary_email')}
            """,  # nosec B608  # fragments are module literals or identifier-validated aliases; values bound, see docs/security/SQL_REVIEW.md
            already_params,
        )
    if seg == "new_cold":
        where_extra = "AND l.stage IN ('new', 'discovery') AND l.temperature IN ('cold', 'warm')"
    elif seg == "warm_hot":
        where_extra = "AND l.stage NOT IN ('won', 'lost') AND (l.temperature IN ('warm', 'hot') OR l.lead_score >= 50)"
    elif seg == "proposal_followup":
        where_extra = "AND l.stage IN ('proposal', 'negotiation')"
    else:
        where_extra = "AND l.stage NOT IN ('lost', 'won', 'deposit_paid')"
    vis_sql, vis_params = ("TRUE", ()) if creator is None else lead_visibility_clause(creator, "l")
    return (
        f"""
        SELECT l.id AS lead_id, l.converted_client_id AS client_id, l.lead_name, l.brand_name,
               l.contact_email, l.service_interest, COALESCE(u.full_name, 'StoryZenic Growth') AS owner_name,
               l.id AS sort_id
        FROM leads l
        LEFT JOIN users u ON u.id = l.owner_id
        WHERE l.email_opt_out = FALSE AND position('@' in l.contact_email) > 1 {where_extra}
          AND {CONSENT_OK_SQL}
          AND {not_suppressed.format(col='l.contact_email')}
          AND {vis_sql}
          {already.format(col='l.contact_email')}
        """,  # nosec B608  # fragments are module literals or identifier-validated aliases; values bound, see docs/security/SQL_REVIEW.md
        (*vis_params, *already_params),
    )


def _select_campaign_recipients(
    segment: str,
    campaign_id: int | None = None,
    creator: dict[str, Any] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    base, params = _recipient_base_query(segment, campaign_id, creator)
    sql = f"SELECT * FROM ({base}) q ORDER BY sort_id DESC"  # nosec B608  # fragments are module literals or identifier-validated aliases; values bound, see docs/security/SQL_REVIEW.md
    if limit is not None:
        sql += " LIMIT %s"
        params = (*params, int(limit))
    rows = query_all(sql, params)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        addr = clean_email(r.get("contact_email"))
        if not addr or addr.lower() in seen:
            continue
        seen.add(addr.lower())
        out.append({**r, "contact_email": addr})
    return out


def _count_campaign_recipients(
    segment: str, campaign_id: int | None, creator: dict[str, Any] | None, skip_failed_since: Any = None
) -> int:
    """Recipients still to mail; failures recorded since ``skip_failed_since`` wait for a later resume."""
    base, params = _recipient_base_query(segment, campaign_id, creator)
    extra = ""
    if skip_failed_since is not None and campaign_id is not None:
        extra = (
            " WHERE NOT EXISTS (SELECT 1 FROM email_deliveries ex WHERE ex.campaign_id = %s "
            "AND lower(ex.recipient_email) = lower(q.contact_email) AND ex.status = 'failed' AND ex.created_at >= %s)"
        )
        params = (*params, campaign_id, skip_failed_since)
    row = query_one(f"SELECT COUNT(DISTINCT lower(contact_email)) AS c FROM ({base}) q{extra}", params)  # nosec B608  # fragments are module literals or identifier-validated aliases; values bound, see docs/security/SQL_REVIEW.md
    return int((row or {}).get("c") or 0)


def recover_stale_queued_deliveries(campaign_id: int) -> int:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_deliveries
            SET status = 'failed', error_message = 'Interrupted before send; recovered for retry'
            WHERE campaign_id = %s AND status = 'queued' AND created_at < NOW() - make_interval(mins => %s)
            """,
            (campaign_id, CAMPAIGN_CLAIM_LEASE_MIN),
        )
        return cur.rowcount or 0


def claim_campaign(campaign_id: int) -> dict[str, Any] | None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_campaigns
            SET status = 'sending', updated_at = NOW()
            WHERE id = %s
              AND (status IN ('draft', 'paused', 'scheduled')
                   OR (status = 'sending' AND updated_at < NOW() - make_interval(mins => %s)))
            RETURNING *
            """,
            (campaign_id, CAMPAIGN_CLAIM_LEASE_MIN),
        )
        return cur.fetchone()


def dispatch_email_campaign(
    campaign_id: int,
    actor_id: int | None = None,
    dry_run: bool | None = None,
    batch_size: int | None = None,
) -> dict[str, Any]:
    exists = query_one("SELECT id, status, created_by, target_segment FROM email_campaigns WHERE id = %s", (campaign_id,))
    if not exists:
        return {"ok": False, "error": "Campaign not found", "code": 404}
    if dry_run is True:
        creator = load_campaign_creator(exists.get("created_by"))
        recipients = _select_campaign_recipients(exists["target_segment"], campaign_id, creator, limit=batch_size)
        preview = [r["contact_email"] for r in recipients]
        return {
            "ok": True,
            "campaign_id": campaign_id,
            "total_recipients": len(preview),
            "sent": len(preview),
            "simulated": len(preview),
            "failed": 0,
            "remaining": 0,
            "throttled": False,
            "status": exists["status"],
            "dry_run": True,
            "preview_recipients": preview,
        }
    camp = claim_campaign(campaign_id)
    if not camp:
        return {"ok": False, "error": f"Campaign is already {exists['status']} and cannot be dispatched again", "code": 409}

    recover_stale_queued_deliveries(campaign_id)
    run_started = utc_now()
    creator = load_campaign_creator(camp.get("created_by"))
    batch = max(1, int(batch_size or email_batch_size()))
    recipients = _select_campaign_recipients(camp["target_segment"], campaign_id, creator, limit=batch * 2 + 10)
    prior = query_one("SELECT COUNT(*) AS c FROM email_deliveries WHERE campaign_id = %s", (campaign_id,))
    if not recipients and not int((prior or {}).get("c") or 0):
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE email_campaigns SET status = 'draft', updated_at = NOW() WHERE id = %s", (campaign_id,))
        return {"ok": False, "error": "No eligible non-opted-out recipients matched this segment", "code": 400}

    cap_left = None
    if dry_run is not True:
        cap_left = max(0, email_daily_cap() - emails_sent_today())

    sent_cnt = 0
    failed_cnt = 0
    simulated_cnt = 0
    processed = 0
    throttled = False

    target_url = safe_http_url(camp.get("target_url") or "")
    for r in recipients:
        if processed >= batch:
            break
        tok = "szm_" + secrets.token_urlsafe(18)
        subj = _personalized_subject(camp["subject"], r, r.get("owner_name") or "", tok)
        body = render_personalized_copy(camp["body_text"], r, r.get("owner_name") or "", tok, target_url=target_url)
        html_body = render_personalized_html(camp["body_text"], r, r.get("owner_name") or "", tok, target_url=target_url)
        deliv_id = None
        try:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO email_deliveries
                        (campaign_id, lead_id, client_id, recipient_email, subject, provider, status, tracking_token, target_url)
                    VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s)
                    RETURNING id
                    """,
                    (campaign_id, r.get("lead_id"), r.get("client_id"), r["contact_email"], subj[:240], camp["email_provider"], tok, target_url),
                )
                deliv_id = cur.fetchone()["id"]
                register_unsubscribe_token(cur, tok, r["contact_email"])
        except pg_errors.UniqueViolation:
            continue
        processed += 1

        res = _dispatch_single_email(camp["email_provider"], r["contact_email"], subj, body, dry_run_override=dry_run, token=tok, html_body=html_body)
        ok = bool(res.get("ok"))
        sim = bool(res.get("simulated"))
        deliv_status = ("simulated" if sim else "sent") if ok else "failed"
        err_msg = "" if ok else str(res.get("error") or "Send failed")[:240]
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE email_deliveries SET status = %s, sent_at = NOW(), error_message = %s WHERE id = %s",
                (deliv_status, err_msg, deliv_id),
            )
            if ok and r.get("lead_id"):
                cur.execute("UPDATE leads SET last_contacted_at = NOW() WHERE id = %s", (r["lead_id"],))
                record_touchpoint(
                    r["lead_id"],
                    r.get("client_id"),
                    "email_sent",
                    f"Campaign: {subj[:120]}",
                    f"Sent via {camp['email_provider']} ({deliv_status})",
                    {"campaign_id": campaign_id, "provider": camp["email_provider"]},
                    actor_id=actor_id,
                    cur=cur,
                )
        if ok:
            sent_cnt += 1
            if sim:
                simulated_cnt += 1
            elif cap_left is not None:
                cap_left -= 1
                if cap_left <= 0:
                    throttled = True
                    break
        else:
            failed_cnt += 1

    remaining = _count_campaign_recipients(camp["target_segment"], campaign_id, creator, skip_failed_since=run_started) if (processed >= batch or throttled or failed_cnt or len(recipients) >= batch * 2 + 10) else 0
    final_status = "sending" if remaining else "sent"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_campaigns
            SET status = %s,
                sent_at = CASE WHEN %s = 'sent' THEN NOW() ELSE sent_at END,
                total_recipients = sent_count + %s + %s,
                sent_count = sent_count + %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (final_status, final_status, sent_cnt, remaining, sent_cnt, campaign_id),
        )
    record_integration_event(camp["email_provider"], "crm.campaign_sent", {"campaign_id": campaign_id, "sent": sent_cnt, "simulated": simulated_cnt}, status="simulated" if simulated_cnt == sent_cnt else "sent")
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "total_recipients": sent_cnt + failed_cnt + remaining,
        "sent": sent_cnt,
        "simulated": simulated_cnt,
        "failed": failed_cnt,
        "remaining": remaining,
        "throttled": throttled,
        "status": final_status,
    }


def resume_pending_campaigns(limit: int = 3) -> int:
    """Worker hook: continue campaigns whose batch lease expired (large sends are finished off-request)."""
    rows = query_all(
        "SELECT id FROM email_campaigns WHERE status = 'sending' AND updated_at < NOW() - make_interval(mins => %s) ORDER BY id LIMIT %s",
        (CAMPAIGN_CLAIM_LEASE_MIN, limit),
    )
    done = 0
    for row in rows:
        res = dispatch_email_campaign(row["id"])
        if res.get("ok"):
            done += 1
    return done


def process_due_email_sequences(actor_id: int | None = None, scope_user: dict[str, Any] | None = None, dry_run: bool = False) -> dict[str, int]:
    """Advance active drip sequence enrollments whose next_run_at has arrived (atomically claimed).

    ``scope_user`` limits a manual run to enrollments of leads that user owns (the worker passes None).
    Unassigned leads are included only for an unscoped run. ``dry_run`` counts due steps and does not send.
    """
    if dry_run:
        scope_all = scope_user is None
        scope_owner = int((scope_user or {}).get("id") or 0)
        row = query_one(
            """
            SELECT COUNT(*) AS c
            FROM email_sequence_enrollments en
            JOIN email_sequences s ON s.id = en.sequence_id
            JOIN leads ls ON ls.id = en.lead_id
            WHERE en.status = 'active' AND s.is_active = TRUE AND en.next_run_at <= NOW()
              AND (%s OR ls.owner_id = %s)
            """,
            (scope_all, scope_owner),
        )
        due_n = int((row or {}).get("c") or 0)
        return {"processed": 0, "sent_steps": due_n, "completed": 0, "dry_run": True}
    cap_left = max(0, email_daily_cap() - emails_sent_today())
    scope_all = scope_user is None
    scope_owner = int((scope_user or {}).get("id") or 0)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_sequence_enrollments
            SET claimed_at = NOW()
            WHERE id IN (
                SELECT en.id
                FROM email_sequence_enrollments en
                JOIN email_sequences s ON s.id = en.sequence_id
                JOIN leads ls ON ls.id = en.lead_id
                WHERE en.status = 'active' AND s.is_active = TRUE AND en.next_run_at <= NOW()
                  AND (en.claimed_at IS NULL OR en.claimed_at < NOW() - INTERVAL '10 minutes')
                  AND (%s OR ls.owner_id = %s)
                ORDER BY en.next_run_at ASC
                LIMIT 50
                FOR UPDATE OF en SKIP LOCKED
            )
            RETURNING id
            """,
            (scope_all, scope_owner),
        )
        claimed_ids = [r["id"] for r in cur.fetchall()]
    due: list[dict[str, Any]] = []
    if claimed_ids:
        due = query_all(
            """
            SELECT en.*, s.name AS sequence_name, s.email_provider,
                   l.lead_name, l.brand_name, l.contact_email, l.service_interest, l.email_opt_out,
                   l.email_unverified, l.consent_confirmed_at,
                   l.converted_client_id AS client_id, COALESCE(u.full_name, 'StoryZenic Growth') AS owner_name
            FROM email_sequence_enrollments en
            JOIN email_sequences s ON s.id = en.sequence_id
            JOIN leads l ON l.id = en.lead_id
            LEFT JOIN users u ON u.id = l.owner_id
            WHERE en.id = ANY(%s)
            ORDER BY en.next_run_at ASC
            """,
            (claimed_ids,),
        )
    processed = 0
    sent_steps = 0
    completed = 0

    for row in due:
        addr = clean_email(row.get("contact_email"))
        if row.get("email_unverified") and not row.get("consent_confirmed_at"):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET status = 'paused', claimed_at = NULL WHERE id = %s", (row["id"],))
            continue
        if row.get("email_opt_out") or not addr or is_email_suppressed(addr):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET status = 'unsubscribed', claimed_at = NULL WHERE id = %s", (row["id"],))
            continue

        next_order = int(row.get("current_step") or 0) + 1
        step = query_one(
            "SELECT * FROM email_sequence_steps WHERE sequence_id = %s AND step_order = %s",
            (row["sequence_id"], next_order),
        )
        if not step:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET status = 'completed', claimed_at = NULL WHERE id = %s", (row["id"],))
            completed += 1
            continue

        if cap_left <= 0:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE email_sequence_enrollments SET claimed_at = NULL WHERE id = %s", (row["id"],))
            continue

        step_target = safe_http_url(step.get("target_url") or "")
        tok = "szs_" + secrets.token_urlsafe(18)
        subj = _personalized_subject(step["subject"], row, row.get("owner_name") or "", tok)
        body = render_personalized_copy(step["body_text"], row, row.get("owner_name") or "", tok, target_url=step_target)
        html_body = render_personalized_html(step["body_text"], row, row.get("owner_name") or "", tok, target_url=step_target)
        res = _dispatch_single_email(row["email_provider"], addr, subj, body, token=tok, html_body=html_body)
        ok = bool(res.get("ok"))
        deliv_status = ("simulated" if res.get("simulated") else "sent") if ok else "failed"
        err_msg = "" if ok else str(res.get("error") or "Send failed")[:240]

        if not ok:
            attempts = int(row.get("attempts") or 0) + 1
            backoff_min = min(1440, 30 * (2 ** (attempts - 1)))
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO email_deliveries
                        (sequence_id, step_order, lead_id, client_id, recipient_email, subject, provider, status, tracking_token, target_url, sent_at, error_message)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'failed', %s, %s, NOW(), %s)
                    """,
                    (row["sequence_id"], next_order, row["lead_id"], row.get("client_id"), addr, subj[:240], row["email_provider"], tok, step_target, err_msg),
                )
                register_unsubscribe_token(cur, tok, addr)
                cur.execute(
                    """
                    UPDATE email_sequence_enrollments
                    SET attempts = %s, last_error = %s, claimed_at = NULL,
                        status = CASE WHEN %s >= 5 THEN 'paused' ELSE status END,
                        next_run_at = NOW() + make_interval(mins => %s)
                    WHERE id = %s
                    """,
                    (attempts, err_msg, attempts, backoff_min, row["id"]),
                )
            processed += 1
            continue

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
                    (sequence_id, step_order, lead_id, client_id, recipient_email, subject, provider, status, tracking_token, target_url, sent_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                """,
                (row["sequence_id"], next_order, row["lead_id"], row.get("client_id"), addr, subj[:240], row["email_provider"], deliv_status, tok, step_target),
            )
            register_unsubscribe_token(cur, tok, addr)
            cur.execute(
                """
                UPDATE email_sequence_enrollments
                SET current_step = %s, status = %s, next_run_at = %s, last_sent_at = NOW(),
                    claimed_at = NULL, attempts = 0, last_error = ''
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
        sent_steps += 1
        if not res.get("simulated"):
            cap_left -= 1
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
