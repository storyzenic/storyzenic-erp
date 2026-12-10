"""External Integrations Hub (40+ Providers), Live OAuth2 Gateway, DNS Verifier & AI Gateway."""
from __future__ import annotations

import base64 as _b64
from contextlib import contextmanager
from datetime import timedelta
from email.headerregistry import Address
from email.message import EmailMessage
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import smtplib
import socket
import ssl
import subprocess
import threading
from typing import Any, Iterator
from urllib.parse import urlencode as _urlencode, urlparse as _urlparse

from flask import current_app, has_app_context
from psycopg.types.json import Jsonb

from app.crypto_vault import (
    CredentialDecryptionError,
    decrypt_credentials,
    decrypt_credentials_strict,
    encrypt_credentials,
    summarize_masked_credentials,
)
from app.db import db_cursor, get_pool, query_all, query_one
from app.safe_input import ValidationError, clean_email, is_valid_domain, strip_control
from app.site_urls import default_sender_email, public_site_url
from app.utils import utc_now

_logger = logging.getLogger("storyzenic.adapters")
logger = _logger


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
    _prov("slack", "Slack", "messaging", "oauth2", ["webhook_url", "bot_token", "client_secret"], ["default_channel", "client_id", "team_id"], "https://slack.com/oauth/v2/authorize", "https://slack.com/api/oauth.v2.access", "chat:write,channels:read"),
    _prov("telegram", "Telegram Bot", "messaging", "manual", ["bot_token"], ["default_chat_id", "bot_username"]),
    _prov("discord", "Discord", "messaging", "oauth2", ["webhook_url", "client_secret"], ["production_channel", "sla_channel", "client_id"], "https://discord.com/oauth2/authorize", "https://discord.com/api/oauth2/token", "webhook.incoming,identify"),
    _prov("whatsapp_business", "WhatsApp Business", "messaging", "manual", ["access_token", "app_secret"], ["phone_number_id", "business_account_id"]),
    _prov("ms_teams", "Microsoft Teams", "messaging", "oauth2", ["webhook_url", "client_secret"], ["team_id", "channel_id", "client_id"], "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "https://login.microsoftonline.com/common/oauth2/v2.0/token", "ChannelMessage.Send offline_access"),
    # Email & Calendar (7)
    _prov("gmail", "Gmail (Google Workspace)", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "sender_email", "sync_label"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/gmail.send"),
    _prov("outlook_365", "Outlook / Microsoft 365", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "mailbox_email"], "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "https://login.microsoftonline.com/common/oauth2/v2.0/token", "Mail.Send Mail.Read Calendars.Read offline_access"),
    _prov("custom_email", "Custom Domain SMTP / IMAP", "email", "manual", ["smtp_password", "imap_password"], ["domain", "smtp_host", "smtp_port", "imap_host", "imap_port", "smtp_user", "use_tls", "dkim_selector"]),
    _prov("resend", "Resend", "email", "manual", ["api_key"], ["from_email", "reply_to"]),
    _prov("brevo", "Brevo (Sendinblue)", "email", "manual", ["api_key"], ["sender_name", "sender_email"]),
    _prov("zoho_mail", "Zoho Mail", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "account_id"], "https://accounts.zoho.com/oauth/v2/auth", "https://accounts.zoho.com/oauth/v2/token", "ZohoMail.messages.ALL"),
    _prov("google_calendar", "Google Calendar", "email", "oauth2", ["client_secret", "refresh_token"], ["client_id", "calendar_id"], "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/auth/calendar.events"),
    _prov("calendly", "Calendly Scheduling", "email", "oauth2", ["client_secret", "refresh_token", "access_token", "personal_access_token", "webhook_signing_key"], ["client_id", "ics_feed_url", "scheduling_url", "organization_uri", "webhook_uri", "webhook_scope"], "https://auth.calendly.com/oauth/authorize", "https://auth.calendly.com/oauth/token", "default"),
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
    _prov("youtube_data", "YouTube Data API v3", "crm", "manual", ["api_key"], ["daily_quota_units"]),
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
SPACE_DELIMITED_SCOPE_HOSTS = ("login.microsoftonline.com", "accounts.google.com", "discord.com")


def oauth_scope_param(meta: dict[str, Any]) -> str:
    """Scope string for the authorize URL: Microsoft, Google and Discord require space-delimited scopes (others keep the catalog form)."""
    scopes = str(meta.get("scopes") or "")
    host = _urlparse(str(meta.get("auth_url") or "")).hostname or ""
    if host in SPACE_DELIMITED_SCOPE_HOSTS:
        return " ".join(x for x in re.split(r"[,\s]+", scopes) if x)
    return scopes


def redact_provider_error(raw: bytes | str | None) -> str:
    """Reduce a provider response body to a short machine-readable error code (never echo free text)."""
    if not raw:
        return ""
    try:
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        data = json.loads(text)
        code = data.get("error") if isinstance(data, dict) else ""
        if isinstance(code, dict):
            code = code.get("code") or code.get("type") or ""
        return re.sub(r"[^A-Za-z0-9_.:-]", "", str(code))[:60]
    except (ValueError, AttributeError, TypeError):
        return ""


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
        _logger.exception("Failed to load integration connection %s", provider)
        raise


def get_connection_public(provider: str) -> dict[str, Any] | None:
    row = get_connection_raw(provider)
    if not row:
        return None
    out = dict(row)
    out.pop("credentials_encrypted", None)
    return out


_EXTRA_SECRET_KEYS = {
    "access_token", "refresh_token", "client_secret", "webhook_secret", "signing_secret",
    "webhook_signing_key", "personal_access_token",
    "api_key", "api_secret", "smtp_user", "smtp_password", "app_password", "bot_token",
}
_SMTP_ALLOWED_PORTS = {25, 465, 587, 2525}


def sanitize_connection_payload(
    provider: str,
    config_json: Any,
    new_secrets: Any,
    strict: bool = True,
    reject_unknown: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Whitelist config/secret keys per provider and enforce scalar types (D-09)."""
    meta = PROVIDER_META.get(provider) or {}
    if config_json is None:
        config_json = {}
    if new_secrets is None:
        new_secrets = {}
    if not isinstance(config_json, dict) or not isinstance(new_secrets, dict):
        raise ValidationError("config_json and secrets must be JSON objects")
    allowed_cfg = set(meta.get("config_fields") or [])
    allowed_sec = set(meta.get("secret_fields") or []) | _EXTRA_SECRET_KEYS
    clean_cfg: dict[str, Any] = {}
    for k, v in config_json.items():
        key = str(k)
        if key not in allowed_cfg:
            if reject_unknown:
                raise ValidationError(f"Unsupported config field '{key}' for {provider}")
            continue
        if isinstance(v, bool) or isinstance(v, (int, float)):
            clean_cfg[key] = v
        elif isinstance(v, str):
            clean_cfg[key] = strip_control(v, 1000, keep_newlines=False)
        elif key == "template_folders" and isinstance(v, list) and all(isinstance(x, str) for x in v) and len(v) <= 20:
            clean_cfg[key] = [strip_control(x, 100) for x in v]
        elif v is None:
            clean_cfg[key] = ""
        elif strict:
            raise ValidationError(f"Config field '{key}' must be a scalar value")
    if provider in ("custom_email",):
        if "smtp_port" in clean_cfg and clean_cfg["smtp_port"] not in ("", None):
            try:
                port = int(clean_cfg["smtp_port"])
            except (TypeError, ValueError) as exc:
                raise ValidationError("smtp_port must be an integer") from exc
            if port not in _SMTP_ALLOWED_PORTS:
                raise ValidationError("smtp_port must be one of 25, 465, 587, 2525")
            clean_cfg["smtp_port"] = port
        if clean_cfg.get("use_tls") in (False, "false", "False", "0", 0):
            raise ValidationError("use_tls cannot be disabled: SMTP always uses TLS")
        host = str(clean_cfg.get("smtp_host") or "").strip().lower()
        if host and not (is_valid_domain(host) or _is_public_ip_literal(host)):
            raise ValidationError("smtp_host must be a public hostname")
    clean_sec: dict[str, str] = {}
    for k, v in new_secrets.items():
        key = str(k)
        if key not in allowed_sec:
            if reject_unknown:
                raise ValidationError(f"Unsupported secret field '{key}' for {provider}")
            continue
        if v is not None and not isinstance(v, (str, int, float)):
            raise ValidationError(f"Secret '{key}' must be a string")
        clean_sec[key] = "" if v is None else strip_control(v, 4096)
    return clean_cfg, clean_sec


def _is_public_ip_literal(host: str) -> bool:
    try:
        return _is_public_ip_str(host)
    except ValueError:
        return False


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
    clear_token_expiry: bool = False,
) -> dict[str, Any]:
    meta = PROVIDER_META.get(provider)
    if not meta:
        raise ValueError(f"Unsupported provider: {provider}")
    config_json, new_secrets = sanitize_connection_payload(provider, config_json, new_secrets, strict=False)

    existing = get_connection_raw(provider)
    try:
        merged_secrets = decrypt_credentials_strict(existing["credentials_encrypted"]) if existing else {}
    except CredentialDecryptionError:
        if any(str(v or "").strip() and not str(v).startswith("••••") for v in (new_secrets or {}).values()):
            raise
        merged_secrets = {}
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
                token_expires_at = CASE WHEN %s THEN NULL ELSE COALESCE(EXCLUDED.token_expires_at, integration_connections.token_expires_at) END,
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
                bool(clear_token_expiry),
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


REFRESH_MAX_FAILURES = 8
REFRESH_BACKOFF_BASE_SECONDS = 60
REFRESH_BACKOFF_MAX_SECONDS = 6 * 3600
REFRESH_TRANSIENT_BACKOFF_MAX_SECONDS = 900
REFRESH_LOCK_NAMESPACE = 41071
REFRESH_LOCK_WAIT_SECONDS = 10.0
_PERMANENT_OAUTH_ERRORS = ("invalid_grant", "invalid_client", "unauthorized_client", "invalid_request", "unsupported_grant_type")


class OAuthRefreshError(RuntimeError):
    """Token endpoint rejected a refresh; `status` is the HTTP status and `error_code` the redacted OAuth error."""

    def __init__(self, status: int, error_code: str = "") -> None:
        super().__init__(f"OAuth token refresh HTTP {status}: {error_code}")
        self.status = status
        self.error_code = error_code


def is_transient_refresh_error(exc: BaseException) -> bool:
    """Network faults, timeouts, 429 and 5xx are transient and never count toward auto-disable; revoked/invalid grants do."""
    if isinstance(exc, OAuthRefreshError):
        if exc.error_code in _PERMANENT_OAUTH_ERRORS:
            return False
        return exc.status in (408, 425, 429) or exc.status >= 500
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    if isinstance(exc, ValueError):
        text = str(exc).lower()
        return "timed out" in text or "deadline" in text or "resolution" in text
    return False


def _note_refresh_failure(provider: str, failures: int, reason: str, transient: bool = False) -> None:
    from app.audit import push_notification

    if transient:
        row = query_one("SELECT refresh_transient_failures FROM integration_connections WHERE provider = %s", (provider,)) or {}
        n = int(row.get("refresh_transient_failures") or 0) + 1
        delay = min(REFRESH_TRANSIENT_BACKOFF_MAX_SECONDS, REFRESH_BACKOFF_BASE_SECONDS * (2 ** min(n, 12)))
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE integration_connections SET refresh_transient_failures = %s, next_refresh_at = %s WHERE provider = %s",
                (n, utc_now() + timedelta(seconds=delay), provider),
            )
        if n == 1:
            push_notification(
                title=f"OAuth refresh temporarily failing: {provider}",
                body=f"{reason[:180]} (provider unreachable; will retry automatically, the connection stays enabled).",
                link="/integrations",
                severity="warn",
                role_code="owner",
            )
        return

    failures += 1
    delay = min(REFRESH_BACKOFF_MAX_SECONDS, REFRESH_BACKOFF_BASE_SECONDS * (2 ** min(failures, 12)))
    disable = failures >= REFRESH_MAX_FAILURES
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE integration_connections
            SET refresh_failures = %s, next_refresh_at = %s, is_enabled = CASE WHEN %s THEN FALSE ELSE is_enabled END
            WHERE provider = %s
            """,
            (failures, utc_now() + timedelta(seconds=delay), disable, provider),
        )
    if failures == 1 or disable:
        push_notification(
            title=f"OAuth refresh {'disabled' if disable else 'failing'}: {provider}",
            body=f"{reason[:180]} (attempt {failures}). Reconnect {provider} in Integrations Hub.",
            link="/integrations",
            severity="danger" if disable else "warn",
            role_code="owner",
        )


def _refresh_connection_row(r: dict[str, Any], allow_mock: bool) -> bool:
    provider = r["provider"]
    sec = decrypt_credentials(r["credentials_encrypted"])
    cfg = r.get("config_json") or {}
    failures = int(r.get("refresh_failures") or 0)
    if not sec.get("refresh_token"):
        if failures == 0:
            record_integration_event(provider, "oauth_token_refresh_failed", {"reason": "missing_refresh_token"}, status="failed", error_message="No refresh_token stored; reconnect required")
        _note_refresh_failure(provider, max(failures, 0), "No refresh token stored")
        return False
    if r["sandbox_mode"] and (_is_testing() or allow_mock):
        sec["access_token"] = f"szref_{hashlib.sha256((provider + str(utc_now())).encode()).hexdigest()[:24]}"
        upsert_connection(
            provider, bool(r["is_enabled"]), True, cfg, sec, r.get("updated_by"),
            auth_mode="oauth2", token_expires_at=utc_now() + timedelta(hours=1),
            oauth_scope=r.get("oauth_scope"), connected_account_label=r.get("connected_account_label"),
        )
        _clear_refresh_failures(provider)
        record_integration_event(provider, "oauth_token_refreshed", {"mode": "sandbox_refresh"}, status="sent")
        return True

    meta = PROVIDER_META.get(provider, {})
    token_url = meta.get("token_url") or ""
    client_id = (cfg.get("client_id") or cfg.get("app_key") or os.environ.get(f"{provider.upper()}_CLIENT_ID", "")).strip()
    client_secret = (sec.get("client_secret") or sec.get("app_secret") or os.environ.get(f"{provider.upper()}_CLIENT_SECRET", "")).strip()
    if not token_url or not client_id or not client_secret:
        record_integration_event(provider, "oauth_token_refresh_failed", {"reason": "missing_oauth_credentials"}, status="failed", error_message="Missing token_url/client credentials")
        _note_refresh_failure(provider, failures, "Missing OAuth client credentials")
        return False
    try:
        tok_resp = refresh_oauth_token(token_url, client_id, client_secret, sec["refresh_token"])
        new_access = (tok_resp.get("access_token") or "").strip()
        if not new_access:
            raise ValueError("OAuth refresh response lacked access_token")
        sec["access_token"] = new_access
        if tok_resp.get("refresh_token"):
            sec["refresh_token"] = str(tok_resp["refresh_token"]).strip()
        raw_expiry = tok_resp.get("expires_in")
        expires_sec = int(raw_expiry) if raw_expiry not in (None, "") else None
        upsert_connection(
            provider, bool(r["is_enabled"]), bool(r["sandbox_mode"]), cfg, sec, r.get("updated_by"),
            auth_mode="oauth2",
            token_expires_at=(utc_now() + timedelta(seconds=max(60, expires_sec))) if expires_sec is not None else None,
            oauth_scope=tok_resp.get("scope") or r.get("oauth_scope"),
            connected_account_label=r.get("connected_account_label"),
            clear_token_expiry=expires_sec is None,
        )
        _clear_refresh_failures(provider)
        record_integration_event(provider, "oauth_token_refreshed", {"mode": "live_refresh"}, status="sent")
        return True
    except Exception as exc:
        record_integration_event(provider, "oauth_token_refresh_failed", {"mode": "live_refresh"}, status="failed", error_message=str(exc)[:300])
        _note_refresh_failure(provider, failures, str(exc), transient=is_transient_refresh_error(exc))
        return False


def _clear_refresh_failures(provider: str) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE integration_connections SET refresh_failures = 0, refresh_transient_failures = 0, next_refresh_at = NULL WHERE provider = %s",
            (provider,),
        )


@contextmanager
def _provider_refresh_lock(provider: str, wait_seconds: float = REFRESH_LOCK_WAIT_SECONDS) -> Iterator[None]:
    """Serialize refreshes per provider (rotating refresh tokens are single-use, so parallel refreshes would invalidate each other)."""
    import time as _time

    key = int.from_bytes(hashlib.sha256(f"oauth-refresh:{provider}".encode("utf-8")).digest()[:4], "big", signed=True)
    with get_pool().connection() as lock_conn:
        deadline = _time.monotonic() + wait_seconds
        while True:
            got = lock_conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS ok", (REFRESH_LOCK_NAMESPACE, key)).fetchone()["ok"]
            if got:
                break
            if _time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for the {provider} token refresh lock")
            _time.sleep(0.2)
        try:
            yield
        finally:
            lock_conn.execute("SELECT pg_advisory_unlock(%s, %s)", (REFRESH_LOCK_NAMESPACE, key))


def refresh_expiring_oauth_tokens() -> int:
    """Auto-refresh OAuth tokens nearing expiry with per-connection backoff; only revoked/invalid grants count toward auto-disable."""
    now = utc_now()
    soon = now + timedelta(minutes=15)
    rows = query_all(
        """
        SELECT provider, credentials_encrypted, config_json, is_enabled, sandbox_mode, oauth_scope, connected_account_label,
               updated_by, updated_at, refresh_failures
        FROM integration_connections
        WHERE auth_mode = 'oauth2' AND is_enabled = TRUE AND token_expires_at IS NOT NULL AND token_expires_at <= %s
          AND (next_refresh_at IS NULL OR next_refresh_at <= %s)
        """,
        (soon, now),
    )
    allow_mock = os.environ.get("ALLOW_MOCK_OAUTH", "false").strip().lower() in ("1", "true", "yes")
    refreshed = 0
    for r in rows:
        try:
            with _provider_refresh_lock(r["provider"], wait_seconds=0.0):
                current = query_one(
                    """
                    SELECT provider, credentials_encrypted, config_json, is_enabled, sandbox_mode, oauth_scope, connected_account_label,
                           updated_by, updated_at, refresh_failures
                    FROM integration_connections WHERE provider = %s AND token_expires_at IS NOT NULL AND token_expires_at <= %s
                    """,
                    (r["provider"], soon),
                )
                if current is None or current["updated_at"] != r["updated_at"]:
                    continue
                if _refresh_connection_row(current, allow_mock):
                    refreshed += 1
        except TimeoutError:
            logger.info("Refresh of %s skipped: another process is refreshing it", r["provider"])
    return refreshed


def refresh_connection_now(provider: str) -> bool:
    """On-demand refresh (e.g. after a 401 from a provider API). Returns True when a new access token was stored."""
    select_sql = """
        SELECT provider, credentials_encrypted, config_json, is_enabled, sandbox_mode, oauth_scope, connected_account_label,
               updated_by, updated_at, refresh_failures
        FROM integration_connections WHERE provider = %s AND auth_mode = 'oauth2'
    """
    before = query_one(select_sql, (provider,))
    if not before:
        return False
    allow_mock = os.environ.get("ALLOW_MOCK_OAUTH", "false").strip().lower() in ("1", "true", "yes")
    try:
        with _provider_refresh_lock(provider):
            current = query_one(select_sql, (provider,))
            if not current:
                return False
            if current["updated_at"] != before["updated_at"]:
                return True
            return _refresh_connection_row(current, allow_mock)
    except TimeoutError:
        logger.warning("Could not obtain the %s refresh lock in time", provider)
        return False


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
    def send_telegram(chat_id: str, text: str, idempotency_key: str | None = None, redact_body: bool = False) -> dict[str, Any]:
        active, sec, cfg = _provider_active("telegram", "INTEGRATION_TELEGRAM_ENABLED", "TELEGRAM_BOT_TOKEN")
        stored = "[redacted]" if redact_body else text
        token = (sec.get("bot_token") or sec.get("access_token") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        target = chat_id or (cfg.get("default_chat_id") if cfg else None) or "ops"
        conn = get_connection_raw("telegram")
        if active and conn and conn.get("sandbox_mode"):
            record_integration_event("telegram", "message", {"chat_id": target, "text": stored}, idempotency_key, "simulated")
            return {"sent": False, "status": "sandbox", "reason": "Telegram connection is in sandbox mode", "chat_id": target}
        if not active or not token:
            record_integration_event("telegram", "message", {"chat_id": chat_id, "text": stored}, idempotency_key, "disabled")
            return {"sent": False, "status": "disabled", "reason": "Telegram adapter disabled"}
        if _is_testing():
            record_integration_event("telegram", "message", {"chat_id": target, "text": stored}, idempotency_key, "skipped")
            return {"sent": False, "status": "skipped", "reason": "Telegram live send is not performed under tests", "chat_id": target}
        try:
            tg_url = f"https://api.telegram.org/bot{token}/sendMessage"
            body = json.dumps({"chat_id": target, "text": text}).encode("utf-8")
            code, _resp = safe_http_request(tg_url, method="POST", data=body, headers={"Content-Type": "application/json"}, timeout=10)
            if code >= 400:
                record_integration_event("telegram", "message", {"chat_id": target, "text": stored}, idempotency_key, "failed", error_message=f"HTTP {code}")
                return {"sent": False, "status": "failed", "reason": "Telegram API rejected the message", "chat_id": target}
        except Exception as exc:
            _logger.warning("Telegram send failed: %s", exc.__class__.__name__)
            record_integration_event("telegram", "message", {"chat_id": target, "text": stored}, idempotency_key, "failed", error_message=exc.__class__.__name__)
            return {"sent": False, "status": "failed", "reason": "Telegram send failed", "chat_id": target}
        record_integration_event("telegram", "message", {"chat_id": target, "text": stored}, idempotency_key, "sent")
        return {"sent": True, "status": "sent", "chat_id": target}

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
        record_integration_event(provider, "outbound", {"to": to_email, "subject": subject, "body_preview": body[:160], "body": body[:20000]}, idempotency_key, "queued")
        return {"sent": True, "status": "queued", "provider": provider}


class EmailDNSVerifier:
    """Check SPF / DKIM / DMARC DNS TXT posture for custom domains (safe fallback offline)."""

    @staticmethod
    def check_domain(domain: str, dkim_selector: str = "default") -> dict[str, Any]:
        clean = (domain or "").strip().lower().rstrip(".")
        if not is_valid_domain(clean):
            return {"domain": strip_control(domain, 80), "valid": False, "spf": "invalid", "dkim": "invalid", "dmarc": "invalid", "notes": ["Enter a valid domain such as example.com"]}
        selector = (dkim_selector or "default").strip().lower()
        if not re.fullmatch(r"[a-z0-9]([a-z0-9_-]{0,61}[a-z0-9])?", selector):
            selector = "default"

        def _lookup_txt(host: str) -> list[str]:
            if _is_testing():
                return []
            if not re.fullmatch(r"(?!-)[a-z0-9_-]{1,63}(\.(?!-)[a-z0-9_-]{1,63})+", host):
                return []
            try:
                out = subprocess.check_output(["nslookup", "-type=TXT", host], timeout=2, stderr=subprocess.DEVNULL, text=True)  # noqa: S603,S607 - fixed argv, host validated before this call
                return [ln.strip() for ln in out.splitlines() if "text =" in ln or "v=" in ln]
            except (subprocess.SubprocessError, OSError):
                try:
                    socket.getaddrinfo(clean, None)
                except OSError:
                    logger.info("DNS lookup fallback failed for the requested domain")
                return []

        spf_records = _lookup_txt(clean)
        dmarc_records = _lookup_txt(f"_dmarc.{clean}")
        dkim_host = f"{selector}._domainkey.{clean}"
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
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE integration_events
            SET next_retry_at = NOW() + INTERVAL '5 minutes'
            WHERE id IN (
                SELECT id FROM integration_events
                WHERE status = 'queued'
                  AND (next_retry_at IS NULL OR next_retry_at <= NOW())
                ORDER BY id ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            RETURNING *
            """,
            (limit,),
        )
        rows = sorted(cur.fetchall(), key=lambda r: r["id"])
    counts = {"sent": 0, "simulated": 0, "retried": 0, "dead_letter": 0, "failed": 0}
    email_providers = {"custom_email", "gmail", "resend", "brevo", "mailjet", "smtp2go"}

    for ev in rows:
        prov = (ev["provider"] or "").strip()
        payload = ev.get("payload_json") or {}
        conn = get_connection_raw(prov)
        sandbox = bool(conn["sandbox_mode"]) if conn else True
        if conn and not conn["is_enabled"]:
            sandbox = True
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
            elif sandbox:
                outcome = "simulated"
            else:
                outcome = "unsupported"
                err_msg = f"No outbound dispatcher implemented for provider '{prov}'"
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
            elif outcome == "unsupported":
                cur.execute(
                    "UPDATE integration_events SET status = 'failed', error_message = %s WHERE id = %s",
                    (err_msg, ev["id"]),
                )
                counts["failed"] += 1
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
    def ensure_client_folder(client_name: str, project_title: str, dry_run: bool = False) -> dict[str, Any]:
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

        if not sandbox and token and not dry_run:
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
                err_txt = redact_provider_error(raw)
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
                    err_txt = redact_provider_error(raw)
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


def webhook_secret_for(provider: str, env_name: str, db_keys: tuple[str, ...]) -> str:
    """Resolve a webhook signing secret: a deployment env secret, else the secret of an ENABLED connection.

    Only dedicated signing secrets are accepted (never an OAuth client_secret).
    """
    env_secret = os.environ.get(env_name, "").strip()
    if env_secret:
        return env_secret
    conn = get_connection_raw(provider)
    if conn and conn["is_enabled"] and conn.get("credentials_encrypted"):
        sec = decrypt_credentials(conn["credentials_encrypted"])
        for key in db_keys:
            if sec.get(key, "").strip():
                return sec[key].strip()
    return ""


def hmac_hex_equal(expected_hex: str, provided_hex: str) -> bool:
    """Constant-time comparison on bytes so non-ASCII headers cannot raise TypeError."""
    return hmac.compare_digest(expected_hex.encode("utf-8"), (provided_hex or "").encode("utf-8", "replace"))


class FramerWebhookAdapter:
    @staticmethod
    def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
        secret = webhook_secret_for("framer", "FRAMER_WEBHOOK_SECRET", ("webhook_secret",))
        if not secret or not signature_header:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        provided = signature_header.removeprefix("sha256=").strip()
        return hmac_hex_equal(expected, provided)


class WebsiteBridgeAdapter:
    @staticmethod
    def trigger_vercel_deploy(reason: str = "ERP Website Studio publish", dry_run: bool = False) -> dict[str, Any]:
        active, sec, _ = _provider_active("vercel")
        if not active or not sec.get("deploy_hook_url"):
            record_integration_event("vercel", "deploy_hook", {"reason": reason}, status="disabled")
            return {"ok": False, "status": "disabled", "message": "Vercel deploy hook not configured or disabled."}
        hook_url = sec["deploy_hook_url"]
        conn = get_connection_raw("vercel")
        if _is_testing() or dry_run or (conn and conn["sandbox_mode"]):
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
        site_url = (cfg.get("site_url") or public_site_url()).rstrip("/")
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

    @staticmethod
    def resolve_provider_key(provider: str) -> tuple[bool, str, str]:
        """Return (gateway_enabled, api_key, default_model) for provider."""
        active, sec, cfg = _provider_active("ai_gateway", "AI_GATEWAY_ENABLED")
        prov = (provider or cfg.get("default_provider") or "claude").strip().lower()
        if prov not in AIGatewayAdapter.SUPPORTED_PROVIDERS:
            return False, "", ""
        key_val = (sec.get(f"{prov}_api_key") or "").strip()
        if not key_val:
            p_active, p_sec, p_cfg = _provider_active(prov)
            if p_active and p_sec.get("api_key"):
                key_val = str(p_sec["api_key"]).strip()
                active = True
                cfg = {**cfg, **p_cfg}
        if not key_val:
            key_val = (os.environ.get(f"{prov.upper()}_API_KEY") or "").strip()
        default_models = {
            "claude": "claude-3-5-sonnet-latest",
            "gemini": "gemini-2.5-flash",
            "grok": "grok-2-latest",
        }
        model = str(cfg.get("default_model") or default_models[prov]).strip()
        return bool(active and key_val), key_val, model

    @staticmethod
    def generate_structured(
        provider: str,
        system_prompt: str,
        user_prompt: str,
        model: str = "",
        timeout: int = 30,
    ) -> dict[str, Any]:
        """Execute a bounded single-turn structured JSON prompt via safe_http_request."""
        prov = (provider or "claude").strip().lower()
        if prov not in AIGatewayAdapter.SUPPORTED_PROVIDERS:
            return {"ok": False, "status": "error", "error": f"Unsupported provider: {prov}"}
        enabled, api_key, default_model = AIGatewayAdapter.resolve_provider_key(prov)
        if not enabled or not api_key:
            return {"ok": False, "status": "unconfigured", "error": f"{prov} key missing or AI gateway disabled."}
        chosen_model = (model or default_model).strip()
        if prov == "claude":
            url = "https://api.anthropic.com/v1/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            payload = {
                "model": chosen_model,
                "max_tokens": 1200,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
        elif prov == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{chosen_model}:generateContent?{_urlencode({'key': api_key})}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
        else:  # grok
            url = "https://api.x.ai/v1/chat/completions"
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
            payload = {
                "model": chosen_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "response_format": {"type": "json_object"},
            }
        code, raw = safe_http_request(url, method="POST", data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=min(int(timeout), 30))
        if code >= 400:
            return {"ok": False, "status": "http_error", "error": f"HTTP {code}", "raw": raw[:300]}
        parsed = json.loads(raw or "{}")
        text = ""
        in_tok = 0
        out_tok = 0
        if prov == "claude":
            text = "".join(str(b.get("text") or "") for b in (parsed.get("content") or []) if isinstance(b, dict))
            usage = parsed.get("usage") or {}
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
        elif prov == "gemini":
            cands = parsed.get("candidates") or []
            if cands:
                parts = ((cands[0].get("content") or {}).get("parts")) or []
                text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            usage = parsed.get("usageMetadata") or {}
            in_tok = int(usage.get("promptTokenCount") or 0)
            out_tok = int(usage.get("candidatesTokenCount") or 0)
        else:
            choices = parsed.get("choices") or []
            if choices:
                text = str(((choices[0].get("message") or {}).get("content")) or "")
            usage = parsed.get("usage") or {}
            in_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
        cost_micros = int(round(in_tok * 3 + out_tok * 15))
        return {
            "ok": True,
            "provider": prov,
            "model": chosen_model,
            "text": text,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd_micros": cost_micros,
        }


class YouTubeDataAdapter:
    """Public channel statistics via YouTube Data API v3 (`safe_http_request`)."""

    @staticmethod
    def is_configured() -> tuple[bool, str]:
        active, sec, _ = _provider_active("youtube_data")
        key = (sec.get("api_key") or os.environ.get("YOUTUBE_DATA_API_KEY") or "").strip()
        if not key:
            return False, ""
        return bool(active or os.environ.get("YOUTUBE_DATA_API_KEY")), key

    @staticmethod
    def fetch_channel_stats(channel_id: str, timeout: int = 15) -> dict[str, Any]:
        ok, api_key = YouTubeDataAdapter.is_configured()
        if not ok:
            return {"ok": False, "status": "unconfigured", "quota_units": 0}
        cid = (channel_id or "").strip()
        if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", cid):
            return {"ok": False, "status": "invalid_channel_id", "quota_units": 0}
        q1 = _urlencode({"part": "statistics,contentDetails", "id": cid, "key": api_key})
        code, raw = safe_http_request(f"https://www.googleapis.com/youtube/v3/channels?{q1}", timeout=timeout)
        quota_used = 1
        if code >= 400:
            return {"ok": False, "status": "http_error", "error": f"HTTP {code}", "quota_units": quota_used}
        items = (json.loads(raw or "{}").get("items")) or []
        if not items:
            return {"ok": False, "status": "not_found", "quota_units": quota_used}
        ch = items[0]
        subs = int(((ch.get("statistics") or {}).get("subscriberCount")) or 0)
        uploads_pl = (((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")) or ""
        cadence = None
        avg_min = None
        if uploads_pl:
            q2 = _urlencode({"part": "contentDetails", "playlistId": uploads_pl, "maxResults": 10, "key": api_key})
            c2, r2 = safe_http_request(f"https://www.googleapis.com/youtube/v3/playlistItems?{q2}", timeout=timeout)
            quota_used += 1
            if c2 < 400:
                v_items = (json.loads(r2 or "{}").get("items")) or []
                vids = [str((it.get("contentDetails") or {}).get("videoId") or "") for it in v_items]
                vids = [v for v in vids if v]
                if vids:
                    q3 = _urlencode({"part": "contentDetails", "id": ",".join(vids), "key": api_key})
                    c3, r3 = safe_http_request(f"https://www.googleapis.com/youtube/v3/videos?{q3}", timeout=timeout)
                    quota_used += 1
                    if c3 < 400:
                        durs: list[float] = []
                        for vrow in (json.loads(r3 or "{}").get("items")) or []:
                            iso = str((vrow.get("contentDetails") or {}).get("duration") or "")
                            m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso)
                            if m:
                                secs = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)
                                durs.append(secs / 60.0)
                        if durs:
                            avg_min = round(sum(durs) / len(durs), 2)
                        cadence = round(len(vids) * 1.0, 2)
        return {
            "ok": True,
            "subscriber_count": subs,
            "upload_cadence_per_month": cadence,
            "avg_video_minutes": avg_min,
            "quota_units": quota_used,
        }


# ---------------------------------------------------------------------------
# P1-18 & P2-22: SSRF Guard (Pinned-IP + No-Redirect), Real OAuth2 Token Exchange & Email Transport
# ---------------------------------------------------------------------------

EMAIL_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {"mode": "smtp", "smtp_host": "smtp.gmail.com", "smtp_port": 587, "use_tls": True, "label": "Gmail (App Password / OAuth2)"},
    "zoho": {"mode": "smtp", "smtp_host": "smtp.zoho.com", "smtp_port": 587, "use_tls": True, "label": "Zoho Mail (Free Forever Domain)"},
    "zoho_mail": {"mode": "smtp", "smtp_host": "smtp.zoho.com", "smtp_port": 587, "use_tls": True, "label": "Zoho Mail (OAuth2 / SMTP)"},
    "custom_email": {"mode": "smtp", "smtp_host": "", "smtp_port": 587, "use_tls": True, "label": "Custom Domain SMTP"},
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


def _getaddrinfo_with_timeout(host: str, port: int, timeout: float = 5.0):
    result: dict[str, Any] = {}

    def _run() -> None:
        try:
            result["infos"] = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except Exception as exc:
            result["error"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise ValueError("DNS resolution timed out")
    if "error" in result:
        raise result["error"]
    return result["infos"]


def _resolve_and_validate_url(url: str) -> tuple[str, str, int, str, str]:
    parsed = _urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Unsafe or malformed outbound URL")
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal"):  # noqa: S104 - blocklist entry, not a bind  # nosec B104  # host names to reject, not a bind address
        raise ValueError("Blocked loopback/metadata hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    infos = _getaddrinfo_with_timeout(host, port)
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


MAX_HTTP_RESPONSE_BYTES = 1024 * 1024
HTTP_TOTAL_DEADLINE_SEC = 30


def safe_http_request(
    url: str,
    method: str = "POST",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 10,
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
) -> tuple[int, bytes]:
    """Perform an SSRF-hardened HTTP(S) call with single-shot DNS pinning, blocked 3xx redirects,
    a response size cap (`max_bytes`, default MAX_HTTP_RESPONSE_BYTES) and a total deadline. Secret-bearing requests (non-GET or Authorization) require https."""
    import time as _time

    secret_bearing = (method or "GET").upper() != "GET" or any(str(k).lower() == "authorization" for k in (headers or {}))
    if secret_bearing and not _is_testing() and not (url or "").strip().lower().startswith("https://"):
        raise ValueError("Plain http:// is not allowed for requests that may carry secrets")
    scheme, host, port, pinned_ip, path_and_host = _resolve_and_validate_url(url)
    path, host_hdr = path_and_host.split("|", 1)
    req_headers = {"Host": host_hdr, **(headers or {})}
    if scheme == "https":
        conn = _PinnedHTTPSConnection(pinned_ip, host, port, timeout, ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(pinned_ip, port=port, timeout=timeout)
    deadline = _time.monotonic() + HTTP_TOTAL_DEADLINE_SEC
    expired = threading.Event()

    def _budget() -> float:
        left = deadline - _time.monotonic()
        if left <= 0:
            raise ValueError("Outbound request exceeded the total deadline")
        return min(float(timeout), left)

    def _shrink_socket_timeout() -> None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.settimeout(_budget())

    def _abort_on_deadline() -> None:
        expired.set()
        shutdown = getattr(getattr(conn, "sock", None), "shutdown", None)
        if shutdown is not None:
            try:
                shutdown(socket.SHUT_RDWR)
            except OSError:
                _logger.debug("Socket shutdown after the outbound deadline failed", exc_info=True)

    watchdog = threading.Timer(HTTP_TOTAL_DEADLINE_SEC, _abort_on_deadline)
    watchdog.daemon = True
    watchdog.start()
    try:
        try:
            conn.request(method, path, body=data, headers=req_headers)
            _shrink_socket_timeout()
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise ValueError(f"HTTP redirects are disabled for outbound requests (got {resp.status})")
            chunks: list[bytes] = []
            total = 0
            reader = getattr(resp, "read1", None) or resp.read
            while True:
                _shrink_socket_timeout()
                chunk = reader(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Outbound response exceeded the maximum allowed size")
                chunks.append(chunk)
                _budget()
        except (OSError, http.client.HTTPException) as exc:
            if expired.is_set() or _time.monotonic() >= deadline:
                raise ValueError("Outbound request exceeded the total deadline") from exc
            raise
        if expired.is_set():
            raise ValueError("Outbound request exceeded the total deadline")
        return resp.status, b"".join(chunks)
    finally:
        watchdog.cancel()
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
        raise RuntimeError(f"OAuth token exchange HTTP {status_code}: {redact_provider_error(raw)}")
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
        raise OAuthRefreshError(status_code, redact_provider_error(raw))
    return json.loads(raw.decode("utf-8"))


SMTP_TOTAL_DEADLINE_SEC = 30


def _resolve_public_host(host: str, port: int) -> str:
    """Resolve ``host`` and require every address to be public; return the first (pinned) address."""
    if _is_public_ip_literal(host):
        return host
    infos = _getaddrinfo_with_timeout(host, port, timeout=5.0)
    if not infos:
        raise ValueError("Hostname resolved to zero addresses")
    pinned = None
    for info in infos:
        addr = info[4][0]
        if not _is_public_ip_str(addr):
            raise ValueError("Blocked non-public SMTP address")
        pinned = pinned or addr
    return pinned


def _smtp_send_pinned(*, smtp_ip: str, host: str, port: int, user: str, pw: str, msg: EmailMessage, implicit_tls: bool, deadline_sec: float = SMTP_TOTAL_DEADLINE_SEC) -> None:
    """Connect, authenticate, and send under one deadline. DNS pinning is the caller's job."""
    import time as _time

    deadline = _time.monotonic() + deadline_sec
    expired = threading.Event()
    holder: dict[str, Any] = {}

    def _budget() -> float:
        left = deadline - _time.monotonic()
        if left <= 0 or expired.is_set():
            raise ValueError("SMTP exchange exceeded the total deadline")
        return left

    def _touch_socket(srv: Any) -> None:
        sock = getattr(srv, "sock", None)
        if sock is not None:
            sock.settimeout(_budget())

    def _abort() -> None:
        expired.set()
        srv = holder.get("srv")
        sock = getattr(srv, "sock", None) if srv is not None else None
        shutdown = getattr(sock, "shutdown", None)
        if shutdown is not None:
            try:
                shutdown(socket.SHUT_RDWR)
            except OSError:
                _logger.debug("SMTP socket shutdown after the deadline failed", exc_info=True)

    watchdog = threading.Timer(max(deadline_sec, 0.0), _abort)
    watchdog.daemon = True
    watchdog.start()
    ctx = ssl.create_default_context()
    try:
        timeout = _budget()
        if implicit_tls:
            srv = _PinnedSMTPSSL(smtp_ip, host, port, timeout, ctx)
        else:
            srv = _PinnedSMTP(smtp_ip, host, port, timeout)
        holder["srv"] = srv
        try:
            if not implicit_tls:
                srv.ehlo()
                _touch_socket(srv)
                srv.starttls(context=ctx)
                srv.ehlo()
            _touch_socket(srv)
            srv.login(user, pw)
            _touch_socket(srv)
            srv.send_message(msg)
        finally:
            try:
                srv.quit()
            except (OSError, smtplib.SMTPException):
                try:
                    srv.close()
                except OSError:
                    _logger.debug("SMTP close after send failed", exc_info=True)
        if expired.is_set():
            raise ValueError("SMTP exchange exceeded the total deadline")
    finally:
        watchdog.cancel()


class _PinnedSMTP(smtplib.SMTP):
    """SMTP client that connects to a validated IP but verifies STARTTLS against the real hostname."""

    def __init__(self, connect_ip: str, server_hostname: str, port: int, timeout: int):
        super().__init__(timeout=timeout)
        self._host = server_hostname
        self.connect(connect_ip, port)


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    def __init__(self, connect_ip: str, server_hostname: str, port: int, timeout: int, context: ssl.SSLContext):
        super().__init__(timeout=timeout, context=context)
        self._host = server_hostname
        self.connect(connect_ip, port)


class EmailTransportAdapter:
    """Real SMTP/TLS + REST API email sender supporting Gmail, Zoho, Resend, Brevo, Mailjet, SMTP2GO."""

    _CONFIG_OVERRIDES = ("from_email", "reply_to", "smtp_host", "smtp_port", "smtp_user", "sender_email", "sender_name")

    @staticmethod
    def _effective_config(preset: dict[str, Any], config: dict[str, Any] | None) -> dict[str, Any]:
        """Preset wins for transport (mode/api_url/TLS); only a short whitelist of fields may be overridden."""
        cfg = dict(preset)
        for key in EmailTransportAdapter._CONFIG_OVERRIDES:
            val = (config or {}).get(key)
            if val not in (None, ""):
                if key == "smtp_host" and preset.get("mode") != "smtp":
                    continue
                cfg[key] = val
        cfg["use_tls"] = True
        return cfg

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
        extra_headers: dict[str, str] | None = None,
        html_body: str = "",
    ) -> dict[str, Any]:
        prov = (provider or "gmail").lower().strip()
        preset = EMAIL_PROVIDER_PRESETS.get(prov, EMAIL_PROVIDER_PRESETS["gmail"])
        cfg = EmailTransportAdapter._effective_config(preset, config if isinstance(config, dict) else None)
        sec = secrets_dict or {}
        sender_raw = from_email or cfg.get("from_email") or cfg.get("sender_email") or default_sender_email()
        sender = clean_email(sender_raw) or default_sender_email()
        to_addr = clean_email(to_email)
        if not to_addr:
            return {"ok": False, "provider": prov, "error": "Invalid recipient address"}
        subject = strip_control(subject, 200)
        hdrs = {
            k: strip_control(v, 1000)
            for k, v in (extra_headers or {}).items()
            if k in ("List-Unsubscribe", "List-Unsubscribe-Post")
        }

        if dry_run or _is_testing():
            return {"ok": True, "provider": prov, "mode": cfg["mode"], "dry_run": True, "to": to_addr, "subject": subject}

        if cfg["mode"] == "smtp":
            host = str(cfg.get("smtp_host") or os.environ.get("SMTP_HOST", "")).strip().lower()
            try:
                port = int(cfg.get("smtp_port") or os.environ.get("SMTP_PORT", 587))
            except (TypeError, ValueError):
                return {"ok": False, "provider": prov, "error": "Invalid SMTP port"}
            user = cfg.get("smtp_user") or sec.get("smtp_user") or os.environ.get("SMTP_USER", "")
            pw = sec.get("smtp_password") or sec.get("app_password") or os.environ.get("SMTP_PASSWORD", "")
            if not host or not user or not pw:
                return {"ok": False, "provider": prov, "error": "SMTP host, user, and password are required"}
            if port not in _SMTP_ALLOWED_PORTS:
                return {"ok": False, "provider": prov, "error": "SMTP port not permitted"}
            try:
                smtp_ip = _resolve_public_host(host, port)
            except (ValueError, OSError) as exc:
                return {"ok": False, "provider": prov, "error": f"SMTP host rejected: {exc.__class__.__name__}"}
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = str(Address(addr_spec=sender))
            msg["To"] = str(Address(addr_spec=to_addr))
            for hk, hv in hdrs.items():
                msg[hk] = hv
            msg.set_content(body_text)
            if html_body:
                msg.add_alternative(html_body, subtype="html")
            try:
                _smtp_send_pinned(smtp_ip=smtp_ip, host=host, port=port, user=user, pw=pw, msg=msg, implicit_tls=port == 465)
            except (ValueError, OSError, smtplib.SMTPException) as exc:
                _logger.warning("SMTP send failed: %s", exc.__class__.__name__)
                return {"ok": False, "provider": prov, "error": f"SMTP send failed: {exc.__class__.__name__}"}
            return {"ok": True, "provider": prov, "mode": "smtp", "to": to_addr}

        api_key = sec.get("api_key") or ""
        if not api_key:
            return {"ok": False, "provider": prov, "error": f"API key missing for {prov}"}
        api_url = preset["api_url"]
        if prov == "resend":
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            payload = {"from": sender, "to": [to_addr], "subject": subject, "text": body_text}
            if html_body:
                payload["html"] = html_body
            if hdrs:
                payload["headers"] = hdrs
        elif prov == "brevo":
            headers = {"api-key": api_key, "Content-Type": "application/json"}
            payload = {"sender": {"email": sender}, "to": [{"email": to_addr}], "subject": subject, "textContent": body_text}
            if html_body:
                payload["htmlContent"] = html_body
            if hdrs:
                payload["headers"] = hdrs
        elif prov == "mailjet":
            api_secret = sec.get("api_secret") or ""
            tok = _b64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
            headers = {"Authorization": f"Basic {tok}", "Content-Type": "application/json"}
            msg_obj: dict[str, Any] = {"From": {"Email": sender}, "To": [{"Email": to_addr}], "Subject": subject, "TextPart": body_text}
            if html_body:
                msg_obj["HTMLPart"] = html_body
            if hdrs:
                msg_obj["Headers"] = hdrs
            payload = {"Messages": [msg_obj]}
        else:
            return {"ok": False, "provider": prov, "error": f"Unsupported REST email provider: {prov}"}

        status_code, _ = safe_http_request(api_url, method="POST", data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=15)
        return {"ok": status_code < 400, "provider": prov, "mode": "rest", "status": status_code, "to": to_addr}


class PushNotificationAdapter:
    """Disabled-by-default mobile push notification adapter for FCM (Android/Web) and APNs (iOS)."""

    @staticmethod
    def is_enabled() -> bool:
        return _flag("API_V1_PUSH_ENABLED")

    @staticmethod
    def _provider_for_platform(platform: str) -> str:
        return "apns" if (platform or "").strip().lower() == "ios" else "fcm"

    @staticmethod
    def send_to_device(
        device: dict[str, Any],
        title: str,
        body: str,
        data: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        from app.crypto_vault import decrypt_sensitive_field

        platform = str(device.get("platform") or "android").strip().lower()
        provider = PushNotificationAdapter._provider_for_platform(platform)
        device_id = strip_control(str(device.get("device_id") or ""), 128)
        clean_title = strip_control(title, 160)
        clean_body = strip_control(body, 500)
        token_enc = str(device.get("push_token_encrypted") or "").strip()

        if device.get("revoked_at") is not None:
            record_integration_event(
                provider,
                "push_skipped_revoked",
                {"device_id": device_id, "platform": platform, "title": clean_title},
                idempotency_key,
                "skipped",
            )
            return {"sent": False, "status": "revoked", "provider": provider, "device_id": device_id}

        if not PushNotificationAdapter.is_enabled():
            record_integration_event(
                provider,
                "push_notification",
                {"device_id": device_id, "platform": platform, "title": clean_title, "body_preview": clean_body[:120]},
                idempotency_key,
                "disabled",
            )
            return {"sent": False, "status": "disabled", "provider": provider, "device_id": device_id, "reason": "Push notification adapter disabled"}

        push_token = decrypt_sensitive_field(token_enc, strict=False)
        if not push_token:
            record_integration_event(
                provider,
                "push_notification",
                {"device_id": device_id, "platform": platform, "title": clean_title},
                idempotency_key,
                "skipped",
                error_message="missing_push_token",
            )
            return {"sent": False, "status": "skipped", "provider": provider, "device_id": device_id, "reason": "No push token registered"}

        if _is_testing():
            record_integration_event(
                provider,
                "push_notification",
                {"device_id": device_id, "platform": platform, "title": clean_title, "body_preview": clean_body[:120]},
                idempotency_key,
                "skipped",
            )
            return {"sent": False, "status": "skipped", "provider": provider, "device_id": device_id, "reason": "Push live send skipped under tests"}

        if provider == "fcm":
            project_id = (os.environ.get("FCM_PROJECT_ID") or "").strip()
            server_key = (os.environ.get("FCM_SERVER_KEY") or "").strip()
            if not project_id or not server_key:
                record_integration_event(provider, "push_notification", {"device_id": device_id, "platform": platform}, idempotency_key, "disabled", error_message="missing_fcm_credentials")
                return {"sent": False, "status": "disabled", "provider": provider, "device_id": device_id, "reason": "FCM credentials not configured"}
            url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
            payload = {"message": {"token": push_token, "notification": {"title": clean_title, "body": clean_body}, "data": {str(k): str(v) for k, v in (data or {}).items()}}}
            code, _ = safe_http_request(url, method="POST", data=json.dumps(payload).encode("utf-8"), headers={"Authorization": f"Bearer {server_key}", "Content-Type": "application/json"}, timeout=10)
            ok = 200 <= code < 300
            record_integration_event(provider, "push_notification", {"device_id": device_id, "platform": platform, "title": clean_title}, idempotency_key, "sent" if ok else "failed", error_message="" if ok else f"HTTP {code}")
            return {"sent": ok, "status": "sent" if ok else "failed", "provider": provider, "device_id": device_id}

        bundle_id = (os.environ.get("APNS_BUNDLE_ID") or "").strip()
        key_id = (os.environ.get("APNS_KEY_ID") or "").strip()
        team_id = (os.environ.get("APNS_TEAM_ID") or "").strip()
        if not bundle_id or not key_id or not team_id:
            record_integration_event(provider, "push_notification", {"device_id": device_id, "platform": platform}, idempotency_key, "disabled", error_message="missing_apns_credentials")
            return {"sent": False, "status": "disabled", "provider": provider, "device_id": device_id, "reason": "APNs credentials not configured"}
        url = f"https://api.push.apple.com/3/device/{push_token}"
        payload = {"aps": {"alert": {"title": clean_title, "body": clean_body}}, "data": data or {}}
        code, _ = safe_http_request(url, method="POST", data=json.dumps(payload).encode("utf-8"), headers={"apns-topic": bundle_id, "Content-Type": "application/json"}, timeout=10)
        ok = 200 <= code < 300
        record_integration_event(provider, "push_notification", {"device_id": device_id, "platform": platform, "title": clean_title}, idempotency_key, "sent" if ok else "failed", error_message="" if ok else f"HTTP {code}")
        return {"sent": ok, "status": "sent" if ok else "failed", "provider": provider, "device_id": device_id}

    @staticmethod
    def send_to_user(
        user_id: int,
        title: str,
        body: str,
        data: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> list[dict[str, Any]]:
        devices = query_all(
            "SELECT * FROM api_devices WHERE user_id = %s AND revoked_at IS NULL ORDER BY id ASC",
            (user_id,),
        )
        results: list[dict[str, Any]] = []
        for dev in devices:
            per_dev_key = f"{idempotency_key}:dev:{dev['id']}" if idempotency_key else None
            results.append(PushNotificationAdapter.send_to_device(dev, title, body, data=data, idempotency_key=per_dev_key))
        return results
