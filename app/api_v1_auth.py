"""Phase 6 /api/v1 token auth, device registration, idempotency, cursor pagination, and shared error helpers."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable

from flask import current_app, g, jsonify, request
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.auth import (
    ACCOUNT_MAX_ATTEMPTS,
    IP_MAX_ATTEMPTS,
    MFA_MAX_ATTEMPTS,
    PAIR_MAX_ATTEMPTS,
    _DUMMY_SCRYPT_HASH,
    _consume_recovery_code_cur,
    _consume_totp_step,
    _first_in_window,
    _is_mfa_rate_limited,
    _recovery_hashes,
    _release_attempts,
    _reserve_attempt,
    _throttle_enabled,
    _totp_secret,
    verify_password,
)
from app.crypto_vault import encrypt_sensitive_field
from app.db import db_cursor, query_one
from app.edit_framework import jsonable, parse_version, versions_match
from app.mfa import verify_totp_step
from app.permissions import decide
from app.safe_input import ValidationError, bounded_int, clean_text, client_ip_bucket
from app.utils import utc_now

DEFAULT_ACCESS_TTL_SECONDS = 900
DEFAULT_REFRESH_TTL_DAYS = 30
MAX_CURSOR_LIMIT = 100
DEFAULT_CURSOR_LIMIT = 50
VALID_PLATFORMS = frozenset({"android", "ios", "web"})


def api_v1_error(
    status: int,
    code: str,
    message: str,
    fields: dict[str, Any] | None = None,
    **extra: Any,
):
    """Return the shared /api/v1 error envelope."""
    payload: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "fields": fields or {},
        },
        "request_id": getattr(g, "request_id", ""),
    }
    if extra:
        payload.update(extra)
    return jsonify(payload), status


def _access_ttl_seconds() -> int:
    raw = os.environ.get("API_V1_ACCESS_TTL_SECONDS", str(DEFAULT_ACCESS_TTL_SECONDS)).strip()
    try:
        val = int(raw or DEFAULT_ACCESS_TTL_SECONDS)
    except ValueError:
        return DEFAULT_ACCESS_TTL_SECONDS
    return max(60, min(86400, val))


def _refresh_ttl_days() -> int:
    raw = os.environ.get("API_V1_REFRESH_TTL_DAYS", str(DEFAULT_REFRESH_TTL_DAYS)).strip()
    try:
        val = int(raw or DEFAULT_REFRESH_TTL_DAYS)
    except ValueError:
        return DEFAULT_REFRESH_TTL_DAYS
    return max(1, min(365, val))


def _signing_key() -> bytes:
    secret = str(current_app.config.get("SECRET_KEY") or os.environ.get("SECRET_KEY") or "").encode("utf-8")
    return hmac.new(secret, b"storyzenic:api_v1_access_token_v1", hashlib.sha256).digest()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def sign_access_token(
    user_id: int,
    session_version: int,
    *,
    device_id: str = "",
    mfa_verified: bool = False,
    ttl_seconds: int | None = None,
    auth_ts: int | None = None,
) -> tuple[str, int]:
    """Sign an access token. `auth` is the time of the password (+MFA) login that started the token family:
    a refresh renews `iat` but never `auth`, so step-up recency cannot be refreshed (ADR-051)."""
    now_ts = int(time.time())
    ttl = ttl_seconds if ttl_seconds is not None else _access_ttl_seconds()
    claims = {
        "v": 1,
        "uid": int(user_id),
        "sv": int(session_version),
        "did": device_id,
        "mfa": bool(mfa_verified),
        "auth": int(auth_ts if auth_ts is not None else now_ts),
        "iat": now_ts,
        "exp": now_ts + ttl,
        "jti": secrets.token_hex(12),
    }
    payload_b64 = _b64url_encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig_b64 = _b64url_encode(hmac.new(_signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest())
    return f"szv1.{payload_b64}.{sig_b64}", ttl


def _load_active_api_user(user_id: int) -> dict[str, Any] | None:
    return query_one(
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
        (user_id,),
    )


def verify_api_v1_access_token(raw_token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """Verify a signed szv1 Bearer access token against current DB state."""
    tok = (raw_token or "").strip()
    parts = tok.split(".")
    if len(parts) != 3 or parts[0] != "szv1":
        return None, None, "invalid_token_format"
    _, payload_b64, sig_b64 = parts
    try:
        expected_sig = _b64url_encode(hmac.new(_signing_key(), payload_b64.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(expected_sig.encode("ascii"), sig_b64.encode("ascii")):
            return None, None, "invalid_signature"
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "malformed_token"

    if not isinstance(claims, dict) or claims.get("v") != 1:
        return None, None, "invalid_claims"
    now_ts = int(time.time())
    try:
        exp = int(claims.get("exp") or 0)
        uid = int(claims.get("uid") or 0)
        sv = int(claims.get("sv") or 0)
    except (TypeError, ValueError):
        return None, None, "invalid_claims"
    if exp <= now_ts:
        return None, None, "token_expired"
    if uid <= 0:
        return None, None, "invalid_subject"

    user = _load_active_api_user(uid)
    if not user:
        return None, None, "user_inactive"
    if user.get("force_pw_change"):
        return None, None, "password_change_required"
    if user.get("role_archived_at") is not None:
        return None, None, "role_archived"
    if int(user.get("session_version") or 1) != sv:
        return None, None, "session_revoked"

    device_id = str(claims.get("did") or "").strip()
    if device_id:
        dev = query_one(
            "SELECT id, revoked_at FROM api_devices WHERE user_id = %s AND device_id = %s",
            (uid, device_id),
        )
        if not dev or dev.get("revoked_at") is not None:
            return None, None, "device_revoked"

    return user, claims, ""


def bearer_step_up_ok(user: dict[str, Any], max_age_minutes: float) -> bool:
    """Check step-up recency and MFA proof for a Bearer-authenticated request.

    Recency is measured from the original login (`auth` claim), never from a refreshed `iat`, so a refresh token
    alone cannot satisfy step-up; the caller must sign in again with password (+ TOTP) (ADR-051).
    """
    claims = getattr(g, "api_v1_token_claims", None)
    if not isinstance(claims, dict):
        return False
    try:
        auth_ts = int(claims.get("auth") or 0)
    except (TypeError, ValueError):
        return False
    if auth_ts <= 0 or (int(time.time()) - auth_ts) > int(max_age_minutes * 60):
        return False
    if user.get("totp_enabled") and not claims.get("mfa"):
        return False
    return True


def require_api_v1_login(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any):
        user = getattr(g, "current_user", None)
        if not user:
            return api_v1_error(401, "unauthorized", "Authentication required.")
        return fn(*args, **kwargs)

    return wrapper


def require_api_v1_module(module: str, action: str = "view") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any):
            user = getattr(g, "current_user", None)
            if not user:
                return api_v1_error(401, "unauthorized", "Authentication required.")
            if not decide(user, module, action).allowed:
                return api_v1_error(403, "forbidden", f"Forbidden: missing {module}.{action} permission.")
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def parse_basic_auth() -> tuple[str, str]:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return "", ""
    raw_b64 = auth[6:].strip()
    if not raw_b64:
        return "", ""
    try:
        decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return "", ""
    if ":" not in decoded:
        return "", ""
    email, password = decoded.split(":", 1)
    return email.strip().lower(), password


def issue_api_v1_tokens(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Authenticate email/password (+ optional TOTP/recovery code) and issue Bearer + refresh tokens."""
    basic_email, basic_pw = parse_basic_auth()
    email = str(data.get("email") or basic_email or "").strip().lower()
    password = str(data.get("password") if "password" in data else (basic_pw or ""))
    totp_code = str(data.get("totp_code") or "").strip()
    recovery_code = str(data.get("recovery_code") or "").strip()
    device_id = clean_text(data.get("device_id") or "", 128, keep_newlines=False)
    platform = str(data.get("platform") or "android").strip().lower()
    device_name = clean_text(data.get("device_name") or "", 160, keep_newlines=False)
    push_token = clean_text(data.get("push_token") or "", 4096, keep_newlines=False)

    if not email or not password or "@" not in email or len(email) > 254:
        return {
            "error": {"code": "invalid_credentials", "message": "Invalid email or password.", "fields": {}},
        }, 401

    if device_id and platform not in VALID_PLATFORMS:
        return {
            "error": {
                "code": "validation_error",
                "message": "platform must be android, ios, or web",
                "fields": {"platform": "must be android, ios, or web"},
            },
        }, 400

    ip = client_ip_bucket()
    throttle_on = _throttle_enabled()
    reservations: list[int | None] = []
    if throttle_on:
        ip_blocked, ip_hit_id = _reserve_attempt(ip, IP_MAX_ATTEMPTS)
        if ip_blocked:
            if _first_in_window(f"ip|{ip}"):
                log_audit("api_v1_login_throttled", "ip", ip[:64], actor_email="")
            return {"error": {"code": "rate_limited", "message": "Too many authentication attempts.", "fields": {}}}, 429
        reservations.append(ip_hit_id)

        pair_blocked, pair_id = _reserve_attempt(f"{ip}|{email}", PAIR_MAX_ATTEMPTS)
        if pair_blocked:
            if _first_in_window(f"pair|{ip}|{email}"):
                log_audit("api_v1_login_throttled", "user", email, actor_email=email)
            return {"error": {"code": "rate_limited", "message": "Too many authentication attempts.", "fields": {}}}, 429
        reservations.append(pair_id)

        acct_limited, acct_id = _reserve_attempt(f"acct|{email}", ACCOUNT_MAX_ATTEMPTS)
        reservations.append(acct_id)
    else:
        acct_limited = False

    user = query_one(
        """
        SELECT u.*, d.name AS designation_name,
               r.code AS role_code, r.name AS role_name, r.is_superadmin,
               r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at
        FROM users u
        JOIN designations d ON d.id = u.designation_id
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE LOWER(u.email) = %s
        """,
        (email,),
    )
    candidate_hash = user["password_hash"] if user else _DUMMY_SCRYPT_HASH
    pw_ok = verify_password(candidate_hash, password)

    if acct_limited and not (user and user.get("status") == "active" and user.get("totp_enabled") and user.get("totp_secret_encrypted")):
        return {"error": {"code": "invalid_credentials", "message": "Invalid email or password.", "fields": {}}}, 401

    if not user or user["status"] != "active" or not pw_ok:
        if user:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE users SET failed_login_attempts = failed_login_attempts + 1 WHERE id = %s", (user["id"],))
            log_audit("api_v1_login_failed", "user", user["id"], actor_email=email)
        return {"error": {"code": "invalid_credentials", "message": "Invalid email or password.", "fields": {}}}, 401

    if user.get("force_pw_change"):
        return {
            "error": {"code": "password_change_required", "message": "Password change required before issuing API tokens.", "fields": {}},
        }, 403
    if user.get("role_archived_at") is not None:
        return {"error": {"code": "role_archived", "message": "User role is archived.", "fields": {}}}, 403

    mfa_verified = False
    matched_step: int | None = None
    rec_hashes: list[str] | None = None

    if user.get("totp_enabled") and user.get("totp_secret_encrypted"):
        if not totp_code and not recovery_code:
            return {
                "error": {"code": "mfa_required", "message": "TOTP or recovery code required.", "fields": {"totp_code": "required"}},
            }, 401
        if _is_mfa_rate_limited(user["id"]):
            return {"error": {"code": "mfa_rate_limited", "message": "Too many MFA attempts. Wait a few minutes.", "fields": {}}}, 429
        _, mfa_res_id = _reserve_attempt(f"mfa|{user['id']}", MFA_MAX_ATTEMPTS)

        if totp_code:
            sec = _totp_secret(user["id"], user.get("totp_secret_encrypted"))
            last_step = int(user.get("totp_last_used_step") or 0)
            matched_step = verify_totp_step(sec, totp_code, last_used_step=last_step)
            if matched_step is None:
                log_audit("api_v1_mfa_failed", "user", user["id"], actor_id=user["id"], actor_email=user["email"])
                return {"error": {"code": "invalid_mfa_code", "message": "Invalid TOTP code.", "fields": {"totp_code": "invalid"}}}, 401
        else:
            rec_hashes = _recovery_hashes(user["id"], recovery_code)
            if not rec_hashes:
                return {"error": {"code": "invalid_mfa_code", "message": "Invalid recovery code.", "fields": {"recovery_code": "invalid"}}}, 401
        mfa_verified = True
        _release_attempts([mfa_res_id])

    _release_attempts(reservations)

    raw_refresh = f"szr1_{secrets.token_urlsafe(36)}"
    refresh_hash = hash_refresh_token(raw_refresh)
    refresh_days = _refresh_ttl_days()
    now_utc = utc_now()
    refresh_exp = now_utc + timedelta(days=refresh_days)
    push_enc = encrypt_sensitive_field(push_token, force=True) if push_token else ""

    with db_cursor(commit=True) as cur:
        if matched_step is not None and not _consume_totp_step(cur, user["id"], matched_step):
            return {"error": {"code": "invalid_mfa_code", "message": "TOTP code already used.", "fields": {"totp_code": "replayed"}}}, 401
        if rec_hashes is not None and not _consume_recovery_code_cur(cur, user["id"], rec_hashes):
            return {"error": {"code": "invalid_mfa_code", "message": "Invalid or already used recovery code.", "fields": {"recovery_code": "invalid"}}}, 401

        cur.execute(
            "UPDATE users SET failed_login_attempts = 0, locked_until = NULL, last_login_at = NOW() WHERE id = %s",
            (user["id"],),
        )
        if device_id:
            cur.execute(
                """
                INSERT INTO api_devices (user_id, device_id, platform, device_name, push_token_encrypted, last_seen_at, revoked_at)
                VALUES (%s, %s, %s, %s, %s, %s, NULL)
                ON CONFLICT (user_id, device_id) DO UPDATE SET
                    platform = EXCLUDED.platform,
                    device_name = COALESCE(NULLIF(EXCLUDED.device_name, ''), api_devices.device_name),
                    push_token_encrypted = CASE
                        WHEN EXCLUDED.push_token_encrypted <> '' THEN EXCLUDED.push_token_encrypted
                        ELSE api_devices.push_token_encrypted
                    END,
                    last_seen_at = EXCLUDED.last_seen_at,
                    revoked_at = NULL
                """,
                (user["id"], device_id, platform, device_name, push_enc or "", now_utc),
            )
        cur.execute("SELECT session_version FROM users WHERE id = %s", (user["id"],))
        issued_sv = int((cur.fetchone() or {}).get("session_version") or 1)
        cur.execute(
            """
            INSERT INTO api_refresh_tokens (
                user_id, device_id, token_hash, expires_at, last_used_at,
                session_version, mfa_verified, auth_at, family_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (user["id"], device_id, refresh_hash, refresh_exp, now_utc, issued_sv, mfa_verified, now_utc, secrets.token_hex(16)),
        )
        tok_row = cur.fetchone()
        log_audit(
            "api_v1_token_issued",
            "api_refresh_token",
            tok_row["id"],
            actor_id=user["id"],
            actor_email=user["email"],
            new_data={"device_id": device_id, "platform": platform if device_id else "", "mfa_verified": mfa_verified},
            cur=cur,
        )

    access_token, ttl = sign_access_token(
        user["id"],
        issued_sv,
        device_id=device_id,
        mfa_verified=mfa_verified,
        auth_ts=int(now_utc.timestamp()),
    )
    return {
        "ok": True,
        "token_type": "Bearer",
        "access_token": access_token,
        "expires_in": ttl,
        "refresh_token": raw_refresh,
        "refresh_expires_in": refresh_days * 86400,
        "device_id": device_id,
        "user": {
            "id": int(user["id"]),
            "email": user["email"],
            "full_name": user["full_name"],
            "role_code": user.get("role_code") or "",
        },
    }, 200


def refresh_api_v1_tokens(raw_refresh: str) -> tuple[dict[str, Any], int]:
    """Rotate a revocable DB-backed refresh token and return a new access + refresh pair."""
    clean_tok = (raw_refresh or "").strip()
    if not clean_tok:
        return {"error": {"code": "invalid_refresh_token", "message": "Refresh token is required.", "fields": {"refresh_token": "required"}}}, 401
    tok_hash = hash_refresh_token(clean_tok)
    now_utc = utc_now()
    new_raw = f"szr1_{secrets.token_urlsafe(36)}"
    new_hash = hash_refresh_token(new_raw)
    refresh_days = _refresh_ttl_days()
    new_exp = now_utc + timedelta(days=refresh_days)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT rt.*, u.email, u.full_name, u.status AS user_status, u.force_pw_change,
                   u.session_version AS current_session_version, u.totp_enabled,
                   r.code AS role_code, r.archived_at AS role_archived_at
            FROM api_refresh_tokens rt
            JOIN users u ON u.id = rt.user_id
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE rt.token_hash = %s
            FOR UPDATE OF rt
            """,
            (tok_hash,),
        )
        rt = cur.fetchone()
        invalid = {"error": {"code": "invalid_refresh_token", "message": "Refresh token is invalid, expired, or revoked.", "fields": {}}}
        if not rt:
            return invalid, 401
        if rt.get("revoked_at") is not None:
            if rt.get("replaced_by_id") is not None and rt.get("family_id"):
                # A rotated token came back: someone holds a copy. End the whole family (ADR-051).
                cur.execute(
                    "UPDATE api_refresh_tokens SET revoked_at = %s WHERE family_id = %s AND revoked_at IS NULL",
                    (now_utc, rt["family_id"]),
                )
                log_audit(
                    "api_v1_refresh_reuse_detected",
                    "api_refresh_token",
                    rt["id"],
                    actor_id=rt["user_id"],
                    actor_email=rt["email"],
                    new_data={"family_revoked": cur.rowcount or 0, "device_id": rt.get("device_id") or ""},
                    cur=cur,
                )
            return invalid, 401
        if rt["expires_at"] <= now_utc:
            return invalid, 401
        if rt["user_status"] != "active" or rt.get("force_pw_change") or rt.get("role_archived_at") is not None:
            return {"error": {"code": "user_inactive", "message": "Account is not eligible for token refresh.", "fields": {}}}, 401
        if rt.get("session_version") is None or int(rt["session_version"]) != int(rt.get("current_session_version") or 1):
            cur.execute("UPDATE api_refresh_tokens SET revoked_at = %s WHERE id = %s", (now_utc, rt["id"]))
            return {"error": {"code": "session_revoked", "message": "Sign in again: the account's sessions were revoked.", "fields": {}}}, 401

        dev_id = str(rt.get("device_id") or "").strip()
        if dev_id:
            cur.execute("SELECT id, revoked_at FROM api_devices WHERE user_id = %s AND device_id = %s", (rt["user_id"], dev_id))
            dev = cur.fetchone()
            if not dev or dev.get("revoked_at") is not None:
                return {"error": {"code": "device_revoked", "message": "Device has been revoked.", "fields": {}}}, 401
            cur.execute("UPDATE api_devices SET last_seen_at = %s WHERE id = %s", (now_utc, dev["id"]))

        auth_at = rt.get("auth_at") or rt.get("created_at") or now_utc
        family_id = rt.get("family_id") or secrets.token_hex(16)
        cur.execute(
            """
            INSERT INTO api_refresh_tokens (
                user_id, device_id, token_hash, expires_at, last_used_at,
                session_version, mfa_verified, auth_at, family_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (rt["user_id"], dev_id, new_hash, new_exp, now_utc, int(rt["session_version"]), bool(rt.get("mfa_verified")), auth_at, family_id),
        )
        new_row = cur.fetchone()
        cur.execute(
            "UPDATE api_refresh_tokens SET revoked_at = %s, last_used_at = %s, replaced_by_id = %s WHERE id = %s",
            (now_utc, now_utc, new_row["id"], rt["id"]),
        )
        log_audit(
            "api_v1_token_refreshed",
            "api_refresh_token",
            new_row["id"],
            actor_id=rt["user_id"],
            actor_email=rt["email"],
            new_data={"rotated_from_id": rt["id"], "device_id": dev_id},
            cur=cur,
        )

    access_token, ttl = sign_access_token(
        rt["user_id"],
        int(rt["session_version"]),
        device_id=dev_id,
        mfa_verified=bool(rt.get("mfa_verified")),
        auth_ts=int(auth_at.timestamp()),
    )
    return {
        "ok": True,
        "token_type": "Bearer",
        "access_token": access_token,
        "expires_in": ttl,
        "refresh_token": new_raw,
        "refresh_expires_in": refresh_days * 86400,
        "device_id": dev_id,
    }, 200


def revoke_api_v1_tokens(
    user: dict[str, Any],
    *,
    device_id: str = "",
    refresh_token: str = "",
    all_devices: bool = False,
) -> dict[str, Any]:
    """Revoke refresh tokens (and bound devices) for the authenticated user."""
    now_utc = utc_now()
    revoked_tokens = 0
    revoked_devices = 0

    with db_cursor(commit=True) as cur:
        if all_devices:
            cur.execute(
                "UPDATE api_refresh_tokens SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
                (now_utc, user["id"]),
            )
            revoked_tokens = cur.rowcount or 0
            cur.execute(
                "UPDATE api_devices SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
                (now_utc, user["id"]),
            )
            revoked_devices = cur.rowcount or 0
        elif device_id:
            cur.execute(
                "UPDATE api_refresh_tokens SET revoked_at = %s WHERE user_id = %s AND device_id = %s AND revoked_at IS NULL",
                (now_utc, user["id"], device_id),
            )
            revoked_tokens = cur.rowcount or 0
            cur.execute(
                "UPDATE api_devices SET revoked_at = %s WHERE user_id = %s AND device_id = %s AND revoked_at IS NULL",
                (now_utc, user["id"], device_id),
            )
            revoked_devices = cur.rowcount or 0
        elif refresh_token:
            cur.execute(
                "UPDATE api_refresh_tokens SET revoked_at = %s WHERE user_id = %s AND token_hash = %s AND revoked_at IS NULL",
                (now_utc, user["id"], hash_refresh_token(refresh_token)),
            )
            revoked_tokens = cur.rowcount or 0
        else:
            cur.execute(
                "UPDATE api_refresh_tokens SET revoked_at = %s WHERE user_id = %s AND revoked_at IS NULL",
                (now_utc, user["id"]),
            )
            revoked_tokens = cur.rowcount or 0

        log_audit(
            "api_v1_token_revoked",
            "user",
            user["id"],
            actor_id=user["id"],
            actor_email=user["email"],
            new_data={
                "device_id": device_id,
                "all_devices": all_devices,
                "revoked_tokens": revoked_tokens,
                "revoked_devices": revoked_devices,
            },
            cur=cur,
        )
    return {
        "ok": True,
        "revoked_tokens": revoked_tokens,
        "revoked_devices": revoked_devices,
    }


def parse_cursor_params() -> tuple[int | None, int, dict[str, Any] | None]:
    """Parse (cursor_id, limit) from request.args; returns (cursor_id, limit, error_response)."""
    raw_limit = request.args.get("limit")
    if raw_limit is None or raw_limit == "":
        limit = DEFAULT_CURSOR_LIMIT
    else:
        try:
            limit = bounded_int(raw_limit, 1, MAX_CURSOR_LIMIT)
        except ValidationError:
            return None, DEFAULT_CURSOR_LIMIT, api_v1_error(
                400, "validation_error", f"limit must be an integer between 1 and {MAX_CURSOR_LIMIT}.", {"limit": "invalid"}
            )

    raw_cursor = (request.args.get("cursor") or "").strip()
    if not raw_cursor:
        return None, limit, None
    try:
        decoded = json.loads(_b64url_decode(raw_cursor).decode("utf-8"))
        cursor_id = int(decoded["id"])
        if cursor_id < 1:
            raise ValueError("non-positive id")
        return cursor_id, limit, None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None, limit, api_v1_error(400, "invalid_cursor", "cursor is malformed.", {"cursor": "invalid"})


def encode_cursor(row_id: int) -> str:
    return _b64url_encode(json.dumps({"id": int(row_id)}, separators=(",", ":")).encode("utf-8"))


def parse_updated_since() -> tuple[datetime | None, Any | None]:
    raw = (request.args.get("updated_since") or "").strip()
    if not raw:
        return None, None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, api_v1_error(
            400,
            "invalid_updated_since",
            "updated_since must be an ISO 8601 timestamp.",
            {"updated_since": "invalid ISO 8601 timestamp"},
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc), None


def check_optimistic_updated_at(row: dict[str, Any], raw_updated_at: Any) -> Any | None:
    """Return a 409 error response with current row if raw_updated_at is present and stale."""
    if raw_updated_at is None or str(raw_updated_at).strip() == "":
        return None
    try:
        parsed = parse_version(raw_updated_at)
    except Exception as exc:
        msg = getattr(exc, "message", str(exc))
        code = getattr(exc, "code", "updated_at_invalid")
        return api_v1_error(400, code, msg, {"updated_at": msg})
    if not versions_match(row.get("updated_at"), parsed):
        return api_v1_error(
            409,
            "stale",
            "Record was modified by another request; reload and retry.",
            {"updated_at": "stale"},
            current=jsonable(row),
        )
    return None


def get_idempotency_key() -> tuple[str | None, Any | None]:
    raw = request.headers.get("Idempotency-Key")
    if raw is None or not raw.strip():
        return None, None
    key = raw.strip()
    if len(key) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in key):
        return None, api_v1_error(
            400,
            "invalid_idempotency_key",
            "Idempotency-Key must be 1..128 printable characters.",
            {"Idempotency-Key": "invalid"},
        )
    return key, None


def canonical_request_sha256(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_idempotent_post(
    user_id: int,
    scope_key: str,
    payload: dict[str, Any],
    handler: Callable[[], tuple[dict[str, Any], int]],
):
    """Execute a POST handler with DB-backed Idempotency-Key replay/conflict enforcement."""
    idem_key, err = get_idempotency_key()
    if err is not None:
        return err
    if not idem_key:
        body, status = handler()
        return jsonify(body), status

    req_sha = canonical_request_sha256(payload)
    scoped_key = f"v1:u{int(user_id)}:{scope_key}"
    existing = query_one(
        """
        SELECT request_hash, status_code, response_json
        FROM api_idempotency_keys
        WHERE user_id = %s AND scope = %s AND idempotency_key = %s
        """,
        (user_id, scoped_key, idem_key),
    )
    if existing:
        if existing["request_hash"] != req_sha:
            return api_v1_error(
                409,
                "idempotency_conflict",
                "Idempotency-Key was already used with a different request payload.",
                {"Idempotency-Key": "payload mismatch"},
            )
        resp = jsonify(existing["response_json"])
        resp.headers["X-Idempotent-Replay"] = "true"
        return resp, int(existing["status_code"])

    body, status = handler()
    if 200 <= int(status) < 300:
        clean_body = jsonable(body)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO api_idempotency_keys (user_id, scope, idempotency_key, request_hash, status_code, response_json)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (scope, idempotency_key) DO NOTHING
                """,
                (user_id, scoped_key, idem_key, req_sha, int(status), Jsonb(clean_body)),
            )
    return jsonify(body), status
