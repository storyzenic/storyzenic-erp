"""RFC 6238 TOTP Multi-Factor Authentication (stdlib-only, zero extra dependencies)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Return a Base32-encoded random secret without padding."""
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def _normalize_secret(secret: str) -> bytes:
    clean = (secret or "").strip().replace(" ", "").upper()
    pad = (-len(clean)) % 8
    return base64.b32decode(clean + ("=" * pad), casefold=True)


def totp_code(secret: str, for_time: int | None = None, step: int = 30, digits: int = 6) -> str:
    """Compute a 6-digit RFC 6238 TOTP code for the given Unix timestamp."""
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step
    key = _normalize_secret(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = ((digest[offset] & 0x7F) << 24) | (digest[offset + 1] << 16) | (digest[offset + 2] << 8) | digest[offset + 3]
    return str(binary % (10 ** digits)).zfill(digits)


def verify_totp_step(
    secret: str,
    code: str,
    window: int = 1,
    for_time: int | None = None,
    last_used_step: int | None = None,
) -> int | None:
    """Verify a 6-digit TOTP code and return the matched 30s time-step (or None).

    If `last_used_step` is provided, steps <= `last_used_step` are rejected to prevent code replay.
    """
    clean_code = (code or "").strip().replace(" ", "")
    if not clean_code.isdigit() or len(clean_code) != 6 or not secret:
        return None
    ts = int(time.time()) if for_time is None else int(for_time)
    base_counter = ts // 30
    try:
        for delta in range(-window, window + 1):
            counter = base_counter + delta
            if last_used_step is not None and counter <= int(last_used_step):
                continue
            expected = totp_code(secret, for_time=counter * 30)
            if hmac.compare_digest(expected, clean_code):
                return counter
    except Exception:
        return None
    return None


def verify_totp(secret: str, code: str, window: int = 1, for_time: int | None = None) -> bool:
    """Verify a 6-digit TOTP code within +/- `window` 30-second steps using constant-time compare."""
    return verify_totp_step(secret, code, window=window, for_time=for_time) is not None


def provisioning_uri(email: str, secret: str, issuer: str = "StoryZenic ERP") -> str:
    label = quote(f"{issuer}:{email}")
    iss = quote(issuer)
    return f"otpauth://totp/{label}?secret={secret}&issuer={iss}&digits=6&period=30"
