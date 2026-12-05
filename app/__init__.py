"""StoryZenic Digital ERP — Flask Application Factory."""
from __future__ import annotations

import json
import logging
import os
import secrets
import traceback
import uuid
from decimal import InvalidOperation
from urllib.parse import urlparse
from datetime import timedelta

from dotenv import load_dotenv
from psycopg import errors as pg_errors
from werkzeug.middleware.proxy_fix import ProxyFix
from flask import Flask, abort, g, jsonify, redirect, render_template, request, session, url_for

from app.auth import auth_bp, ensure_csrf_token
from app.blueprints.core import core_bp
from app.db import close_conn, init_pool, query_one
from app.utils import fmt_dhaka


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
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # 2MB JSON/form limit; video uploads strictly forbidden
    )
    if test_config:
        app.config.update(test_config)

    # Fail closed if critical secrets are missing or insecure defaults, regardless of FLASK_ENV.
    # Local development may opt out only with explicit ALLOW_INSECURE_DEV=1 (or pytest TESTING=True).
    _env_mode = (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower()
    _allow_insecure_dev = os.environ.get("ALLOW_INSECURE_DEV", "0").strip().lower() in ("1", "true", "yes")
    if not app.config.get("TESTING") and not (_allow_insecure_dev and _env_mode != "production"):
        _bad = {
            "",
            "dev-insecure-change-me",
            "change-me",
            "change-me-to-a-long-random-hex-string",
            "change-me-device-salt",
            "change-me-framer-secret",
        }
        _sec = (app.config.get("SECRET_KEY") or "").strip()
        if _sec in _bad or len(_sec) < 32:
            raise RuntimeError(
                "SECRET_KEY must be a strong (>=32 char) random secret. "
                "For local development only, set ALLOW_INSECURE_DEV=1."
            )
        if _env_mode == "production":
            _enc = (os.environ.get("INTEGRATION_ENCRYPTION_KEY") or "").strip()
            _dev_salt = (os.environ.get("DEVICE_PUSH_SHARED_SALT") or "").strip()
            _framer = (os.environ.get("FRAMER_WEBHOOK_SECRET") or "").strip()
            if _enc in _bad or len(_enc) < 32:
                raise RuntimeError("INTEGRATION_ENCRYPTION_KEY must be set (>=32 char) separately from SECRET_KEY in production.")
            if _enc == _sec:
                raise RuntimeError("INTEGRATION_ENCRYPTION_KEY must be distinct from SECRET_KEY in production.")
            if _dev_salt in _bad or len(_dev_salt) < 16:
                raise RuntimeError("DEVICE_PUSH_SHARED_SALT must be set (>=16 char) in production.")
            if _framer in _bad and _framer != "":
                raise RuntimeError("FRAMER_WEBHOOK_SECRET must not use a placeholder default in production.")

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

    _pub_host = (urlparse(app.config["PUBLIC_SITE_URL"]).hostname or "storyzenic.com").lower().rstrip(".")
    _public_hosts = {_pub_host, f"www.{_pub_host.removeprefix('www.')}"}
    _allowed_app_hosts = {
        h.strip().lower().rstrip(".")
        for h in (os.environ.get("ALLOWED_APP_HOSTS") or "app.storyzenic.com,localhost,127.0.0.1,testserver").split(",")
        if h.strip()
    }

    @app.before_request
    def load_user_and_verify_csrf():
        g.request_id = (request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]).strip()[:64]

        # Strict Same-Server Dual-Host Isolation (normalize trailing dot to prevent storyzenic.com. bypass)
        req_host = (request.host or "").split(":")[0].lower().rstrip(".")
        is_public_route = (
            request.path in ("/", "/site", "/healthz", "/robots.txt", "/sitemap.xml", "/llms.txt")
            or request.path.startswith(("/static/", "/api/public/v1/website/", "/sign/"))
        )
        if req_host in _public_hosts:
            if not is_public_route:
                abort(404)
        elif req_host and req_host not in _allowed_app_hosts and not app.config.get("TESTING"):
            if not is_public_route:
                abort(404)

        g.current_user = None
        uid = session.get("user_id")
        if uid:
            g.current_user = query_one(
                """
                SELECT u.*, d.code AS designation_code, d.name AS designation_name
                FROM users u
                JOIN designations d ON d.id = u.designation_id
                WHERE u.id = %s AND u.status = 'active'
                """,
                (uid,),
            )
            if not g.current_user or (session.get("session_version") is not None and int(session.get("session_version")) != int(g.current_user.get("session_version") or 1)):
                g.current_user = None
                session.clear()

        # CSRF check on state-changing requests (exempt token-auth device push & external webhooks)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            exempt_prefixes = ("/api/v1/attendance/push", "/api/v1/webhooks/", "/api/v1/mcp", "/api/public/v1/website/")
            if not request.path.startswith(exempt_prefixes) and app.config.get("WTF_CSRF_ENABLED", True):
                expected = session.get("csrf_token")
                provided = (
                    request.headers.get("X-CSRF-Token")
                    or request.form.get("csrf_token")
                )
                if not expected or not provided or not secrets.compare_digest(expected, provided):
                    if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                        return jsonify({"error": "Invalid or missing CSRF token"}), 403
                    abort(403, description="Invalid or missing CSRF token")

        if g.current_user and g.current_user.get("force_pw_change"):
            allowed_pw_paths = ("/change-password", "/api/auth/change-password", "/logout", "/api/theme", "/healthz")
            if request.path not in allowed_pw_paths and not request.path.startswith("/static/"):
                if request.path.startswith("/api/") or "/api/" in request.path or request.is_json:
                    return jsonify({"error": "Password change required before continuing.", "force_pw_change": True}), 403
                return redirect(url_for("auth.change_password_page"))

    @app.after_request
    def apply_security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.path.startswith("/site"):
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
            frame_anc = "'self'"
        else:
            resp.headers.setdefault("X-Frame-Options", "DENY")
            frame_anc = "'none'"
        resp.headers.setdefault(
            "Content-Security-Policy",
            f"default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: https:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors {frame_anc}",
        )
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if getattr(g, "request_id", None):
            resp.headers["X-Request-ID"] = g.request_id
        if request.path.startswith("/static/") and resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    @app.context_processor
    def inject_globals():
        return {
            "app_name": app.config["APP_NAME"],
            "public_site_url": app.config["PUBLIC_SITE_URL"],
            "app_base_url": app.config["APP_BASE_URL"],
            "current_user": getattr(g, "current_user", None),
            "csrf_token": ensure_csrf_token,
        }

    def _wants_json() -> bool:
        return request.path.startswith("/api/") or "/api/" in request.path or request.is_json

    @app.route("/healthz")
    def healthz():
        try:
            row = query_one("SELECT 1 AS ok")
            ok = bool(row and row["ok"] == 1)
            return jsonify({"status": "ok" if ok else "degraded", "db": ok}), (200 if ok else 503)
        except Exception as exc:
            _req_logger.error(json.dumps({"event": "healthz_error", "request_id": getattr(g, "request_id", ""), "error": str(exc)}))
            return jsonify({"status": "error", "db": False}), 503

    @app.errorhandler(400)
    def err_400(e):
        msg = getattr(e, "description", "Bad request")
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 400
        return render_template("errors/500.html", status_code=400, heading="Bad Request", message=msg), 400

    @app.errorhandler(403)
    def err_403(e):
        if _wants_json():
            return jsonify({"error": getattr(e, "description", "Forbidden"), "request_id": getattr(g, "request_id", "")}), 403
        return render_template("errors/403.html", message=getattr(e, "description", "Access denied")), 403

    @app.errorhandler(404)
    def err_404(e):
        if _wants_json():
            return jsonify({"error": "Not found", "request_id": getattr(g, "request_id", "")}), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(405)
    def err_405(e):
        if _wants_json():
            return jsonify({"error": "Method not allowed", "request_id": getattr(g, "request_id", "")}), 405
        return render_template("errors/500.html", status_code=405, heading="Method Not Allowed", message="This HTTP method is not allowed on this route."), 405

    @app.errorhandler(413)
    def err_413(e):
        msg = "Request payload exceeds the 2MB limit."
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 413
        return render_template("errors/500.html", status_code=413, heading="Payload Too Large", message=msg), 413

    @app.errorhandler(500)
    def err_500(e):
        orig = getattr(e, "original_exception", e)
        _req_logger.error(json.dumps({
            "event": "unhandled_500",
            "request_id": getattr(g, "request_id", ""),
            "path": request.path,
            "method": request.method,
            "error": str(orig),
            "traceback": traceback.format_exc(limit=12),
        }))
        if _wants_json():
            return jsonify({"error": "Internal server error", "request_id": getattr(g, "request_id", "")}), 500
        return render_template("errors/500.html", status_code=500, heading="Internal Server Error", message="An unexpected error occurred."), 500

    def _rollback_conn() -> None:
        conn = getattr(g, "db_conn", None)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass

    @app.errorhandler(InvalidOperation)
    @app.errorhandler(pg_errors.InvalidTextRepresentation)
    @app.errorhandler(pg_errors.NumericValueOutOfRange)
    @app.errorhandler(pg_errors.CheckViolation)
    @app.errorhandler(pg_errors.ForeignKeyViolation)
    def err_bad_input_or_fk(e):
        _rollback_conn()
        msg = "Invalid numeric, date, identifier, or foreign-key reference."
        if _wants_json():
            return jsonify({"error": msg, "request_id": getattr(g, "request_id", "")}), 400
        return render_template("errors/500.html", status_code=400, heading="Bad Request", message=msg), 400

    @app.errorhandler(pg_errors.UniqueViolation)
    def err_unique_conflict(e):
        _rollback_conn()
        msg = "A conflicting record with that unique value already exists."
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
    from app.blueprints.portal import portal_bp
    from app.blueprints.bi import bi_bp
    from app.blueprints.enterprise import enterprise_bp
    from app.blueprints.integrations import integrations_bp
    from app.blueprints.website import website_bp
    from app.blueprints.settings_api import settings_bp
    from app.blueprints.settings_hub import settings_hub_bp
    from app.blueprints.calendar_mod import calendar_bp
    from app.mcp_server import mcp_bp

    app.register_blueprint(crm_bp)
    app.register_blueprint(clients_bp)
    app.register_blueprint(production_bp)
    app.register_blueprint(capacity_bp)
    app.register_blueprint(accounting_bp)
    app.register_blueprint(payroll_bp)
    app.register_blueprint(attendance_bp)
    app.register_blueprint(assets_bp)
    app.register_blueprint(portal_bp)
    app.register_blueprint(bi_bp)
    app.register_blueprint(enterprise_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(website_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(settings_hub_bp)
    app.register_blueprint(calendar_bp)
    app.register_blueprint(mcp_bp)

    return app
