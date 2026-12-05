"""Integrations Control Center, Custom Allowlisted Plugins & MCP Token Management."""
from __future__ import annotations

from datetime import timedelta
import base64
import hashlib
import json
import os
import re
import secrets
from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, url_for
from psycopg.types.json import Jsonb

from app.adapters import (
    EmailDNSVerifier,
    FramerWebhookAdapter,
    GoogleDriveAdapter,
    HubSpotAdapter,
    NotificationAdapter,
    PROVIDER_CATALOG,
    PROVIDER_META,
    WebsiteBridgeAdapter,
    exchange_oauth_code,
    get_connection_public,
    get_connection_raw,
    record_integration_event,
    run_connection_health_check,
    upsert_connection,
)
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.mcp_server import MCP_TOOLS, generate_mcp_token
from app.plugin_registry import ALLOWLISTED_HANDLERS, execute_plugin
from app.rbac import ROLE_OWNER, require_module
from app.utils import utc_now

integrations_bp = Blueprint("integrations", __name__)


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
        SELECT tl.*, u.full_name, u.email, d.code AS role_code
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
               u.full_name AS user_name, d.code AS role_code
        FROM mcp_tokens t
        JOIN users u ON u.id = t.user_id
        JOIN designations d ON d.id = u.designation_id
        ORDER BY t.id DESC
        """
    )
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


@integrations_bp.route("/integrations/oauth/<provider>/start", methods=["GET"])
@require_module("integrations", "edit")
def oauth_start(provider: str):
    meta = PROVIDER_META.get(provider)
    if not meta or meta.get("auth_type") != "oauth2":
        abort(404)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO oauth_states (state, provider, user_id, code_verifier, redirect_after) VALUES (%s, %s, %s, %s, '/integrations')",
            (state, provider, g.current_user["id"], verifier),
        )

    conn = get_connection_raw(provider)
    cfg = (conn.get("config_json") or {}) if conn else {}
    client_id = (cfg.get("client_id") or cfg.get("app_key") or os.environ.get(f"{provider.upper()}_CLIENT_ID", "")).strip()

    if client_id and request.args.get("mode") == "live" and meta.get("auth_url"):
        cb_url = url_for("integrations.oauth_callback", provider=provider, _external=True)
        qs = urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": cb_url,
            "scope": meta.get("scopes", ""),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return redirect(f"{meta['auth_url']}?{qs}")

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
    return render_template("oauth_consent.html", provider_meta=meta, state=state, scopes=(meta.get("scopes") or "read,write").split(","))


@integrations_bp.route("/integrations/oauth/<provider>/callback", methods=["GET"])
@require_module("integrations", "edit")
def oauth_callback(provider: str):
    from app.crypto_vault import decrypt_credentials

    meta = PROVIDER_META.get(provider)
    state = (request.args.get("state") or "").strip()
    code = (request.args.get("code") or "").strip()
    if not meta or not state or not code:
        return jsonify({"error": "Missing OAuth code or state"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute(
            "DELETE FROM oauth_states WHERE state = %s AND provider = %s AND user_id = %s AND expires_at > (NOW() AT TIME ZONE 'UTC') RETURNING *",
            (state, provider, g.current_user["id"]),
        )
        st_row = cur.fetchone()
    if not st_row:
        return jsonify({"error": "OAuth CSRF state mismatch or expired"}), 403

    existing = get_connection_raw(provider)
    cfg = (existing.get("config_json") or {}) if existing else {}
    sec = decrypt_credentials(existing["credentials_encrypted"]) if existing else {}
    account_label = (request.args.get("account_label") or g.current_user["email"]).strip()
    scope_val = meta.get("scopes", "")

    if code.startswith("szcode_") and _allow_mock_oauth():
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
        expires_in = int(tok.get("expires_in") or 3600)
        scope_val = str(tok.get("scope") or scope_val)
        is_sandbox = False
        expires_at = utc_now() + timedelta(seconds=max(60, expires_in))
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
    data = request.get_json(silent=True) or {}
    saved = upsert_connection(
        provider=provider,
        is_enabled=bool(data.get("is_enabled", False)),
        sandbox_mode=bool(data.get("sandbox_mode", True)),
        config_json=data.get("config_json") or {},
        new_secrets=data.get("secrets") or {},
        user_id=g.current_user["id"],
    )
    # Never log secret values in audit_log
    log_audit(
        "integration_updated",
        "integration",
        provider,
        new_data={"is_enabled": saved["is_enabled"], "sandbox_mode": saved["sandbox_mode"], "secret_hint": saved["secret_hint"]},
    )
    return jsonify({"ok": True, "connection": saved})


@integrations_bp.route("/integrations/api/connections/<provider>/test", methods=["POST"])
@require_module("integrations", "edit")
def api_test_connection(provider: str):
    if provider not in PROVIDER_META:
        return jsonify({"error": "Unknown provider"}), 404
    data = request.get_json(silent=True) or {}
    health = run_connection_health_check(provider, dry_run=bool(data.get("dry_run", True)))

    # Provider-specific dry-run demonstration
    extra: dict = {}
    if provider == "slack":
        extra = NotificationAdapter.send_slack(data.get("channel", "#studio-ops"), "StoryZenic Integration Test (Dry-Run)")
    elif provider == "discord":
        extra = NotificationAdapter.send_discord(data.get("channel", "production"), "StoryZenic Discord SLA Alert Test")
    elif provider == "telegram":
        extra = NotificationAdapter.send_telegram(data.get("chat_id", "ops"), "StoryZenic Telegram Bot Test")
    elif provider in ("gmail", "custom_email"):
        extra = NotificationAdapter.send_email(data.get("to_email", "ops@storyzenic.com"), "StoryZenic Email Adapter Test", "Test message queued.")
    elif provider == "google_drive":
        extra = GoogleDriveAdapter.ensure_client_folder("Sample Client", "Pilot Edit")
    elif provider == "hubspot":
        extra = HubSpotAdapter.sync_leads(dry_run=True)
    elif provider == "vercel":
        extra = WebsiteBridgeAdapter.trigger_vercel_deploy("Integration Hub Test")
    elif provider == "indexnow":
        extra = WebsiteBridgeAdapter.ping_indexnow(["https://storyzenic.com/"])

    return jsonify({"ok": True, "health": health, "adapter_result": extra})


@integrations_bp.route("/integrations/api/email/dns-check", methods=["POST"])
@require_module("integrations", "view")
def api_email_dns_check():
    data = request.get_json(silent=True) or {}
    domain = (data.get("domain") or "storyzenic.com").strip()
    selector = (data.get("dkim_selector") or "default").strip()
    res = EmailDNSVerifier.check_domain(domain, selector)
    record_integration_event("custom_email", "dns_check", {"domain": domain, "spf": res["spf"], "dkim": res["dkim"], "dmarc": res["dmarc"]}, status="sent")
    return jsonify({"ok": True, "dns": res})


@integrations_bp.route("/integrations/api/framer/replay", methods=["POST"])
@require_module("integrations", "edit")
def api_framer_replay():
    data = request.get_json(silent=True) or {}
    payload = data.get("payload") or {"name": "Framer Replay Lead", "email": "replay@creator.example", "budget": 2400}
    raw = json.dumps(payload).encode("utf-8")
    sig_valid = FramerWebhookAdapter.verify_signature(raw, data.get("signature"))
    record_integration_event("framer", "payload_replay", {"signature_checked": True, "valid": sig_valid, "lead_email": payload.get("email", "")}, status="sent")
    return jsonify({"ok": True, "signature_valid": sig_valid, "replayed_payload": payload})


@integrations_bp.route("/integrations/api/telegram-links", methods=["POST"])
@require_module("integrations", "edit")
def api_link_telegram_user():
    data = request.get_json(silent=True) or {}
    uid = data.get("user_id") or g.current_user["id"]
    if g.current_user["designation_code"] != ROLE_OWNER:
        uid = g.current_user["id"]  # non-owners may only bind their own Telegram identity
    tg_id = (data.get("telegram_user_id") or "").strip()
    if not uid or not tg_id:
        return jsonify({"error": "user_id and telegram_user_id required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO telegram_user_links (user_id, telegram_user_id, telegram_username)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET telegram_user_id = EXCLUDED.telegram_user_id, telegram_username = EXCLUDED.telegram_username, is_active = TRUE
            RETURNING *
            """,
            (uid, tg_id, (data.get("telegram_username") or "").strip()),
        )
        link = cur.fetchone()
    log_audit("telegram_user_linked", "telegram_user_link", link["id"], new_data={"user_id": uid, "telegram_user_id": tg_id})
    return jsonify({"ok": True, "link": link}), 201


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
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    handler = (data.get("handler_name") or "").strip()
    if handler not in ALLOWLISTED_HANDLERS:
        return jsonify({"error": "Handler rejected: only allowlisted handlers can be registered (no arbitrary code execution)"}), 400
    if not name:
        return jsonify({"error": "Plugin name is required"}), 400
    pkey = re.sub(r"[^a-z0-9_-]", "-", (data.get("plugin_key") or name).lower()).strip("-")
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
            (pkey, name, handler, (data.get("description") or "").strip(), perms, Jsonb(data.get("config_json") or {}), bool(data.get("is_enabled", True)), g.current_user["id"]),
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
    data = request.get_json(silent=True) or {}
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
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    user_id = data.get("user_id") or g.current_user["id"]
    if g.current_user["designation_code"] != ROLE_OWNER:
        user_id = g.current_user["id"]  # non-owners may only mint tokens for themselves
    allowed = [t for t in (data.get("allowed_tools") or list(MCP_TOOLS.keys())) if t in MCP_TOOLS]
    if not label:
        return jsonify({"error": "Token label is required"}), 400
    raw, prefix, hashed = generate_mcp_token()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, label, user_id, token_prefix, allowed_tools, is_active, created_at
            """,
            (label, user_id, prefix, hashed, allowed, g.current_user["id"]),
        )
        tok = cur.fetchone()
    log_audit("mcp_token_created", "mcp_token", tok["id"], new_data={"label": label, "prefix": prefix, "user_id": user_id})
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
    """Constant-time HMAC-SHA256 check. Fails closed when secret or signature is missing."""
    import hmac as _hmac

    if not secret or not sig_header:
        return False
    clean_sig = sig_header.replace("sha256=", "").strip()
    expected = _hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return _hmac.compare_digest(expected, clean_sig)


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
    from app.crypto_vault import decrypt_credentials

    raw = request.get_data()
    sig = request.headers.get("X-Frameio-Signature") or request.headers.get("X-Review-Signature") or ""
    conn = get_connection_raw("frameio")
    secret = os.environ.get("FRAMEIO_WEBHOOK_SECRET", "").strip()
    if not secret and conn and conn.get("credentials_encrypted"):
        sec = decrypt_credentials(conn["credentials_encrypted"])
        secret = (sec.get("webhook_secret") or sec.get("client_secret") or "").strip()
    if not secret:
        return jsonify({"error": "Review webhook signing secret is not configured"}), 503
    ts_hdr = request.headers.get("X-Review-Timestamp") or request.headers.get("X-Frameio-Timestamp") or ""
    if not _timestamp_fresh(ts_hdr):
        return jsonify({"error": "Missing or stale webhook timestamp"}), 401
    signed = ts_hdr.encode("utf-8") + b"." + raw
    if not _verify_hmac(secret, signed, sig):
        return jsonify({"error": "Invalid review webhook signature"}), 401

    data = request.get_json(silent=True) or {}
    event_id = (data.get("event_id") or data.get("idempotency_key") or "").strip()
    if not event_id:
        return jsonify({"error": "event_id or idempotency_key is required"}), 400
    event_type = (data.get("event_type") or "comment_created").strip()
    deliv_id = int(data.get("deliverable_id") or 0)
    if not deliv_id:
        return jsonify({"error": "deliverable_id is required"}), 400
    deliv = query_one("SELECT id, client_id, stage FROM deliverables WHERE id = %s", (deliv_id,))
    if not deliv:
        return jsonify({"error": "Deliverable not found"}), 404

    if event_id:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO webhook_idempotency_events (provider, idempotency_key, event_type, payload_json)
                VALUES ('frameio_review', %s, %s, %s)
                ON CONFLICT (provider, idempotency_key) DO NOTHING
                RETURNING id
                """,
                (event_id, event_type, Jsonb(data)),
            )
            if not cur.fetchone():
                return jsonify({"ok": True, "deduplicated": True})

    body = (data.get("comment") or data.get("body") or "External review note").strip()
    tc_sec, tc_lbl = parse_timecode_sec(data.get("timecode") or data.get("timestamp") or "00:00")
    cat = (data.get("category") or "cut").strip().lower()
    if cat not in ("cut", "color", "sound", "vfx", "caption", "general"):
        cat = "general"

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO review_comments (deliverable_id, timecode_sec, timecode_label, author_type, author_name, body, category, external_id)
            VALUES (%s, %s, %s, 'frameio', %s, %s, %s, %s)
            RETURNING *
            """,
            (deliv_id, tc_sec, tc_lbl, (data.get("author_name") or "Frame.io Reviewer").strip(), body, cat, event_id),
        )
        comment = cur.fetchone()
        if data.get("remember_style") and data.get("style_title"):
            cur.execute(
                "INSERT INTO client_style_memory (client_id, category, rule_title, content, source) VALUES (%s, %s, %s, %s, 'frameio_webhook')",
                (deliv["client_id"], "editing", str(data.get("style_title"))[:120], body),
            )

    transition_res = None
    if event_type == "revision_requested" and deliv["stage"] == "client_review":
        owner_row = query_one("SELECT u.id FROM users u JOIN designations d ON d.id = u.designation_id WHERE d.code IN ('pm', 'owner') ORDER BY u.id LIMIT 1")
        if owner_row:
            transition_res, _ = execute_stage_transition(deliv_id, "revisions", owner_row["id"], note=f"Frame.io revision [{tc_lbl}]: {body}")

    record_integration_event("frameio", f"webhook.{event_type}", {"deliverable_id": deliv_id, "timecode": tc_lbl}, status="sent")
    return jsonify({"ok": True, "comment": comment, "transition": transition_res}), 201


@integrations_bp.route("/api/v1/webhooks/slack/actions", methods=["POST"])
def webhook_slack_interactive():
    """Slack Interactive Slash / Action Endpoint (stage advance, SLA query, remote clock-in)."""
    import hmac as _hmac
    from app.blueprints.production import execute_stage_transition
    from app.crypto_vault import decrypt_credentials

    raw = request.get_data()
    ts = request.headers.get("X-Slack-Request-Timestamp", "")
    sig = request.headers.get("X-Slack-Signature", "")
    conn = get_connection_raw("slack")
    signing_secret = os.environ.get("SLACK_SIGNING_SECRET", "").strip()
    if not signing_secret and conn and conn.get("credentials_encrypted"):
        sec = decrypt_credentials(conn["credentials_encrypted"])
        signing_secret = (sec.get("client_secret") or sec.get("signing_secret") or "").strip()

    if not signing_secret:
        return jsonify({"error": "Slack signing secret is not configured"}), 503  # fail closed, never bypass via sandbox_mode
    if not _timestamp_fresh(ts):
        return jsonify({"error": "Missing or stale Slack timestamp"}), 401
    basestring = f"v0:{ts}:{raw.decode('utf-8', errors='ignore')}".encode("utf-8")
    expected = "v0=" + _hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    if not sig or not _hmac.compare_digest(expected, sig):
        return jsonify({"error": "Invalid Slack signature"}), 401

    data = request.get_json(silent=True) or {}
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
        from urllib.parse import parse_qs
        qs = parse_qs(raw.decode("utf-8", errors="ignore"), keep_blank_values=True)
        if qs.get("payload"):
            try:
                data = json.loads(qs["payload"][0])
            except ValueError:
                data = {}
        else:
            data = {k: v[0] for k, v in qs.items() if v}

    action = (data.get("action") or data.get("command") or "").strip().lower()
    if not action and isinstance(data.get("actions"), list) and data["actions"]:
        first_act = data["actions"][0] or {}
        action = (first_act.get("action_id") or "").strip().lower()
        if not data.get("deliverable_id") and first_act.get("value"):
            try:
                val_obj = json.loads(first_act["value"])
                if isinstance(val_obj, dict):
                    data.update(val_obj)
            except ValueError:
                pass
    # Bind the action to a verified Slack identity link; never trust a self-declared actor_email.
    slack_user_obj = data.get("user") if isinstance(data.get("user"), dict) else {}
    slack_uid = str(data.get("slack_user_id") or data.get("user_id") or slack_user_obj.get("id") or "").strip()
    actor = None
    from app.blueprints.production import can_access_deliverable, execute_stage_transition
    from app.rbac import has_permission

    if slack_uid:
        actor = query_one(
            """
            SELECT u.id, u.full_name, u.designation_id, u.client_id, d.code AS designation_code
            FROM slack_user_links sl
            JOIN users u ON u.id = sl.user_id
            JOIN designations d ON d.id = u.designation_id
            WHERE sl.slack_user_id = %s AND sl.is_active = TRUE AND u.status = 'active'
            """,
            (slack_uid,),
        )
    if not actor:
        return jsonify({"error": "Slack user is not linked to an active ERP account"}), 403

    if action in ("sla_status", "/sz-sla"):
        if not has_permission(actor, "production", "view"):
            return jsonify({"error": "Forbidden: missing production.view permission"}), 403
        if actor["designation_code"] == "editor":
            emp = query_one("SELECT id FROM employees WHERE user_id = %s", (actor["id"],))
            rows = query_all(
                "SELECT id, title, stage, sla_status FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' AND assigned_editor_id = %s LIMIT 8",
                (emp["id"] if emp else -1,),
            )
        else:
            rows = query_all("SELECT id, title, stage, sla_status FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' LIMIT 8")
        record_integration_event("slack", "interactive.sla_status", {"count": len(rows)}, status="sent")
        return jsonify({"ok": True, "response_type": "ephemeral", "at_risk_count": len(rows), "items": [dict(r) for r in rows]})

    if action in ("advance_stage", "/sz-stage"):
        if not has_permission(actor, "production", "edit"):
            return jsonify({"error": "Forbidden: missing production.edit permission"}), 403
        did = int(data.get("deliverable_id") or 0)
        deliv = query_one("SELECT id, assigned_editor_id, client_id FROM deliverables WHERE id = %s", (did,))
        if not deliv:
            return jsonify({"error": "Deliverable not found"}), 404
        if not can_access_deliverable(actor, deliv):
            return jsonify({"error": "Forbidden: deliverable is not assigned to you"}), 403
        to_stage = (data.get("to_stage") or "").strip()
        payload, code = execute_stage_transition(did, to_stage, actor["id"], note=(data.get("note") or "Moved via Slack Action").strip())
        record_integration_event("slack", "interactive.advance_stage", {"deliverable_id": did, "to_stage": to_stage, "code": code}, status="sent")
        return jsonify(payload), code

    if action in ("remote_checkin", "/sz-checkin"):
        if not has_permission(actor, "attendance", "create"):
            return jsonify({"error": "Forbidden: missing attendance.create permission"}), 403
        emp = query_one("SELECT id, full_name FROM employees WHERE user_id = %s", (actor["id"],))
        if not emp:
            return jsonify({"error": "No employee profile for Slack user"}), 404
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO attendance_days (employee_id, work_date, status, source) VALUES (%s, CURRENT_DATE, 'remote_pending', 'slack') ON CONFLICT (employee_id, work_date) DO UPDATE SET status = 'remote_pending', source = 'slack' WHERE attendance_days.status IN ('absent', 'remote_pending') AND attendance_days.locked_by_payroll = FALSE RETURNING *",
                (emp["id"],),
            )
            att = cur.fetchone()
        record_integration_event("slack", "interactive.remote_checkin", {"employee_id": emp["id"]}, status="sent")
        return jsonify({"ok": True, "attendance": att, "message": f"Remote check-in logged for {emp['full_name']}"})

    return jsonify({"error": "Unsupported Slack action (supported: sla_status, advance_stage, remote_checkin)"}), 400


@integrations_bp.route("/integrations/api/webhooks/dry-run", methods=["POST"])
@require_module("integrations", "edit")
def api_dry_run_workflow_bridge():
    """Let Owner test Frame.io / Slack interactive bridge safely from Integrations Hub."""
    data = request.get_json(silent=True) or {}
    bridge = (data.get("bridge") or "slack").strip()
    deliv = query_one("SELECT id, title FROM deliverables ORDER BY id LIMIT 1")
    record_integration_event(bridge, "workflow_bridge.dry_run", {"sample_deliverable": deliv["title"] if deliv else "none"}, status="sent")
    log_audit("workflow_bridge_dry_run", "integration", 0, new_data={"bridge": bridge})
    return jsonify({"ok": True, "bridge": bridge, "status": "verified", "sample_deliverable": deliv["title"] if deliv else None})
