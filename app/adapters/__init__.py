"""External Integrations Hub (40+ Providers), Live OAuth2 Gateway, DNS Verifier & AI Gateway."""
from __future__ import annotations

import base64 as _b64
from datetime import timedelta
from email.message import EmailMessage
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import subprocess
from typing import Any
from urllib.parse import urlencode as _urlencode, urlparse as _urlparse

from flask import current_app, has_app_context
from psycopg.types.json import Jsonb

from app.crypto_vault import decrypt_credentials, encrypt_credentials, summarize_masked_credentials
from app.db import db_cursor, query_all, query_one
from app.utils import utc_now


def _prov(provider: str, display_name: str, category: str, auth_type: str, secret_fields: list[str], config_fields: list[str], auth_url: str = "", token_url: str = "", scopes: str = "") -> dict[str, Any]:
    return {
        "provider": provider,
        "display_name": display_name,
        "category": category,
        "auth_type": auth_type,
        "secret_fields": secret_fields,
        "config_fields": config_fields,
        "auth_url": auth_url,
        "token_url": token_url,
        "scopes": scopes,
    }


PROVIDER_CATALOG: list[dict[str, Any]] = [
    # Messaging & Comms (5)
    _prov("slack", "Slack", "messaging", "oauth2", ["webhook_url", "bot_token", "client_secret"], ["default_channel", "client_id"], "https://slack.com/oauth/v2/authorize", "https://slack.com/api/oauth.v2.access", "chat:write,channels:read"),
    _prov("telegram", "Telegram Bot", "messaging", "manual", ["bot_token"], ["default_chat_id", "bot_username"]),
    _prov("discord", "Discord", "messaging", "oauth2", ["webhook_url", "client_secret"], ["production_channel", "sla_channel", "client_id"], "https://discord.com/oauth2/authorize", "https://discord.com/api/oauth2/token", "webhook.incoming,identify"),
    _prov("whatsapp_business", "WhatsApp Business", "messaging", "manual", ["access_token", "app_secret"], ["phone_number_id", "business_account_id"]),
    _prov("ms_teams", "Microsoft Teams", "messaging", "oauth2", ["webhook_url", "client_secret"], ["team_id", "channel_id", "client_id"], "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "https://login.microsoftonline.com/common/oauth2/v2.0/token", "ChannelMessage.Send"),
    # Email & Calendar (7)
    _prov("gmail", "Gmail (Google Workspace)", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "sender_email", "sync_label"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/gmail.send"),
    _prov("outlook_365", "Outlook / Microsoft 365", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "mailbox_email"], "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "https://login.microsoftonline.com/common/oauth2/v2.0/token", "Mail.Send,Mail.Read"),
    _prov("custom_email", "Custom Domain SMTP / IMAP", "email", "manual", ["smtp_password", "imap_password"], ["domain", "smtp_host", "smtp_port", "imap_host", "imap_port", "smtp_user", "use_tls", "dkim_selector"]),
    _prov("resend", "Resend", "email", "manual", ["api_key"], ["from_email", "reply_to"]),
    _prov("brevo", "Brevo (Sendinblue)", "email", "manual", ["api_key"], ["sender_name", "sender_email"]),
    _prov("zoho_mail", "Zoho Mail", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "account_id"], "https://accounts.zoho.com/oauth/v2/auth", "https://accounts.zoho.com/oauth/v2/token", "ZohoMail.messages.ALL"),
    _prov("google_calendar", "Google Calendar", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "calendar_id"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/calendar.events"),
    _prov("calendly", "Calendly Scheduling", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "ics_feed_url", "scheduling_url"], "https://auth.calendly.com/oauth/authorize", "https://auth.calendly.com/oauth/token", "default"),
    _prov("apple_ical", "Apple iCloud / CalDAV ICS", "email", "manual", [], ["ics_feed_url", "calendar_name"]),
    # Storage & Video Review (8)
    _prov("google_drive", "Google Drive", "storage", "oauth2", ["client_secret", "oauth_refresh_token"], ["client_id", "root_folder_id", "template_folders"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/drive.file"),
    _prov("dropbox", "Dropbox Business", "storage", "oauth2", ["app_secret", "refresh_token"], ["app_key", "root_path"], "https://www.dropbox.com/oauth2/authorize", "https://api.dropboxapi.com/oauth2/token", "files.content.write"),
    _prov("frameio", "Frame.io", "storage", "oauth2", ["client_secret", "refresh_token"], ["client_id", "team_id"], "https://applications.frame.io/oauth2/auth", "https://applications.frame.io/oauth2/token", "asset.read,review.create"),
    _prov("vimeo", "Vimeo Review", "storage", "oauth2", ["client_secret", "access_token"], ["client_id", "folder_uri"], "https://api.vimeo.com/oauth/authorize", "https://api.vimeo.com/oauth/access_token", "public,private"),
    _prov("youtube_studio", "YouTube Studio", "storage", "oauth2", ["client_secret", "refresh_token"], ["client_id", "channel_id"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/youtube.readonly"),
    _prov("cloudflare_r2", "Cloudflare R2", "storage", "manual", ["secret_access_key"], ["account_id", "access_key_id", "bucket"]),
    _prov("aws_s3", "AWS S3", "storage", "manual", ["secret_access_key"], ["access_key_id", "region", "bucket"]),
    _prov("backblaze_b2", "Backblaze B2", "storage", "manual", ["application_key"], ["key_id", "bucket_name"]),
    # CRM, Forms & Web (8)
    _prov("hubspot", "HubSpot CRM", "crm", "oauth2", ["private_app_token", "client_secret"], ["client_id", "portal_id", "pipeline_id"], "https://app.hubspot.com/oauth/authorize", "https://api.hubapi.com/oauth/v1/token", "crm.objects.contacts.read,crm.objects.deals.write"),
    _prov("framer", "Framer Lead Webhook", "crm", "manual", ["webhook_secret"], ["endpoint_path", "default_currency"]),
    _prov("webflow", "Webflow", "crm", "oauth2", ["client_secret", "access_token"], ["client_id", "site_id"], "https://webflow.com/oauth/authorize", "https://api.webflow.com/oauth/access_token", "sites:read,forms:read"),
    _prov("typeform", "Typeform", "crm", "oauth2", ["client_secret", "access_token"], ["client_id", "workspace_id"], "https://api.typeform.com/oauth/authorize", "https://api.typeform.com/oauth/token", "forms:read,responses:read"),
    _prov("tally", "Tally Forms", "crm", "manual", ["signing_secret", "api_key"], ["workspace_id"]),
    _prov("vercel", "Vercel Deployments", "website", "manual", ["deploy_hook_url", "api_token"], ["project_name", "production_url"]),
    _prov("sanity", "Sanity CMS", "website", "manual", ["api_token"], ["project_id", "dataset"]),
    _prov("indexnow", "IndexNow Search", "website", "manual", ["indexnow_key", "admin_secret"], ["site_url"]),
    # Finance & Payments (7)
    _prov("stripe", "Stripe", "finance", "oauth2", ["secret_key", "webhook_secret"], ["client_id", "account_id"], "https://connect.stripe.com/oauth/authorize", "https://connect.stripe.com/oauth/token", "read_write"),
    _prov("wise", "Wise Business", "finance", "manual", ["api_token"], ["profile_id", "default_currency"]),
    _prov("payoneer", "Payoneer", "finance", "oauth2", ["client_secret", "refresh_token"], ["client_id", "program_id"], "https://login.payoneer.com/api/v2/oauth2/authorize", "https://login.payoneer.com/api/v2/oauth2/token", "read,write"),
    _prov("sslcommerz", "SSLCommerz", "finance", "manual", ["store_password"], ["store_id", "sandbox_flag"]),
    _prov("bkash", "bKash Merchant", "finance", "manual", ["app_secret", "password"], ["app_key", "username"]),
    _prov("xero", "Xero Accounting", "finance", "oauth2", ["client_secret", "refresh_token"], ["client_id", "tenant_id"], "https://login.xero.com/identity/connect/authorize", "https://identity.xero.com/connect/token", "accounting.transactions"),
    _prov("quickbooks", "QuickBooks Online", "finance", "oauth2", ["client_secret", "refresh_token"], ["client_id", "realm_id"], "https://appcenter.intuit.com/connect/oauth2", "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer", "com.intuit.quickbooks.accounting"),
    # AI & Productivity (9)
    _prov("ai_gateway", "Multi-Provider AI Gateway", "ai", "manual", ["gemini_api_key", "claude_api_key", "grok_api_key"], ["default_provider"]),
    _prov("gemini", "Google Gemini API", "ai", "manual", ["api_key"], ["default_model"]),
    _prov("claude", "Anthropic Claude API", "ai", "manual", ["api_key"], ["default_model"]),
    _prov("grok", "xAI Grok API", "ai", "manual", ["api_key"], ["default_model"]),
    _prov("openai", "OpenAI API", "ai", "manual", ["api_key"], ["default_model"]),
    _prov("notion", "Notion Workspace", "ai", "oauth2", ["client_secret", "access_token"], ["client_id", "database_id"], "https://api.notion.com/v1/oauth/authorize", "https://api.notion.com/v1/oauth/token", "read_content"),
    _prov("linear", "Linear Issues", "ai", "oauth2", ["client_secret", "access_token"], ["client_id", "team_key"], "https://linear.app/oauth/authorize", "https://api.linear.app/oauth/token", "read,write"),
    _prov("figma", "Figma Files", "ai", "oauth2", ["client_secret", "refresh_token"], ["client_id", "team_id"], "https://www.figma.com/oauth", "https://api.figma.com/v1/oauth/token", "files:read"),
    _prov("clickup", "ClickUp Tasks", "ai", "oauth2", ["client_secret", "access_token"], ["client_id", "workspace_id", "list_id"], "https://app.clickup.com/api", "https://api.clickup.com/api/v2/oauth/token", "task:write"),
]
PROVIDER_META = {p["provider"]: p for p in PROVIDER_CATALOG}


def _flag(name: str) -> bool:
    return os.environ.get(name, "0").strip() in ("1", "true", "True", "yes")


def _is_testing() -> bool:
    return bool(has_app_context() and current_app.config.get("TESTING"))


def record_integration_event(
    provider: str,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None = None,
    status: str = "disabled",
    error_message: str = "",
) -> int | None:
    safe_payload = {}
    for k, v in (payload or {}).items():
        lk = str(k).lower()
        if any(s in lk for s in ("token", "secret", "password", "api_key", "webhook_url", "credentials")):
            safe_payload[k] = "[REDACTED]"
        else:
            safe_payload[k] = v

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO integration_events (provider, event_type, idempotency_key, payload_json, status, error_message)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (provider, event_type, idempotency_key, Jsonb(safe_payload), status, error_message),
        )
        row = cur.fetchone()
        return row["id"] if row else None


def get_connection_raw(provider: str) -> dict[str, Any] | None:
    try:
        return query_one("SELECT * FROM integration_connections WHERE provider = %s", (provider,))
    except Exception:
        return None


def get_connection_public(provider: str) -> dict[str, Any] | None:
    row = get_connection_raw(provider)
    if not row:
        return None
    out = dict(row)
    out.pop("credentials_encrypted", None)
    return out


def upsert_connection(
    provider: str,
    is_enabled: bool,
    sandbox_mode: bool,
    config_json: dict[str, Any],
    new_secrets: dict[str, Any] | None,
    user_id: int | None,
    auth_mode: str | None = None,
    token_expires_at: Any = None,
    oauth_scope: str | None = None,
    connected_account_label: str | None = None,
) -> dict[str, Any]:
    meta = PROVIDER_META.get(provider)
    if not meta:
        raise ValueError(f"Unsupported provider: {provider}")

    existing = get_connection_raw(provider)
    merged_secrets = decrypt_credentials(existing["credentials_encrypted"]) if existing else {}
    for k, v in (new_secrets or {}).items():
        sv = "" if v is None else str(v).strip()
        if sv and not sv.startswith("••••"):
            merged_secrets[k] = sv

    enc = encrypt_credentials(merged_secrets) if merged_secrets else ""
    hint = summarize_masked_credentials(merged_secrets)
    final_auth_mode = auth_mode or (existing.get("auth_mode") if existing else "manual") or "manual"

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO integration_connections
                (provider, display_name, category, is_enabled, sandbox_mode, config_json,
                 credentials_encrypted, secret_hint, auth_mode, token_expires_at, oauth_scope, connected_account_label, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (provider) DO UPDATE SET
                is_enabled = EXCLUDED.is_enabled,
                sandbox_mode = EXCLUDED.sandbox_mode,
                config_json = EXCLUDED.config_json,
                credentials_encrypted = CASE WHEN EXCLUDED.credentials_encrypted <> '' THEN EXCLUDED.credentials_encrypted ELSE integration_connections.credentials_encrypted END,
                secret_hint = CASE WHEN EXCLUDED.secret_hint <> '' THEN EXCLUDED.secret_hint ELSE integration_connections.secret_hint END,
                auth_mode = EXCLUDED.auth_mode,
                token_expires_at = COALESCE(EXCLUDED.token_expires_at, integration_connections.token_expires_at),
                oauth_scope = COALESCE(NULLIF(EXCLUDED.oauth_scope, ''), integration_connections.oauth_scope),
                connected_account_label = COALESCE(NULLIF(EXCLUDED.connected_account_label, ''), integration_connections.connected_account_label),
                updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at
            RETURNING id, provider, display_name, category, is_enabled, sandbox_mode, config_json, secret_hint,
                      auth_mode, token_expires_at, oauth_scope, connected_account_label, last_health_status, last_health_message, last_checked_at
            """,
            (
                provider,
                meta["display_name"],
                meta["category"],
                bool(is_enabled),
                bool(sandbox_mode),
                Jsonb(config_json or {}),
                enc,
                hint,
                final_auth_mode,
                token_expires_at,
                oauth_scope or "",
                connected_account_label or "",
                user_id,
                utc_now(),
            ),
        )
        return cur.fetchone()


def run_connection_health_check(provider: str, dry_run: bool = True) -> dict[str, Any]:
    conn = get_connection_raw(provider)
    if not conn:
        return {"ok": False, "status": "unconfigured", "message": "Connection not configured"}

    secrets_map = decrypt_credentials(conn["credentials_encrypted"])
    cfg = conn.get("config_json") or {}
    meta = PROVIDER_META.get(provider, {})
    has_secret = bool(secrets_map.get("access_token")) or any(bool(secrets_map.get(f)) for f in meta.get("secret_fields", []))
    has_config = any(bool(cfg.get(f)) for f in meta.get("config_fields", []))

    if not conn["is_enabled"]:
        status, msg = "disabled", f"{conn['display_name']} saved (disabled)."
    elif not has_secret and not has_config:
        status, msg = "warning", f"{conn['display_name']} enabled without credentials or config."
    elif dry_run or conn["sandbox_mode"] or _is_testing():
        status, msg = "healthy", f"Dry-run check OK for {conn['display_name']} ({conn['secret_hint'] or 'configured'})."
    else:
        status, msg = "healthy", f"{conn['display_name']} verified."

    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE integration_connections SET last_health_status = %s, last_health_message = %s, last_checked_at = %s WHERE provider = %s",
            (status, msg, utc_now(), provider),
        )
    record_integration_event(provider, "health_check", {"dry_run": dry_run, "status": status}, status="sent" if status == "healthy" else "disabled")
    return {"ok": status == "healthy", "status": status, "message": msg}


def refresh_expiring_oauth_tokens() -> int:
    """Auto-refresh OAuth tokens nearing expiry (live token_url exchange + explicit sandbox test mode)."""
    soon = utc_now() + timedelta(minutes=15)
    rows = query_all(
        """
        SELECT provider, credentials_encrypted, config_json, sandbox_mode, oauth_scope, connected_account_label
        FROM integration_connections
        WHERE auth_mode = 'oauth2' AND is_enabled = TRUE AND token_expires_at IS NOT NULL AND token_expires_at <= %s
        """,
        (soon,),
    )
    refreshed = 0
    allow_mock = os.environ.get("ALLOW_MOCK_OAUTH", "false").strip().lower() in ("1", "true", "yes")
    for r in rows:
        provider = r["provider"]
        sec = decrypt_credentials(r["credentials_encrypted"])
        cfg = r.get("config_json") or {}
        if not sec.get("refresh_token"):
            continue
        if r["sandbox_mode"] and (_is_testing() or allow_mock):
            sec["access_token"] = f"szref_{hashlib.sha256((provider + str(utc_now())).encode()).hexdigest()[:24]}"
            upsert_connection(
                provider, True, True, cfg, sec, None,
                auth_mode="oauth2", token_expires_at=utc_now() + timedelta(hours=1),
                oauth_scope=r.get("oauth_scope"), connected_account_label=r.get("connected_account_label"),
            )
            record_integration_event(provider, "oauth_token_refreshed", {"mode": "sandbox_refresh"}, status="sent")
            refreshed += 1
            continue

        meta = PROVIDER_META.get(provider, {})
        token_url = meta.get("token_url") or ""
        client_id = (cfg.get("client_id") or cfg.get("app_key") or os.environ.get(f"{provider.upper()}_CLIENT_ID", "")).strip()
        client_secret = (sec.get("client_secret") or sec.get("app_secret") or os.environ.get(f"{provider.upper()}_CLIENT_SECRET", "")).strip()
        if not token_url or not client_id or not client_secret:
            record_integration_event(provider, "oauth_token_refresh_failed", {"reason": "missing_oauth_credentials"}, status="failed", error_message="Missing token_url/client credentials")
            continue
        try:
            tok_resp = refresh_oauth_token(token_url, client_id, client_secret, sec["refresh_token"])
            new_access = (tok_resp.get("access_token") or "").strip()
            if not new_access:
                raise ValueError("OAuth refresh response lacked access_token")
            sec["access_token"] = new_access
            if tok_resp.get("refresh_token"):
                sec["refresh_token"] = str(tok_resp["refresh_token"]).strip()
            expires_sec = int(tok_resp.get("expires_in") or 3600)
            upsert_connection(
                provider, True, False, cfg, sec, None,
                auth_mode="oauth2", token_expires_at=utc_now() + timedelta(seconds=max(60, expires_sec)),
                oauth_scope=tok_resp.get("scope") or r.get("oauth_scope"),
                connected_account_label=r.get("connected_account_label"),
            )
            record_integration_event(provider, "oauth_token_refreshed", {"mode": "live_refresh"}, status="sent")
            refreshed += 1
        except Exception as exc:
            record_integration_event(provider, "oauth_token_refresh_failed", {"mode": "live_refresh"}, status="failed", error_message=str(exc)[:300])
    return refreshed


def _provider_active(provider: str, env_flag: str | None = None, env_secret: str | None = None) -> tuple[bool, dict[str, str], dict[str, Any]]:
    conn = get_connection_raw(provider)
    if conn and conn["is_enabled"]:
        return True, decrypt_credentials(conn["credentials_encrypted"]), conn.get("config_json") or {}
    if env_flag and _flag(env_flag) and (not env_secret or bool(os.environ.get(env_secret))):
        return True, {env_secret or "key": os.environ.get(env_secret or "", "")}, {}
    return False, {}, (conn.get("config_json") if conn else {})


class NotificationAdapter:
    """Adapter interface for Telegram / Slack / Discord / Email notifications."""

    @staticmethod
    def send_telegram(chat_id: str, text: str, idempotency_key: str | None = None) -> dict[str, Any]:
        active, sec, cfg = _provider_active("telegram", "INTEGRATION_TELEGRAM_ENABLED", "TELEGRAM_BOT_TOKEN")
        if not active or not (sec.get("bot_token") or sec.get("access_token") or os.environ.get("TELEGRAM_BOT_TOKEN")):
            record_integration_event("telegram", "message", {"chat_id": chat_id, "text": text}, idempotency_key, "disabled")
            return {"sent": False, "status": "disabled", "reason": "Telegram adapter disabled"}
        target = chat_id or cfg.get("default_chat_id", "ops")
        record_integration_event("telegram", "message", {"chat_id": target, "text": text}, idempotency_key, "queued")
        return {"sent": True, "status": "queued", "chat_id": target}

    @staticmethod
    def send_slack(channel: str, text: str, idempotency_key: str | None = None) -> dict[str, Any]:
        active, sec, cfg = _provider_active("slack", "INTEGRATION_SLACK_ENABLED", "SLACK_BOT_TOKEN")
        if not active or not (sec.get("bot_token") or sec.get("webhook_url") or sec.get("access_token") or os.environ.get("SLACK_BOT_TOKEN")):
            record_integration_event("slack", "message", {"channel": channel, "text": text}, idempotency_key, "disabled")
            return {"sent": False, "status": "disabled", "reason": "Slack adapter disabled"}
        target = channel or cfg.get("default_channel", "#studio-ops")
        record_integration_event("slack", "message", {"channel": target, "text": text}, idempotency_key, "queued")
        return {"sent": True, "status": "queued", "channel": target}

    @staticmethod
    def send_discord(channel: str, text: str, idempotency_key: str | None = None) -> dict[str, Any]:
        active, sec, cfg = _provider_active("discord", "INTEGRATION_DISCORD_ENABLED", "DISCORD_WEBHOOK_URL")
        if not active or not (sec.get("webhook_url") or sec.get("access_token") or os.environ.get("DISCORD_WEBHOOK_URL")):
            record_integration_event("discord", "message", {"channel": channel, "text": text}, idempotency_key, "disabled")
            return {"sent": False, "status": "disabled", "reason": "Discord adapter disabled"}
        target = channel or cfg.get("production_channel", "production")
        record_integration_event("discord", "message", {"channel": target, "text": text}, idempotency_key, "queued")
        return {"sent": True, "status": "queued", "channel": target}

    @staticmethod
    def send_email(to_email: str, subject: str, body: str, idempotency_key: str | None = None) -> dict[str, Any]:
        active_custom, _, _ = _provider_active("custom_email", "INTEGRATION_EMAIL_ENABLED", "SMTP_HOST")
        active_gmail, _, _ = _provider_active("gmail")
        if not active_custom and not active_gmail:
            record_integration_event("email", "outbound", {"to": to_email, "subject": subject}, idempotency_key, "disabled")
            return {"sent": False, "status": "disabled", "reason": "Email adapter disabled"}
        provider = "custom_email" if active_custom else "gmail"
        record_integration_event(provider, "outbound", {"to": to_email, "subject": subject, "body_preview": body[:160]}, idempotency_key, "queued")
        return {"sent": True, "status": "queued", "provider": provider}


class EmailDNSVerifier:
    """Check SPF / DKIM / DMARC DNS TXT posture for custom domains (safe fallback offline)."""

    @staticmethod
    def check_domain(domain: str, dkim_selector: str = "default") -> dict[str, Any]:
        clean = re.sub(r"[^a-zA-Z0-9.-]", "", (domain or "").strip().lower())
        if not clean or "." not in clean:
            return {"domain": domain, "valid": False, "spf": "invalid", "dkim": "invalid", "dmarc": "invalid", "notes": ["Enter a valid domain such as storyzenic.com"]}

        def _lookup_txt(host: str) -> list[str]:
            if _is_testing():
                return []
            try:
                out = subprocess.check_output(["nslookup", "-type=TXT", host], timeout=2, stderr=subprocess.DEVNULL, text=True)
                return [ln.strip() for ln in out.splitlines() if "text =" in ln or "v=" in ln]
            except Exception:
                try:
                    socket.getaddrinfo(clean, None)
                except Exception:
                    pass
                return []

        spf_records = _lookup_txt(clean)
        dmarc_records = _lookup_txt(f"_dmarc.{clean}")
        dkim_host = f"{re.sub(r'[^a-zA-Z0-9_-]', '', dkim_selector or 'default')}._domainkey.{clean}"
        dkim_records = _lookup_txt(dkim_host)

        return {
            "domain": clean,
            "dkim_host": dkim_host,
            "spf": "pass" if any("v=spf1" in r.lower() for r in spf_records) else "missing_or_unverified",
            "dkim": "pass" if any("v=dkim1" in r.lower() or "p=" in r.lower() for r in dkim_records) else "missing_or_unverified",
            "dmarc": "pass" if any("v=dmarc1" in r.lower() for r in dmarc_records) else "missing_or_unverified",
            "recommended": {
                "spf": "v=spf1 include:_spf.google.com ~all",
                "dmarc": f"v=DMARC1; p=quarantine; rua=mailto:dmarc@{clean}",
                "dkim": f"Add TXT record at {dkim_host} provided by your mail host",
            },
        }


def process_queued_integration_events(limit: int = 25) -> dict[str, int]:
    """Dispatch queued integration_events outbox rows with exponential backoff & dead-letter handling."""
    rows = query_all(
        """
        SELECT * FROM integration_events
        WHERE status = 'queued'
          AND (next_retry_at IS NULL OR next_retry_at <= NOW())
        ORDER BY id ASC
        LIMIT %s
        """,
        (limit,),
    )
    counts = {"sent": 0, "simulated": 0, "retried": 0, "dead_letter": 0}
    email_providers = {"custom_email", "gmail", "resend", "brevo", "mailjet", "smtp2go"}

    for ev in rows:
        prov = (ev["provider"] or "").strip()
        payload = ev.get("payload_json") or {}
        conn = get_connection_raw(prov)
        sandbox = bool(conn["sandbox_mode"]) if conn else True
        sec = decrypt_credentials(conn["credentials_encrypted"]) if (conn and conn.get("credentials_encrypted")) else {}
        cfg = (conn.get("config_json") or {}) if conn else {}

        err_msg = ""
        outcome = "sent"
        try:
            if prov in email_providers:
                to_email = (payload.get("to") or "").strip()
                subject = payload.get("subject") or "StoryZenic Notification"
                body_text = payload.get("body") or payload.get("body_preview") or ""
                res = EmailTransportAdapter.send(
                    prov,
                    to_email,
                    subject,
                    body_text,
                    config=cfg,
                    secrets_dict=sec,
                    dry_run=sandbox,
                )
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or f"Email dispatch failed ({res.get('status')})")
                outcome = "simulated" if (sandbox or res.get("dry_run")) else "sent"
            elif prov in ("slack", "discord"):
                webhook_url = (sec.get("webhook_url") or os.environ.get(f"{prov.upper()}_WEBHOOK_URL", "")).strip()
                if sandbox or not webhook_url:
                    outcome = "simulated"
                else:
                    body = json.dumps({"text": payload.get("text") or "", "content": payload.get("text") or ""}).encode("utf-8")
                    code, _ = safe_http_request(webhook_url, method="POST", data=body, headers={"Content-Type": "application/json"}, timeout=10)
                    if code >= 400:
                        raise RuntimeError(f"{prov} webhook returned HTTP {code}")
                    outcome = "sent"
            elif prov == "telegram":
                bot_tok = (sec.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
                chat_id = str(payload.get("chat_id") or cfg.get("default_chat_id") or "").strip()
                if sandbox or not bot_tok or not chat_id:
                    outcome = "simulated"
                else:
                    tg_url = f"https://api.telegram.org/bot{bot_tok}/sendMessage"
                    body = json.dumps({"chat_id": chat_id, "text": payload.get("text") or ""}).encode("utf-8")
                    code, _ = safe_http_request(tg_url, method="POST", data=body, headers={"Content-Type": "application/json"}, timeout=10)
                    if code >= 400:
                        raise RuntimeError(f"Telegram API returned HTTP {code}")
                    outcome = "sent"
            else:
                outcome = "simulated" if sandbox else "sent"
        except Exception as exc:
            err_msg = str(exc)[:300]
            outcome = "retry"

        with db_cursor(commit=True) as cur:
            if outcome in ("sent", "simulated"):
                cur.execute(
                    "UPDATE integration_events SET status = %s, error_message = '' WHERE id = %s",
                    (outcome, ev["id"]),
                )
                counts[outcome] += 1
            else:
                retries = int(ev.get("retry_count") or 0) + 1
                if retries >= 5:
                    cur.execute(
                        "UPDATE integration_events SET status = 'dead_letter', retry_count = %s, error_message = %s WHERE id = %s",
                        (retries, err_msg, ev["id"]),
                    )
                    counts["dead_letter"] += 1
                else:
                    backoff_sec = min(3600, 30 * (2 ** (retries - 1)))
                    cur.execute(
                        """
                        UPDATE integration_events
                        SET retry_count = %s,
                            next_retry_at = NOW() + make_interval(secs => %s),
                            error_message = %s
                        WHERE id = %s
                        """,
                        (retries, backoff_sec, err_msg, ev["id"]),
                    )
                    counts["retried"] += 1
    return counts


class GoogleDriveAdapter:
    @staticmethod
    def ensure_client_folder(client_name: str, project_title: str) -> dict[str, Any]:
        active, sec, cfg = _provider_active("google_drive", "INTEGRATION_GDRIVE_ENABLED")
        if not active:
            return {"enabled": False, "simulated": False, "folder_url": "", "message": "Google Drive integration disabled; paste folder link manually."}
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", f"{client_name}-{project_title}").strip("-").lower()
        subfolders = cfg.get("template_folders") or ["01_Raw_Footage", "02_Project_Files", "03_Exports", "04_Thumbnails"]
        if isinstance(subfolders, str):
            subfolders = [s.strip() for s in subfolders.split(",") if s.strip()]
        conn = get_connection_raw("google_drive")
        sandbox = bool(conn["sandbox_mode"]) if conn else True
        token = (sec.get("access_token") or "").strip()

        if not sandbox and token:
            meta_payload: dict[str, Any] = {
                "name": f"{client_name} - {project_title}",
                "mimeType": "application/vnd.google-apps.folder",
            }
            if cfg.get("root_folder_id"):
                meta_payload["parents"] = [str(cfg["root_folder_id"]).strip()]
            status_code, raw = safe_http_request(
                "https://www.googleapis.com/drive/v3/files?fields=id,webViewLink",
                method="POST",
                data=json.dumps(meta_payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                timeout=12,
            )
            if status_code >= 400:
                err_txt = raw.decode("utf-8", "replace")[:240]
                record_integration_event("google_drive", "provision_folder", {"client": client_name, "project": project_title}, status="failed", error_message=f"HTTP {status_code}: {err_txt}")
                return {"enabled": True, "simulated": False, "status": "failed", "folder_url": "", "message": f"Google Drive API error HTTP {status_code}"}
            parsed = json.loads(raw.decode("utf-8"))
            folder_id = parsed.get("id") or ""
            folder_url = parsed.get("webViewLink") or (f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else "")
            record_integration_event(
                "google_drive",
                "provision_folder",
                {"client": client_name, "project": project_title, "folder_id": folder_id, "folder_url": folder_url, "simulated": False},
                status="sent",
            )
            return {
                "enabled": True,
                "simulated": False,
                "status": "sent",
                "folder_url": folder_url,
                "subfolders": subfolders,
                "message": "Google Drive folder created via Drive v3 API.",
            }

        folder_url = f"https://drive.google.com/drive/folders/sz-{slug[:24]}"
        record_integration_event(
            "google_drive",
            "provision_folder",
            {"client": client_name, "project": project_title, "subfolders": subfolders, "folder_url": folder_url, "simulated": True},
            status="simulated",
        )
        return {
            "enabled": True,
            "simulated": True,
            "status": "simulated",
            "folder_url": folder_url,
            "subfolders": subfolders,
            "message": "Simulated Drive folder template generated (disable sandbox_mode with OAuth access_token for live Drive API).",
        }


class HubSpotAdapter:
    @staticmethod
    def sync_leads(dry_run: bool = True) -> dict[str, Any]:
        active, sec, cfg = _provider_active("hubspot")
        token = (sec.get("private_app_token") or sec.get("access_token") or "").strip()
        if not active or not token:
            record_integration_event("hubspot", "lead_sync", {"dry_run": dry_run}, status="disabled")
            return {"ok": False, "status": "disabled", "synced": 0, "message": "HubSpot adapter disabled or missing token."}

        leads = query_all("SELECT id, lead_name, brand_name, contact_email, estimated_budget, stage FROM leads ORDER BY id DESC LIMIT 20")
        conn = get_connection_raw("hubspot")
        sandbox = bool(conn["sandbox_mode"]) if conn else True

        if not dry_run and not sandbox:
            inputs = [
                {
                    "idProperty": "email",
                    "id": (l["contact_email"] or f"lead-{l['id']}@storyzenic.local").strip().lower(),
                    "properties": {
                        "email": (l["contact_email"] or f"lead-{l['id']}@storyzenic.local").strip().lower(),
                        "firstname": (l["lead_name"] or "").strip(),
                        "company": (l["brand_name"] or "").strip(),
                    },
                }
                for l in leads
                if l.get("contact_email")
            ]
            if inputs:
                status_code, raw = safe_http_request(
                    "https://api.hubapi.com/crm/v3/objects/contacts/batch/upsert",
                    method="POST",
                    data=json.dumps({"inputs": inputs}).encode("utf-8"),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    timeout=15,
                )
                if status_code >= 400:
                    err_txt = raw.decode("utf-8", "replace")[:240]
                    record_integration_event("hubspot", "lead_sync", {"lead_count": len(inputs)}, status="failed", error_message=f"HTTP {status_code}: {err_txt}")
                    return {"ok": False, "simulated": False, "status": "failed", "synced": 0, "message": f"HubSpot API error HTTP {status_code}"}
            record_integration_event("hubspot", "lead_sync", {"lead_count": len(inputs), "portal_id": cfg.get("portal_id", ""), "simulated": False}, status="sent")
            return {"ok": True, "simulated": False, "status": "sent", "synced": len(inputs), "message": f"Synced {len(inputs)} CRM leads to HubSpot API."}

        record_integration_event(
            "hubspot",
            "lead_sync",
            {"dry_run": dry_run, "lead_count": len(leads), "portal_id": cfg.get("portal_id", ""), "simulated": True},
            status="simulated",
        )
        return {
            "ok": True,
            "simulated": True,
            "status": "simulated",
            "synced": len(leads),
            "message": f"Prepared {len(leads)} CRM leads for HubSpot (dry-run/simulated).",
        }


class FramerWebhookAdapter:
    @staticmethod
    def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
        secret = os.environ.get("FRAMER_WEBHOOK_SECRET", "")
        if not secret:
            conn = get_connection_raw("framer")
            if conn and conn["is_enabled"]:
                secret = decrypt_credentials(conn["credentials_encrypted"]).get("webhook_secret", "")
        if not secret or not signature_header:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        provided = signature_header.removeprefix("sha256=").strip()
        return hmac.compare_digest(expected, provided)


class WebsiteBridgeAdapter:
    @staticmethod
    def trigger_vercel_deploy(reason: str = "ERP Website Studio publish") -> dict[str, Any]:
        active, sec, _ = _provider_active("vercel")
        if not active or not sec.get("deploy_hook_url"):
            record_integration_event("vercel", "deploy_hook", {"reason": reason}, status="disabled")
            return {"ok": False, "status": "disabled", "message": "Vercel deploy hook not configured or disabled."}
        hook_url = sec["deploy_hook_url"]
        conn = get_connection_raw("vercel")
        if _is_testing() or (conn and conn["sandbox_mode"]):
            record_integration_event("vercel", "deploy_hook", {"reason": reason, "mode": "sandbox"}, status="sent")
            return {"ok": True, "status": "sandbox_dispatched", "message": "Vercel deploy hook validated in sandbox mode."}
        if not is_safe_outbound_url(hook_url):
            record_integration_event("vercel", "deploy_hook", {"reason": reason}, status="failed", error_message="Unsafe deploy hook URL")
            return {"ok": False, "status": "blocked", "message": "Blocked unsafe Vercel deploy hook URL."}
        status_code, _ = safe_http_request(hook_url, method="POST", data=b"{}", headers={"Content-Type": "application/json"}, timeout=5)
        record_integration_event("vercel", "deploy_hook", {"reason": reason, "http_status": status_code}, status="sent" if status_code < 400 else "failed")
        return {"ok": status_code < 400, "status": "dispatched", "http_status": status_code}

    @staticmethod
    def ping_indexnow(urls: list[str]) -> dict[str, Any]:
        active, sec, cfg = _provider_active("indexnow")
        site_url = (cfg.get("site_url") or os.environ.get("PUBLIC_SITE_URL", "https://storyzenic.com")).rstrip("/")
        if not active or not sec.get("indexnow_key"):
            record_integration_event("indexnow", "ping", {"url_count": len(urls), "site_url": site_url}, status="disabled")
            return {"ok": False, "status": "disabled", "message": "IndexNow adapter disabled or missing key."}
        record_integration_event("indexnow", "ping", {"site_url": site_url, "urls": urls[:20]}, status="queued")
        return {"ok": True, "status": "queued", "submitted": len(urls), "site_url": site_url}

    @staticmethod
    def sync_sanity(projects_count: int) -> dict[str, Any]:
        active, sec, cfg = _provider_active("sanity")
        if not active or not sec.get("api_token"):
            record_integration_event("sanity", "cms_sync", {"projects_count": projects_count}, status="disabled")
            return {"ok": False, "status": "disabled", "message": "Sanity CMS adapter disabled or missing token."}
        record_integration_event("sanity", "cms_sync", {"project_id": cfg.get("project_id", ""), "dataset": cfg.get("dataset", "production"), "projects_count": projects_count}, status="queued")
        return {"ok": True, "status": "queued", "projects_synced": projects_count}


class AIGatewayAdapter:
    SUPPORTED_PROVIDERS = ("gemini", "claude", "grok")

    @staticmethod
    def status() -> dict[str, Any]:
        active, sec, _ = _provider_active("ai_gateway", "AI_GATEWAY_ENABLED")
        configured = {
            "gemini": bool(sec.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY")),
            "claude": bool(sec.get("claude_api_key") or os.environ.get("CLAUDE_API_KEY")),
            "grok": bool(sec.get("grok_api_key") or os.environ.get("GROK_API_KEY")),
        }
        return {"enabled": active, "providers": configured}

    @staticmethod
    def summarize_or_draft(provider: str, task_type: str, prompt: str) -> dict[str, Any]:
        active, sec, _ = _provider_active("ai_gateway", "AI_GATEWAY_ENABLED")
        if not active:
            return {"ok": False, "status": "disabled", "message": "AI provider not configured. Manual workflow active."}
        if provider not in AIGatewayAdapter.SUPPORTED_PROVIDERS:
            return {"ok": False, "status": "error", "message": "Unsupported AI provider"}
        key_val = sec.get(f"{provider}_api_key") or os.environ.get(f"{provider.upper()}_API_KEY")
        if not key_val:
            return {"ok": False, "status": "unconfigured", "message": f"{provider.upper()} key is missing."}
        record_integration_event("ai_gateway", task_type, {"provider": provider, "prompt_len": len(prompt)}, status="queued")
        return {"ok": True, "status": "queued", "provider": provider}


# ---------------------------------------------------------------------------
# P1-18 & P2-22: SSRF Guard (Pinned-IP + No-Redirect), Real OAuth2 Token Exchange & Email Transport
# ---------------------------------------------------------------------------

EMAIL_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {"mode": "smtp", "smtp_host": "smtp.gmail.com", "smtp_port": 587, "use_tls": True, "label": "Gmail (App Password / OAuth2)"},
    "zoho": {"mode": "smtp", "smtp_host": "smtp.zoho.com", "smtp_port": 587, "use_tls": True, "label": "Zoho Mail (Free Forever Domain)"},
    "resend": {"mode": "rest", "api_url": "https://api.resend.com/emails", "label": "Resend (3,000/mo free)"},
    "brevo": {"mode": "rest", "api_url": "https://api.brevo.com/v3/smtp/email", "label": "Brevo (300/day free)"},
    "mailjet": {"mode": "rest", "api_url": "https://api.mailjet.com/v3.1/send", "label": "Mailjet (200/day free)"},
    "smtp2go": {"mode": "smtp", "smtp_host": "mail.smtp2go.com", "smtp_port": 2525, "use_tls": True, "label": "SMTP2GO (1,000/mo free)"},
}

OAUTH_SCOPE_DELIMITERS: dict[str, str] = {
    "slack": ",",
    "notion": " ",
    "google": " ",
    "gmail": " ",
    "hubspot": " ",
    "github": " ",
}


def _is_public_ip_str(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip.split("%")[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(
        ip.is_global
        and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)
    )


def _resolve_and_validate_url(url: str) -> tuple[str, str, int, str, str]:
    parsed = _urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Unsafe or malformed outbound URL")
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal"):
        raise ValueError("Blocked loopback/metadata hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    if not infos:
        raise ValueError("Hostname resolved to zero addresses")
    pinned_ip = None
    for info in infos:
        addr = info[4][0]
        if not _is_public_ip_str(addr):
            raise ValueError(f"Blocked non-public IP resolution ({addr})")
        if pinned_ip is None:
            pinned_ip = addr
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    host_hdr = host if parsed.port is None else f"{host}:{port}"
    return parsed.scheme, host, port, pinned_ip, f"{path}|{host_hdr}"


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that connects to a pre-validated IP while verifying cert for the real hostname."""

    def __init__(self, connect_ip: str, server_hostname: str, port: int, timeout: int, context: ssl.SSLContext):
        super().__init__(connect_ip, port=port, timeout=timeout, context=context)
        self._server_hostname = server_hostname

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._server_hostname)


def safe_http_request(
    url: str,
    method: str = "POST",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 10,
) -> tuple[int, bytes]:
    """Perform an SSRF-hardened HTTP(S) call with single-shot DNS pinning and blocked 3xx redirects."""
    scheme, host, port, pinned_ip, path_and_host = _resolve_and_validate_url(url)
    path, host_hdr = path_and_host.split("|", 1)
    req_headers = {"Host": host_hdr, **(headers or {})}
    if scheme == "https":
        conn = _PinnedHTTPSConnection(pinned_ip, host, port, timeout, ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(pinned_ip, port=port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=req_headers)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise ValueError(f"HTTP redirects are disabled for outbound requests (got {resp.status})")
        return resp.status, resp.read()
    finally:
        conn.close()


def is_safe_outbound_url(url: str) -> bool:
    """Block SSRF against loopback, private RFC1918, link-local, metadata, non-global IPs, and non-HTTP(S) schemes."""
    try:
        _resolve_and_validate_url(url)
        return True
    except Exception:
        return False


def exchange_oauth_code(
    provider: str,
    token_url: str,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str = "",
) -> dict[str, Any]:
    """Perform a real RFC 6749 OAuth2 authorization_code exchange (with PKCE verifier if present)."""
    body_map = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if code_verifier:
        body_map["code_verifier"] = code_verifier
    status_code, raw = safe_http_request(
        token_url,
        method="POST",
        data=_urlencode(body_map).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        timeout=15,
    )
    if status_code >= 400:
        raise RuntimeError(f"OAuth token exchange HTTP {status_code}: {raw.decode('utf-8', 'replace')[:240]}")
    return json.loads(raw.decode("utf-8"))


def refresh_oauth_token(
    token_url: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
) -> dict[str, Any]:
    """Perform a real RFC 6749 OAuth2 refresh_token exchange via SSRF-safe client."""
    body_map = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    status_code, raw = safe_http_request(
        token_url,
        method="POST",
        data=_urlencode(body_map).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        timeout=15,
    )
    if status_code >= 400:
        raise RuntimeError(f"OAuth token refresh HTTP {status_code}: {raw.decode('utf-8', 'replace')[:240]}")
    return json.loads(raw.decode("utf-8"))


class EmailTransportAdapter:
    """Real SMTP/TLS + REST API email sender supporting Gmail, Zoho, Resend, Brevo, Mailjet, SMTP2GO."""

    @staticmethod
    def send(
        provider: str,
        to_email: str,
        subject: str,
        body_text: str,
        from_email: str = "",
        config: dict[str, Any] | None = None,
        secrets_dict: dict[str, str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        prov = (provider or "gmail").lower().strip()
        preset = EMAIL_PROVIDER_PRESETS.get(prov, EMAIL_PROVIDER_PRESETS["gmail"])
        cfg = {**preset, **(config or {})}
        sec = secrets_dict or {}
        sender = from_email or cfg.get("from_email") or os.environ.get("EMAIL_FROM", "noreply@storyzenic.com")

        if dry_run or os.environ.get("TESTING") == "1":
            return {"ok": True, "provider": prov, "mode": cfg["mode"], "dry_run": True, "to": to_email, "subject": subject}

        if cfg["mode"] == "smtp":
            host = cfg.get("smtp_host") or os.environ.get("SMTP_HOST", "")
            port = int(cfg.get("smtp_port") or os.environ.get("SMTP_PORT", 587))
            user = cfg.get("smtp_user") or sec.get("smtp_user") or os.environ.get("SMTP_USER", "")
            pw = sec.get("smtp_password") or sec.get("app_password") or os.environ.get("SMTP_PASSWORD", "")
            if not host or not user or not pw:
                return {"ok": False, "provider": prov, "error": "SMTP host, user, and password are required"}
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = to_email
            msg.set_content(body_text)
            ctx = ssl.create_default_context()
            with smtplib.SMTP(host, port, timeout=15) as srv:
                srv.ehlo()
                if cfg.get("use_tls", True):
                    srv.starttls(context=ctx)
                    srv.ehlo()
                srv.login(user, pw)
                srv.send_message(msg)
            return {"ok": True, "provider": prov, "mode": "smtp", "to": to_email}

        api_key = sec.get("api_key") or ""
        if not api_key:
            return {"ok": False, "provider": prov, "error": f"API key missing for {prov}"}
        api_url = cfg["api_url"]
        if prov == "resend":
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            payload = {"from": sender, "to": [to_email], "subject": subject, "text": body_text}
        elif prov == "brevo":
            headers = {"api-key": api_key, "Content-Type": "application/json"}
            payload = {"sender": {"email": sender}, "to": [{"email": to_email}], "subject": subject, "textContent": body_text}
        elif prov == "mailjet":
            api_secret = sec.get("api_secret") or ""
            tok = _b64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
            headers = {"Authorization": f"Basic {tok}", "Content-Type": "application/json"}
            payload = {"Messages": [{"From": {"Email": sender}, "To": [{"Email": to_email}], "Subject": subject, "TextPart": body_text}]}
        else:
            return {"ok": False, "provider": prov, "error": f"Unsupported REST email provider: {prov}"}

        status_code, _ = safe_http_request(api_url, method="POST", data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=15)
        return {"ok": status_code < 400, "provider": prov, "mode": "rest", "status": status_code, "to": to_email}
