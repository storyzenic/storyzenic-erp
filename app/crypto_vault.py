"""Encrypted credential vault for Integration Hub secrets (MultiFernet AES-128-CBC + HMAC)."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

_logger = logging.getLogger("storyzenic.crypto_vault")

_INSECURE_DEFAULTS = {
    "",
    "dev-insecure-change-me",
    "change-me",
    "replace-me",
    "storyzenic-dev-secret",
}


def _is_production() -> bool:
    return (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower() == "production"


def _fernet_from_raw(raw_key: str) -> Fernet:
    # Accept a raw 44-byte URL-safe base64 Fernet key directly, else derive a deterministic 32-byte key via SHA-256
    candidate = raw_key.strip()
    if len(candidate) == 44:
        try:
            return Fernet(candidate.encode("utf-8"))
        except Exception:
            pass
    digest = hashlib.sha256(f"storyzenic-vault-v1:{raw_key}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _derive_fernet() -> MultiFernet:
    primary = (os.environ.get("INTEGRATION_ENCRYPTION_KEY") or "").strip()
    if _is_production() and primary in _INSECURE_DEFAULTS:
        raise RuntimeError(
            "INTEGRATION_ENCRYPTION_KEY must be set to a strong, dedicated secret when FLASK_ENV=production."
        )

    keys: list[Fernet] = []
    if primary:
        keys.append(_fernet_from_raw(primary))

    # Optional comma-separated previous keys for zero-downtime MultiFernet rotation
    prev_raw = (os.environ.get("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS") or "").strip()
    for part in prev_raw.split(","):
        p = part.strip()
        if p and p != primary:
            keys.append(_fernet_from_raw(p))

    # Non-production / legacy decryption fallback (only when dedicated key is unset or migrating)
    if not _is_production():
        legacy = (os.environ.get("SECRET_KEY") or "dev-insecure-change-me").strip()
        if legacy != primary:
            keys.append(_fernet_from_raw(legacy))

    if not keys:
        raise RuntimeError("No valid integration encryption key available.")
    return MultiFernet(keys)


def encrypt_credentials(secrets_dict: dict[str, Any]) -> str:
    clean = {k: str(v) for k, v in (secrets_dict or {}).items() if v is not None and str(v).strip() != ""}
    payload = json.dumps(clean, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _derive_fernet().encrypt(payload).decode("utf-8")


def decrypt_credentials(token_str: str) -> dict[str, str]:
    if not token_str:
        return {}
    try:
        raw = _derive_fernet().decrypt(token_str.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (InvalidToken, ValueError, TypeError) as exc:
        _logger.warning("Credential decryption failed (%s); verify INTEGRATION_ENCRYPTION_KEY rotation keys", exc.__class__.__name__)
        return {}


def rotate_credentials(token_str: str) -> str:
    """Re-encrypt an existing ciphertext under the current primary key."""
    if not token_str:
        return ""
    return _derive_fernet().rotate(token_str.encode("utf-8")).decode("utf-8")


def mask_secret(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 4:
        return "••••"
    return "••••••••" + v[-4:]


def encrypt_sensitive_field(value: str | None) -> str | None:
    """Encrypt a single PII string with enc:v1: prefix when ENCRYPT_EMPLOYEE_BANK_PII=1."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.startswith("enc:v1:"):
        return raw
    if os.environ.get("ENCRYPT_EMPLOYEE_BANK_PII", "0").strip().lower() not in ("1", "true", "yes"):
        return raw
    tok = _derive_fernet().encrypt(raw.encode("utf-8")).decode("utf-8")
    return f"enc:v1:{tok}"


def decrypt_sensitive_field(value: str | None) -> str:
    """Transparently decrypt an enc:v1:-prefixed PII string (or return plaintext unchanged)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if not raw.startswith("enc:v1:"):
        return raw
    try:
        return _derive_fernet().decrypt(raw[7:].encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        _logger.warning("PII field decryption failed (%s)", exc.__class__.__name__)
        return ""


def summarize_masked_credentials(secrets_dict: dict[str, str]) -> str:
    if not secrets_dict:
        return ""
    parts = [f"{k}={mask_secret(v)}" for k, v in sorted(secrets_dict.items()) if v]
    return ", ".join(parts[:3])
