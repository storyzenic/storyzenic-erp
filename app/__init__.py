"""StoryZenic Digital ERP — Flask Application Factory."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import uuid
from decimal import InvalidOperation
from urllib.parse import urlparse
from datetime import timedelta

import psycopg
from dotenv import load_dotenv
from psycopg import errors as pg_errors
from werkzeug.middleware.proxy_fix import ProxyFix
from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for

from app.approvals import PendingApprovalConflict
from app.auth import (
    MFA_ALLOWED_PATHS,
    auth_bp,
    ensure_csrf_token,
    mfa_enrollment_required,
    session_user_valid,
)
from app.blueprints.core import core_bp
from app.crypto_vault import passphrase_has_enough_entropy, vault_key_is_strong
from app.db import close_conn, init_pool, query_one
from app.logging_config import configure_logging, scrub_traceback
from app.secret_placeholders import is_placeholder
from app.site_urls import validate_site_urls_for_production
from app.utils import fmt_dhaka, insecure_dev_allowed, scrub_secret_path

_logger = logging.getLogger("storyzenic.app")

_CSRF_EXEMPT_PATHS = (
    "/api/v1/attendance/push",
    "/api/v1/webhooks",
    "/api/v1/mcp",
    "/api/public/v1/website",
    "/integrations/slack/events",
)
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
_DEFAULT_DB_PASSWORD_MARKER = "storyzenic_dev_pass"  # noqa: S105 - published dev default that must be rejected, not a secret
_SENSITIVE_LOG_DETAIL = re.compile(r"(DETAIL:|Failing row contains|Key \().*", re.DOTALL)


def _csrf_exempt(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _CSRF_EXEMPT_PATHS)


def _exception_summary(exc: BaseException) -> dict:
    """Log-safe description: never includes psycopg row data / parameter values."""
    info: dict = {"type": exc.__class__.__name__}
    if isinstance(exc, psycopg.Error):
        diag = getattr(exc, "diag", None)
        info["sqlstate"] = getattr(exc, "sqlstate", None) or ""
        info["message"] = (getattr(diag, "message_primary", None) or "")[:200]
    else:
        info["message"] = _SENSITIVE_LOG_DETAIL.sub("", str(exc))[:300]
    return info


def _safe_traceback(exc: BaseException) -> str:
    return scrub_traceback(exc.__traceback__)


def create_app(test_config: dict | None = None) -> Flask:
    load_dotenv()
    app = Flask(
        __name__,
        template_folder="../templates",
        static_folder="../static",
    )

    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-insecure-change-me"),
        DATABASE_URL=os.environ.get(
            "DATABASE_URL",
            "postgresql://storyzenic:storyzenic_dev_pass@localhost:5432/storyzenic_erp",
        ),
        APP_NAME=os.environ.get("APP_NAME", "StoryZenic Digital"),
        PUBLIC_SITE_URL=os.environ.get("PUBLIC_SITE_URL", "https://storyzenic.com"),
        APP_BASE_URL=os.environ.get("APP_BASE_URL", "http://localhost:5050"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        SESSION_REFRESH_EACH_REQUEST=False,
        SESSION_ABSOLUTE_HOURS=float(os.environ.get("SESSION_ABSOLUTE_HOURS", "12") or 12),
        SESSION_IDLE_MINUTES=float(os.environ.get("SESSION_IDLE_MINUTES", "60") or 60),
        STEP_UP_MAX_AGE_MINUTES=float(os.getenv("STEP_UP_MAX_AGE_MINUTES") or 15),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # 2MB JSON/form limit; video uploads strictly forbidden
    )
    if test_config:
        app.config.update(test_config)

    dev_mode = bool(app.config.get("TESTING")) or insecure_dev_allowed()
    if "SESSION_COOKIE_SECURE" not in (test_config or {}):
        _cookie_env = (os.environ.get("SESSION_COOKIE_SECURE") or "").strip()
        if dev_mode:
            app.config["SESSION_COOKIE_SECURE"] = _cookie_env == "1"
        else:
            if _cookie_env == "0":
                _logger.warning("SESSION_COOKIE_SECURE=0 is ignored outside local development; cookies are always Secure.")
            app.config["SESSION_COOKIE_SECURE"] = True

    # Fail closed unless this is explicit local development (ALLOW_INSECURE_DEV=1 and FLASK_ENV != production)
    # or the pytest harness (TESTING=True). Production is the default, not an opt-in.
    if not dev_mode:
        _sec = (app.config.get("SECRET_KEY") or "").strip()
        if is_placeholder(_sec) or len(_sec) < 32 or not passphrase_has_enough_entropy(_sec):
            raise RuntimeError(
                "SECRET_KEY must be a strong (>=32 char) random secret with enough entropy. "
                "For local development only, set ALLOW_INSECURE_DEV=1."
            )
        _enc = (os.environ.get("INTEGRATION_ENCRYPTION_KEY") or "").strip()
        _dev_salt = (os.environ.get("DEVICE_PUSH_SHARED_SALT") or "").strip()
        _framer = (os.environ.get("FRAMER_WEBHOOK_SECRET") or "").strip()
        if is_placeholder(_enc) or len(_enc) < 32:
            raise RuntimeError("INTEGRATION_ENCRYPTION_KEY must be set (>=32 char) separately from SECRET_KEY.")
        if not vault_key_is_strong(_enc):
            raise RuntimeError("INTEGRATION_ENCRYPTION_KEY has too little entropy; use a Fernet key or a long random string.")
        if _enc == _sec:
            raise RuntimeError("INTEGRATION_ENCRYPTION_KEY must be distinct from SECRET_KEY.")
        if is_placeholder(_dev_salt) or len(_dev_salt) < 16:
            raise RuntimeError("DEVICE_PUSH_SHARED_SALT must be set (>=16 char).")
        if _framer != "" and is_placeholder(_framer):
            raise RuntimeError("FRAMER_WEBHOOK_SECRET must not use a placeholder default.")
        if _DEFAULT_DB_PASSWORD_MARKER in (app.config.get("DATABASE_URL") or ""):
            raise RuntimeError("DATABASE_URL still uses the default development database password.")
        validate_site_urls_for_production(strict=True)

    # Trust reverse proxy headers only when explicitly running behind Caddy / trusted proxy (prevents IP spoofing)
    trust_proxy = bool(app.config.get("TRUST_PROXY")) or os.environ.get("TRUST_PROXY", "0").strip().lower() in ("1", "true", "yes")
    if trust_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    init_pool(app.config["DATABASE_URL"])
    app.teardown_appcontext(close_conn)

    @app.template_filter("dhaka")
    def dhaka_filter(dt):
        return fmt_dhaka(dt)

    # Structured JSON logger for production observability
    _req_logger = logging.getLogger("storyzenic.http")
    if not _req_logger.handlers:
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(message)s"))
        _req_logger.addHandler(_h)
        _req_logger.setLevel(logging.INFO)
        _req_logger.propagate = False
    configure_logging()

    _pub_host = (urlparse(app.config["PUBLIC_SITE_URL"]).hostname or "localhost").lower().rstrip(".")
    _public_hosts = {_pub_host, f"www.{_pub_host.removeprefix('www.')}"}
    app.config["PUBLIC_SITE_HOSTS"] = frozenset(_public_hosts)
    _app_host = (urlparse(app.config["APP_BASE_URL"]).hostname or "").lower().rstrip(".")
    _explicit_hosts = os.environ.get("ALLOWED_APP_HOSTS") or None
    if _explicit_hosts is None:
        _explicit_hosts = "localhost,127.0.0.1,testserver" + (f",{_app_host}" if _app_host else "") if dev_mode else _app_host
    _allowed_app_hosts = {h.strip().lower().rstrip(".") for h in _explicit_hosts.split(",") if h.strip()}

    def _csp_nonce() -> str:
        nonce = getattr(g, "csp_nonce", None)
        if not nonce:
            nonce = secrets.token_urlsafe(16)
            g.csp_nonce = nonce
        return nonce

    @app.before_request
    def load_user_and_verify_csrf():
        _csp_nonce()
        incoming_request_id = (request.headers.get("X-Request-ID") or "").strip()
        g.request_id = incoming_request_id if _REQUEST_ID_RE.fullmatch(incoming_request_id) else uuid.uuid4().hex[:16]

        # Strict Same-Server Dual-Host Isolation (normalize trailing dot to prevent storyzenic.com. bypass)
        req_host = (request.host or "").split(":")[0].lower().rstrip(".")
        is_public_route = (
            request.path in ("/", "/site", "/healthz", "/robots.txt", "/sitemap.xml", "/llms.txt")
            or request.path.startswith(("/static/", "/api/public/v1/website/", "/sign/"))
        )
        g.public_site_request = req_host in _public_hosts
        if req_host in _public_hosts:
            if not is_public_route:
                abort(404)
        elif req_host and req_host not in _allowed_app_hosts and not app.config.get("TESTING"):
            if not is_public_route:
                abort(404)

        g.current_user = None
        g.auth_via = None
        g.api_v1_token_claims = None
        session_cookie_present = bool(request.cookies.get(app.config.get("SESSION_COOKIE_NAME", "session")))
        uid = session.get("user_id")
        if uid:
            g.current_user = query_one(
                """
                SELECT u.*, d.name AS designation_name,
                       r.code AS role_code, r.name AS role_name, r.is_superadmin,
                       r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at,
                       r.updated_at AS role_updated_at
                FROM users u
                JOIN designations d ON d.id = u.designation_id
                LEFT JOIN roles r ON r.id = u.role_id
                WHERE u.id = %s AND u.status = 'active'
                """,
                (uid,),
            )
            if not g.current_user or not session_user_valid(g.current_user):
                g.current_user = None
                session.clear()
            else:
                g.auth_via = "session"

        has_session_user = bool(session.get("user_id"))
        auth_hdr = request.headers.get("Authorization", "")
        bearer_verified = False
        is_v1_envelope = request.path.startswith("/api/v1/") and not _csrf_exempt(request.path)
        if is_v1_envelope and auth_hdr.startswith("Bearer "):
            if request.path == "/api/v1/auth/refresh":
                if not session_cookie_present and not has_session_user:
                    bearer_verified = True
            else:
                from app.api_v1_auth import api_v1_error, verify_api_v1_access_token

                b_user, b_claims, b_err = verify_api_v1_access_token(auth_hdr[7:].strip())
                if b_user is None:
                    return api_v1_error(401, b_err or "unauthorized", "Invalid or expired Bearer token.")
                if not session_cookie_present and not has_session_user:
                    g.current_user = b_user
                    g.api_v1_token_claims = b_claims
                    g.auth_via = "bearer"
                    bearer_verified = True

        # CSRF check on state-changing requests (exempt token-auth device push, external webhooks, and verified non-cookie Bearer /api/v1 requests)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            native_token_endpoint_ok = (
                not session_cookie_present
                and not has_session_user
                and request.path in ("/api/v1/auth/token", "/api/v1/auth/refresh")
                and (
                    auth_hdr.startswith("Basic ")
                    or (request.path == "/api/v1/auth/refresh" and auth_hdr.startswith("Bearer "))
                    or request.headers.get("X-SZ-Client", "").strip().lower() == "native"
                )
            )
            skip_csrf = _csrf_exempt(request.path) or (
                is_v1_envelope
                and not session_cookie_present
                and not has_session_user
                and (bearer_verified or native_token_endpoint_ok)
            )
            if not skip_csrf and app.config.get("WTF_CSRF_ENABLED", True):
                expected = session.get("csrf_token")
                provided = (
                    request.headers.get("X-CSRF-Token")
                    or request.form.get("csrf_token")
                )
                token_ok = False
                if expected and provided:
                    try:
                        token_ok = secrets.compare_digest(str(expected).encode("utf-8"), str(provided).encode("utf-8"))
                    except UnicodeEncodeError:
                        token_ok = False
                if not token_ok:
                    if is_v1_envelope:
                        from app.api_v1_auth import api_v1_error

                        return api_v1_error(403, "csrf_failed", "Invalid or missing CSRF token.")
                    if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                        return jsonify({"error": "Invalid or missing CSRF token"}), 403
                    abort(403, description="Invalid or missing CSRF token")

        if g.current_user and g.current_user.get("force_pw_change"):
            allowed_pw_paths = ("/change-password", "/api/auth/change-password", "/logout", "/api/theme", "/healthz", "/sw.js")
            if request.path not in allowed_pw_paths and not request.path.startswith("/static/"):
                if is_v1_envelope:
                    from app.api_v1_auth import api_v1_error

                    return api_v1_error(403, "password_change_required", "Password change required before continuing.", force_pw_change=True)
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "Password change required before continuing.", "force_pw_change": True}), 403
                return redirect(url_for("auth.change_password_page"))

        if g.current_user and mfa_enrollment_required(g.current_user):
            if request.path not in MFA_ALLOWED_PATHS and not request.path.startswith(("/static/", "/api/auth/mfa/")):
                if is_v1_envelope:
                    from app.api_v1_auth import api_v1_error

                    return api_v1_error(403, "mfa_enrollment_required", "MFA enrollment required before continuing.", mfa_enrollment_required=True)
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "MFA enrollment required before continuing.", "mfa_enrollment_required": True}), 403
                return redirect(url_for("auth.mfa_enroll_page"))

    @app.after_request
    def apply_security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.path.startswith("/site"):
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
            frame_anc = "'self'"
        else:
            resp.headers.setdefault("X-Frame-Options", "DENY")
            frame_anc = "'none'"
        nonce = _csp_nonce()
        public_page = request.path.startswith("/site") or bool(getattr(g, "public_site_request", False))
        img_src = "'self' data: https:" if public_page else "'self' data:"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "script-src-attr 'none'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            f"img-src {img_src}; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            f"frame-ancestors {frame_anc}"
        )
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if getattr(g, "request_id", None):
            resp.headers["X-Request-ID"] = g.request_id
        if request.path.startswith("/static/"):
            if resp.status_code in (200, 304):
                from app.blueprints.website import ASSET_VERSION

                if request.args.get("v") == ASSET_VERSION:
                    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                else:
                    resp.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
        else:
            sensitive_path = request.path.startswith(("/api/", "/admin", "/settings", "/mfa", "/login", "/audit", "/people", "/roles"))
            has_session = bool(request.cookies.get(app.config.get("SESSION_COOKIE_NAME", "session"))) or session.modified or bool(session)
            if sensitive_path or has_session:
                resp.headers.setdefault("Cache-Control", "no-store, max-age=0")
                resp.headers.setdefault("Pragma", "no-cache")
        return resp

    @app.context_processor
    def inject_globals():
        from app.board_v3 import board_status_model, is_board_v3
        from app.crm_service import crm_ui_mode, is_crm_v3
        from app.gamification import gamification_mode, is_gamification_active
        from app.quick_wins import quick_wins_enabled
        from app.rbac import get_user_nav_items, has_permission, is_superadmin_user

        user = getattr(g, "current_user", None)
        return {
            "app_name": app.config["APP_NAME"],
            "public_site_url": app.config["PUBLIC_SITE_URL"],
            "app_base_url": app.config["APP_BASE_URL"],
            "current_user": user,
            "csrf_token": ensure_csrf_token,
            "csp_nonce": _csp_nonce(),
            "can": (lambda mod, act="view": has_permission(user, mod, act)),
            "is_superadmin": (lambda: is_superadmin_user(user)),
            "nav_modules": (lambda: get_user_nav_items(user) if user else []),
            # ERP v3 Phase 0 UI (grouped nav, palette, edit controls); False renders every page exactly as v2.
            "quick_wins_v3": quick_wins_enabled(),
            # ERP v3 Phase 1 Board v3 flag (legacy|v3, default legacy).
            "board_status_model": board_status_model(),
            "is_board_v3": is_board_v3(),
            # ERP v3 Phase 2 Gamification flag (off|shadow|on, default off).
            "gamification_mode": gamification_mode(),
            "gamification_active": is_gamification_active(),
            # ERP v3 Phase 5 CRM v3 flag (v2|v3, default v2).
            "crm_ui_mode": crm_ui_mode(),
            "is_crm_v3": is_crm_v3(),
        }

    def _wants_json() -> bool:
        return request.path.startswith("/api/") or "/api/" in request.path or request.is_json

    def _wants_v1_error() -> bool:
        return request.path.startswith("/api/v1/") and not _csrf_exempt(request.path)

    @app.route("/sw.js")
    def service_worker():
        """Serve the static-shell service worker from the root so its scope covers app pages (ADR-051).

        It still caches only /static/ assets and never /api/* or HTML; no-cache lets browsers pick up new versions.
        """
        resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript", max_age=0)
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["Service-Worker-Allowed"] = "/"
        return resp

    @app.route("/healthz")
    def healthz():
        try:
            row = query_one("SELECT 1 AS ok")
            ok = bool(row and row["ok"] == 1)
            return jsonify({"status": "ok" if ok else "degraded", "db": ok}), (200 if ok else 503)
        except Exception as exc:
            _req_logger.error(json.dumps({"event": "healthz_error", "request_id": getattr(g, "request_id", ""), "error": _exception_summary(exc)}))
            return jsonify({"status": "error", "db": False}), 503

    @app.errorhandler(400)
    def err_400(e):
        msg = getattr(e, "description", "Bad request")
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(400, "bad_request", msg)
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 400
        return render_template("errors/500.html", status_code=400, heading="Bad Request", message=msg), 400

    @app.errorhandler(403)
    def err_403(e):
        msg = getattr(e, "description", "Forbidden")
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(403, "forbidden", msg)
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 403
        return render_template("errors/403.html", message=msg), 403

    @app.errorhandler(404)
    def err_404(e):
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(404, "not_found", "Not found")
        if _wants_json():
            return jsonify({"error": "Not found", "request_id": getattr(g, "request_id", "")}), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(405)
    def err_405(e):
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(405, "method_not_allowed", "Method not allowed")
        if _wants_json():
            return jsonify({"error": "Method not allowed", "request_id": getattr(g, "request_id", "")}), 405
        return render_template("errors/500.html", status_code=405, heading="Method Not Allowed", message="This HTTP method is not allowed on this route."), 405

    @app.errorhandler(413)
    def err_413(e):
        msg = "Request payload exceeds the 2MB limit."
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(413, "payload_too_large", msg)
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 413
        return render_template("errors/500.html", status_code=413, heading="Payload Too Large", message=msg), 413

    @app.errorhandler(500)
    def err_500(e):
        orig = getattr(e, "original_exception", e)
        summary = _exception_summary(orig)
        _req_logger.error(json.dumps({
            "event": "unhandled_500",
            "request_id": getattr(g, "request_id", ""),
            "path": scrub_secret_path(request.path),
            "method": request.method,
            "error": f"{summary['type']}: {summary['message']}",
            "sqlstate": summary.get("sqlstate", ""),
            "traceback": _safe_traceback(orig),
        }))
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(500, "internal_error", "Internal server error")
        if _wants_json():
            return jsonify({"error": "Internal server error", "request_id": getattr(g, "request_id", "")}), 500
        return render_template("errors/500.html", status_code=500, heading="Internal Server Error", message="An unexpected error occurred."), 500

    def _rollback_conn() -> None:
        conn = getattr(g, "db_conn", None)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                logging.getLogger("storyzenic.app").warning("rollback after request error failed", exc_info=True)

    @app.errorhandler(InvalidOperation)
    @app.errorhandler(pg_errors.InvalidTextRepresentation)
    @app.errorhandler(pg_errors.NumericValueOutOfRange)
    @app.errorhandler(pg_errors.CheckViolation)
    @app.errorhandler(pg_errors.ForeignKeyViolation)
    def err_bad_input_or_fk(e):
        _rollback_conn()
        msg = "Invalid numeric, date, identifier, or foreign-key reference."
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(400, "invalid_input", msg)
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 400
        return render_template("errors/500.html", status_code=400, heading="Bad Request", message=msg), 400

    @app.errorhandler(PendingApprovalConflict)
    def err_pending_approval_conflict(e):
        _rollback_conn()
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            extra = {"pending_approval_id": e.approval_id} if getattr(e, "approval_id", None) is not None else {}
            return api_v1_error(409, "pending_approval_conflict", str(e), **extra)
        if _wants_json():
            body = {"error": str(e), "request_id": getattr(g, "request_id", "")}
            if getattr(e, "approval_id", None) is not None:
                body["pending_approval_id"] = e.approval_id
            return jsonify(body), 409
        return render_template("errors/500.html", status_code=409, heading="Conflict", message=str(e)), 409

    @app.errorhandler(pg_errors.UniqueViolation)
    def err_unique_conflict(e):
        _rollback_conn()
        msg = "A conflicting record with that unique value already exists."
        if _wants_v1_error():
            from app.api_v1_auth import api_v1_error

            return api_v1_error(409, "unique_conflict", msg)
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 409
        return render_template("errors/500.html", status_code=409, heading="Conflict", message=msg), 409

    app.register_blueprint(auth_bp)
    app.register_blueprint(core_bp)

    from app.blueprints.crm import crm_bp
    from app.blueprints.clients import clients_bp
    from app.blueprints.production import production_bp
    from app.blueprints.capacity import capacity_bp
    from app.blueprints.accounting import accounting_bp
    from app.blueprints.payroll import payroll_bp
    from app.blueprints.attendance import attendance_bp
    from app.blueprints.assets import assets_bp
    from app.blueprints.bi import bi_bp
    from app.blueprints.people import people_bp
    from app.blueprints.enterprise import enterprise_bp
    from app.blueprints.integrations import integrations_bp
    from app.blueprints.website import website_bp
    from app.blueprints.settings_api import settings_bp
    from app.blueprints.settings_hub import settings_hub_bp
    from app.blueprints.calendar_mod import calendar_bp
    from app.blueprints.goals import goals_bp
    from app.blueprints.work import work_bp
    from app.blueprints.outreach import outreach_bp
    from app.blueprints.ai_center import ai_bp
    from app.blueprints.shell_v3 import shell_v3_bp
    from app.blueprints.api_v1 import api_v1_bp
    from app.mcp_server import mcp_bp

    app.register_blueprint(crm_bp)
    app.register_blueprint(clients_bp)
    app.register_blueprint(production_bp)
    app.register_blueprint(capacity_bp)
    app.register_blueprint(accounting_bp)
    app.register_blueprint(payroll_bp)
    app.register_blueprint(attendance_bp)
    app.register_blueprint(assets_bp)
    app.register_blueprint(bi_bp)
    app.register_blueprint(people_bp)

    @app.route("/portal", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    @app.route("/portal/<path:rest>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def portal_gone(rest: str = ""):
        return ("Client Portal retired in ERP v2.0", 410)
    app.register_blueprint(enterprise_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(website_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(settings_hub_bp)
    app.register_blueprint(calendar_bp)
    app.register_blueprint(goals_bp)
    app.register_blueprint(work_bp)
    app.register_blueprint(outreach_bp)
    app.register_blueprint(ai_bp)
    app.register_blueprint(shell_v3_bp)
    app.register_blueprint(api_v1_bp)
    app.register_blueprint(mcp_bp)

    return app
