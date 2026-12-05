"""Authentication, CSRF protection, login rate limiting, and shell API endpoints."""
from __future__ import annotations

import secrets
import time
from datetime import timedelta

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, request, session, url_for, g
from werkzeug.security import check_password_hash, generate_password_hash

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import get_user_nav_items, require_login
from app.utils import utc_now

auth_bp = Blueprint("auth", __name__)

def hash_password(password: str) -> str:
    return generate_password_hash(password, method="scrypt")


def verify_password(password_hash: str, password: str) -> bool:
    return check_password_hash(password_hash, password)


def ensure_csrf_token() -> str:
    tok = session.get("csrf_token")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["csrf_token"] = tok
    return tok


IP_WINDOW_SEC = 300
IP_MAX_ATTEMPTS = 15
PAIR_MAX_ATTEMPTS = 5
ACCOUNT_MAX_ATTEMPTS = 15
MFA_MAX_ATTEMPTS = 5
UNIFORM_LOGIN_ERROR = "Invalid email or password."
_DUMMY_SCRYPT_HASH = generate_password_hash("storyzenic-constant-time-timing-guard", method="scrypt")


def _is_ip_rate_limited(ip: str) -> bool:
    """PostgreSQL-backed sliding window shared by every gunicorn worker/replica (failed attempts only)."""
    if current_app.config.get("DISABLE_IP_RATE_LIMIT"):
        return False
    row = query_one(
        "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
        (ip, IP_WINDOW_SEC),
    )
    return int(row["c"]) >= IP_MAX_ATTEMPTS


def _is_pair_rate_limited(ip: str, email: str) -> bool:
    """Per-(IP, email) brute-force throttle (failed attempts only)."""
    if current_app.config.get("DISABLE_IP_RATE_LIMIT") or not email:
        return False
    row = query_one(
        "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
        (f"{ip}|{email}", IP_WINDOW_SEC),
    )
    return int(row["c"]) >= PAIR_MAX_ATTEMPTS


def _is_account_rate_limited(email: str) -> bool:
    """Per-account distributed brute-force throttle across IPs (failed attempts only)."""
    if current_app.config.get("DISABLE_IP_RATE_LIMIT") or not email:
        return False
    row = query_one(
        "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
        (f"acct|{email}", IP_WINDOW_SEC),
    )
    return int(row["c"]) >= ACCOUNT_MAX_ATTEMPTS


def _is_mfa_rate_limited(user_id: int) -> bool:
    """Per-account MFA verification attempt throttle (always enforced, including tests)."""
    row = query_one(
        "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
        (f"mfa|{user_id}", IP_WINDOW_SEC),
    )
    return int(row["c"]) >= MFA_MAX_ATTEMPTS


def _record_failed_login(ip: str, email: str = "") -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (ip,))
        if email:
            cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"{ip}|{email}",))
            cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"acct|{email}",))


def _record_mfa_failure(user_id: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"mfa|{user_id}",))


def _safe_next_url(raw: str | None, default: str) -> str:
    """Allow only same-site relative paths (blocks //evil.com, /\\evil.com, absolute URLs)."""
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return default
    if any(ord(c) < 32 for c in raw):
        return default
    return raw


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if getattr(g, "current_user", None):
        return redirect(url_for("core.dashboard"))

    error = None
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _is_ip_rate_limited(ip):
            return render_template("login.html", error=UNIFORM_LOGIN_ERROR), 401

        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        user = query_one(
            """
            SELECT u.*, d.code AS designation_code, d.name AS designation_name
            FROM users u
            JOIN designations d ON d.id = u.designation_id
            WHERE LOWER(u.email) = %s
            """,
            (email,),
        )

        # Always run scrypt check regardless of account existence/throttle so timing stays constant
        candidate_hash = user["password_hash"] if user else _DUMMY_SCRYPT_HASH
        pw_ok = verify_password(candidate_hash, password)

        if _is_pair_rate_limited(ip, email) or _is_account_rate_limited(email):
            log_audit("login_blocked_throttle", "user", user["id"] if user else email, actor_id=user["id"] if user else None, actor_email=email)
            return render_template("login.html", error=UNIFORM_LOGIN_ERROR), 401

        if not user or user["status"] != "active" or not pw_ok:
            _record_failed_login(ip, email)
            if user:
                fails = (user["failed_login_attempts"] or 0) + 1
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "UPDATE users SET failed_login_attempts = %s WHERE id = %s",
                        (fails, user["id"]),
                    )
            log_audit("login_failed", "user", user["id"] if user else email, actor_email=email)
            return render_template("login.html", error=UNIFORM_LOGIN_ERROR), 401

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE users
                SET failed_login_attempts = 0, locked_until = NULL, last_login_at = NOW()
                WHERE id = %s
                """,
                (user["id"],),
            )
        session.clear()
        session["csrf_token"] = secrets.token_urlsafe(32)
        session.permanent = True
        default_url = "/portal" if user["designation_code"] == "client" else "/"
        next_dest = _safe_next_url(request.args.get("next"), default_url)

        if user.get("totp_enabled") and user.get("totp_secret_encrypted"):
            session["mfa_pending_user_id"] = user["id"]
            session["mfa_pending_next"] = next_dest
            return redirect(url_for("auth.mfa_verify_page"))

        session["user_id"] = user["id"]
        session["session_version"] = int(user.get("session_version") or 1)

        log_audit("login_success", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
        if user.get("force_pw_change"):
            return redirect(url_for("auth.change_password_page"))
        return redirect(next_dest)

    return render_template("login.html", error=error)


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    if request.method == "GET" and not current_app.config.get("TESTING"):
        return jsonify({"error": "Method not allowed; submit POST /logout"}), 405
    user = getattr(g, "current_user", None)
    if user:
        log_audit("logout", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
    session.clear()
    return redirect(url_for("auth.login"))


@auth_bp.route("/api/theme", methods=["POST"])
def toggle_theme():
    current = request.cookies.get("theme", "dark")
    nxt = "light" if current == "dark" else "dark"
    resp = make_response(jsonify({"theme": nxt}))
    resp.set_cookie("theme", nxt, max_age=31536000, httponly=False, samesite="Lax")
    return resp


@auth_bp.route("/api/nav", methods=["GET"])
@require_login
def api_nav():
    user = g.current_user
    items = get_user_nav_items(user)
    unread = query_one(
        """
        SELECT COUNT(*) AS c FROM notifications n
        WHERE n.is_read = FALSE
          AND (n.user_id = %s OR n.role_code = %s)
          AND NOT EXISTS (
              SELECT 1 FROM notification_reads nr
              WHERE nr.notification_id = n.id AND nr.user_id = %s
          )
        """,
        (user["id"], user["designation_code"], user["id"]),
    )
    pending_appr = 0
    if user["designation_code"] in ("owner", "accounts", "pm"):
        pa = query_one("SELECT COUNT(*) AS c FROM approvals WHERE status = 'pending'")
        pending_appr = int(pa["c"] or 0) if pa else 0
    sla_cnt = 0
    if user["designation_code"] in ("owner", "pm", "editor"):
        sc = query_one("SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery'")
        sla_cnt = int(sc["c"] or 0) if sc else 0
    notif_cnt = int(unread["c"] or 0) if unread else 0
    return jsonify(
        {
            "user": f"{user['full_name']} ({user['designation_name']})",
            "full_name": user["full_name"],
            "role_name": user["designation_name"],
            "designation": user["designation_code"],
            "can_settings": user["designation_code"] in ("owner", "accounts", "pm"),
            "unread_notifications": notif_cnt + pending_appr + sla_cnt,
            "items": [
                {
                    "key": it["module_key"],
                    "title": it["module_title"],
                    "group": it["module_group"],
                    "link": it["route_path"],
                    "icon": it["icon_key"],
                }
                for it in items
            ],
        }
    )


@auth_bp.route("/api/notifications", methods=["GET"])
@require_login
def api_notifications():
    user = g.current_user
    rows = query_all(
        """
        SELECT n.id, n.title, n.body, n.link, n.severity,
               (n.is_read OR EXISTS (
                   SELECT 1 FROM notification_reads nr
                   WHERE nr.notification_id = n.id AND nr.user_id = %s
               )) AS is_read,
               n.created_at
        FROM notifications n
        WHERE n.user_id = %s OR n.role_code = %s
        ORDER BY n.created_at DESC
        LIMIT 20
        """,
        (user["id"], user["id"], user["designation_code"]),
    )
    approvals = []
    if user["designation_code"] in ("owner", "accounts", "pm"):
        approvals = query_all(
            "SELECT id, action_type, entity_type, reason, created_at FROM approvals WHERE status = 'pending' ORDER BY id DESC LIMIT 6"
        )
    sla_alerts = []
    if user["designation_code"] in ("owner", "pm", "editor"):
        sla_alerts = query_all(
            "SELECT id, title, stage, sla_status, due_at FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' ORDER BY due_at ASC LIMIT 6"
        )
    return jsonify({"notifications": rows, "pending_approvals": approvals, "sla_alerts": sla_alerts})


@auth_bp.route("/api/notifications/<int:nid>/read", methods=["POST"])
@require_login
def api_notifications_read(nid: int):
    user = g.current_user
    notif = query_one(
        "SELECT id, user_id, role_code FROM notifications WHERE id = %s AND (user_id = %s OR role_code = %s)",
        (nid, user["id"], user["designation_code"]),
    )
    if not notif:
        return jsonify({"error": "Notification not found"}), 404
    with db_cursor(commit=True) as cur:
        if notif["user_id"] == user["id"]:
            cur.execute("UPDATE notifications SET is_read = TRUE WHERE id = %s", (nid,))
        else:
            cur.execute(
                "INSERT INTO notification_reads (notification_id, user_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (nid, user["id"]),
            )
    return jsonify({"ok": True})


@auth_bp.route("/api/auth/change-password", methods=["POST"])
@require_login
def api_change_password():
    data = request.get_json(silent=True) or {}
    cur_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    if len(new_pw) < 10:
        return jsonify({"error": "New password must be at least 10 characters."}), 400
    user = g.current_user
    if not verify_password(user["password_hash"], cur_pw):
        return jsonify({"error": "Current password is incorrect."}), 401
    new_hash = hash_password(new_pw)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s, force_pw_change = FALSE, session_version = session_version + 1 WHERE id = %s RETURNING session_version",
            (new_hash, user["id"]),
        )
        sv = cur.fetchone()["session_version"]
    session["session_version"] = int(sv)
    log_audit("password_changed", "user", user["id"])
    return jsonify({"ok": True})


@auth_bp.route("/change-password", methods=["GET", "POST"])
@require_login
def change_password_page():
    user = g.current_user
    if request.method == "POST":
        cur_pw = request.form.get("current_password") or ""
        new_pw = request.form.get("new_password") or ""
        confirm_pw = request.form.get("confirm_password") or ""
        if len(new_pw) < 10:
            return render_template("change_password.html", error="New password must be at least 10 characters."), 400
        if new_pw != confirm_pw:
            return render_template("change_password.html", error="New passwords do not match."), 400
        if not verify_password(user["password_hash"], cur_pw):
            return render_template("change_password.html", error="Current password is incorrect."), 401
        new_hash = hash_password(new_pw)
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE users SET password_hash = %s, force_pw_change = FALSE, session_version = session_version + 1 WHERE id = %s RETURNING session_version",
                (new_hash, user["id"]),
            )
            sv = cur.fetchone()["session_version"]
        session["session_version"] = int(sv)
        log_audit("password_changed", "user", user["id"])
        dest = "/portal" if user.get("designation_code") == "client" else "/"
        return redirect(dest)
    return render_template("change_password.html", error=None)


@auth_bp.route("/mfa-verify", methods=["GET", "POST"])
def mfa_verify_page():
    pending_uid = session.get("mfa_pending_user_id")
    if not pending_uid:
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        from app.crypto_vault import decrypt_credentials
        from app.mfa import verify_totp_step

        if int(session.get("mfa_attempts") or 0) >= MFA_MAX_ATTEMPTS or _is_mfa_rate_limited(int(pending_uid)):
            session.pop("mfa_pending_user_id", None)
            session.pop("mfa_pending_next", None)
            session.pop("mfa_attempts", None)
            log_audit("mfa_verify_throttled", "user", pending_uid, actor_id=pending_uid)
            return render_template("mfa_verify.html", error="Too many invalid MFA attempts. Please sign in again later."), 429

        code = (request.form.get("code") or "").strip()
        user = query_one(
            """
            SELECT u.*, d.code AS designation_code
            FROM users u
            JOIN designations d ON d.id = u.designation_id
            WHERE u.id = %s AND u.status = 'active'
            """,
            (pending_uid,),
        )
        if not user or not user.get("totp_enabled"):
            session.clear()
            return redirect(url_for("auth.login"))
        sec = decrypt_credentials(user.get("totp_secret_encrypted") or "").get("secret", "")
        last_step = int(user.get("totp_last_used_step") or 0)
        matched_step = verify_totp_step(sec, code, last_used_step=last_step)
        if matched_step is None:
            session["mfa_attempts"] = int(session.get("mfa_attempts") or 0) + 1
            _record_mfa_failure(user["id"])
            log_audit("mfa_verify_failed", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
            return render_template("mfa_verify.html", error="Invalid, expired, or already-used 6-digit code."), 401

        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE users SET totp_last_used_step = %s WHERE id = %s AND COALESCE(totp_last_used_step, 0) < %s",
                (matched_step, user["id"], matched_step),
            )
            if cur.rowcount != 1:
                _record_mfa_failure(user["id"])
                log_audit("mfa_verify_replay_blocked", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
                return render_template("mfa_verify.html", error="This 6-digit code was already used. Wait for the next code."), 401

        next_dest = session.pop("mfa_pending_next", "/")
        session.pop("mfa_pending_user_id", None)
        session.pop("mfa_attempts", None)
        session["user_id"] = user["id"]
        session["session_version"] = int(user.get("session_version") or 1)
        session["csrf_token"] = secrets.token_urlsafe(32)
        log_audit("login_success_mfa", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
        if user.get("force_pw_change"):
            return redirect(url_for("auth.change_password_page"))
        return redirect(_safe_next_url(next_dest, "/"))
    return render_template("mfa_verify.html", error=None)


@auth_bp.route("/api/auth/mfa/setup", methods=["POST"])
@require_login
def api_mfa_setup():
    from app.crypto_vault import decrypt_credentials, encrypt_credentials
    from app.mfa import generate_totp_secret, provisioning_uri, verify_totp_step

    user = g.current_user
    data = request.get_json(silent=True) or {}
    row = query_one(
        "SELECT totp_enabled, totp_secret_encrypted, totp_last_used_step FROM users WHERE id = %s",
        (user["id"],),
    )
    if row and row.get("totp_enabled"):
        pw = data.get("current_password") or ""
        code = (data.get("code") or "").strip()
        if not verify_password(user["password_hash"], pw):
            return jsonify({"error": "Current password required to rotate active MFA."}), 401
        cur_sec = decrypt_credentials(row.get("totp_secret_encrypted") or "").get("secret", "")
        if verify_totp_step(cur_sec, code, last_used_step=int(row.get("totp_last_used_step") or 0)) is None:
            return jsonify({"error": "Valid current 6-digit authenticator code required to rotate active MFA."}), 401

    secret = generate_totp_secret()
    enc = encrypt_credentials({"secret": secret})
    with db_cursor(commit=True) as cur:
        # Never disable active MFA during setup; store in pending column until verified by /api/auth/mfa/enable
        cur.execute(
            "UPDATE users SET totp_pending_secret_encrypted = %s WHERE id = %s",
            (enc, user["id"]),
        )
    log_audit("mfa_setup_initiated", "user", user["id"])
    return jsonify({
        "ok": True,
        "secret": secret,
        "otpauth_uri": provisioning_uri(user["email"], secret),
    })


@auth_bp.route("/api/auth/mfa/enable", methods=["POST"])
@require_login
def api_mfa_enable():
    from app.crypto_vault import decrypt_credentials
    from app.mfa import verify_totp_step

    user = g.current_user
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    row = query_one(
        "SELECT totp_pending_secret_encrypted, totp_secret_encrypted, totp_enabled FROM users WHERE id = %s",
        (user["id"],),
    )
    pending_enc = (row or {}).get("totp_pending_secret_encrypted") or ""
    if not pending_enc and row and not row.get("totp_enabled"):
        pending_enc = row.get("totp_secret_encrypted") or ""
    sec = decrypt_credentials(pending_enc).get("secret", "") if pending_enc else ""
    if not sec:
        return jsonify({"error": "Run MFA setup first."}), 400
    matched_step = verify_totp_step(sec, code)
    if matched_step is None:
        return jsonify({"error": "Invalid 6-digit authenticator code."}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE users
            SET totp_secret_encrypted = %s,
                totp_pending_secret_encrypted = '',
                totp_enabled = TRUE,
                totp_last_used_step = %s
            WHERE id = %s
            """,
            (pending_enc, matched_step, user["id"]),
        )
    log_audit("mfa_enabled", "user", user["id"])
    return jsonify({"ok": True, "totp_enabled": True})


@auth_bp.route("/api/auth/mfa/disable", methods=["POST"])
@require_login
def api_mfa_disable():
    from app.crypto_vault import decrypt_credentials
    from app.mfa import verify_totp_step

    user = g.current_user
    data = request.get_json(silent=True) or {}
    pw = data.get("current_password") or ""
    code = (data.get("code") or "").strip()
    if not verify_password(user["password_hash"], pw):
        return jsonify({"error": "Current password is incorrect."}), 401
    row = query_one("SELECT totp_secret_encrypted, totp_enabled, totp_last_used_step FROM users WHERE id = %s", (user["id"],))
    if row and row["totp_enabled"]:
        sec = decrypt_credentials(row.get("totp_secret_encrypted") or "").get("secret", "")
        if verify_totp_step(sec, code, last_used_step=int(row.get("totp_last_used_step") or 0)) is None:
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE users SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '' WHERE id = %s",
            (user["id"],),
        )
    log_audit("mfa_disabled", "user", user["id"])
    return jsonify({"ok": True, "totp_enabled": False})
