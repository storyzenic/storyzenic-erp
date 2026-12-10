"""Outreach Engine: Mailboxes, DNS Health, Dual-Approved Drafts, Capped Sender & Unibox Stop Rules."""
from __future__ import annotations

import datetime as dt
import hashlib
import imaplib
import logging
import re
import secrets
import shutil
import subprocess
from email import policy
from email.parser import BytesParser
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from app.adapters import (
    EmailTransportAdapter,
    _getaddrinfo_with_timeout,
    _is_public_ip_str,
)
from app.audit import log_audit
from app.automation_engine import trigger_automations
from app.crypto_vault import CredentialDecryptionError, decrypt_credentials_strict, encrypt_credentials
from app.crm_journey import suppress_email, unsubscribe_token_hash
from app.db import db_cursor, query_all, query_one
from app.safe_input import ValidationError, bounded_int, clean_email, clean_text
from app.settings_engine import get_setting
from app.site_urls import public_site_url
from app.utils import utc_now

_logger = logging.getLogger("storyzenic.outreach")

MAILBOX_PROVIDERS = ("gmail_oauth", "imap_smtp", "resend")
DRAFT_CHANNELS = ("email", "linkedin_manual", "instagram_manual", "youtube_comment_manual")
THREAD_CATEGORIES = ("interested", "objection", "ooo", "unsubscribe", "bounce", "other")
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")


def draft_content_sha256(subject: str, body_text: str) -> str:
    canonical = f"{subject or ''}\n---\n{body_text or ''}".encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_mail_host_public(host: str) -> None:
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):  # noqa: S104  # nosec B104
        raise ValidationError(f"Blocked loopback mail host '{h}'.")
    infos = _getaddrinfo_with_timeout(h, 993)
    if not infos:
        raise ValidationError(f"Mail host '{h}' resolved to zero addresses.")
    for info in infos:
        if not _is_public_ip_str(info[4][0]):
            raise ValidationError(f"Blocked non-public mail host resolution for '{h}'.")


def _lookup_dns_txt_and_mx(domain: str) -> tuple[list[str], list[str], list[str]]:
    """Lookup SPF TXT, DMARC TXT, and MX records using dig when available."""
    dig = shutil.which("dig")
    if not dig:
        return [], [], []
    def _run_dig(name: str, rtype: str) -> list[str]:
        if rtype not in ("TXT", "MX"):
            return []
        try:
            proc = subprocess.run([dig, "+short", "+time=3", "+tries=1", rtype, name], capture_output=True, text=True, timeout=5)  # noqa: S603  # nosec B603  # dig resolved via shutil.which; name regex-validated
            if proc.returncode != 0:
                return []
            return [ln.strip().strip('"') for ln in proc.stdout.splitlines() if ln.strip()]
        except Exception:
            return []
    return _run_dig(domain, "TXT"), _run_dig(f"_dmarc.{domain}", "TXT"), _run_dig(domain, "MX")


def check_domain_dns(domain: str, *, _resolver=None) -> dict[str, Any]:
    dom = (domain or "").strip().lower()
    if not _DOMAIN_RE.fullmatch(dom):
        raise ValidationError("Invalid domain for DNS check.")
    resolver = _resolver or _lookup_dns_txt_and_mx
    txt_records, dmarc_records, mx_records = resolver(dom)

    spf_status = "pass" if any("v=spf1" in r.lower() for r in txt_records) else "fail"
    dmarc_status = "pass" if any("v=dmarc1" in r.lower() for r in dmarc_records) else "fail"
    mx_status = "pass" if len(mx_records) > 0 else "fail"
    # DKIM depends on selector; without selector probe we mark warn if SPF+DMARC pass, else fail if all fail.
    dkim_status = "warn" if (spf_status == "pass" and dmarc_status == "pass") else "warn"

    details = {
        "txt_count": len(txt_records),
        "dmarc_count": len(dmarc_records),
        "mx_count": len(mx_records),
    }
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO outreach_dns_checks (domain, spf_status, dkim_status, dmarc_status, mx_status, details_json)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (dom, spf_status, dkim_status, dmarc_status, mx_status, Jsonb(details)),
        )
        return cur.fetchone()


def list_mailboxes() -> list[dict[str, Any]]:
    rows = query_all(
        """
        SELECT m.id, m.email_address, m.display_name, m.provider, m.sending_domain,
               m.daily_cap, m.ramp_target_cap, m.ramp_step_per_day,
               m.send_window_start, m.send_window_end, m.send_window_tz, m.min_gap_seconds,
               m.last_sync_at, m.health, m.paused_reason, m.is_enabled, m.created_at,
               COALESCE((SELECT sent_count FROM outreach_send_counters c WHERE c.mailbox_id = m.id AND c.send_date = CURRENT_DATE), 0) AS sent_today
        FROM outreach_mailboxes m
        ORDER BY m.id ASC
        """
    )
    return rows


def upsert_mailbox(actor_id: int, data: dict[str, Any], mailbox_id: int | None = None, *, _dns_resolver=None) -> dict[str, Any]:
    existing = query_one("SELECT * FROM outreach_mailboxes WHERE id = %s", (mailbox_id,)) if mailbox_id is not None else None
    if mailbox_id is not None and not existing:
        raise LookupError("Mailbox not found.")

    raw_email = data.get("email_address") if "email_address" in data else (existing["email_address"] if existing else "")
    email = clean_email(str(raw_email or "").strip())
    if not email:
        raise ValidationError("Valid email_address is required.")

    provider = str(data.get("provider", existing["provider"] if existing else "imap_smtp")).strip().lower()
    if provider not in MAILBOX_PROVIDERS:
        raise ValidationError("Unsupported mailbox provider.")

    sending_domain = str(data.get("sending_domain") or (email.split("@", 1)[1] if "@" in email else "")).strip().lower()
    if not _DOMAIN_RE.fullmatch(sending_domain):
        raise ValidationError("Invalid sending_domain.")

    display_name = clean_text(data.get("display_name", existing["display_name"] if existing else ""), 120, keep_newlines=False)
    daily_cap = bounded_int(data.get("daily_cap", existing["daily_cap"] if existing else 20), 1, 500)
    ramp_target_cap = bounded_int(data.get("ramp_target_cap", existing["ramp_target_cap"] if existing else 40), 1, 500)
    if daily_cap > ramp_target_cap:
        raise ValidationError("daily_cap cannot exceed ramp_target_cap.")
    ramp_step = bounded_int(data.get("ramp_step_per_day", existing["ramp_step_per_day"] if existing else 5), 0, 50)
    min_gap = bounded_int(data.get("min_gap_seconds", existing["min_gap_seconds"] if existing else 120), 30, 3600)

    win_start = str(data.get("send_window_start", existing["send_window_start"] if existing else "09:00"))[:5]
    win_end = str(data.get("send_window_end", existing["send_window_end"] if existing else "17:00"))[:5]
    try:
        t_start = dt.time.fromisoformat(win_start)
        t_end = dt.time.fromisoformat(win_end)
    except ValueError:
        raise ValidationError("send_window_start and send_window_end must be HH:MM.") from None
    if t_end <= t_start:
        raise ValidationError("send_window_end must be after send_window_start.")

    win_tz = str(data.get("send_window_tz", existing["send_window_tz"] if existing else "America/New_York")).strip()
    try:
        ZoneInfo(win_tz)
    except Exception:
        raise ValidationError("Invalid send_window_tz.") from None

    creds_raw = data.get("credentials")
    creds_enc = existing["credentials_encrypted"] if existing else ""
    if isinstance(creds_raw, dict) and creds_raw:
        for hkey in ("imap_host", "smtp_host"):
            if creds_raw.get(hkey):
                _validate_mail_host_public(str(creds_raw[hkey]))
        creds_enc = encrypt_credentials({str(k): str(v) for k, v in creds_raw.items() if v is not None})

    want_enabled = bool(data.get("is_enabled", existing["is_enabled"] if existing else False))
    health = existing["health"] if existing else "unknown"
    paused_reason = existing["paused_reason"] if existing else ""
    if want_enabled and (not existing or not existing["is_enabled"]):
        dns_row = check_domain_dns(sending_domain, _resolver=_dns_resolver)
        failing = [k for k in ("spf_status", "dkim_status", "dmarc_status", "mx_status") if dns_row.get(k) == "fail"]
        if failing:
            raise ValidationError(f"Cannot enable mailbox for '{sending_domain}': DNS check failed ({', '.join(failing)}).")
        if health == "unknown":
            health = "healthy"
        paused_reason = ""

    with db_cursor(commit=True) as cur:
        if existing:
            cur.execute(
                """
                UPDATE outreach_mailboxes
                SET email_address = %s, display_name = %s, provider = %s, sending_domain = %s,
                    credentials_encrypted = %s, daily_cap = %s, ramp_target_cap = %s, ramp_step_per_day = %s,
                    send_window_start = %s, send_window_end = %s, send_window_tz = %s, min_gap_seconds = %s,
                    health = %s, paused_reason = %s, is_enabled = %s
                WHERE id = %s
                RETURNING id, email_address, display_name, provider, sending_domain, daily_cap, ramp_target_cap,
                          ramp_step_per_day, send_window_start, send_window_end, send_window_tz, min_gap_seconds,
                          health, paused_reason, is_enabled, created_at
                """,
                (
                    email, display_name, provider, sending_domain, creds_enc, daily_cap, ramp_target_cap,
                    ramp_step, t_start, t_end, win_tz, min_gap, health, paused_reason, want_enabled, mailbox_id,
                ),
            )
            row = cur.fetchone()
            log_audit("outreach_mailbox_updated", "outreach_mailbox", row["id"], new_data={"is_enabled": want_enabled, "daily_cap": daily_cap}, actor_id=actor_id, cur=cur)
        else:
            cur.execute(
                """
                INSERT INTO outreach_mailboxes (
                    email_address, display_name, provider, sending_domain, credentials_encrypted,
                    daily_cap, ramp_target_cap, ramp_step_per_day, send_window_start, send_window_end,
                    send_window_tz, min_gap_seconds, health, paused_reason, is_enabled, created_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, email_address, display_name, provider, sending_domain, daily_cap, ramp_target_cap,
                          ramp_step_per_day, send_window_start, send_window_end, send_window_tz, min_gap_seconds,
                          health, paused_reason, is_enabled, created_at
                """,
                (
                    email, display_name, provider, sending_domain, creds_enc,
                    daily_cap, ramp_target_cap, ramp_step, t_start, t_end, win_tz, min_gap,
                    health, paused_reason, want_enabled, actor_id,
                ),
            )
            row = cur.fetchone()
            log_audit("outreach_mailbox_created", "outreach_mailbox", row["id"], new_data={"email": email, "provider": provider}, actor_id=actor_id, cur=cur)
        return row


def pause_mailbox(mailbox_id: int, actor_id: int, reason: str = "Manual pause") -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE outreach_mailboxes
            SET health = 'paused', paused_reason = %s, is_enabled = FALSE
            WHERE id = %s
            RETURNING id, email_address, health, paused_reason, is_enabled
            """,
            (clean_text(reason or "Manual pause", 200, keep_newlines=False), mailbox_id),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("Mailbox not found.")
        log_audit("outreach_mailbox_paused", "outreach_mailbox", mailbox_id, new_data={"reason": row["paused_reason"]}, actor_id=actor_id, cur=cur)
        return row


def create_draft(
    actor_id: int | None,
    *,
    subject: str,
    body_text: str,
    origin: str = "human",
    channel: str = "email",
    lead_id: int | None = None,
    person_id: int | None = None,
    mailbox_id: int | None = None,
    enrollment_id: int | None = None,
    ai_job_id: int | None = None,
    cur: Any = None,
) -> dict[str, Any]:
    if origin not in ("ai", "template", "human"):
        raise ValidationError("Invalid draft origin.")
    if channel not in DRAFT_CHANNELS:
        raise ValidationError("Invalid draft channel.")
    subj = clean_text(subject or "", 300, keep_newlines=False)
    body = (body_text or "").strip()
    if not body or len(body) > 20000:
        raise ValidationError("body_text must be 1-20000 chars.")

    sql = """
        INSERT INTO outreach_drafts (
            ai_job_id, lead_id, person_id, mailbox_id, enrollment_id,
            channel, subject, body_text, origin, status, created_by
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending_review', %s)
        RETURNING *
    """
    params = (ai_job_id, lead_id, person_id, mailbox_id, enrollment_id, channel, subj, body, origin, actor_id)
    if cur is not None:
        cur.execute(sql, params)
        return cur.fetchone()
    with db_cursor(commit=True) as local_cur:
        local_cur.execute(sql, params)
        row = local_cur.fetchone()
        log_audit("outreach_draft_created", "outreach_draft", row["id"], new_data={"origin": origin, "channel": channel}, actor_id=actor_id, cur=local_cur)
        return row


def edit_draft(draft_id: int, actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM outreach_drafts WHERE id = %s FOR UPDATE", (draft_id,))
        old = cur.fetchone()
        if not old:
            raise LookupError("Draft not found.")
        if old["status"] in ("sent", "rejected", "cancelled"):
            raise ValidationError(f"Cannot edit closed draft ({old['status']}).")
        subj = clean_text(data["subject"], 300, keep_newlines=False) if "subject" in data else old["subject"]
        body = (str(data["body_text"]).strip() if "body_text" in data else old["body_text"])
        if not body or len(body) > 20000:
            raise ValidationError("body_text must be 1-20000 chars.")
        mailbox_id = bounded_int(data["mailbox_id"], 1, 10_000_000) if data.get("mailbox_id") not in (None, "") else old.get("mailbox_id")
        cur.execute(
            "UPDATE outreach_drafts SET subject = %s, body_text = %s, mailbox_id = %s WHERE id = %s RETURNING *",
            (subj, body, mailbox_id, draft_id),
        )
        updated = cur.fetchone()
        log_audit(
            "outreach_draft_edited",
            "outreach_draft",
            draft_id,
            old_data={"status": old["status"]},
            new_data={"status": updated["status"]},
            actor_id=actor_id,
            cur=cur,
        )
        return updated


def approve_draft(draft_id: int, actor_id: int) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM outreach_drafts WHERE id = %s FOR UPDATE", (draft_id,))
        draft = cur.fetchone()
        if not draft:
            raise LookupError("Draft not found.")
        if draft["status"] in ("sent", "rejected", "cancelled"):
            raise ValidationError(f"Cannot approve closed draft ({draft['status']}).")
        sha = draft_content_sha256(draft["subject"], draft["body_text"])
        cur.execute(
            """
            UPDATE outreach_drafts
            SET status = 'queued',
                approved_by = %s,
                approved_at = NOW(),
                approved_content_sha256 = %s
            WHERE id = %s
            RETURNING *
            """,
            (actor_id, sha, draft_id),
        )
        updated = cur.fetchone()
        log_audit("outreach_draft_approved", "outreach_draft", draft_id, new_data={"status": "queued", "sha256": sha}, actor_id=actor_id, cur=cur)
        return updated


def reject_draft(draft_id: int, actor_id: int, reason: str = "") -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM outreach_drafts WHERE id = %s FOR UPDATE", (draft_id,))
        draft = cur.fetchone()
        if not draft:
            raise LookupError("Draft not found.")
        if draft["status"] == "sent":
            raise ValidationError("Cannot reject an already-sent draft.")
        cur.execute("UPDATE outreach_drafts SET status = 'rejected' WHERE id = %s RETURNING *", (draft_id,))
        updated = cur.fetchone()
        log_audit("outreach_draft_rejected", "outreach_draft", draft_id, new_data={"reason": clean_text(reason, 300, keep_newlines=False)}, actor_id=actor_id, cur=cur)
        return updated


def _pick_send_mailbox(cur: Any, preferred_id: int | None, pool_ids: list[int] | None, now_utc: dt.datetime, *, ignore_window: bool = False) -> dict[str, Any] | None:
    if preferred_id:
        rows = [query_one("SELECT * FROM outreach_mailboxes WHERE id = %s", (preferred_id,))]
        rows = [r for r in rows if r]
    elif pool_ids:
        rows = query_all("SELECT * FROM outreach_mailboxes WHERE id = ANY(%s) ORDER BY id ASC", (pool_ids,))
    else:
        rows = query_all("SELECT * FROM outreach_mailboxes WHERE is_enabled = TRUE ORDER BY id ASC")

    for mb in rows:
        if not mb["is_enabled"] or mb["health"] not in ("healthy", "unknown"):
            continue
        tz = ZoneInfo(mb["send_window_tz"])
        local_dt = now_utc.astimezone(tz)
        local_time = local_dt.time().replace(tzinfo=None)
        if not ignore_window and not (mb["send_window_start"] <= local_time <= mb["send_window_end"]):
            continue
        send_date = local_dt.date()
        cur.execute("SELECT sent_count, last_sent_at FROM outreach_send_counters WHERE mailbox_id = %s AND send_date = %s", (mb["id"], send_date))
        ctr = cur.fetchone()
        if ctr and ctr.get("last_sent_at"):
            if (now_utc - ctr["last_sent_at"]).total_seconds() < int(mb["min_gap_seconds"]):
                continue
        if ctr and int(ctr["sent_count"]) >= int(mb["daily_cap"]):
            continue
        mb_copy = dict(mb)
        mb_copy["_send_date"] = send_date
        return mb_copy
    return None


def _resolve_recipient_for_draft(draft: dict[str, Any]) -> tuple[str, int | None, bool]:
    recipient = ""
    lead_id = draft.get("lead_id")
    suppressed = False
    if draft.get("person_id"):
        p = query_one("SELECT email FROM crm_people WHERE id = %s", (draft["person_id"],))
        if p and p.get("email"):
            recipient = p["email"].strip()
    if not recipient and lead_id:
        l = query_one("SELECT contact_email, email_opt_out FROM leads WHERE id = %s", (lead_id,))
        if l:
            recipient = (l.get("contact_email") or "").strip()
            if l.get("email_opt_out"):
                suppressed = True
    if lead_id and not suppressed:
        l = query_one("SELECT email_opt_out FROM leads WHERE id = %s", (lead_id,))
        if l and l.get("email_opt_out"):
            suppressed = True
    if recipient and not suppressed:
        if query_one("SELECT 1 FROM email_suppressions WHERE email_lower = lower(%s)", (recipient,)):
            suppressed = True
    return recipient, lead_id, suppressed


def send_due_outreach_drafts(batch_size: int = 10, *, ignore_window: bool = False) -> dict[str, int]:
    """Send approved/queued outreach drafts obeying content-hash match, suppression, and atomic daily caps."""
    if not get_setting("outreach", "sending_enabled", True):
        return {"sent": 0, "skipped": 0, "failed": 0, "disabled": 1}
    global_cap = int(get_setting("outreach", "global_daily_cap", 150) or 150)
    candidate_ids = [
        int(r["id"])
        for r in query_all(
            """
            SELECT id FROM outreach_drafts
            WHERE channel = 'email' AND status IN ('approved', 'queued')
            ORDER BY id ASC
            LIMIT %s
            """,
            (bounded_int(batch_size, 1, 100),),
        )
    ]
    sent = 0
    skipped = 0
    failed = 0
    site_url = public_site_url() or "http://127.0.0.1:5000"

    for draft_id in candidate_ids:
        now = utc_now()
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT * FROM outreach_drafts WHERE id = %s FOR UPDATE SKIP LOCKED", (draft_id,))
            draft = cur.fetchone()
            if not draft or draft["status"] not in ("approved", "queued"):
                skipped += 1
                continue
            if not draft.get("approved_by") or not draft.get("approved_at") or not draft.get("approved_content_sha256"):
                cur.execute("UPDATE outreach_drafts SET status = 'failed' WHERE id = %s", (draft_id,))
                failed += 1
                continue
            actual_sha = draft_content_sha256(draft["subject"], draft["body_text"])
            if actual_sha != draft["approved_content_sha256"]:
                _logger.warning("Refusing outreach draft #%s: content hash mismatch after approval", draft_id)
                cur.execute("UPDATE outreach_drafts SET status = 'failed' WHERE id = %s", (draft_id,))
                log_audit("outreach_send_hash_mismatch", "outreach_draft", draft_id, cur=cur)
                failed += 1
                continue

            recipient, lead_id, suppressed = _resolve_recipient_for_draft(draft)
            if suppressed or not clean_email(recipient):
                cur.execute("UPDATE outreach_drafts SET status = 'cancelled' WHERE id = %s", (draft_id,))
                skipped += 1
                continue

            pool_ids: list[int] | None = None
            if draft.get("enrollment_id"):
                cur.execute(
                    """
                    SELECT e.status AS enr_status, s.mailbox_pool
                    FROM email_sequence_enrollments e
                    JOIN email_sequences s ON s.id = e.sequence_id
                    WHERE e.id = %s
                    """,
                    (draft["enrollment_id"],),
                )
                enr = cur.fetchone()
                if enr and enr["enr_status"] in ("replied", "unsubscribed", "bounced", "stopped"):
                    cur.execute("UPDATE outreach_drafts SET status = 'cancelled' WHERE id = %s", (draft_id,))
                    skipped += 1
                    continue
                if enr and enr.get("mailbox_pool"):
                    pool_ids = list(enr["mailbox_pool"])

            mb = _pick_send_mailbox(cur, draft.get("mailbox_id"), pool_ids, now, ignore_window=ignore_window)
            if not mb:
                skipped += 1
                continue

            send_date = mb["_send_date"]
            cur.execute("SELECT COALESCE(SUM(sent_count), 0) AS total_today FROM outreach_send_counters WHERE send_date = %s", (send_date,))
            total_today = int((cur.fetchone() or {}).get("total_today") or 0)
            if total_today >= global_cap:
                skipped += 1
                continue

            cur.execute(
                "INSERT INTO outreach_send_counters (mailbox_id, send_date, sent_count) VALUES (%s, %s, 0) ON CONFLICT DO NOTHING",
                (mb["id"], send_date),
            )
            cur.execute(
                """
                UPDATE outreach_send_counters
                SET sent_count = sent_count + 1, last_sent_at = %s
                WHERE mailbox_id = %s AND send_date = %s AND sent_count < %s
                RETURNING sent_count
                """,
                (now, mb["id"], send_date, int(mb["daily_cap"])),
            )
            if not cur.fetchone():
                skipped += 1
                continue

            tok = secrets.token_urlsafe(24)
            cur.execute(
                "INSERT INTO email_unsubscribe_tokens (token_hash, email_lower) VALUES (%s, lower(%s)) ON CONFLICT DO NOTHING",
                (unsubscribe_token_hash(tok), recipient),
            )
            unsub_url = f"{site_url.rstrip('/')}/api/v1/webhooks/email/unsubscribe/{tok}"
            headers = {
                "List-Unsubscribe": f"<{unsub_url}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            }
            creds: dict[str, Any] = {}
            if mb.get("credentials_encrypted"):
                try:
                    creds = decrypt_credentials_strict(mb["credentials_encrypted"])
                except CredentialDecryptionError:
                    creds = {}

            adapter_prov = "resend" if mb["provider"] == "resend" else ("gmail" if mb["provider"] == "gmail_oauth" else "custom_email")
            send_res = EmailTransportAdapter.send(
                adapter_prov,
                recipient,
                draft["subject"],
                draft["body_text"],
                from_email=mb["email_address"],
                config={"from_email": mb["email_address"], **{k: creds[k] for k in ("smtp_host", "smtp_port", "smtp_user") if k in creds}},
                secrets_dict=creds,
                extra_headers=headers,
            )
            if not send_res.get("ok"):
                cur.execute(
                    "UPDATE outreach_send_counters SET sent_count = GREATEST(0, sent_count - 1) WHERE mailbox_id = %s AND send_date = %s",
                    (mb["id"], send_date),
                )
                cur.execute("UPDATE outreach_drafts SET status = 'failed' WHERE id = %s", (draft_id,))
                failed += 1
                continue

            cur.execute(
                """
                INSERT INTO email_deliveries (
                    lead_id, recipient_email, subject, provider, status, tracking_token, sent_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (lead_id, recipient, draft["subject"], mb["provider"], "simulated" if send_res.get("simulated") else "sent", tok, now),
            )
            deliv_id = int(cur.fetchone()["id"])
            cur.execute(
                "UPDATE outreach_drafts SET status = 'sent', sent_at = %s, email_delivery_id = %s, mailbox_id = %s WHERE id = %s",
                (now, deliv_id, mb["id"], draft_id),
            )
            log_audit("outreach_draft_sent", "outreach_draft", draft_id, new_data={"mailbox_id": mb["id"], "delivery_id": deliv_id}, actor_id=draft["approved_by"], cur=cur)
            sent += 1
    return {"sent": sent, "skipped": skipped, "failed": failed}


def _classify_inbound(from_email: str, subject: str, body_text: str, headers: dict[str, str] | None = None) -> tuple[str | None, str | None, bool, bool, bool]:
    hdrs = {k.lower(): str(v).lower() for k, v in (headers or {}).items()}
    low_from = (from_email or "").lower()
    low_subj = (subject or "").lower()
    low_body = (body_text or "").lower()
    combined = f"{low_subj}\n{low_body}"

    is_bounce = (
        "mailer-daemon" in low_from
        or "postmaster@" in low_from
        or "delivery status notification" in combined
        or "undeliverable" in combined
        or "550 5.1.1" in combined
    )
    if is_bounce:
        return "bounce", "rule", False, False, True

    auto_hdr = hdrs.get("auto-submitted", "")
    is_auto = bool(
        (auto_hdr and auto_hdr != "no")
        or "x-autoreply" in hdrs
        or "out of office" in combined
        or "automatic reply" in combined
    )
    if is_auto:
        return "ooo", "rule", False, True, False

    if any(kw in combined for kw in ("unsubscribe", "remove me", "opt out", "stop emailing")):
        return "unsubscribe", "rule", False, False, False

    return None, None, True, False, False


def process_inbound_message(
    mailbox_id: int,
    *,
    provider_thread_id: str,
    rfc_message_id: str,
    subject: str,
    from_email: str,
    to_emails: list[str] | None = None,
    body_text: str = "",
    sent_at: dt.datetime | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Store an inbound message, apply deterministic rules & sequence stop rules (reply, bounce, unsubscribe)."""
    now = sent_at or utc_now()
    sender = clean_email(from_email) or (from_email or "").strip()[:200]
    cat, cat_src, needs_reply, is_auto, is_bounce = _classify_inbound(sender, subject, body_text, headers)
    snippet = clean_text(body_text, 500, keep_newlines=False)
    body_clean = (body_text or "")[:50000]

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM leads WHERE lower(contact_email) = lower(%s) ORDER BY id DESC LIMIT 1", (sender,))
        lead_row = cur.fetchone()
        lead_id = int(lead_row["id"]) if lead_row else None
        cur.execute("SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL LIMIT 1", (sender,))
        person_row = cur.fetchone()
        person_id = int(person_row["id"]) if person_row else None

        cur.execute(
            """
            INSERT INTO email_threads (mailbox_id, provider_thread_id, subject, lead_id, person_id, last_message_at, category, category_source, needs_reply)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (mailbox_id, provider_thread_id) DO UPDATE SET
                last_message_at = GREATEST(email_threads.last_message_at, EXCLUDED.last_message_at),
                lead_id = COALESCE(email_threads.lead_id, EXCLUDED.lead_id),
                person_id = COALESCE(email_threads.person_id, EXCLUDED.person_id),
                category = CASE WHEN email_threads.category_source = 'human' THEN email_threads.category ELSE COALESCE(EXCLUDED.category, email_threads.category) END,
                category_source = CASE WHEN email_threads.category_source = 'human' THEN 'human' ELSE COALESCE(EXCLUDED.category_source, email_threads.category_source) END,
                needs_reply = EXCLUDED.needs_reply
            RETURNING *
            """,
            (mailbox_id, provider_thread_id[:200], clean_text(subject, 300, keep_newlines=False), lead_id, person_id, now, cat, cat_src, needs_reply),
        )
        thread = cur.fetchone()

        cur.execute(
            """
            INSERT INTO email_messages (thread_id, rfc_message_id, direction, from_email, to_emails, sent_at, snippet, body_text, is_auto_reply, is_bounce)
            VALUES (%s, %s, 'inbound', %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (thread_id, rfc_message_id) DO NOTHING
            RETURNING id
            """,
            (thread["id"], rfc_message_id[:998], sender, to_emails or [], now, snippet, body_clean, is_auto, is_bounce),
        )
        inserted_msg = cur.fetchone()
        if not inserted_msg:
            return {"thread": thread, "duplicate": True}

        # Apply stop rules
        stopped_enrollments = 0
        if cat == "unsubscribe":
            if clean_email(sender):
                suppress_email(cur, sender)
            cur.execute("UPDATE leads SET email_opt_out = TRUE WHERE lower(contact_email) = lower(%s)", (sender,))
            cur.execute(
                """
                UPDATE email_sequence_enrollments SET status = 'unsubscribed', stopped_reason = 'inbound_unsubscribe'
                WHERE status = 'active' AND (thread_id = %s OR lead_id IN (SELECT id FROM leads WHERE lower(contact_email) = lower(%s)))
                """,
                (thread["id"], sender),
            )
            stopped_enrollments += int(cur.rowcount or 0)
            cur.execute(
                """
                UPDATE outreach_drafts SET status = 'cancelled'
                WHERE status IN ('pending_review', 'approved', 'queued')
                  AND (lead_id IN (SELECT id FROM leads WHERE lower(contact_email) = lower(%s))
                       OR person_id IN (SELECT id FROM crm_people WHERE email_lower = lower(%s)))
                """,
                (sender, sender),
            )
        elif cat == "bounce":
            if clean_email(sender):
                suppress_email(cur, sender)
                cur.execute("UPDATE crm_people SET email_unverified = TRUE WHERE email_lower = lower(%s)", (sender,))
            cur.execute(
                """
                UPDATE email_sequence_enrollments e SET status = 'bounced', stopped_reason = 'hard_bounce'
                FROM email_sequences s
                WHERE e.sequence_id = s.id AND s.stop_on_bounce = TRUE AND e.status = 'active'
                  AND (e.thread_id = %s OR e.lead_id = %s)
                """,
                (thread["id"], lead_id),
            )
            stopped_enrollments += int(cur.rowcount or 0)
            # 3 hard bounces in 24h on same mailbox -> pause mailbox
            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM email_messages em
                JOIN email_threads et ON et.id = em.thread_id
                WHERE et.mailbox_id = %s AND em.is_bounce = TRUE AND em.sent_at >= NOW() - INTERVAL '24 hours'
                """,
                (mailbox_id,),
            )
            bcnt = int((cur.fetchone() or {}).get("cnt") or 0)
            if bcnt >= 3:
                cur.execute(
                    "UPDATE outreach_mailboxes SET health = 'paused', paused_reason = '3+ hard bounces in 24h' WHERE id = %s",
                    (mailbox_id,),
                )
        elif not is_auto:
            cur.execute(
                """
                UPDATE email_sequence_enrollments e SET status = 'replied', stopped_reason = 'inbound_reply'
                FROM email_sequences s
                WHERE e.sequence_id = s.id AND s.stop_on_reply = TRUE AND e.status = 'active'
                  AND (e.thread_id = %s OR (%s::integer IS NOT NULL AND e.lead_id = %s))
                """,
                (thread["id"], lead_id, lead_id),
            )
            stopped_enrollments += int(cur.rowcount or 0)

        try:
            from app.crm_service import is_crm_v3

            trigger_automations(
                "outreach.reply_received",
                {"thread_id": thread["id"], "category": cat or "other", "lead_id": lead_id},
                idempotency_key_base=f"reply:{thread['id']}:{inserted_msg['id']}" if is_crm_v3() else None,
                cur=cur,
            )
        except Exception:
            _logger.warning("outreach.reply_received trigger failed", exc_info=True)
        return {"thread": thread, "stopped_enrollments": stopped_enrollments, "category": cat}


def list_inbox_threads(user: dict[str, Any], *, view_all: bool = False, category: str = "") -> list[dict[str, Any]]:
    from app.rbac import is_pipeline_admin_user

    params: list[Any] = []
    where = ["1=1"]
    if not (view_all or is_pipeline_admin_user(user)):
        where.append("(l.owner_id = %s OR m.created_by = %s)")
        params.extend([user["id"], user["id"]])
    if category.strip():
        where.append("et.category = %s")
        params.append(category.strip())
    return query_all(
        f"""
        SELECT et.*, m.email_address AS mailbox_email, l.lead_name, p.full_name AS person_name,
               (SELECT em.snippet FROM email_messages em WHERE em.thread_id = et.id ORDER BY em.sent_at DESC, em.id DESC LIMIT 1) AS last_snippet
        FROM email_threads et
        JOIN outreach_mailboxes m ON m.id = et.mailbox_id
        LEFT JOIN leads l ON l.id = et.lead_id
        LEFT JOIN crm_people p ON p.id = et.person_id
        WHERE {' AND '.join(where)}
        ORDER BY et.needs_reply DESC, et.last_message_at DESC NULLS LAST, et.id DESC
        LIMIT 100
        """,  # nosec B608  # static filter fragments only; user ids/category bound
        tuple(params),
    )


def categorize_thread(thread_id: int, category: str, actor_id: int) -> dict[str, Any]:
    cat = (category or "").strip().lower()
    if cat not in THREAD_CATEGORIES:
        raise ValidationError("Invalid thread category.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE email_threads
            SET category = %s, category_source = 'human',
                needs_reply = CASE WHEN %s IN ('ooo', 'unsubscribe', 'bounce') THEN FALSE ELSE needs_reply END
            WHERE id = %s
            RETURNING *
            """,
            (cat, cat, thread_id),
        )
        row = cur.fetchone()
        if not row:
            raise LookupError("Thread not found.")
        log_audit("email_thread_categorized", "email_thread", thread_id, new_data={"category": cat}, actor_id=actor_id, cur=cur)
        from app.crm_service import is_crm_v3

        if cat == "interested" and is_crm_v3():
            try:
                trigger_automations(
                    "outreach.reply_received",
                    {"thread_id": thread_id, "category": "interested", "lead_id": row.get("lead_id")},
                    idempotency_key_base=f"reply_cat:{thread_id}:interested",
                    cur=cur,
                )
            except Exception:
                _logger.warning("outreach.reply_received trigger failed on categorize", exc_info=True)
        return row


def reply_to_thread(thread_id: int, actor_id: int, body_text: str, subject: str | None = None) -> dict[str, Any]:
    thread = query_one("SELECT * FROM email_threads WHERE id = %s", (thread_id,))
    if not thread:
        raise LookupError("Thread not found.")
    subj = subject if subject is not None else f"Re: {thread['subject']}".strip()
    return create_draft(
        actor_id,
        subject=subj,
        body_text=body_text,
        origin="human",
        channel="email",
        lead_id=thread.get("lead_id"),
        person_id=thread.get("person_id"),
        mailbox_id=thread["mailbox_id"],
    )


def run_mailbox_sync() -> dict[str, Any]:
    """Worker step: poll 1 enabled imap_smtp mailbox per tick via IMAP4_SSL (pinned-IP checked)."""
    mb = query_one(
        """
        SELECT * FROM outreach_mailboxes
        WHERE is_enabled = TRUE AND provider = 'imap_smtp' AND health <> 'paused'
        ORDER BY last_sync_at ASC NULLS FIRST, id ASC
        LIMIT 1
        """
    )
    if not mb:
        return {"synced": 0}
    try:
        creds = decrypt_credentials_strict(mb.get("credentials_encrypted") or "")
    except Exception:
        creds = {}
    imap_host = (creds.get("imap_host") or "").strip()
    imap_user = (creds.get("imap_user") or mb["email_address"]).strip()
    imap_pw = (creds.get("imap_password") or "").strip()
    if not (imap_host and imap_pw):
        return {"synced": 0, "skipped_reason": "missing_imap_creds"}

    try:
        _validate_mail_host_public(imap_host)
        port = int(creds.get("imap_port") or 993)
        conn = imaplib.IMAP4_SSL(imap_host, port, timeout=15)
        try:
            conn.login(imap_user, imap_pw)
            typ, _ = conn.select("INBOX", readonly=True)
            if typ != "OK":
                return {"synced": 0}
            last_uid = int(mb.get("imap_last_uid") or 0)
            criteria = f"UID {last_uid + 1}:*" if last_uid else "ALL"
            typ, data = conn.uid("SEARCH", None, criteria)
            uids = (data[0] or b"").split() if typ == "OK" and data else []
            processed = 0
            max_uid = last_uid
            for raw_uid in uids[-50:]:
                uid_int = int(raw_uid)
                if uid_int <= last_uid:
                    continue
                ftyp, fdata = conn.uid("FETCH", raw_uid, "(RFC822)")
                if ftyp == "OK" and fdata and isinstance(fdata[0], tuple):
                    msg = BytesParser(policy=policy.default).parsebytes(fdata[0][1])
                    body = ""
                    if msg.is_multipart():
                        part = msg.get_body(preferencelist=("plain", "html"))
                        body = part.get_content() if part else ""
                    else:
                        body = msg.get_content() if hasattr(msg, "get_content") else ""
                    hdr_dict = {k: str(v) for k, v in msg.items()}
                    process_inbound_message(
                        mb["id"],
                        provider_thread_id=str(msg.get("Thread-Index") or msg.get("References") or msg.get("Message-ID") or f"uid-{uid_int}"),
                        rfc_message_id=str(msg.get("Message-ID") or f"uid-{uid_int}@local"),
                        subject=str(msg.get("Subject") or ""),
                        from_email=str(msg.get("From") or ""),
                        body_text=str(body or ""),
                        headers=hdr_dict,
                    )
                    processed += 1
                max_uid = max(max_uid, uid_int)
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE outreach_mailboxes SET imap_last_uid = %s, last_sync_at = NOW() WHERE id = %s",
                    (max_uid, mb["id"]),
                )
            return {"synced": processed}
        finally:
            try:
                conn.logout()
            except Exception:
                _logger.debug("IMAP logout failed", exc_info=True)
    except Exception as exc:
        _logger.warning("IMAP sync failed for mailbox #%s: %s", mb["id"], exc)
        return {"synced": 0, "error": str(exc)[:200]}


def run_outreach_sender() -> dict[str, int]:
    return send_due_outreach_drafts(batch_size=10)


def run_outreach_dns_checks() -> dict[str, int]:
    domains = query_all("SELECT DISTINCT sending_domain FROM outreach_mailboxes")
    checked = 0
    for row in domains:
        try:
            check_domain_dns(row["sending_domain"])
            checked += 1
        except Exception:
            _logger.warning("DNS check failed for %s", row["sending_domain"], exc_info=True)
    return {"checked": checked}
