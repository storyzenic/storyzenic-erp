"""Integrations Control Center, Custom Allowlisted Plugins & MCP Token Management."""
from __future__ import annotations

from datetime import timedelta
import base64
import hmac
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, url_for
from psycopg.types.json import Jsonb

from app.adapters import (
    oauth_scope_param,
    EmailDNSVerifier,
    FramerWebhookAdapter,
    GoogleDriveAdapter,
    NotificationAdapter,
    PROVIDER_CATALOG,
    PROVIDER_META,
    WebsiteBridgeAdapter,
    exchange_oauth_code,
    get_connection_raw,
    hmac_hex_equal,
    record_integration_event,
    run_connection_health_check,
    sanitize_connection_payload,
    upsert_connection,
    webhook_secret_for,
)
from app.audit import log_audit
from app.calendar_sync import handle_google_calendar_push
from app.auth import require_recent_auth, verify_reauth_password
from app.crypto_vault import CredentialDecryptionError, decrypt_credentials, decrypt_credentials_strict, encrypt_credentials, encrypt_sensitive_field
from app.db import db_cursor, query_all, query_one
from app.mcp_server import MCP_READ_ONLY_TOOLS, MCP_TOOLS, generate_mcp_token
from app.plugin_registry import ALLOWLISTED_HANDLERS, execute_plugin
from app.rate_limit import hit as rate_hit
from app.rbac import require_module
from app.safe_input import (
    as_dict,
    bounded_int,
    clean_text,
    ip_limits_disabled,
    json_body,
    register_input_error_handlers,
)
from app.scheduling_service import calendly_webhooks_enabled, handle_calendly_webhook
from app.site_urls import is_production, public_site_host, public_site_url
from app.utils import DHAKA_TZ, get_json_object, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.integrations")

integrations_bp = Blueprint("integrations", __name__)
register_input_error_handlers(integrations_bp)

PRIVILEGED_MCP_ROLES = ("owner", "accounts")
MCP_DEFAULT_EXPIRY_DAYS = 90
MCP_MAX_EXPIRY_DAYS = 365


@integrations_bp.route("/integrations")
@require_module("integrations", "view")
def integrations_home():
    existing = query_all(
        """
        SELECT id, provider, display_name, category, is_enabled, sandbox_mode,
               config_json, secret_hint, last_health_status, last_health_message, last_checked_at
        FROM integration_connections
        ORDER BY id
        """
    )
    by_provider = {r["provider"]: r for r in existing}
    connections = []
    for meta in PROVIDER_CATALOG:
        rec = by_provider.get(meta["provider"]) or {
            "provider": meta["provider"],
            "display_name": meta["display_name"],
            "category": meta["category"],
            "is_enabled": False,
            "sandbox_mode": True,
            "config_json": {},
            "secret_hint": "",
            "last_health_status": "untested",
            "last_health_message": "",
            "last_checked_at": None,
        }
        connections.append({**meta, **rec})

    events = query_all("SELECT * FROM integration_events ORDER BY id DESC LIMIT 60")
    telegram_links = query_all(
        """
        SELECT tl.id, tl.user_id, tl.telegram_user_id, tl.telegram_username, tl.is_active, tl.verified_at, tl.created_at,
               u.full_name, u.email, d.code AS role_code
        FROM telegram_user_links tl
        JOIN users u ON u.id = tl.user_id
        JOIN designations d ON d.id = u.designation_id
        ORDER BY tl.id DESC
        """
    )
    users = query_all("SELECT u.id, u.full_name, u.email, d.code AS role_code FROM users u JOIN designations d ON d.id = u.designation_id WHERE u.status = 'active' ORDER BY u.full_name")
    plugins = query_all("SELECT * FROM custom_plugins ORDER BY id DESC")
    plugin_runs = query_all(
        """
        SELECT pe.*, cp.name AS plugin_name, cp.handler_name
        FROM plugin_executions pe
        JOIN custom_plugins cp ON cp.id = pe.plugin_id
        ORDER BY pe.id DESC LIMIT 40
        """
    )
    mcp_tokens = query_all(
        """
        SELECT t.id, t.label, t.user_id, t.token_prefix, t.allowed_tools, t.is_active, t.last_used_at, t.created_at,
               t.expires_at, t.allowed_cidrs, u.full_name AS user_name, d.code AS role_code
        FROM mcp_tokens t
        JOIN users u ON u.id = t.user_id
        JOIN designations d ON d.id = u.designation_id
        ORDER BY t.id DESC
        """
    )
    app_base = str(current_app.config.get("APP_BASE_URL") or "").strip().rstrip("/")
    if not app_base:
        app_base = request.url_root.rstrip("/")
    calendly_conn = next((c for c in connections if c.get("provider") == "calendly"), None)
    clickup_conn = next((c for c in connections if c.get("provider") == "clickup"), None)
    clickup_bindings = query_all(
        "SELECT id, clickup_list_id, project_id, direction, conflict_policy, is_enabled, last_full_sync_at, created_at FROM clickup_list_bindings ORDER BY id DESC"
    )
    from app.clickup_import import list_import_overview

    clickup_import = list_import_overview(limit=15)
    return render_template(
        "integrations.html",
        connections=connections,
        events=events,
        telegram_links=telegram_links,
        users=users,
        plugins=plugins,
        plugin_runs=plugin_runs,
        handlers=ALLOWLISTED_HANDLERS,
        mcp_tokens=mcp_tokens,
        mcp_tools=MCP_TOOLS,
        mcp_read_only_tools=sorted(MCP_READ_ONLY_TOOLS),
        mcp_tool_count=len(MCP_TOOLS),
        default_dns_domain=public_site_host(),
        calendly_conn=calendly_conn,
        calendly_webhook_url=f"{app_base}/api/v1/webhooks/calendly",
        calendly_webhooks_enabled=calendly_webhooks_enabled(),
        clickup_conn=clickup_conn,
        clickup_bindings=clickup_bindings,
        clickup_import=clickup_import,
    )


def _allow_mock_oauth() -> bool:
    if os.environ.get("FLASK_ENV", "").strip().lower() == "production":
        return os.environ.get("ALLOW_MOCK_OAUTH", "false").strip().lower() in ("1", "true", "yes")
    env_val = os.environ.get("ALLOW_MOCK_OAUTH", "").strip().lower()
    if env_val in ("1", "true", "yes"):
        return True
    if env_val in ("0", "false", "no"):
        return False
    return bool(current_app.config.get("TESTING"))


def _is_live_connection(existing: dict | None) -> bool:
    return existing is not None and not bool(existing["sandbox_mode"])


def _live_change_refusal(password: Any):
    """Going live, or touching a connection that is live, is for the Owner and needs the password again."""
    from app.rbac import is_superadmin_user

    if not is_superadmin_user(g.current_user):
        return jsonify({"error": "Only the owner can switch to or modify a live (non-sandbox) integration"}), 403
    reauth = verify_reauth_password(g.current_user, password or "")
    if reauth == "limited":
        return jsonify({"error": "Too many failed verification attempts. Try again later."}), 429
    if reauth != "ok":
        return jsonify({"error": "confirm_password is required to enable or modify live mode", "confirm_password_required": True}), 403
    return None


def _live_oauth_refusal():
    """Same rule for the OAuth redirects, which are GET requests: Owner plus a recent password proof."""
    from app.auth import recent_auth_ok, step_up_required_response
    from app.rbac import is_superadmin_user

    if not is_superadmin_user(g.current_user):
        return jsonify({"error": "Only the owner can connect or replace a live (non-sandbox) integration"}), 403
    return None if recent_auth_ok() else step_up_required_response()


@integrations_bp.route("/integrations/oauth/<provider>/start", methods=["GET"])
@require_module("integrations", "edit")
def oauth_start(provider: str):
    meta = PROVIDER_META.get(provider)
    if not meta or meta.get("auth_type") != "oauth2":
        abort(404)
    conn = get_connection_raw(provider)
    cfg = (conn.get("config_json") or {}) if conn else {}
    client_id = (cfg.get("client_id") or cfg.get("app_key") or os.environ.get(f"{provider.upper()}_CLIENT_ID", "")).strip()
    live_redirect = bool(client_id and request.args.get("mode") == "live" and meta.get("auth_url"))
    if live_redirect or _is_live_connection(conn):
        refusal = _live_oauth_refusal()
        if refusal:
            return refusal
    if request.args.get("check") == "1":
        return jsonify({"ok": True})

    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO oauth_states (state, provider, user_id, code_verifier, redirect_after) VALUES (%s, %s, %s, %s, '/integrations')",
            (state, provider, g.current_user["id"], verifier),
        )

    if live_redirect:
        cb_url = url_for("integrations.oauth_callback", provider=provider, _external=True)
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": cb_url,
            "scope": oauth_scope_param(meta),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if "accounts.google.com" in meta["auth_url"]:
            params.update({"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"})
        return redirect(f"{meta['auth_url']}?{urlencode(params)}")

    if not _allow_mock_oauth():
        return jsonify({"error": f"Configure {meta['display_name']} client_id or enable ALLOW_MOCK_OAUTH=true for local gateway test."}), 400
    return redirect(url_for("integrations.oauth_gateway_simulator", provider=provider, state=state))


@integrations_bp.route("/integrations/oauth/gateway/<provider>", methods=["GET", "POST"])
@require_module("integrations", "edit")
def oauth_gateway_simulator(provider: str):
    if not _allow_mock_oauth():
        abort(403)
    meta = PROVIDER_META.get(provider)
    state = request.args.get("state") or request.form.get("state") or ""
    st_row = query_one("SELECT * FROM oauth_states WHERE state = %s AND provider = %s AND expires_at > (NOW() AT TIME ZONE 'UTC')", (state, provider))
    if not meta or not st_row:
        return jsonify({"error": "Invalid or expired OAuth state"}), 400
    if request.method == "POST":
        if request.form.get("decision") == "deny":
            return redirect("/integrations?oauth_denied=" + provider)
        code = "szcode_" + secrets.token_urlsafe(16)
        account_label = (request.form.get("account_label") or f"{g.current_user['email']} ({meta['display_name']})").strip()
        return redirect(url_for("integrations.oauth_callback", provider=provider, code=code, state=state, account_label=account_label))
    return render_template("oauth_consent.html", provider_meta=meta, state=state, scopes=[x for x in re.split(r"[,\s]+", meta.get("scopes") or "read,write") if x])


@integrations_bp.route("/integrations/oauth/<provider>/callback", methods=["GET"])
@require_module("integrations", "edit")
def oauth_callback(provider: str):
    meta = PROVIDER_META.get(provider)
    state = (request.args.get("state") or "").strip()
    code = (request.args.get("code") or "").strip()
    if not meta or not state or not code:
        return jsonify({"error": "Missing OAuth code or state"}), 400
    simulated = code.startswith("szcode_") and _allow_mock_oauth()
    existing = get_connection_raw(provider)
    if not simulated or _is_live_connection(existing):
        refusal = _live_oauth_refusal()
        if refusal:
            return refusal

    with db_cursor(commit=True) as cur:
        cur.execute(
            "DELETE FROM oauth_states WHERE state = %s AND provider = %s AND user_id = %s AND expires_at > (NOW() AT TIME ZONE 'UTC') RETURNING *",
            (state, provider, g.current_user["id"]),
        )
        st_row = cur.fetchone()
    if not st_row:
        return jsonify({"error": "OAuth CSRF state mismatch or expired"}), 403

    cfg = (existing.get("config_json") or {}) if existing else {}
    try:
        sec = decrypt_credentials_strict(existing["credentials_encrypted"]) if existing else {}
    except CredentialDecryptionError:
        return jsonify({"error": "Stored credentials cannot be decrypted; restore INTEGRATION_ENCRYPTION_KEY before reconnecting."}), 409
    account_label = clean_text(request.args.get("account_label") or g.current_user["email"], 200, keep_newlines=False)
    scope_val = meta.get("scopes", "")

    if simulated:
        access_token = f"szoauth_{provider}_{secrets.token_urlsafe(18)}"
        refresh_token = f"szref_{provider}_{secrets.token_urlsafe(18)}"
        is_sandbox = True
        expires_at = utc_now() + timedelta(hours=1)
        health_msg = f"Sandbox OAuth2 connected as {account_label}"
    else:
        token_url = meta.get("token_url") or ""
        client_id = (cfg.get("client_id") or cfg.get("app_key") or os.environ.get(f"{provider.upper()}_CLIENT_ID", "")).strip()
        client_secret = (sec.get("client_secret") or sec.get("app_secret") or os.environ.get(f"{provider.upper()}_CLIENT_SECRET", "")).strip()
        if not token_url or not client_id or not client_secret:
            return jsonify({"error": f"Live OAuth2 client credentials / token_url not configured for {provider}."}), 400
        cb_url = url_for("integrations.oauth_callback", provider=provider, _external=True)
        try:
            tok = exchange_oauth_code(
                provider=provider,
                token_url=token_url,
                client_id=client_id,
                client_secret=client_secret,
                code=code,
                redirect_uri=cb_url,
                code_verifier=st_row.get("code_verifier") or "",
            )
        except Exception as exc:
            record_integration_event(provider, "oauth_exchange_failed", {"error": str(exc)[:240]}, status="failed", error_message=str(exc)[:240])
            return jsonify({"error": f"OAuth2 authorization code exchange failed: {exc}"}), 502
        access_token = (tok.get("access_token") or "").strip()
        if not access_token:
            return jsonify({"error": "OAuth2 provider response missing access_token"}), 502
        refresh_token = (tok.get("refresh_token") or "").strip()
        try:
            expires_in = int(tok["expires_in"]) if tok.get("expires_in") not in (None, "") else None
        except (TypeError, ValueError):
            expires_in = None
        scope_val = str(tok.get("scope") or scope_val)
        is_sandbox = False
        expires_at = utc_now() + timedelta(seconds=max(60, expires_in)) if expires_in is not None else None
        health_msg = f"OAuth2 connected as {account_label}"

    new_sec = {"access_token": access_token}
    if refresh_token:
        new_sec["refresh_token"] = refresh_token

    saved = upsert_connection(
        provider=provider,
        is_enabled=True,
        sandbox_mode=is_sandbox,
        config_json=cfg,
        new_secrets=new_sec,
        user_id=g.current_user["id"],
        auth_mode="oauth2",
        token_expires_at=expires_at,
        oauth_scope=scope_val,
        connected_account_label=account_label,
        clear_token_expiry=expires_at is None,
    )
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE integration_connections SET last_health_status = 'healthy', last_health_message = %s, last_checked_at = %s WHERE provider = %s",
            (health_msg, utc_now(), provider),
        )
    log_audit("integration_oauth_connected", "integration", provider, new_data={"account_label": account_label, "scope": scope_val, "sandbox": is_sandbox})
    record_integration_event(provider, "oauth_connected", {"account_label": account_label, "mode": saved["auth_mode"], "sandbox": is_sandbox}, status="sent")
    return redirect(f"/integrations?connected={provider}")


@integrations_bp.route("/integrations/api/connections/<provider>", methods=["POST"])
@require_module("integrations", "edit")
def api_save_connection(provider: str):
    if provider not in PROVIDER_META:
        return jsonify({"error": "Unknown provider"}), 404
    data = json_body()
    raw_cfg, raw_sec = data.get("config_json"), data.get("secrets")
    config_json, new_secrets = sanitize_connection_payload(provider, raw_cfg, raw_sec, strict=True)
    ignored_config = sorted(set(map(str, as_dict(raw_cfg))) - set(config_json))
    ignored_secrets = sorted(set(map(str, as_dict(raw_sec))) - set(new_secrets))
    want_sandbox = bool(data.get("sandbox_mode", True))
    existing = get_connection_raw(provider)
    going_live = (not want_sandbox) and (existing is None or bool(existing["sandbox_mode"]))
    want_enabled = bool(data.get("is_enabled", False))
    existing_live = _is_live_connection(existing)
    kill_switch = (not want_enabled) and not new_secrets and config_json == ((existing.get("config_json") or {}) if existing else {})
    if existing_live and kill_switch:
        # Switching off stays password-free for every editor, but must not double as a downgrade to sandbox.
        want_sandbox = False
    elif going_live or existing_live:
        refusal = _live_change_refusal(data.get("confirm_password"))
        if refusal:
            return refusal
    saved = upsert_connection(
        provider=provider,
        is_enabled=want_enabled,
        sandbox_mode=want_sandbox,
        config_json=config_json,
        new_secrets=new_secrets,
        user_id=g.current_user["id"],
    )
    if provider == "calendly":
        from app.blueprints.website import _invalidate_site_cache

        _invalidate_site_cache()
    # Never log secret values in audit_log
    log_audit(
        "integration_updated",
        "integration",
        provider,
        new_data={
            "is_enabled": saved["is_enabled"],
            "sandbox_mode": saved["sandbox_mode"],
            "secret_hint": saved["secret_hint"],
            "config_keys": sorted(config_json.keys()),
            "secret_keys_changed": sorted(k for k, v in new_secrets.items() if v),
            "went_live": going_live,
        },
    )
    return jsonify({"ok": True, "connection": saved, "ignored_config_keys": ignored_config, "ignored_secret_keys": ignored_secrets})


def _test_preview(provider: str, cfg: dict) -> dict:
    """What a live test would do, without performing any side effect."""
    actor_email = g.current_user["email"]
    previews = {
        "slack": {"action": "post message", "channel": cfg.get("default_channel") or "#studio-ops"},
        "discord": {"action": "post message", "channel": cfg.get("production_channel") or "production"},
        "telegram": {"action": "send message", "chat_id": cfg.get("default_chat_id") or "ops"},
        "gmail": {"action": "send test e-mail", "to": actor_email},
        "custom_email": {"action": "send test e-mail", "to": actor_email},
        "google_drive": {"action": "create sample folder", "name": "Sample Client - Pilot Edit"},
        "hubspot": {"action": "dry-run lead sync (no external call)"},
        "vercel": {"action": "trigger production deploy hook"},
        "indexnow": {"action": "ping search engines", "site": public_site_url()},
    }
    return {"dry_run": True, "would": previews.get(provider, {"action": "none (no provider-specific action)"})}


@integrations_bp.route("/integrations/api/connections/<provider>/test", methods=["POST"])
@require_module("integrations", "edit")
def api_test_connection(provider: str):
    """Dry-run by default: reports a would-do preview. A live test is owner-only, password-confirmed and
    can only target the configured default destination or the actor's own mailbox."""
    if provider not in PROVIDER_META:
        return jsonify({"error": "Unknown provider"}), 404
    data = json_body()
    dry_run = data.get("dry_run", True) is not False
    conn = get_connection_raw(provider)
    cfg = as_dict((conn or {}).get("config_json"))
    if dry_run:
        health = run_connection_health_check(provider, dry_run=True)
        return jsonify({"ok": True, "health": health, "adapter_result": _test_preview(provider, cfg)})

    from app.rbac import is_superadmin_user

    if not is_superadmin_user(g.current_user):
        return jsonify({"error": "Only the owner can run a live integration test"}), 403
    reauth = verify_reauth_password(g.current_user, data.get("confirm_password") or "")
    if reauth == "limited":
        return jsonify({"error": "Too many failed verification attempts. Try again later."}), 429
    if reauth != "ok":
        return jsonify({"error": "confirm_password is required for a live test"}), 403
    if not conn or not conn["is_enabled"] or conn["sandbox_mode"]:
        return jsonify({"error": "Live tests require an enabled, non-sandbox connection"}), 409
    health = run_connection_health_check(provider, dry_run=False)
    extra: dict = {}
    if provider == "slack":
        extra = NotificationAdapter.send_slack(cfg.get("default_channel") or "#studio-ops", "StoryZenic Integration Test")
    elif provider == "discord":
        extra = NotificationAdapter.send_discord(cfg.get("production_channel") or "production", "StoryZenic Discord Test")
    elif provider == "telegram":
        extra = NotificationAdapter.send_telegram(str(cfg.get("default_chat_id") or "ops"), "StoryZenic Telegram Bot Test")
    elif provider in ("gmail", "custom_email"):
        extra = NotificationAdapter.send_email(g.current_user["email"], "StoryZenic Email Adapter Test", "Test message queued.")
    elif provider == "google_drive":
        extra = GoogleDriveAdapter.ensure_client_folder("Sample Client", "Pilot Edit")
    elif provider == "vercel":
        extra = WebsiteBridgeAdapter.trigger_vercel_deploy("Integration Hub live test")
    else:
        return jsonify({"error": f"Live test is not supported for {provider}"}), 400
    log_audit("integration_live_test", "integration", provider, new_data={"result_status": extra.get("status"), "sandbox": False})
    return jsonify({"ok": True, "health": health, "adapter_result": extra})


@integrations_bp.route("/integrations/api/email/dns-check", methods=["POST"])
@require_module("integrations", "edit")
def api_email_dns_check():
    data = json_body()
    if not ip_limits_disabled() and not rate_hit(f"dnscheck:{g.current_user['id']}", 10, 60):
        return jsonify({"error": "Too many DNS checks; try again shortly."}), 429
    domain = clean_text(data.get("domain") or public_site_host(), 253, keep_newlines=False)
    selector = clean_text(data.get("dkim_selector") or "default", 63, keep_newlines=False)
    res = EmailDNSVerifier.check_domain(domain, selector)
    return jsonify({"ok": True, "dns": res})


@integrations_bp.route("/integrations/api/framer/replay", methods=["POST"])
@require_module("integrations", "edit")
def api_framer_replay():
    data = json_body()
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {"name": "Framer Replay Lead", "email": "replay@creator.example", "budget": 2400}
    raw = json.dumps(payload).encode("utf-8")
    sig_valid = FramerWebhookAdapter.verify_signature(raw, data.get("signature") if isinstance(data.get("signature"), str) else None)
    record_integration_event("framer", "payload_replay", {"signature_checked": True, "valid": sig_valid, "lead_email": str(payload.get("email", ""))[:200]}, status="sent")
    return jsonify({"ok": True, "signature_valid": sig_valid, "replayed_payload": payload})


TELEGRAM_VERIFY_TTL_MIN = 15


def _hash_link_code(code: str) -> str:
    return hashlib.sha256(f"sz-tg-link:{code}".encode()).hexdigest()


@integrations_bp.route("/integrations/api/telegram-links", methods=["POST"])
@require_module("integrations", "edit")
def api_link_telegram_user():
    """Create a PENDING Telegram link; it becomes active only after a one-time code is redeemed (D-28)."""
    data = json_body()
    from app.rbac import is_superadmin_user

    uid = bounded_int(data.get("user_id"), 1, 2**31 - 1, default=g.current_user["id"])
    if not is_superadmin_user(g.current_user):
        uid = g.current_user["id"]  # non-owners may only bind their own Telegram identity
    tg_id = clean_text(data.get("telegram_user_id"), 32, keep_newlines=False)
    if not tg_id or not re.fullmatch(r"-?[0-9]{3,20}|[A-Za-z0-9_-]{3,32}", tg_id):
        return jsonify({"error": "user_id and a valid telegram_user_id are required"}), 400
    if not query_one("SELECT id FROM users WHERE id = %s AND status = 'active'", (uid,)):
        return jsonify({"error": "user_id must be an active user"}), 400
    code = secrets.token_hex(4).upper()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO telegram_user_links (user_id, telegram_user_id, telegram_username, is_active, verified_at, verification_hash, verification_expires_at)
            VALUES (%s, %s, %s, FALSE, NULL, %s, (NOW() AT TIME ZONE 'UTC') + make_interval(mins => %s))
            ON CONFLICT (user_id) DO UPDATE SET
                telegram_user_id = EXCLUDED.telegram_user_id,
                telegram_username = EXCLUDED.telegram_username,
                is_active = FALSE, verified_at = NULL,
                verification_hash = EXCLUDED.verification_hash,
                verification_expires_at = EXCLUDED.verification_expires_at
            RETURNING id, user_id, telegram_user_id, telegram_username, is_active, verified_at, created_at
            """,
            (uid, tg_id, clean_text(data.get("telegram_username"), 64, keep_newlines=False), _hash_link_code(code), TELEGRAM_VERIFY_TTL_MIN),
        )
        link = cur.fetchone()
        log_audit("telegram_user_link_requested", "telegram_user_link", link["id"], new_data={"user_id": uid, "telegram_user_id": tg_id}, cur=cur)
    delivery = NotificationAdapter.send_telegram(
        tg_id,
        f"StoryZenic ERP link code: {code} (expires in {TELEGRAM_VERIFY_TTL_MIN} min). Ignore if you did not request it.",
        idempotency_key=f"tglink:{link['id']}:{_hash_link_code(code)[:12]}",
        redact_body=True,
    )
    payload = {"ok": True, "link": link, "expires_in_minutes": TELEGRAM_VERIFY_TTL_MIN}
    status = delivery.get("status")
    if delivery.get("sent"):
        payload["code_delivery"] = "telegram_bot"
    elif status == "sandbox":
        payload["code_delivery"] = "not_sent_sandbox"
        payload["verification_code"] = code
    elif status == "disabled":
        payload["code_delivery"] = "returned_to_creator"
        payload["verification_code"] = code
    else:
        return jsonify({"error": "Telegram did not accept the link code. It was not returned because the bot is enabled."}), 502
    return jsonify(payload), 201


@integrations_bp.route("/integrations/api/telegram-links/<int:link_id>/verify", methods=["POST"])
@require_module("integrations", "edit")
def api_verify_telegram_link(link_id: int):
    data = json_body()
    code = clean_text(data.get("code"), 32, keep_newlines=False).upper()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE telegram_user_links
            SET is_active = TRUE, verified_at = (NOW() AT TIME ZONE 'UTC'), verification_hash = '', verification_expires_at = NULL
            WHERE id = %s AND verification_hash <> '' AND verification_hash = %s
              AND verification_expires_at > (NOW() AT TIME ZONE 'UTC')
            RETURNING id, user_id, telegram_user_id, is_active, verified_at
            """,
            (link_id, _hash_link_code(code)),
        )
        link = cur.fetchone()
        if link:
            log_audit("telegram_user_link_verified", "telegram_user_link", link_id, new_data={"user_id": link["user_id"]}, cur=cur)
    if not link:
        return jsonify({"error": "Invalid or expired verification code"}), 400
    return jsonify({"ok": True, "link": link})


# ---------------------------------------------------------------------------
# Sandboxed Custom Plugins (/integrations/plugins)
# ---------------------------------------------------------------------------
@integrations_bp.route("/integrations/plugins")
@require_module("integrations", "view")
def plugins_page():
    return integrations_home()


@integrations_bp.route("/integrations/api/plugins", methods=["POST"])
@require_module("integrations", "edit")
def api_register_plugin():
    data = json_body()
    name = clean_text(data.get("name"), 120, keep_newlines=False)
    handler = clean_text(data.get("handler_name"), 80, keep_newlines=False)
    if handler not in ALLOWLISTED_HANDLERS:
        return jsonify({"error": "Handler rejected: only allowlisted handlers can be registered (no arbitrary code execution)"}), 400
    if not name:
        return jsonify({"error": "Plugin name is required"}), 400
    pkey = re.sub(r"[^a-z0-9_-]", "-", clean_text(data.get("plugin_key") or name, 80, keep_newlines=False).lower()).strip("-")
    plugin_cfg = data.get("config_json")
    if plugin_cfg is not None and not isinstance(plugin_cfg, dict):
        return jsonify({"error": "config_json must be an object"}), 400
    perms = ALLOWLISTED_HANDLERS[handler]["required_permissions"]

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO custom_plugins (plugin_key, name, handler_name, description, permissions, config_json, is_enabled, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (plugin_key) DO UPDATE SET
                name = EXCLUDED.name,
                handler_name = EXCLUDED.handler_name,
                description = EXCLUDED.description,
                config_json = EXCLUDED.config_json
            RETURNING *
            """,
            (pkey, name, handler, clean_text(data.get("description"), 500, keep_newlines=False), perms, Jsonb(plugin_cfg or {}), bool(data.get("is_enabled", True)), g.current_user["id"]),
        )
        plugin = cur.fetchone()
    log_audit("plugin_registered", "custom_plugin", plugin["id"], new_data={"plugin_key": pkey, "handler": handler})
    return jsonify({"ok": True, "plugin": plugin}), 201


@integrations_bp.route("/integrations/api/plugins/<int:plugin_id>/toggle", methods=["POST"])
@require_module("integrations", "edit")
def api_toggle_plugin(plugin_id: int):
    row = query_one("SELECT * FROM custom_plugins WHERE id = %s", (plugin_id,))
    if not row:
        return jsonify({"error": "Plugin not found"}), 404
    nxt = not bool(row["is_enabled"])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE custom_plugins SET is_enabled = %s WHERE id = %s RETURNING *", (nxt, plugin_id))
        updated = cur.fetchone()
    log_audit("plugin_toggled", "custom_plugin", plugin_id, new_data={"is_enabled": nxt})
    return jsonify({"ok": True, "plugin": updated})


@integrations_bp.route("/integrations/api/plugins/<int:plugin_id>/run", methods=["POST"])
@require_module("integrations", "edit")
def api_run_plugin(plugin_id: int):
    data = json_body()
    try:
        res = execute_plugin(plugin_id, g.current_user["id"], data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    status_code = 200 if res["ok"] else 409
    return jsonify(res), status_code


# ---------------------------------------------------------------------------
# MCP Server Token Management
# ---------------------------------------------------------------------------
@integrations_bp.route("/integrations/api/mcp-tokens", methods=["POST"])
@require_module("integrations", "edit")
def api_create_mcp_token():
    data = json_body()
    label = clean_text(data.get("label"), 120, keep_newlines=False)
    if not label:
        return jsonify({"error": "Token label is required"}), 400
    from app.rbac import is_superadmin_user

    user_id = bounded_int(data.get("user_id"), 1, 2**31 - 1, default=g.current_user["id"])
    if not is_superadmin_user(g.current_user):
        user_id = g.current_user["id"]  # non-owners may only mint tokens for themselves
    target = query_one(
        """
        SELECT u.id, u.status, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.id = %s AND u.status = 'active' AND d.code <> 'client'
        """,
        (user_id,),
    )
    if not target:
        return jsonify({"error": "user_id must be an active staff user"}), 400

    raw_tools = data.get("allowed_tools")
    if raw_tools is None:
        allowed = sorted(MCP_READ_ONLY_TOOLS)
    else:
        if not isinstance(raw_tools, list) or not raw_tools or not all(isinstance(t, str) for t in raw_tools):
            return jsonify({"error": "allowed_tools must be a non-empty list of tool names"}), 400
        unknown = sorted({t for t in raw_tools if t not in MCP_TOOLS})
        if unknown:
            return jsonify({"error": f"Unknown MCP tools: {', '.join(unknown)}"}), 400
        allowed = sorted(set(raw_tools))

    expires_days = bounded_int(data.get("expires_in_days"), 1, MCP_MAX_EXPIRY_DAYS, default=MCP_DEFAULT_EXPIRY_DAYS)
    cidrs: list[str] = []
    raw_cidrs = data.get("allowed_cidrs")
    if raw_cidrs not in (None, ""):
        if not isinstance(raw_cidrs, list) or len(raw_cidrs) > 10:
            return jsonify({"error": "allowed_cidrs must be a list of at most 10 CIDR ranges"}), 400
        for c in raw_cidrs:
            try:
                cidrs.append(str(ipaddress.ip_network(str(c).strip(), strict=False)))
            except ValueError:
                return jsonify({"error": f"Invalid CIDR range: {clean_text(c, 64, keep_newlines=False)}"}), 400

    if is_superadmin_user(target) or bool(target.get("role_requires_mfa")) or target.get("role_code") in ("super_admin", "cfo_acc_hr"):
        reauth = verify_reauth_password(g.current_user, data.get("current_password") or "")
        if reauth == "limited":
            return jsonify({"error": "Too many failed verification attempts. Try again later."}), 429
        if reauth != "ok":
            return jsonify({"error": "current_password is required to mint a token bound to an owner/accounts user"}), 403

    raw, prefix, hashed = generate_mcp_token()
    expires_at = utc_now() + timedelta(days=expires_days)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, allowed_cidrs, expires_at, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, label, user_id, token_prefix, allowed_tools, allowed_cidrs, expires_at, is_active, created_at
            """,
            (label, user_id, prefix, hashed, allowed, cidrs, expires_at, g.current_user["id"]),
        )
        tok = cur.fetchone()
        log_audit(
            "mcp_token_created", "mcp_token", tok["id"],
            new_data={"label": label, "prefix": prefix, "user_id": user_id, "tools": allowed, "expires_at": expires_at.isoformat(), "cidrs": cidrs},
            cur=cur,
        )
    return jsonify({"ok": True, "token": raw, "record": tok}), 201


@integrations_bp.route("/integrations/api/mcp-tokens/<int:token_id>/revoke", methods=["POST"])
@require_module("integrations", "edit")
def api_revoke_mcp_token(token_id: int):
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE mcp_tokens SET is_active = FALSE WHERE id = %s RETURNING id", (token_id,))
        row = cur.fetchone()
    if not row:
        return jsonify({"error": "Token not found"}), 404
    log_audit("mcp_token_revoked", "mcp_token", token_id)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Frame.io / Framer Review Webhook & Slack Interactive Actions Bridge
# ---------------------------------------------------------------------------
WEBHOOK_REPLAY_WINDOW_SEC = 300


def _verify_hmac(secret: str, raw_body: bytes, sig_header: str) -> bool:
    """Constant-time HMAC-SHA256 check on bytes. Fails closed when secret or signature is missing."""
    import hmac as _hmac

    if not secret or not sig_header:
        return False
    clean_sig = sig_header.replace("sha256=", "").strip()
    expected = _hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac_hex_equal(expected, clean_sig)


def _timestamp_fresh(ts_raw: str) -> bool:
    """Reject missing/non-numeric timestamps and anything outside the replay window."""
    import time as _time

    try:
        ts = int(str(ts_raw).strip())
    except (TypeError, ValueError):
        return False
    return abs(_time.time() - ts) <= WEBHOOK_REPLAY_WINDOW_SEC


@integrations_bp.route("/api/v1/webhooks/review", methods=["POST"])
def webhook_review_event():
    """Frame.io / Framer Video Review Webhook: logs timecoded review_comments, optional style memory, & revision rounds."""
    from app.blueprints.production import execute_stage_transition, parse_timecode_sec

    raw = request.get_data()
    sig = request.headers.get("X-Frameio-Signature") or request.headers.get("X-Review-Signature") or ""
    secret = webhook_secret_for("frameio", "FRAMEIO_WEBHOOK_SECRET", ("webhook_secret",))
    if not secret:
        return jsonify({"error": "Review webhook signing secret is not configured"}), 503
    ts_hdr = request.headers.get("X-Review-Timestamp") or request.headers.get("X-Frameio-Timestamp") or ""
    if not _timestamp_fresh(ts_hdr):
        return jsonify({"error": "Missing or stale webhook timestamp"}), 401
    signed = ts_hdr.encode("utf-8") + b"." + raw
    if not _verify_hmac(secret, signed, sig):
        return jsonify({"error": "Invalid review webhook signature"}), 401

    data = json_body()
    event_id = clean_text(data.get("event_id") or data.get("idempotency_key"), 200, keep_newlines=False)
    if not event_id:
        return jsonify({"error": "event_id or idempotency_key is required"}), 400
    event_type = clean_text(data.get("event_type") or "comment_created", 60, keep_newlines=False)
    deliv_id = bounded_int(data.get("deliverable_id"), 1, 2**31 - 1, default=0)
    if not deliv_id:
        return jsonify({"error": "deliverable_id is required"}), 400
    deliv = query_one("SELECT id, client_id, stage FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404

    body = clean_text(data.get("comment") or data.get("body") or "External review note", 2000)
    tc_sec, tc_lbl = parse_timecode_sec(clean_text(data.get("timecode") or data.get("timestamp") or "00:00", 20, keep_newlines=False))
    cat = clean_text(data.get("category") or "cut", 20, keep_newlines=False).lower()
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"

    transition_res = None
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json)
            VALUES ('frameio_review', %s, %s, %s)
            ON CONFLICT (provider, idempotency_key) DO NOTHING
            RETURNING id
            """,
            (event_id, event_type, Jsonb({k: data[k] for k in ("event_id", "event_type", "deliverable_id", "timecode", "category") if k in data})),
        )
        if not cur.fetchone():
            return jsonify({"ok": True, "deduplicated": True})
        cur.execute(
            """
            INSERT INTO review_comments (deliverable_id, timecode_sec, timecode_label, author_type, author_name, body, category, external_id)
            VALUES (%s, %s, %s, 'frameio', %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, tc_sec, tc_lbl, clean_text(data.get("author_name") or "Frame.io Reviewer", 120, keep_newlines=False), body, cat, event_id),
        )
        comment = cur.fetchone()
        if data.get("remember_style") and data.get("style_title"):
            cur.execute(
                "INSERT INTO client_style_memory (client_id, category, rule_title, content, source, review_status) VALUES (%s, %s, %s, %s, 'frameio_webhook', 'pending')",
                (deliv["client_id"], "editing", clean_text(data.get("style_title"), 120, keep_newlines=False), body),
            )
        if event_type == "revision_requested" and deliv["stage"] == "client_review":
            transition_res, _ = execute_stage_transition(
                deliv_id, "revisions", None, note=f"Frame.io revision [{tc_lbl}]: {body}", integration_actor="frameio"
            )
        record_integration_event("frameio", f"webhook.{event_type}", {"deliverable_id": deliv_id, "timecode": tc_lbl}, status="sent")
    return jsonify({"ok": True, "comment": comment, "transition": transition_res}), 201


SLACK_BUTTON_VALUE_KEYS = ("deliverable_id", "to_stage", "note")


def _slack_signature_valid(secret: str, ts: str, raw: bytes, sig: str) -> bool:
    import hmac as _hmac

    basestring = b"v0:" + ts.strip().encode("utf-8") + b":" + raw
    expected = "v0=" + _hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return bool(sig) and hmac_hex_equal(expected, sig)


@integrations_bp.route("/api/v1/webhooks/slack/actions", methods=["POST"])
def webhook_slack_interactive():
    """Slack Interactive Slash / Action Endpoint (stage advance, SLA query, remote clock-in)."""
    from urllib.parse import parse_qs

    from app.blueprints.production import can_access_deliverable, execute_stage_transition
    from app.rbac import has_permission

    raw = request.get_data()
    ts = request.headers.get("X-Slack-Request-Timestamp", "")
    sig = request.headers.get("X-Slack-Signature", "")
    signing_secret = webhook_secret_for("slack", "SLACK_SIGNING_SECRET", ("signing_secret",))

    if not signing_secret:
        return jsonify({"error": "Slack signing secret is not configured"}), 503  # fail closed, never bypass via sandbox_mode
    if not _timestamp_fresh(ts):
        return jsonify({"error": "Missing or stale Slack timestamp"}), 401
    if not _slack_signature_valid(signing_secret, ts, raw, sig):
        return jsonify({"error": "Invalid Slack signature"}), 401

    data = json_body()
    if not data and request.form:
        if request.form.get("payload"):
            try:
                parsed_payload = json.loads(request.form["payload"])
                if isinstance(parsed_payload, dict):
                    data = parsed_payload
            except ValueError:
                data = {}
        if not data:
            data = request.form.to_dict(flat=True)
    if not data and "application/x-www-form-urlencoded" in (request.content_type or ""):
        qs = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        if qs.get("payload"):
            try:
                loaded = json.loads(qs["payload"][0])
                data = loaded if isinstance(loaded, dict) else {}
            except ValueError:
                data = {}
        else:
            data = {k: v[0] for k, v in qs.items() if v}

    action = clean_text(data.get("action") or data.get("command"), 60, keep_newlines=False).lower()
    if not action and isinstance(data.get("actions"), list) and data["actions"] and isinstance(data["actions"][0], dict):
        first_act = data["actions"][0]
        action = clean_text(first_act.get("action_id"), 60, keep_newlines=False).lower()
        if not data.get("deliverable_id") and first_act.get("value"):
            try:
                val_obj = json.loads(first_act["value"])
                if isinstance(val_obj, dict):
                    data.update({k: val_obj[k] for k in SLACK_BUTTON_VALUE_KEYS if k in val_obj})
            except ValueError:
                pass
    # Bind the action to a verified Slack identity link; never trust a self-declared actor_email.
    slack_user_obj = data.get("user") if isinstance(data.get("user"), dict) else {}
    slack_uid = clean_text(data.get("slack_user_id") or data.get("user_id") or slack_user_obj.get("id"), 64, keep_newlines=False)
    slack_team_obj = data.get("team") if isinstance(data.get("team"), dict) else {}
    team_id = clean_text(data.get("team_id") or slack_team_obj.get("id"), 64, keep_newlines=False)
    conn = get_connection_raw("slack")
    expected_team = (os.environ.get("SLACK_TEAM_ID") or as_dict((conn or {}).get("config_json")).get("team_id") or "").strip()
    if not expected_team and is_production():
        return jsonify({"error": "Slack workspace binding is not configured (set SLACK_TEAM_ID)"}), 503
    if expected_team and team_id != expected_team:
        return jsonify({"error": "Slack workspace is not authorised for this ERP"}), 403
    actor = None

    if slack_uid:
        actor = query_one(
            """
            SELECT u.id, u.full_name, u.designation_id, u.role_id, u.client_id, u.status, u.totp_enabled,
                   r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
                   r.archived_at AS role_archived_at, sl.team_id AS link_team_id
            FROM slack_user_links sl
            JOIN users u ON u.id = sl.user_id
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE sl.slack_user_id = %s AND sl.is_active = TRUE AND u.status = 'active'
            """,
            (slack_uid,),
        )
    if not actor or (actor.get("link_team_id") and team_id != actor["link_team_id"]):
        return jsonify({"error": "Slack user is not linked to an active ERP account"}), 403

    class _SlackRejected(Exception):
        def __init__(self, payload: dict, code: int):
            self.payload = payload
            self.code = code

    def _with_slack_idempotency(mutate):
        body_hash = hashlib.sha256(raw).hexdigest()
        try:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json)
                    VALUES ('slack_actions', %s, %s, %s)
                    ON CONFLICT (provider, idempotency_key) DO NOTHING
                    RETURNING id
                    """,
                    (sig, action[:60], Jsonb({"body_sha256": body_hash})),
                )
                if cur.fetchone() is None:
                    return {"ok": True, "deduplicated": True}, 200
                payload, code = mutate(cur)
                if int(code) >= 400:
                    raise _SlackRejected(payload, int(code))
                return payload, int(code)
        except _SlackRejected as exc:
            return exc.payload, exc.code

    if action in ("sla_status", "/sz-sla"):
        if not has_permission(actor, "production", "view"):
            return jsonify({"error": "Forbidden: missing production.view permission"}), 403
        from app.rbac import editor_scope_employee_id

        scope_emp = editor_scope_employee_id(actor)
        if scope_emp is not None:
            rows = query_all(
                "SELECT id, title, stage, sla_status FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' AND assigned_editor_id = %s LIMIT 8",
                (scope_emp,),
            )
        else:
            rows = query_all("SELECT id, title, stage, sla_status FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' LIMIT 8")
        record_integration_event("slack", "interactive.sla_status", {"count": len(rows)}, status="sent")
        return jsonify({"ok": True, "response_type": "ephemeral", "at_risk_count": len(rows), "items": [dict(r) for r in rows]})

    if action in ("advance_stage", "/sz-stage"):
        if not has_permission(actor, "production", "edit"):
            return jsonify({"error": "Forbidden: missing production.edit permission"}), 403
        did = bounded_int(data.get("deliverable_id"), 1, 2**31 - 1, default=0)
        deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (did,))
        if not deliv:
            return jsonify({"error": "Deliverable not found"}), 404
        if not can_access_deliverable(actor, deliv):
            return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
        to_stage = clean_text(data.get("to_stage"), 40, keep_newlines=False)
        note = clean_text(data.get("note") or "Moved via Slack Action", 500, keep_newlines=False)

        def _advance(_cur):
            return execute_stage_transition(did, to_stage, actor["id"], note=note)

        payload, code = _with_slack_idempotency(_advance)
        record_integration_event("slack", "interactive.advance_stage", {"deliverable_id": did, "to_stage": to_stage, "code": code}, status="sent" if code < 400 else "failed")
        return jsonify(payload), code

    if action in ("remote_checkin", "/sz-checkin"):
        if not has_permission(actor, "attendance", "create"):
            return jsonify({"error": "Forbidden: missing attendance.create permission"}), 403
        emp = query_one("SELECT id, full_name FROM employees WHERE user_id = %s", (actor["id"],))
        if not emp:
            return jsonify({"error": "No employee profile for Slack user"}), 404
        work_day = today_dhaka()

        def _checkin(cur):
            cur.execute(
                "INSERT INTO attendance_days (employee_id, work_date, status, source) VALUES (%s, %s, 'remote_pending', 'slack') ON CONFLICT (employee_id, work_date) DO UPDATE SET status = 'remote_pending', source = 'slack' WHERE attendance_days.status IN ('absent', 'remote_pending') AND attendance_days.locked_by_payroll = FALSE RETURNING *",
                (emp["id"], work_day),
            )
            att = cur.fetchone()
            return {"ok": True, "attendance": att, "message": f"Remote check-in logged for {emp['full_name']}"}, 200

        payload, code = _with_slack_idempotency(_checkin)
        record_integration_event("slack", "interactive.remote_checkin", {"employee_id": emp["id"], "code": code}, status="sent" if code < 400 else "failed")
        return jsonify(payload), code

    return jsonify({"error": "Unsupported Slack action (supported: sla_status, advance_stage, remote_checkin)"}), 400


BRIDGES = ("frameio", "slack", "mcp")


@integrations_bp.route("/integrations/api/webhooks/dry-run", methods=["POST"])
@require_module("integrations", "edit")
def api_dry_run_workflow_bridge():
    """Report the real readiness of a bridge (secret present, connection enabled, signature round-trip)."""
    import hmac as _hmac
    import time as _time

    data = json_body()
    bridge = clean_text(data.get("bridge") or "slack", 20, keep_newlines=False)
    if bridge not in BRIDGES:
        return jsonify({"error": f"bridge must be one of {', '.join(BRIDGES)}"}), 400
    checks: dict[str, bool] = {}
    if bridge == "mcp":
        active_tokens = query_one("SELECT COUNT(*) AS c FROM mcp_tokens WHERE is_active = TRUE AND expires_at > NOW()")
        checks = {"active_token_exists": bool(active_tokens and active_tokens["c"]), "tools_registered": len(MCP_TOOLS) > 0}
    else:
        provider, env_name, key = ("frameio", "FRAMEIO_WEBHOOK_SECRET", "webhook_secret") if bridge == "frameio" else ("slack", "SLACK_SIGNING_SECRET", "signing_secret")
        secret = webhook_secret_for(provider, env_name, (key,))
        conn = get_connection_raw(provider)
        checks["secret_configured"] = bool(secret)
        checks["connection_enabled"] = bool(os.environ.get(env_name, "").strip()) or bool(conn and conn["is_enabled"])
        if secret:
            probe = b"dry-run"
            ts = str(int(_time.time()))
            if bridge == "slack":
                probe_sig = "v0=" + _hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + probe, hashlib.sha256).hexdigest()
                checks["signature_round_trip"] = _slack_signature_valid(secret, ts, probe, probe_sig) and not _slack_signature_valid(secret, ts, probe, "v0=" + "0" * 64)
            else:
                sigv = _hmac.new(secret.encode(), ts.encode() + b"." + probe, hashlib.sha256).hexdigest()
                checks["signature_round_trip"] = _verify_hmac(secret, ts.encode() + b"." + probe, sigv)
    verified = bool(checks) and all(checks.values())
    deliv = query_one("SELECT id, title FROM deliverables ORDER BY id LIMIT 1")
    record_integration_event(bridge, "workflow_bridge.dry_run", {"sample_deliverable": deliv["title"] if deliv else "none", "checks": checks}, status="sent" if verified else "failed")
    log_audit("workflow_bridge_dry_run", "integration", 0, new_data={"bridge": bridge, "checks": checks})
    return jsonify({"ok": True, "bridge": bridge, "status": "verified" if verified else "not_ready", "checks": checks, "sample_deliverable": deliv["title"] if deliv else None})


@integrations_bp.route("/integrations/slack/events", methods=["POST"])
@integrations_bp.route("/api/v1/webhooks/slack/events", methods=["POST"])
def webhook_slack_events():
    """Slack Events API & attendance slash endpoint (HMAC-v0, 300s replay, retries, retract)."""
    from app.attendance_engine import ingest_slack_attendance_events

    payload, status = ingest_slack_attendance_events(request)
    return jsonify(payload), status


@integrations_bp.route("/api/v1/webhooks/telegram", methods=["POST"])
def webhook_telegram_events():
    """Telegram Bot API webhook for attendance commands (/in, /out, /leave, /wfh)."""
    from app.attendance_engine import get_adapter
    from app.i18n import t

    chan = query_one("SELECT * FROM attendance_channels WHERE channel_key = 'telegram'")
    if not chan:
        return jsonify({"error": "Telegram channel not configured"}), 404
    adapter = get_adapter("telegram")
    ok, err = adapter.verify(request, chan)
    if not ok:
        return jsonify({"error": err}), 401
    if not chan["is_enabled"] or chan["role"] == "disabled":
        return jsonify({"ok": True, "ignored": "channel_disabled"}), 200
    events = adapter.parse(request, chan)
    if not events:
        return jsonify({"ok": True, "ignored": "non_attendance"}), 200

    recorded = 0
    with db_cursor(commit=True) as cur:
        for ev in events:
            cur.execute(
                """
                INSERT INTO attendance_raw_events (
                    channel_id, external_event_id, external_subject, external_tenant,
                    event_kind, occurred_at_utc, clock_source, raw_text, payload_sha256, source_ip
                )
                VALUES (%s, %s, %s, '', %s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id, external_event_id) DO NOTHING
                RETURNING id, occurred_at_utc
                """,
                (chan["id"], ev["external_event_id"], ev["external_subject"], ev["event_kind"], ev["occurred_at_utc"], ev["clock_source"], ev["raw_text"], ev["payload_sha256"], ev.get("source_ip")),
            )
            ins = cur.fetchone()
            if not ins:
                continue
            recorded += 1
            local_dt = ins["occurred_at_utc"].astimezone(DHAKA_TZ)
            work_date = local_dt.date()
            cur.execute(
                """
                SELECT i.employee_id, e.preferred_language
                FROM attendance_channel_identities i
                JOIN employees e ON e.id = i.employee_id
                WHERE i.channel_id = %s AND i.is_active = TRUE AND i.external_subject = %s
                  AND i.valid_from <= %s AND (i.valid_to IS NULL OR %s <= i.valid_to)
                LIMIT 1
                """,
                (chan["id"], ev["external_subject"], work_date, work_date),
            )
            ident = cur.fetchone()
            lang = ident["preferred_language"] if ident else "en"
            if ident and ev["event_kind"] in ("check_in", "check_out"):
                cur.execute(
                    "INSERT INTO attendance_recompute_queue (employee_id, work_date) VALUES (%s, %s) ON CONFLICT (employee_id, work_date) DO UPDATE SET queued_at = NOW(), attempts = 0",
                    (ident["employee_id"], work_date),
                )
            elif ident and ev["event_kind"] == "leave_notice":
                cur.execute(
                    """
                    INSERT INTO leave_requests (employee_id, leave_date, leave_type, reason, status, notified_at, notified_via, source_event_id)
                    SELECT %s, %s, 'casual', %s, 'pending', %s, 'telegram', %s
                    WHERE NOT EXISTS (SELECT 1 FROM leave_requests WHERE employee_id = %s AND leave_date = %s AND status IN ('pending', 'approved'))
                    """,
                    (ident["employee_id"], work_date, ev["raw_text"], ev["occurred_at_utc"], ins["id"], ident["employee_id"], work_date),
                )
            reply_key = {"check_in": "att.checked_in", "leave_notice": "att.leave_logged", "wfh_notice": "att.wfh_logged"}.get(ev["event_kind"], "att.checked_out")
            msg = t(reply_key if ident else "att.unlinked", lang, time=local_dt.strftime("%H:%M"), date=work_date.isoformat(), channel="Telegram")
            cur.execute(
                """
                INSERT INTO integration_events (provider, event_type, status, idempotency_key, payload_json)
                VALUES ('telegram', 'telegram.attendance_reply', 'queued', %s, %s)
                ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                """,
                (f"tg-att:{ins['id']}", Jsonb({"telegram_user_id": ev["external_subject"], "text": msg})),
            )
    return jsonify({"ok": True, "recorded": recorded}), 200


@integrations_bp.route("/api/v1/webhooks/clickup/<int:binding_id>", methods=["POST"])
def webhook_clickup_events(binding_id: int):
    """ClickUp two-way sync inbound webhook (HMAC X-Signature verified, 400 on failure)."""
    from app.clickup_sync import handle_clickup_webhook

    raw_body = request.get_data() or b""
    payload, code = handle_clickup_webhook(
        binding_id,
        raw_body,
        request.headers.get("X-Signature"),
        source_ip=request.remote_addr or "unknown",
    )
    return jsonify(payload), code


@integrations_bp.route("/integrations/api/clickup/bindings", methods=["GET"])
@require_module("integrations", "view")
def api_list_clickup_bindings():
    rows = query_all("SELECT id, clickup_list_id, project_id, status_map_json, field_map_json, direction, conflict_policy, webhook_id, is_enabled, last_full_sync_at, created_at FROM clickup_list_bindings ORDER BY id DESC")
    return jsonify({"ok": True, "bindings": rows})


@integrations_bp.route("/integrations/api/clickup/bindings", methods=["POST"])
@require_module("integrations", "manage_settings")
@require_recent_auth
def api_create_clickup_binding():
    data = json_body()
    list_id = clean_text(data.get("clickup_list_id"), 40, keep_newlines=False)
    if not list_id:
        return jsonify({"error": "clickup_list_id required"}), 400
    proj_id = bounded_int(data["project_id"], 1, 10_000_000) if data.get("project_id") else None
    status_map = data.get("status_map_json") or {}
    field_map = data.get("field_map_json") or {}
    direction = (data.get("direction") or "two_way").strip()
    if direction not in ("pull_only", "push_only", "two_way"):
        return jsonify({"error": "Invalid direction"}), 400
    policy = (data.get("conflict_policy") or "erp_wins").strip()
    if policy not in ("erp_wins", "clickup_wins", "manual"):
        return jsonify({"error": "Invalid conflict_policy"}), 400
    raw_secret = str(data.get("webhook_secret") or "").strip() or secrets.token_urlsafe(24)
    if len(raw_secret) < 16:
        return jsonify({"error": "webhook_secret must be at least 16 characters"}), 400
    enc_secret = encrypt_sensitive_field(raw_secret, force=True)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO clickup_list_bindings
                (clickup_list_id, project_id, status_map_json, field_map_json, direction, conflict_policy, webhook_id, webhook_secret_encrypted, is_enabled, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, clickup_list_id, project_id, direction, conflict_policy, is_enabled, created_at
            """,
            (list_id, proj_id, Jsonb(status_map), Jsonb(field_map), direction, policy, clean_text(data.get("webhook_id") or "", 80), enc_secret, bool(data.get("is_enabled", True)), g.current_user["id"]),
        )
        b = cur.fetchone()
    log_audit("clickup_binding_created", "clickup_list_binding", b["id"], new_data={"clickup_list_id": list_id, "project_id": proj_id})
    return jsonify({"ok": True, "binding": b, "webhook_secret": raw_secret}), 201


@integrations_bp.route("/integrations/api/clickup/bindings/<int:binding_id>", methods=["PATCH"])
@require_module("integrations", "manage_settings")
@require_recent_auth
def api_update_clickup_binding(binding_id: int):
    existing = query_one("SELECT id FROM clickup_list_bindings WHERE id = %s", (binding_id,))
    if not existing:
        return jsonify({"error": "Binding not found"}), 404
    data = json_body()
    direction = data.get("direction")
    if direction is not None and direction not in ("pull_only", "push_only", "two_way"):
        return jsonify({"error": "Invalid direction"}), 400
    policy = data.get("conflict_policy")
    if policy is not None and policy not in ("erp_wins", "clickup_wins", "manual"):
        return jsonify({"error": "Invalid conflict_policy"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE clickup_list_bindings
               SET status_map_json = COALESCE(%s, status_map_json),
                   field_map_json = COALESCE(%s, field_map_json),
                   direction = COALESCE(%s, direction),
                   conflict_policy = COALESCE(%s, conflict_policy),
                   is_enabled = COALESCE(%s, is_enabled)
             WHERE id = %s
            RETURNING id, clickup_list_id, project_id, direction, conflict_policy, is_enabled
            """,
            (
                Jsonb(data["status_map_json"]) if "status_map_json" in data else None,
                Jsonb(data["field_map_json"]) if "field_map_json" in data else None,
                direction,
                policy,
                bool(data["is_enabled"]) if "is_enabled" in data else None,
                binding_id,
            ),
        )
        b = cur.fetchone()
    log_audit("clickup_binding_updated", "clickup_list_binding", binding_id, new_data={"is_enabled": b["is_enabled"]})
    return jsonify({"ok": True, "binding": b})


# ---------------------------------------------------------------------------
# Phase 4: ClickUp Importer & Retirement (Steps A-F)
# ---------------------------------------------------------------------------
@integrations_bp.route("/integrations/api/clickup/import/runs", methods=["GET"])
@require_module("integrations", "view")
def api_clickup_import_runs():
    from app.clickup_import import list_import_overview

    limit = bounded_int(request.args.get("limit"), 1, 100, default=20)
    return jsonify({"ok": True, **list_import_overview(limit=limit)})


@integrations_bp.route("/integrations/api/clickup/import/runs/<int:run_id>", methods=["GET"])
@require_module("integrations", "view")
def api_clickup_import_run_detail(run_id: int):
    run = query_one("SELECT * FROM clickup_import_runs WHERE id = %s", (run_id,))
    if not run:
        return jsonify({"error": "Import run not found"}), 404
    issues = query_all("SELECT * FROM clickup_import_issues WHERE run_id = %s ORDER BY id", (run_id,))
    return jsonify({"ok": True, "run": run, "issues": issues})


@integrations_bp.route("/integrations/api/clickup/import/inventory", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_inventory():
    from app.clickup_import import ClickUpRateLimitError, get_clickup_client, run_inventory

    data = get_json_object()
    client = get_clickup_client()
    if client is None:
        return jsonify({"ok": False, "error": "ClickUp adapter is disabled or in sandbox mode. Enable live ClickUp credentials in Integrations Hub first."}), 409
    ws_id = clean_text(data.get("workspace_id"), 60, keep_newlines=False) or None
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=None) if data.get("binding_id") else None
    try:
        res = run_inventory(client, workspace_id=ws_id, binding_id=binding_id, actor_user_id=g.current_user["id"])
    except ClickUpRateLimitError as exc:
        return jsonify({"ok": False, "error": str(exc), "retry_after": exc.retry_after}), 429
    return jsonify(res), 201


@integrations_bp.route("/integrations/api/clickup/import/mapping", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_mapping():
    from app.clickup_import import build_mapping_proposal

    data = get_json_object()
    inv_run_id = bounded_int(data.get("inventory_run_id"), 1, 10_000_000, default=None) if data.get("inventory_run_id") else None
    if inv_run_id is not None:
        row = query_one("SELECT id, binding_id, mapping_json FROM clickup_import_runs WHERE id = %s AND phase = 'A'", (inv_run_id,))
    else:
        row = query_one("SELECT id, binding_id, mapping_json FROM clickup_import_runs WHERE phase = 'A' ORDER BY id DESC LIMIT 1")
    if not row:
        return jsonify({"error": "Run Step A (Inventory) before generating a mapping"}), 400
    inventory = (row.get("mapping_json") or {}).get("inventory") or {}
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=row.get("binding_id")) if data.get("binding_id") else row.get("binding_id")
    default_pid = bounded_int(data.get("default_project_id"), 1, 10_000_000, default=None) if data.get("default_project_id") else None
    default_wt = clean_text(data.get("default_work_type_key") or "long_form", 40, keep_newlines=False)
    res = build_mapping_proposal(
        inventory,
        binding_id=binding_id,
        actor_user_id=g.current_user["id"],
        default_project_id=default_pid,
        default_work_type_key=default_wt,
    )
    return jsonify(res), 201


@integrations_bp.route("/integrations/api/clickup/import/runs/<int:run_id>/approve-mapping", methods=["POST"])
@require_module("integrations", "manage_settings")
def api_clickup_import_approve_mapping(run_id: int):
    from app.clickup_import import approve_mapping

    data = get_json_object()
    res = approve_mapping(run_id, data, actor_user_id=g.current_user["id"])
    if not res.get("ok"):
        code = 404 if res.get("code") == "not_found" else 400
        return jsonify(res), code
    return jsonify(res)


@integrations_bp.route("/integrations/api/clickup/import/dry-run", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_dry_run():
    from app.clickup_import import ClickUpRateLimitError, get_clickup_client, run_dry_run

    data = get_json_object()
    client = get_clickup_client()
    if client is None:
        return jsonify({"ok": False, "error": "ClickUp adapter is disabled or in sandbox mode."}), 409
    list_id = clean_text(data.get("clickup_list_id"), 40, keep_newlines=False)
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=None) if data.get("binding_id") else None
    if not list_id and binding_id:
        b = query_one("SELECT clickup_list_id FROM clickup_list_bindings WHERE id = %s", (binding_id,))
        list_id = b["clickup_list_id"] if b else ""
    if not list_id:
        return jsonify({"error": "clickup_list_id or binding_id is required"}), 400
    map_run_id = bounded_int(data.get("mapping_run_id"), 1, 10_000_000, default=None) if data.get("mapping_run_id") else None
    mapping = as_dict(data.get("mapping"))
    if not mapping:
        m_row = query_one("SELECT mapping_json FROM clickup_import_runs WHERE id = %s", (map_run_id,)) if map_run_id else query_one("SELECT mapping_json FROM clickup_import_runs WHERE phase = 'B' ORDER BY id DESC LIMIT 1")
        mapping = (m_row or {}).get("mapping_json") or {}
    try:
        res = run_dry_run(client, list_id, mapping, binding_id=binding_id, actor_user_id=g.current_user["id"])
    except ClickUpRateLimitError as exc:
        return jsonify({"ok": False, "error": str(exc), "retry_after": exc.retry_after}), 429
    return jsonify(res), 201


@integrations_bp.route("/integrations/api/clickup/import/run", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_run():
    from app.clickup_import import get_clickup_client, run_import

    data = get_json_object()
    client = get_clickup_client()
    if client is None:
        return jsonify({"ok": False, "error": "ClickUp adapter is disabled or in sandbox mode."}), 409
    run_id = bounded_int(data.get("run_id"), 1, 10_000_000, default=None) if data.get("run_id") else None
    list_id = clean_text(data.get("clickup_list_id"), 40, keep_newlines=False)
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=None) if data.get("binding_id") else None
    if run_id and not binding_id:
        r_row = query_one("SELECT binding_id FROM clickup_import_runs WHERE id = %s", (run_id,))
        binding_id = r_row.get("binding_id") if r_row else None
    if not list_id and binding_id:
        b = query_one("SELECT clickup_list_id FROM clickup_list_bindings WHERE id = %s", (binding_id,))
        list_id = b["clickup_list_id"] if b else ""
    if not list_id:
        return jsonify({"error": "clickup_list_id or binding_id is required"}), 400
    mapping = as_dict(data.get("mapping"))
    if not mapping and not run_id:
        m_row = query_one("SELECT mapping_json FROM clickup_import_runs WHERE phase = 'B' ORDER BY id DESC LIMIT 1")
        mapping = (m_row or {}).get("mapping_json") or {}
    res = run_import(client, list_id, mapping or None, run_id=run_id, binding_id=binding_id, actor_user_id=g.current_user["id"])
    if res.get("paused_rate_limit"):
        return jsonify(res), 429
    if not res.get("ok"):
        return jsonify(res), 404 if res.get("code") == "not_found" else 400
    return jsonify(res), 201


@integrations_bp.route("/integrations/api/clickup/import/drift-report", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_drift_report():
    from app.clickup_import import get_clickup_client, run_clickup_drift_report

    data = get_json_object()
    client = get_clickup_client()
    if client is None:
        return jsonify({"ok": False, "error": "ClickUp adapter is disabled or in sandbox mode."}), 409
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=None) if data.get("binding_id") else None
    res = run_clickup_drift_report(client, binding_id=binding_id, actor_user_id=g.current_user["id"])
    return jsonify({"ok": True, **res})


@integrations_bp.route("/integrations/api/clickup/import/cutover", methods=["POST"])
@require_module("integrations", "manage_settings")
def api_clickup_import_cutover():
    from app.clickup_import import get_clickup_client, run_cutover

    data = get_json_object()
    binding_id = bounded_int(data.get("binding_id"), 1, 10_000_000, default=0)
    if not binding_id:
        return jsonify({"error": "binding_id is required"}), 400
    client = get_clickup_client()
    res = run_cutover(client, binding_id, actor_user_id=g.current_user["id"])
    if not res.get("ok"):
        if res.get("paused_rate_limit"):
            return jsonify(res), 429
        return jsonify(res), 404 if res.get("code") == "not_found" else 400
    return jsonify(res)


@integrations_bp.route("/integrations/api/clickup/import/issues/<int:issue_id>/resolve", methods=["POST"])
@require_module("integrations", "edit")
def api_clickup_import_resolve_issue(issue_id: int):
    from app.clickup_import import resolve_import_issue

    res = resolve_import_issue(issue_id, actor_user_id=g.current_user["id"])
    if not res.get("ok"):
        return jsonify(res), 404
    return jsonify(res)


def _validate_webhook_schema(body: Any, schema: dict[str, Any]) -> str | None:
    if not isinstance(body, dict):
        return "JSON payload must be an object"
    if not schema:
        return None
    if schema.get("type") and schema["type"] != "object":
        return "Schema root type mismatch"
    for req_key in schema.get("required") or []:
        if req_key not in body:
            return f"Missing required property '{req_key}'"
    props = schema.get("properties") or {}
    for k, rule in props.items():
        if k not in body or not isinstance(rule, dict):
            continue
        val = body[k]
        tname = rule.get("type")
        if tname == "string" and not isinstance(val, str):
            return f"Property '{k}' must be string"
        if tname == "integer" and (not isinstance(val, int) or isinstance(val, bool)):
            return f"Property '{k}' must be integer"
        if tname == "number" and (not isinstance(val, (int, float)) or isinstance(val, bool)):
            return f"Property '{k}' must be number"
        if tname == "boolean" and not isinstance(val, bool):
            return f"Property '{k}' must be boolean"
        if "maxLength" in rule and isinstance(val, str) and len(val) > int(rule["maxLength"]):
            return f"Property '{k}' exceeds maxLength {rule['maxLength']}"
        if "enum" in rule and val not in rule["enum"]:
            return f"Property '{k}' not in enum"
    return None


@integrations_bp.route("/api/v1/webhooks/in/<slug>", methods=["POST"])
def webhook_generic_inbound(slug: str):
    """Generic HMAC-SHA256 inbound webhook endpoint firing webhook.received (Section 4.3.5)."""
    ep = query_one("SELECT * FROM inbound_webhook_endpoints WHERE slug = %s AND is_enabled = TRUE", (slug,))
    if not ep:
        return jsonify({"error": "Webhook endpoint not found or disabled"}), 404

    raw_body = request.get_data() or b""
    content_len = request.content_length if request.content_length is not None else len(raw_body)
    if content_len > int(ep["max_body_bytes"]) or len(raw_body) > int(ep["max_body_bytes"]):
        return jsonify({"error": "Payload exceeds max_body_bytes"}), 413

    cidrs = ep.get("allowed_cidrs") or []
    if cidrs:
        remote_ip_str = (request.remote_addr or "").strip()
        try:
            addr = ipaddress.ip_address(remote_ip_str)
            allowed = any(addr in ipaddress.ip_network(str(c), strict=False) for c in cidrs)
        except ValueError:
            allowed = False
        if not allowed:
            return jsonify({"error": "Source IP outside allowed_cidrs"}), 403

    ts_raw = request.headers.get("X-SZ-Timestamp", "").strip()
    try:
        ts_val = int(ts_raw)
    except ValueError:
        return jsonify({"error": "Missing or invalid X-SZ-Timestamp"}), 401
    if abs(int(time.time()) - ts_val) > int(ep["replay_window_seconds"]):
        return jsonify({"error": "Timestamp outside replay window"}), 401

    sig_hdr = request.headers.get("X-SZ-Signature", "").strip()
    if not sig_hdr.startswith("v1="):
        return jsonify({"error": "Missing or malformed X-SZ-Signature"}), 401
    provided_hex = sig_hdr[3:].lower()
    sec_map = decrypt_credentials(ep["secret_encrypted"])
    candidate_secrets = []
    if sec_map.get("current"):
        candidate_secrets.append(sec_map["current"])
    if sec_map.get("previous") and sec_map.get("previous_expires_at"):
        try:
            exp = datetime_from_iso(sec_map["previous_expires_at"])
            if exp >= utc_now():
                candidate_secrets.append(sec_map["previous"])
        except ValueError:
            logger.debug("Invalid previous_expires_at on inbound webhook %s", slug)
    signed_msg = f"{ts_val}.".encode("utf-8") + raw_body
    sig_valid = any(
        hmac.compare_digest(hmac.new(sec.encode("utf-8"), signed_msg, hashlib.sha256).hexdigest().lower(), provided_hex)
        for sec in candidate_secrets
    )
    if not sig_valid:
        return jsonify({"error": "Invalid HMAC signature"}), 401

    event_id = clean_text(request.headers.get("X-SZ-Event-Id") or "", 120, keep_newlines=False)
    if not event_id:
        return jsonify({"error": "X-SZ-Event-Id header required"}), 400
    idem_key = f"in:{slug}:{event_id}"

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return jsonify({"error": "Invalid JSON body"}), 422
    schema_err = _validate_webhook_schema(body, ep.get("payload_schema_json") or {})
    if schema_err:
        return jsonify({"error": schema_err}), 422

    from app.automation_engine import trigger_automations
    from app.webhook_receipts import BUSY, DUPLICATE, webhook_receipt

    with webhook_receipt("inbound_webhook", idem_key, "webhook.received", {"slug": slug}) as state:
        if state == DUPLICATE:
            return jsonify({"ok": True, "duplicate": True}), 200
        if state == BUSY:
            return jsonify({"error": "Event is already being processed; retry later"}), 503
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE inbound_webhook_endpoints SET last_received_at = NOW() WHERE id = %s", (ep["id"],))
        run_ids = trigger_automations(
            "webhook.received",
            {"endpoint_slug": slug, "body": body},
            idempotency_key_base=idem_key,
        )
    return jsonify({"ok": True, "event_id": event_id, "automation_runs": run_ids}), 202


def datetime_from_iso(raw: str):
    from datetime import datetime
    return datetime.fromisoformat(raw)


@integrations_bp.route("/integrations/api/inbound-webhooks", methods=["GET", "POST"])
@require_module("admin", "manage_settings")
@require_recent_auth
def api_manage_inbound_webhooks():
    if request.method == "GET":
        rows = query_all("SELECT id, slug, label, replay_window_seconds, max_body_bytes, payload_schema_json, is_enabled, last_received_at, rotated_at, created_at FROM inbound_webhook_endpoints ORDER BY id DESC")
        return jsonify({"ok": True, "endpoints": rows})
    data = json_body()
    label = clean_text(data.get("label"), 120, keep_newlines=False)
    slug = (data.get("slug") or f"wh-{secrets.token_hex(8)}").strip().lower()
    if not re.fullmatch(r"^[a-z0-9-]{16,64}$", slug) or not label:
        return jsonify({"error": "Valid label and 16-64 char slug required"}), 400
    raw_secret = secrets.token_urlsafe(32)
    enc = encrypt_credentials({"current": raw_secret})
    replay_win = bounded_int(data.get("replay_window_seconds", 300), 30, 900)
    max_bytes = bounded_int(data.get("max_body_bytes", 65536), 1024, 262144)
    cidrs = data.get("allowed_cidrs") or []
    schema = data.get("payload_schema_json") or {}
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO inbound_webhook_endpoints
                (slug, label, secret_encrypted, replay_window_seconds, allowed_cidrs, max_body_bytes, payload_schema_json, is_enabled, created_by)
            VALUES (%s, %s, %s, %s, %s::cidr[], %s, %s, %s, %s)
            RETURNING id, slug, label, replay_window_seconds, max_body_bytes, is_enabled, created_at
            """,
            (slug, label, enc, replay_win, cidrs, max_bytes, Jsonb(schema), bool(data.get("is_enabled", True)), g.current_user["id"]),
        )
        ep = cur.fetchone()
    log_audit("inbound_webhook_created", "inbound_webhook_endpoint", ep["id"], new_data={"slug": slug})
    return jsonify({"ok": True, "endpoint": ep, "secret": raw_secret}), 201


@integrations_bp.route("/integrations/api/inbound-webhooks/<int:ep_id>/rotate", methods=["POST"])
@require_module("admin", "manage_settings")
@require_recent_auth
def api_rotate_inbound_webhook(ep_id: int):
    ep = query_one("SELECT * FROM inbound_webhook_endpoints WHERE id = %s", (ep_id,))
    if not ep:
        return jsonify({"error": "Endpoint not found"}), 404
    cur_map = decrypt_credentials(ep["secret_encrypted"])
    old_sec = cur_map.get("current", "")
    new_sec = secrets.token_urlsafe(32)
    exp = (utc_now() + timedelta(hours=24)).isoformat()
    enc = encrypt_credentials({"current": new_sec, "previous": old_sec, "previous_expires_at": exp})
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE inbound_webhook_endpoints SET secret_encrypted = %s, rotated_at = NOW() WHERE id = %s", (enc, ep_id))
    log_audit("inbound_webhook_rotated", "inbound_webhook_endpoint", ep_id)
    return jsonify({"ok": True, "secret": new_sec, "previous_valid_until": exp})


# ---------------------------------------------------------------------------
# Phase 3: Calendly & Google Calendar Inbound Webhooks + Calendly Connect
# ---------------------------------------------------------------------------


@integrations_bp.route("/api/v1/webhooks/calendly", methods=["POST"])
def api_webhook_calendly():
    if not calendly_webhooks_enabled():
        return jsonify({"ok": False, "error": "Calendly webhooks are disabled"}), 404
    raw_body = request.get_data(cache=False, as_text=False) or b""
    sig_header = request.headers.get("Calendly-Webhook-Signature", "")
    result, status = handle_calendly_webhook(raw_body, sig_header)
    return jsonify(result), status


@integrations_bp.route("/api/v1/webhooks/google-calendar", methods=["POST"])
def api_webhook_google_calendar():
    result, status = handle_google_calendar_push(request.headers)
    return jsonify(result), status


@integrations_bp.route("/integrations/api/calendly/connect", methods=["POST"])
@require_module("integrations", "edit")
def api_calendly_connect():
    data = get_json_object()
    raw_cfg = as_dict(data.get("config_json") or {
        "scheduling_url": data.get("scheduling_url") or "",
        "organization_uri": data.get("organization_uri") or "",
        "webhook_scope": data.get("webhook_scope") or "organization",
    })
    raw_sec = as_dict(data.get("secrets") or {
        "personal_access_token": data.get("personal_access_token") or "",
        "webhook_signing_key": data.get("webhook_signing_key") or "",
    })
    app_base = str(current_app.config.get("APP_BASE_URL") or "").strip().rstrip("/") or request.url_root.rstrip("/")
    webhook_url = f"{app_base}/api/v1/webhooks/calendly"
    raw_cfg["webhook_uri"] = webhook_url
    config_json, new_secrets = sanitize_connection_payload("calendly", raw_cfg, raw_sec, strict=True)

    existing = get_connection_raw("calendly")
    want_sandbox = bool(data.get("sandbox_mode", True))
    want_enabled = bool(data.get("is_enabled", True))
    if not want_sandbox or _is_live_connection(existing):
        refusal = _live_change_refusal(data.get("confirm_password"))
        if refusal:
            return refusal

    saved = upsert_connection(
        provider="calendly",
        is_enabled=want_enabled,
        sandbox_mode=want_sandbox,
        config_json=config_json,
        new_secrets=new_secrets,
        user_id=g.current_user["id"],
    )
    from app.blueprints.website import _invalidate_site_cache

    _invalidate_site_cache()

    simulated = want_sandbox or bool(current_app.config.get("TESTING"))
    log_audit(
        "calendly_connected",
        "integration",
        "calendly",
        actor_id=g.current_user["id"],
        new_data={"is_enabled": saved["is_enabled"], "sandbox_mode": saved["sandbox_mode"], "webhook_url": webhook_url, "simulated": simulated},
    )
    record_integration_event(
        "calendly",
        "calendly.webhook_connected",
        {"webhook_url": webhook_url, "simulated": simulated},
        status="simulated" if simulated else "sent",
    )
    return jsonify({
        "ok": True,
        "connection": saved,
        "webhook_url": webhook_url,
        "webhooks_enabled": calendly_webhooks_enabled(),
        "simulated": simulated,
    })
