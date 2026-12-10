"""Authentication, CSRF protection, login rate limiting, and shell API endpoints."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from functools import wraps

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, request, session, url_for, g
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.password_policy import validate_password
from app.rbac import editor_scope_employee_id, get_user_nav_items, require_login
from app.safe_input import client_ip_bucket
from app.utils import get_json_object, insecure_dev_allowed, utc_now

auth_bp = Blueprint("auth", __name__)
_logger = logging.getLogger("storyzenic.auth")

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
REAUTH_MAX_ATTEMPTS = 5
MFA_PENDING_MAX_AGE_SEC = 300
EMAIL_MAX_LEN = 254
TRUSTED_DEVICE_COOKIE = "sz_trusted"
TRUSTED_DEVICE_COOKIE_SECURE = "__Host-sz_trusted"
ENROL_CODE_TTL_HOURS = 24
STEP_UP_DEFAULT_MINUTES = 15
TRUSTED_DEVICE_MAX_AGE_SEC = 30 * 24 * 3600
RECOVERY_CODE_COUNT = 10
UNIFORM_LOGIN_ERROR = "Invalid email or password."
MFA_ALLOWED_PATHS = (
    "/mfa-enroll",
    "/logout",
    "/change-password",
    "/api/auth/change-password",
    "/api/theme",
    "/api/nav",
    "/healthz",
    "/sw.js",
)
_DUMMY_SCRYPT_HASH = generate_password_hash("storyzenic-constant-time-timing-guard", method="scrypt")


def _count_attempts(key: str) -> int:
    row = query_one(
        "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
        (key, IP_WINDOW_SEC),
    )
    return int(row["c"])


def _throttle_enabled() -> bool:
    return not current_app.config.get("DISABLE_IP_RATE_LIMIT")


def _is_mfa_rate_limited(user_id: int) -> bool:
    """Per-account MFA verification attempt throttle (always enforced, including tests)."""
    return _count_attempts(f"mfa|{user_id}") >= MFA_MAX_ATTEMPTS


def _is_reauth_limited(user_id: int) -> bool:
    """Throttle for endpoints that re-verify the password/TOTP of an already signed-in user (always enforced)."""
    return _count_attempts(f"reauth|{user_id}") >= REAUTH_MAX_ATTEMPTS


def _reserve_attempt(key: str, limit: int) -> tuple[bool, int | None]:
    """Atomically count and record one attempt for `key` (advisory-locked, so parallel requests cannot all see 0).

    Returns (blocked, reservation_id). Blocked requests are not recorded, so polling cannot keep a bucket full.
    """
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        cur.execute(
            "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > NOW() - make_interval(secs => %s)",
            (key, IP_WINDOW_SEC),
        )
        if int(cur.fetchone()["c"]) >= limit:
            return True, None
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s) RETURNING id", (key,))
        return False, int(cur.fetchone()["id"])


def _release_attempts(ids: list[int | None]) -> None:
    real = [i for i in ids if i]
    if real:
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM login_attempts WHERE id = ANY(%s)", (real,))


def clear_login_throttle(cur, user_id: int, email: str) -> int:
    """Owner action: drop every throttle bucket tied to an account (login, MFA, re-auth)."""
    email = (email or "").strip().lower()
    cur.execute(
        """
        DELETE FROM login_attempts
        WHERE ip IN (%s, %s, %s, %s, %s)
           OR (%s <> '' AND right(ip, length(%s) + 1) = '|' || %s)
        """,
        (f"acct|{email}", f"mfa|{user_id}", f"reauth|{user_id}", f"blk|acct|{email}", f"brief|{user_id}", email, email, email),
    )
    return cur.rowcount or 0


def _record_mfa_failure(user_id: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"mfa|{user_id}",))


def _record_reauth_failure(user_id: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (f"reauth|{user_id}",))


def _first_in_window(marker_key: str) -> bool:
    """True once per throttle window for `marker_key` (bounds audit/notification writes from blocked traffic)."""
    marker = f"blk|{marker_key}"
    if _count_attempts(marker):
        return False
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (marker,))
    return True


def _safe_next_url(raw: str | None, default: str) -> str:
    """Allow only same-site relative paths (blocks //evil.com, /\\evil.com, absolute URLs)."""
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return default
    if any(ord(c) < 32 for c in raw):
        return default
    return raw


def _email_is_acceptable(email: str) -> bool:
    return 0 < len(email) <= EMAIL_MAX_LEN and all(32 <= ord(c) < 127 or ord(c) > 159 for c in email)


def _trusted_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="sz-trusted-device")


def _trusted_cookie_name() -> str:
    return TRUSTED_DEVICE_COOKIE_SECURE if current_app.config.get("SESSION_COOKIE_SECURE") else TRUSTED_DEVICE_COOKIE


def _set_trusted_device(resp, user: dict):
    """Signed device cookie bound to the user's session_version, so password/MFA resets and deactivation revoke it."""
    resp.set_cookie(
        _trusted_cookie_name(),
        _trusted_serializer().dumps({"u": int(user["id"]), "sv": int(user.get("session_version") or 1)}),
        max_age=TRUSTED_DEVICE_MAX_AGE_SEC,
        httponly=True,
        samesite="Lax",
        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")),
        path="/",
    )
    return resp


def _is_trusted_device(user: dict) -> bool:
    raw = request.cookies.get(_trusted_cookie_name())
    if not raw:
        return False
    try:
        data = _trusted_serializer().loads(raw, max_age=TRUSTED_DEVICE_MAX_AGE_SEC)
    except BadSignature:
        return False
    return (
        isinstance(data, dict)
        and data.get("u") == int(user["id"])
        and data.get("sv") == int(user.get("session_version") or 1)
    )


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()


def start_authenticated_session(user: dict, totp_proven: bool = False) -> None:
    """Create a fresh server-side-tracked session (fixation-safe: cookie contents are rebuilt from scratch)."""
    session.clear()
    session["csrf_token"] = secrets.token_urlsafe(32)
    session.permanent = True
    sid = secrets.token_urlsafe(32)
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM auth_sessions WHERE created_at < NOW() - INTERVAL '2 days'")
        cur.execute(
            """
            INSERT INTO auth_sessions (sid_hash, user_id, ip_address, user_agent, step_up_at, totp_proven)
            VALUES (%s, %s, %s, %s, NOW(), %s)
            """,
            (
                _sid_hash(sid),
                user["id"],
                (request.remote_addr or "")[:64],
                (request.headers.get("User-Agent") or "")[:200],
                bool(totp_proven),
            ),
        )
    session["sid"] = sid
    session["user_id"] = user["id"]
    session["session_version"] = int(user.get("session_version") or 1)
    session["auth_at"] = int(time.time())


def mark_step_up(cur, totp_proven: bool) -> None:
    """Record a step-up proof on the server-side session. The cookie timestamp alone is not the proof."""
    sid = session.get("sid")
    user_id = session.get("user_id")
    if sid and user_id:
        cur.execute(
            """
            UPDATE auth_sessions
            SET step_up_at = NOW(), totp_proven = %s
            WHERE sid_hash = %s AND user_id = %s AND revoked_at IS NULL
            """,
            (bool(totp_proven), _sid_hash(str(sid)), user_id),
        )
    session["auth_at"] = int(time.time())


def session_user_valid(user: dict) -> bool:
    """Validate the signed cookie against the server-side registry (revocation, absolute and idle expiry)."""
    sid = session.get("sid")
    sv = session.get("session_version")
    if not sid or sv is None:
        return False
    try:
        if int(sv) != int(user.get("session_version") or 1):
            return False
    except (TypeError, ValueError):
        return False
    absolute = float(current_app.config.get("SESSION_ABSOLUTE_HOURS", 12)) * 3600
    idle = float(current_app.config.get("SESSION_IDLE_MINUTES", 60)) * 60
    row = query_one(
        """
        SELECT id FROM auth_sessions
        WHERE sid_hash = %s AND user_id = %s AND revoked_at IS NULL
          AND created_at > NOW() - make_interval(secs => %s)
          AND last_seen_at > NOW() - make_interval(secs => %s)
        """,
        (_sid_hash(sid), user["id"], absolute, idle),
    )
    if not row:
        return False
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE auth_sessions SET last_seen_at = NOW() WHERE id = %s AND last_seen_at < NOW() - INTERVAL '60 seconds'",
            (row["id"],),
        )
    return True


def revoke_user_sessions(cur, user_id: int, keep_current: bool = False) -> None:
    sid = session.get("sid") if keep_current else None
    if sid:
        cur.execute(
            "UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL AND sid_hash <> %s",
            (user_id, _sid_hash(sid)),
        )
    else:
        cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))
    # Every session_version bump (password change, MFA change or reset, role change, admin reset) also ends all
    # /api/v1 refresh tokens: the web session kept by keep_current is never an API token (ADR-051).
    cur.execute("UPDATE api_refresh_tokens SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))


def _required_mfa_designations() -> set[str]:
    raw = current_app.config.get("REQUIRE_MFA_DESIGNATIONS")
    if raw is None:
        raw = os.environ.get("REQUIRE_MFA_DESIGNATIONS")
    if raw is None:
        raw = "" if (current_app.config.get("TESTING") or insecure_dev_allowed()) else "owner,accounts,pm"
    if isinstance(raw, str):
        raw = raw.split(",")
    return {str(x).strip().lower() for x in raw if str(x).strip()}


def mfa_enrollment_required(user: dict) -> bool:
    from app.rbac import notification_role_codes

    if user.get("totp_enabled"):
        return False
    req = _required_mfa_designations()
    codes = set(notification_role_codes(user))
    if codes & req:
        return True
    if not (current_app.config.get("TESTING") or insecure_dev_allowed()):
        return bool(user.get("role_requires_mfa"))
    return False


def _recovery_hash_with(key: bytes, user_id: int, code: str) -> str:
    return hmac.new(key, f"mfa-recovery:{user_id}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def _recovery_pepper() -> bytes:
    """Dedicated pepper: MFA_RECOVERY_PEPPER when set, else an HKDF-style subkey of SECRET_KEY."""
    explicit = (os.getenv("MFA_RECOVERY_PEPPER") or current_app.config.get("MFA_RECOVERY_PEPPER") or "").strip()
    if explicit:
        return explicit.encode("utf-8")
    root = str(current_app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(root, b"storyzenic:mfa-recovery-pepper:v2", hashlib.sha256).digest()


def _recovery_hash(user_id: int, code: str) -> str:
    return _recovery_hash_with(_recovery_pepper(), user_id, code)


def _legacy_recovery_hash(user_id: int, code: str) -> str:
    """Hashes written before the dedicated pepper keyed the HMAC with SECRET_KEY directly."""
    return _recovery_hash_with(str(current_app.config["SECRET_KEY"]).encode("utf-8"), user_id, code)


def _enrol_code_hash(user_id: int, code: str) -> str:
    return _recovery_hash_with(_recovery_pepper(), user_id, f"enrol:{_normalize_recovery_code(code)}")


def issue_enrolment_code(cur, user_id: int) -> str:
    """One-time code an owner relays out-of-band after an MFA reset; enrolment needs it before a new TOTP is accepted."""
    raw = base64.b32encode(secrets.token_bytes(7)).decode("ascii")[:10]
    cur.execute(
        "UPDATE users SET mfa_enrol_code_hash = %s, mfa_enrol_code_expires_at = NOW() + make_interval(hours => %s) WHERE id = %s",
        (_enrol_code_hash(user_id, raw), ENROL_CODE_TTL_HOURS, user_id),
    )
    return f"{raw[:5]}-{raw[5:]}"


def _normalize_recovery_code(raw: str) -> str:
    return re.sub(r"[\s-]", "", raw or "").upper()


def generate_recovery_codes(cur, user_id: int) -> list[str]:
    """Replace the user's recovery codes; plaintext is returned once and only hashes are stored."""
    cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,))
    codes: list[str] = []
    while len(codes) < RECOVERY_CODE_COUNT:
        raw = base64.b32encode(secrets.token_bytes(7)).decode("ascii")[:10]
        if raw in {c.replace("-", "") for c in codes}:
            continue
        codes.append(f"{raw[:5]}-{raw[5:]}")
    for code in codes:
        cur.execute(
            "INSERT INTO mfa_recovery_codes (user_id, code_hash) VALUES (%s, %s)",
            (user_id, _recovery_hash(user_id, code.replace("-", ""))),
        )
    return codes


def _recovery_hashes(user_id: int, raw: str) -> list[str] | None:
    code = _normalize_recovery_code(raw)
    if not re.fullmatch(r"[A-Z2-7]{10}", code):
        return None
    return [_recovery_hash(user_id, code), _legacy_recovery_hash(user_id, code)]


def _consume_recovery_code_cur(cur, user_id: int, hashes: list[str]) -> bool:
    cur.execute(
        "UPDATE mfa_recovery_codes SET used_at = NOW() WHERE user_id = %s AND code_hash = ANY(%s) AND used_at IS NULL",
        (user_id, hashes),
    )
    return cur.rowcount == 1


def _consume_recovery_code(user_id: int, raw: str) -> bool:
    hashes = _recovery_hashes(user_id, raw)
    if not hashes:
        return False
    with db_cursor(commit=True) as cur:
        return _consume_recovery_code_cur(cur, user_id, hashes)


def _totp_secret(user_id: int, token: str | None) -> str:
    """Decrypt a stored TOTP secret; blobs carrying a user binding are rejected when moved to another account."""
    from app.crypto_vault import PURPOSE_TOTP, decrypt_credentials

    data = decrypt_credentials(token or "", purpose=PURPOSE_TOTP)
    bound = data.get("uid")
    if bound is not None and str(bound) != str(user_id):
        return ""
    return data.get("secret", "")


def _consume_totp_step(cur, user_id: int, step: int) -> bool:
    cur.execute(
        "UPDATE users SET totp_last_used_step = %s WHERE id = %s AND COALESCE(totp_last_used_step, 0) < %s",
        (step, user_id, step),
    )
    return cur.rowcount == 1


def _reauth_throttled_response(as_json: bool = True):
    if as_json:
        return jsonify({"error": "Too many failed verification attempts. Try again later."}), 429
    return render_template("change_password.html", error="Too many failed verification attempts. Try again later."), 429


def verify_reauth_password(user: dict, password: object) -> str:
    """Throttled password re-verification for sensitive actions: returns 'ok', 'limited' or 'invalid'."""
    if _is_reauth_limited(user["id"]):
        return "limited"
    if not isinstance(password, str) or not password:
        return "invalid"
    if not verify_password(user["password_hash"], password):
        _record_reauth_failure(user["id"])
        return "invalid"
    return "ok"


def _step_up_max_age_sec() -> float:
    return float(current_app.config.get("STEP_UP_MAX_AGE_MINUTES", STEP_UP_DEFAULT_MINUTES)) * 60


def recent_auth_ok() -> bool:
    """True when this server-side session proved password (and TOTP when enrolled) within the step-up window.

    The signed cookie carries a timestamp, but the proof that counts is auth_sessions.step_up_at plus totp_proven.
    A password-only write cannot refresh the window for an account that has an authenticator.
    """
    try:
        proved_at = int(session.get("auth_at") or 0)
    except (TypeError, ValueError):
        return False
    if time.time() - proved_at > _step_up_max_age_sec():
        return False
    user = getattr(g, "current_user", None) or {}
    sid = session.get("sid")
    if not sid or not user.get("id"):
        return False
    try:
        row = query_one(
            """
            SELECT totp_proven FROM auth_sessions
            WHERE sid_hash = %s AND user_id = %s AND revoked_at IS NULL
              AND step_up_at IS NOT NULL
              AND step_up_at > NOW() - make_interval(secs => %s)
            """,
            (_sid_hash(str(sid)), user["id"], _step_up_max_age_sec()),
        )
    except Exception:
        _logger.warning("step-up proof lookup failed", exc_info=True)
        return False
    if not row:
        return False
    if user.get("totp_enabled") and not row["totp_proven"]:
        return False
    return True


def step_up_required_response():
    user = getattr(g, "current_user", None) or {}
    body = {
        "error": "Recent re-authentication required for this action.",
        "reauth_required": True,
        "totp_required": bool(user.get("totp_enabled")),
    }
    return jsonify(body), 403


def require_recent_auth(fn):
    """Privileged operations need a password (+TOTP) proof from the last STEP_UP_MAX_AGE_MINUTES."""
    fn._sz_recent_auth = True  # type: ignore[attr-defined]

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if getattr(g, "current_user", None) and not recent_auth_ok():
            return step_up_required_response()
        return fn(*args, **kwargs)

    wrapper._sz_recent_auth = True  # type: ignore[attr-defined]
    return wrapper


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if getattr(g, "current_user", None):
        return redirect(url_for("core.dashboard"))

    error = None
    if request.method == "POST":
        ip = client_ip_bucket()
        throttle_on = _throttle_enabled()
        reservations: list[int | None] = []

        def _blocked():
            return render_template("login.html", error=UNIFORM_LOGIN_ERROR), 401

        if throttle_on:
            ip_blocked, ip_hit_id = _reserve_attempt(ip, IP_MAX_ATTEMPTS)
            if ip_blocked:
                if _first_in_window(f"ip|{ip}"):
                    log_audit("login_blocked_throttle", "ip", ip[:64], actor_email="")
                return _blocked()
            reservations.append(ip_hit_id)

        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        if not _email_is_acceptable(email):
            return _blocked()

        account_limited = False
        if throttle_on:
            pair_blocked, pair_id = _reserve_attempt(f"{ip}|{email}", PAIR_MAX_ATTEMPTS)
            if pair_blocked:
                if _first_in_window(f"pair|{ip}|{email}"):
                    log_audit("login_blocked_throttle", "user", email, actor_email=email)
                return _blocked()
            reservations.append(pair_id)
            account_limited, acct_id = _reserve_attempt(f"acct|{email}", ACCOUNT_MAX_ATTEMPTS)
            reservations.append(acct_id)

        user = query_one(
            """
            SELECT u.*, d.name AS designation_name,
                   r.code AS role_code, r.name AS role_name, r.is_superadmin,
                   r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at,
                   r.updated_at AS role_updated_at
            FROM users u
            JOIN designations d ON d.id = u.designation_id
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE LOWER(u.email) = %s
            """,
            (email,),
        )

        # Always run scrypt before the throttled 401. The account-bucket branch used to return first for
        # password-only accounts and only then verify MFA accounts, which timed who had an authenticator.
        candidate_hash = user["password_hash"] if user else _DUMMY_SCRYPT_HASH
        pw_ok = verify_password(candidate_hash, password)

        if account_limited:
            # Once the account bucket is full only a request that can still be second-factor checked is let through:
            # a known device (cookie bound to the current session_version) or an account with TOTP enabled. Everyone
            # else gets the uniform 401, so an attacker spraying passwords cannot lock owners out of MFA-protected
            # accounts or trusted devices. The password check above has already run, so this return is not faster.
            can_proceed = bool(
                user and user["status"] == "active" and (_is_trusted_device(user) or (user.get("totp_enabled") and user.get("totp_secret_encrypted")))
            )
            if not can_proceed:
                if _first_in_window(f"acct|{email}"):
                    log_audit("login_blocked_throttle", "user", user["id"] if user else email, actor_id=user["id"] if user else None, actor_email=email)
                    if user:
                        push_notification(
                            title="Sign-in attempts throttled",
                            body=f"Repeated failed sign-ins for {email}; the account is temporarily rate limited.",
                            link="/audit",
                            severity="warn",
                            role_code="owner",
                        )
                return _blocked()

        if not user or user["status"] != "active" or not pw_ok:
            if user:
                with db_cursor(commit=True) as cur:
                    cur.execute("UPDATE users SET failed_login_attempts = failed_login_attempts + 1 WHERE id = %s", (user["id"],))
                log_audit("login_failed", "user", user["id"], actor_email=email)
            elif _first_in_window(f"unk|{ip}"):
                log_audit("login_failed", "user", email, actor_email=email)
            return _blocked()

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE users
                SET failed_login_attempts = 0, locked_until = NULL, last_login_at = NOW()
                WHERE id = %s
                """,
                (user["id"],),
            )
        _release_attempts(reservations)
        next_dest = _safe_next_url(request.args.get("next"), "/")

        if user.get("totp_enabled") and user.get("totp_secret_encrypted"):
            session.clear()
            session["csrf_token"] = secrets.token_urlsafe(32)
            session.permanent = True
            session["mfa_pending_user_id"] = user["id"]
            session["mfa_pending_next"] = next_dest
            session["mfa_pending_at"] = int(time.time())
            session["mfa_pending_sv"] = int(user.get("session_version") or 1)
            return redirect(url_for("auth.mfa_verify_page"))

        start_authenticated_session(user)
        log_audit("login_success", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
        if user.get("force_pw_change"):
            resp = redirect(url_for("auth.change_password_page"))
        else:
            resp = redirect(next_dest)
        return _set_trusted_device(resp, user)

    return render_template("login.html", error=error)


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    if request.method == "GET" and not current_app.config.get("TESTING"):
        return jsonify({"error": "Method not allowed; submit POST /logout"}), 405
    user = getattr(g, "current_user", None)
    sid = session.get("sid")
    if user or sid:
        with db_cursor(commit=True) as cur:
            if sid:
                cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE sid_hash = %s AND revoked_at IS NULL", (_sid_hash(sid),))
            if user:
                log_audit("logout", "user", user["id"], actor_id=user["id"], actor_email=user["email"], cur=cur)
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
    from app.rbac import has_permission, is_superadmin_user, notification_role_codes

    user = g.current_user
    items = get_user_nav_items(user)
    role_codes = notification_role_codes(user)
    unread = query_one(
        """
        SELECT COUNT(*) AS c FROM notifications n
        WHERE n.is_read = FALSE
          AND (n.user_id = %s OR n.role_code = ANY(%s))
          AND NOT EXISTS (
              SELECT 1 FROM notification_reads nr
              WHERE nr.notification_id = n.id AND nr.user_id = %s
          )
        """,
        (user["id"], role_codes, user["id"]),
    )
    pending_appr = 0
    if is_superadmin_user(user) or has_permission(user, "inbox", "approve") or has_permission(user, "admin", "approve"):
        pa = query_one("SELECT COUNT(*) AS c FROM approvals WHERE status = 'pending'")
        pending_appr = int(pa["c"] or 0) if pa else 0
    sla_cnt = 0
    if has_permission(user, "production", "view"):
        scope = editor_scope_employee_id(user)
        if scope is None:
            sc = query_one("SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery'")
        else:
            sc = query_one(
                "SELECT COUNT(*) AS c FROM deliverables WHERE sla_status IN ('at_risk','overdue') AND stage <> 'final_delivery' AND assigned_editor_id = %s",
                (scope,),
            )
        sla_cnt = int(sc["c"] or 0) if sc else 0
    notif_cnt = int(unread["c"] or 0) if unread else 0
    role_label = user.get("role_name") or user["designation_name"]
    from app.quick_wins import quick_wins_enabled

    v3_shell: dict = {}
    if quick_wins_enabled():
        # ERP v3 Phase 0 (ADR-044): grouped sidebar and "+ New" menu built in code; absent while the flag is off.
        from app.nav_v3 import create_menu, grouped_nav

        v3_shell = {"nav_version": "v3", "groups": grouped_nav(user), "create_menu": create_menu(user)}
    return jsonify(
        {
            **v3_shell,
            "user": f"{user['full_name']} ({role_label})",
            "full_name": user["full_name"],
            "role_name": role_label,
            "role_code": user.get("role_code"),
            "is_superadmin": is_superadmin_user(user),
            "can_settings": is_superadmin_user(user) or has_permission(user, "settings", "view") or has_permission(user, "admin", "view"),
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
    from app.rbac import has_permission, is_superadmin_user, notification_role_codes

    user = g.current_user
    role_codes = notification_role_codes(user)
    rows = query_all(
        """
        SELECT n.id, n.title, n.body, n.link, n.severity,
               (n.is_read OR EXISTS (
                   SELECT 1 FROM notification_reads nr
                   WHERE nr.notification_id = n.id AND nr.user_id = %s
               )) AS is_read,
               n.created_at
        FROM notifications n
        WHERE n.user_id = %s OR n.role_code = ANY(%s)
        ORDER BY n.created_at DESC
        LIMIT 20
        """,
        (user["id"], user["id"], role_codes),
    )
    approvals = []
    if is_superadmin_user(user) or has_permission(user, "inbox", "approve") or has_permission(user, "admin", "approve"):
        approvals = query_all(
            "SELECT id, action_type, entity_type, reason, created_at FROM approvals WHERE status = 'pending' ORDER BY id DESC LIMIT 6"
        )
    sla_alerts = []
    if has_permission(user, "production", "view"):
        scope = editor_scope_employee_id(user)
        if scope is None:
            sla_alerts = query_all(
                "SELECT id, title, stage, sla_status, due_at FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' ORDER BY due_at ASC LIMIT 6"
            )
        else:
            sla_alerts = query_all(
                "SELECT id, title, stage, sla_status, due_at FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' AND assigned_editor_id = %s ORDER BY due_at ASC LIMIT 6",
                (scope,),
            )
    return jsonify({"notifications": rows, "pending_approvals": approvals, "sla_alerts": sla_alerts})


@auth_bp.route("/api/notifications/<int:nid>/read", methods=["POST"])
@require_login
def api_notifications_read(nid: int):
    from app.rbac import notification_role_codes

    user = g.current_user
    role_codes = notification_role_codes(user)
    notif = query_one(
        "SELECT id, user_id, role_code FROM notifications WHERE id = %s AND (user_id = %s OR role_code = ANY(%s))",
        (nid, user["id"], role_codes),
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


def _classify_password_second_factor(user: dict, code: str) -> tuple[str, int | None]:
    """Return how a password change may refresh step-up: skip, missing, invalid, totp, or recovery."""
    from app.mfa import verify_totp_step

    row = query_one(
        "SELECT totp_secret_encrypted, totp_enabled, totp_last_used_step FROM users WHERE id = %s",
        (user["id"],),
    )
    if not row or not row["totp_enabled"] or not row.get("totp_secret_encrypted"):
        return "skip", None
    supplied = (code or "").strip()
    if not supplied:
        return "missing", None
    clean = supplied.replace(" ", "")
    if clean.isdigit():
        sec = _totp_secret(user["id"], row.get("totp_secret_encrypted"))
        matched = verify_totp_step(sec, clean, last_used_step=int(row.get("totp_last_used_step") or 0))
        if matched is None:
            return "invalid", None
        return "totp", matched
    if _recovery_hashes(user["id"], supplied) is None:
        return "invalid", None
    return "recovery", None


def _commit_password_change(user: dict, new_hash: str, factor: str, matched_step: int | None, code: str) -> bool:
    """Store the new password. Refresh step-up only when the enrolled second factor was consumed, or none is enrolled."""
    refresh = factor in ("skip", "totp", "recovery")
    with db_cursor(commit=True) as cur:
        if factor == "totp":
            if matched_step is None or not _consume_totp_step(cur, user["id"], matched_step):
                _record_reauth_failure(user["id"])
                return False
        elif factor == "recovery":
            hashes = _recovery_hashes(user["id"], code)
            if not hashes or not _consume_recovery_code_cur(cur, user["id"], hashes):
                _record_reauth_failure(user["id"])
                return False
        cur.execute(
            "UPDATE users SET password_hash = %s, force_pw_change = FALSE, session_version = session_version + 1 WHERE id = %s RETURNING session_version",
            (new_hash, user["id"]),
        )
        sv = cur.fetchone()["session_version"]
        revoke_user_sessions(cur, user["id"], keep_current=True)
        log_audit("password_changed", "user", user["id"], cur=cur)
        if refresh:
            mark_step_up(cur, totp_proven=factor in ("totp", "recovery"))
    session["session_version"] = int(sv)
    return refresh


def _password_form_error(error: str, status: int, user: dict):
    return render_template("change_password.html", error=error, totp_enabled=bool(user.get("totp_enabled"))), status


@auth_bp.route("/api/auth/change-password", methods=["POST"])
@require_login
def api_change_password():
    data = get_json_object()
    cur_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    if not isinstance(cur_pw, str) or not isinstance(new_pw, str):
        return jsonify({"error": "Passwords must be strings."}), 400
    user = g.current_user
    policy_error = validate_password(new_pw, email=user.get("email") or "", full_name=user.get("full_name") or "")
    if policy_error:
        return jsonify({"error": policy_error}), 400
    if _is_reauth_limited(user["id"]):
        return _reauth_throttled_response()
    if not verify_password(user["password_hash"], cur_pw):
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Current password is incorrect."}), 401
    if new_pw == cur_pw:
        return jsonify({"error": "New password must differ from the current password."}), 400
    code = str(data.get("code") or "")
    factor, matched_step = _classify_password_second_factor(user, code)
    if factor == "invalid":
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Valid authenticator or recovery code required."}), 401
    refreshed = _commit_password_change(user, hash_password(new_pw), factor, matched_step, code)
    if factor in ("totp", "recovery") and not refreshed:
        return jsonify({"error": "Valid authenticator or recovery code required."}), 401
    return jsonify({"ok": True, "step_up": refreshed})


@auth_bp.route("/change-password", methods=["GET", "POST"])
@require_login
def change_password_page():
    user = g.current_user
    if request.method == "POST":
        cur_pw = request.form.get("current_password") or ""
        new_pw = request.form.get("new_password") or ""
        confirm_pw = request.form.get("confirm_password") or ""
        policy_error = validate_password(new_pw, email=user.get("email") or "", full_name=user.get("full_name") or "")
        if policy_error:
            return _password_form_error(policy_error, 400, user)
        if new_pw != confirm_pw:
            return _password_form_error("New passwords do not match.", 400, user)
        if _is_reauth_limited(user["id"]):
            return _reauth_throttled_response(as_json=False)
        if not verify_password(user["password_hash"], cur_pw):
            _record_reauth_failure(user["id"])
            return _password_form_error("Current password is incorrect.", 401, user)
        if new_pw == cur_pw:
            return _password_form_error("New password must differ from the current password.", 400, user)
        code = request.form.get("code") or ""
        factor, matched_step = _classify_password_second_factor(user, code)
        if factor == "invalid":
            _record_reauth_failure(user["id"])
            return _password_form_error("Valid authenticator or recovery code required.", 401, user)
        refreshed = _commit_password_change(user, hash_password(new_pw), factor, matched_step, code)
        if factor in ("totp", "recovery") and not refreshed:
            return _password_form_error("Valid authenticator or recovery code required.", 401, user)
        return redirect("/")
    return render_template("change_password.html", error=None, totp_enabled=bool(user.get("totp_enabled")))


def _clear_mfa_pending() -> None:
    for key in ("mfa_pending_user_id", "mfa_pending_next", "mfa_pending_at", "mfa_pending_sv", "mfa_attempts"):
        session.pop(key, None)


def _mfa_pending_is_fresh() -> bool:
    try:
        return int(time.time()) - int(session.get("mfa_pending_at") or 0) <= MFA_PENDING_MAX_AGE_SEC
    except (TypeError, ValueError):
        return False


@auth_bp.route("/mfa-verify", methods=["GET", "POST"])
def mfa_verify_page():
    pending_uid = session.get("mfa_pending_user_id")
    if not pending_uid:
        return redirect(url_for("auth.login"))
    if not _mfa_pending_is_fresh():
        session.clear()
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        from app.mfa import verify_totp_step

        if int(session.get("mfa_attempts") or 0) >= MFA_MAX_ATTEMPTS or _is_mfa_rate_limited(int(pending_uid)):
            _clear_mfa_pending()
            log_audit("mfa_verify_throttled", "user", pending_uid, actor_id=pending_uid)
            return render_template("mfa_verify.html", error="Too many invalid MFA attempts. Please sign in again later."), 429

        code = (request.form.get("code") or "").strip()[:64]
        user = query_one(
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
            (pending_uid,),
        )
        if not user or not user.get("totp_enabled") or int(user.get("session_version") or 1) != int(session.get("mfa_pending_sv") or 0):
            session.clear()
            return redirect(url_for("auth.login"))

        clean_code = code.replace(" ", "")
        used_recovery = False
        if clean_code.isdigit():
            sec = _totp_secret(user["id"], user.get("totp_secret_encrypted"))
            last_step = int(user.get("totp_last_used_step") or 0)
            matched_step = verify_totp_step(sec, clean_code, last_used_step=last_step)
            if matched_step is None:
                session["mfa_attempts"] = int(session.get("mfa_attempts") or 0) + 1
                _record_mfa_failure(user["id"])
                log_audit("mfa_verify_failed", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
                return render_template("mfa_verify.html", error="Invalid, expired, or already-used code."), 401
            with db_cursor(commit=True) as cur:
                if not _consume_totp_step(cur, user["id"], matched_step):
                    _record_mfa_failure(user["id"])
                    log_audit("mfa_verify_replay_blocked", "user", user["id"], actor_id=user["id"], actor_email=user["email"], cur=cur)
                    replay = True
                else:
                    replay = False
            if replay:
                return render_template("mfa_verify.html", error="This 6-digit code was already used. Wait for the next code."), 401
        else:
            if not _consume_recovery_code(user["id"], code):
                session["mfa_attempts"] = int(session.get("mfa_attempts") or 0) + 1
                _record_mfa_failure(user["id"])
                log_audit("mfa_verify_failed", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
                return render_template("mfa_verify.html", error="Invalid, expired, or already-used code."), 401
            used_recovery = True

        next_dest = session.get("mfa_pending_next") or "/"
        start_authenticated_session(user, totp_proven=True)
        log_audit(
            "login_success_mfa_recovery" if used_recovery else "login_success_mfa",
            "user",
            user["id"],
            actor_id=user["id"],
            actor_email=user["email"],
        )
        if user.get("force_pw_change"):
            resp = redirect(url_for("auth.change_password_page"))
        else:
            resp = redirect(_safe_next_url(next_dest, "/"))
        return _set_trusted_device(resp, user)
    return render_template("mfa_verify.html", error=None)


@auth_bp.route("/mfa-enroll", methods=["GET"])
@require_login
def mfa_enroll_page():
    return render_template("mfa_enroll.html", already_enabled=bool(g.current_user.get("totp_enabled")))


@auth_bp.route("/api/auth/mfa/setup", methods=["POST"])
@require_login
def api_mfa_setup():
    from app.crypto_vault import PURPOSE_TOTP, encrypt_credentials
    from app.mfa import generate_totp_secret, provisioning_uri, verify_totp_step

    user = g.current_user
    data = get_json_object()
    row = query_one(
        """
        SELECT totp_enabled, totp_secret_encrypted, totp_last_used_step, mfa_enrol_code_hash, mfa_enrol_code_expires_at
        FROM users WHERE id = %s
        """,
        (user["id"],),
    )
    rotating = bool(row and row.get("totp_enabled"))
    matched_step = None
    pw = data.get("current_password") or ""
    pw_state = verify_reauth_password(user, pw)
    if pw_state == "limited":
        return _reauth_throttled_response()
    if pw_state != "ok":
        msg = "Current password required to rotate active MFA." if rotating else "Current password required to enrol MFA."
        return jsonify({"error": msg}), 401
    if rotating:
        code = str(data.get("code") or "").strip()
        cur_sec = _totp_secret(user["id"], row.get("totp_secret_encrypted"))
        matched_step = verify_totp_step(cur_sec, code, last_used_step=int(row.get("totp_last_used_step") or 0))
        if matched_step is None:
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid current 6-digit authenticator code required to rotate active MFA."}), 401
    elif row and row.get("mfa_enrol_code_hash"):
        expires = row.get("mfa_enrol_code_expires_at")
        supplied = _normalize_recovery_code(str(data.get("enrolment_code") or ""))
        expected_hash = row["mfa_enrol_code_hash"]
        if expires is None or expires < utc_now():
            return jsonify({"error": "The enrolment code has expired; ask an owner to reset your MFA again.", "enrolment_code_required": True}), 403
        if not supplied or not secrets.compare_digest(_enrol_code_hash(user["id"], supplied), expected_hash):
            _record_reauth_failure(user["id"])
            return jsonify({"error": "A valid enrolment code from the owner is required after an MFA reset.", "enrolment_code_required": True}), 403

    secret = generate_totp_secret()
    enc = encrypt_credentials({"secret": secret, "uid": user["id"]}, purpose=PURPOSE_TOTP)
    with db_cursor(commit=True) as cur:
        if matched_step is not None and not _consume_totp_step(cur, user["id"], matched_step):
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid current 6-digit authenticator code required to rotate active MFA."}), 401
        # Never disable active MFA during setup; store in pending column until verified by /api/auth/mfa/enable
        cur.execute(
            "UPDATE users SET totp_pending_secret_encrypted = %s WHERE id = %s",
            (enc, user["id"]),
        )
        log_audit("mfa_setup_initiated", "user", user["id"], cur=cur)
    return jsonify({
        "ok": True,
        "secret": secret,
        "otpauth_uri": provisioning_uri(user["email"], secret),
    })


@auth_bp.route("/api/auth/mfa/enable", methods=["POST"])
@require_login
def api_mfa_enable():
    from app.mfa import verify_totp_step

    user = g.current_user
    data = get_json_object()
    code = str(data.get("code") or "").strip()
    row = query_one(
        "SELECT totp_pending_secret_encrypted, totp_secret_encrypted, totp_enabled FROM users WHERE id = %s",
        (user["id"],),
    )
    pending_enc = (row or {}).get("totp_pending_secret_encrypted") or ""
    if not pending_enc and row and not row.get("totp_enabled"):
        pending_enc = row.get("totp_secret_encrypted") or ""
    sec = _totp_secret(user["id"], pending_enc)
    if not sec:
        return jsonify({"error": "Run MFA setup first."}), 400
    if _is_reauth_limited(user["id"]):
        return _reauth_throttled_response()
    matched_step = verify_totp_step(sec, code)
    if matched_step is None:
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Invalid 6-digit authenticator code."}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE users
            SET totp_secret_encrypted = %s,
                totp_pending_secret_encrypted = '',
                totp_enabled = TRUE,
                totp_last_used_step = %s,
                mfa_enrol_code_hash = '',
                mfa_enrol_code_expires_at = NULL,
                session_version = session_version + 1
            WHERE id = %s
            RETURNING session_version
            """,
            (pending_enc, matched_step, user["id"]),
        )
        sv = cur.fetchone()["session_version"]
        revoke_user_sessions(cur, user["id"], keep_current=True)
        recovery_codes = generate_recovery_codes(cur, user["id"])
        log_audit("mfa_enabled", "user", user["id"], cur=cur)
        mark_step_up(cur, totp_proven=True)
        cur.execute(
            """
            INSERT INTO notifications (user_id, role_code, title, body, link, severity)
            VALUES (%s, NULL, 'Two-factor authentication enabled', 'An authenticator app was enrolled on your account. Contact an owner immediately if this was not you.', '/admin', 'warn'),
                   (NULL, 'owner', 'MFA enrolled', %s, '/audit', 'info')
            """,
            (user["id"], f"{user['email']} enrolled an authenticator app."),
        )
    session["session_version"] = int(sv)
    return jsonify({"ok": True, "totp_enabled": True, "recovery_codes": recovery_codes})


@auth_bp.route("/api/auth/mfa/recovery-codes", methods=["POST"])
@require_login
def api_mfa_regenerate_recovery_codes():
    from app.mfa import verify_totp_step

    user = g.current_user
    data = get_json_object()
    if _is_reauth_limited(user["id"]):
        return _reauth_throttled_response()
    pw = data.get("current_password") or ""
    code = str(data.get("code") or "").strip()
    row = query_one("SELECT totp_secret_encrypted, totp_enabled, totp_last_used_step FROM users WHERE id = %s", (user["id"],))
    if not row or not row["totp_enabled"]:
        return jsonify({"error": "Enable MFA before generating recovery codes."}), 400
    if not isinstance(pw, str) or not verify_password(user["password_hash"], pw):
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Current password is incorrect."}), 401
    sec = _totp_secret(user["id"], row.get("totp_secret_encrypted"))
    matched_step = verify_totp_step(sec, code, last_used_step=int(row.get("totp_last_used_step") or 0))
    if matched_step is None:
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
    with db_cursor(commit=True) as cur:
        if not _consume_totp_step(cur, user["id"], matched_step):
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
        codes = generate_recovery_codes(cur, user["id"])
        log_audit("mfa_recovery_codes_regenerated", "user", user["id"], cur=cur)
    return jsonify({"ok": True, "recovery_codes": codes})


@auth_bp.route("/api/auth/mfa/disable", methods=["POST"])
@require_login
def api_mfa_disable():
    from app.mfa import verify_totp_step

    user = g.current_user
    data = get_json_object()
    if _is_reauth_limited(user["id"]):
        return _reauth_throttled_response()
    pw = data.get("current_password") or ""
    code = str(data.get("code") or "").strip()
    if not isinstance(pw, str) or not verify_password(user["password_hash"], pw):
        _record_reauth_failure(user["id"])
        return jsonify({"error": "Current password is incorrect."}), 401
    row = query_one("SELECT totp_secret_encrypted, totp_enabled, totp_last_used_step FROM users WHERE id = %s", (user["id"],))
    matched_step = None
    if row and row["totp_enabled"]:
        sec = _totp_secret(user["id"], row.get("totp_secret_encrypted"))
        matched_step = verify_totp_step(sec, code, last_used_step=int(row.get("totp_last_used_step") or 0))
        if matched_step is None:
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
    with db_cursor(commit=True) as cur:
        if matched_step is not None and not _consume_totp_step(cur, user["id"], matched_step):
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
        cur.execute(
            """
            UPDATE users
            SET totp_enabled = FALSE, totp_secret_encrypted = '', totp_pending_secret_encrypted = '',
                mfa_enrol_code_hash = '', mfa_enrol_code_expires_at = NULL,
                session_version = session_version + 1
            WHERE id = %s
            RETURNING session_version
            """,
            (user["id"],),
        )
        sv = cur.fetchone()["session_version"]
        cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user["id"],))
        revoke_user_sessions(cur, user["id"], keep_current=True)
        log_audit("mfa_disabled", "user", user["id"], cur=cur)
    session["session_version"] = int(sv)
    return jsonify({"ok": True, "totp_enabled": False})


@auth_bp.route("/api/auth/reauth", methods=["POST"])
@require_login
def api_reauth():
    """Step-up: re-prove password (+ current TOTP when enrolled) to unlock privileged operations for a short window."""
    from app.mfa import verify_totp_step

    user = g.current_user
    data = get_json_object()
    state = verify_reauth_password(user, data.get("current_password") or "")
    if state == "limited":
        return _reauth_throttled_response()
    if state != "ok":
        return jsonify({"error": "Current password is incorrect."}), 401
    matched_step = None
    row = query_one("SELECT totp_secret_encrypted, totp_enabled, totp_last_used_step FROM users WHERE id = %s", (user["id"],))
    if row and row["totp_enabled"]:
        sec = _totp_secret(user["id"], row.get("totp_secret_encrypted"))
        matched_step = verify_totp_step(sec, str(data.get("code") or "").strip(), last_used_step=int(row.get("totp_last_used_step") or 0))
        if matched_step is None:
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
    with db_cursor(commit=True) as cur:
        if matched_step is not None and not _consume_totp_step(cur, user["id"], matched_step):
            _record_reauth_failure(user["id"])
            return jsonify({"error": "Valid 6-digit authenticator code required."}), 401
        log_audit("reauth_success", "user", user["id"], cur=cur)
        mark_step_up(cur, totp_proven=bool(row and row["totp_enabled"]))
    return jsonify({"ok": True, "valid_for_minutes": _step_up_max_age_sec() / 60})
