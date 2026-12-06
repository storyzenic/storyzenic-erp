"""Encrypted credential vault for Integration Hub secrets (MultiFernet AES-128-CBC + HMAC)."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import math
import os
from collections import Counter
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from app.secret_placeholders import is_placeholder
from app.utils import insecure_dev_allowed

_logger = logging.getLogger("storyzenic.crypto_vault")


def _is_production() -> bool:
    """Strict mode: everything except explicit local development (ALLOW_INSECURE_DEV=1, FLASK_ENV != production)."""
    return not insecure_dev_allowed()


class CredentialDecryptionError(RuntimeError):
    """Stored credentials could not be decrypted (wrong/rotated key); write paths must not overwrite them."""


class SensitiveFieldError(ValueError):
    """A bank/wallet value is malformed (reserved prefix) or its stored ciphertext cannot be decrypted."""


_SENSITIVE_PREFIX = "enc:v1:"
_V2_SCRYPT_SALT = b"storyzenic-vault-v2"
MIN_PASSPHRASE_LEN = 32
MIN_PASSPHRASE_DISTINCT = 10
MIN_PASSPHRASE_ENTROPY_BITS = 2.8
MIN_FERNET_DISTINCT_BYTES = 12
MIN_FERNET_ENTROPY_BITS = 4.0
PURPOSE_CREDENTIALS = "integration_creds"
PURPOSE_TOTP = "totp"
PURPOSE_BANK_PII = "bank_pii"


def _as_fernet_key(raw_key: str) -> bytes | None:
    candidate = raw_key.strip()
    if len(candidate) == 44:
        try:
            Fernet(candidate.encode("utf-8"))
        except ValueError:
            _logger.warning(
                "Encryption key is 44 characters but not a valid Fernet key; deriving a key via KDF instead. "
                "Fix typos before storing data: a corrected key would not decrypt it."
            )
            return None
        return candidate.encode("utf-8")
    return None


def _legacy_key(raw_key: str) -> bytes:
    """Legacy derivation (unsalted SHA-256); retained only to decrypt ciphertexts written before the v2 KDF."""
    direct = _as_fernet_key(raw_key)
    if direct is not None:
        return direct
    digest = hashlib.sha256(f"storyzenic-vault-v1:{raw_key}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _fernet_from_raw(raw_key: str) -> Fernet:
    return Fernet(_legacy_key(raw_key))


def _deployment_salt() -> bytes | None:
    """Optional per-deployment scrypt salt (INTEGRATION_ENCRYPTION_SALT); the constant salt remains a decrypt fallback."""
    raw = (os.getenv("INTEGRATION_ENCRYPTION_SALT") or "").strip()
    return raw.encode("utf-8") if raw else None


@functools.lru_cache(maxsize=32)
def _base_key(raw_key: str, salt: bytes | None = None) -> bytes:
    direct = _as_fernet_key(raw_key)
    if direct is not None:
        return direct
    kdf = Scrypt(salt=salt or _V2_SCRYPT_SALT, length=32, n=2**14, r=8, p=1)
    return base64.urlsafe_b64encode(kdf.derive(raw_key.encode("utf-8")))


def _purpose_key(base_key: bytes, purpose: str) -> bytes:
    okm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=f"storyzenic-vault:{purpose}".encode("utf-8"),
    ).derive(base64.urlsafe_b64decode(base_key))
    return base64.urlsafe_b64encode(okm)


def _drop_legacy_fallbacks() -> bool:
    """INTEGRATION_ENCRYPTION_DROP_LEGACY=1 retires every decrypt fallback once scripts/reencrypt_vault.py has run."""
    return (os.getenv("INTEGRATION_ENCRYPTION_DROP_LEGACY") or "").strip().lower() in ("1", "true", "yes")


@functools.lru_cache(maxsize=64)
def _fernets_for(raw_key: str, purpose: str, salt: bytes | None = None, drop_legacy: bool = False) -> tuple[Fernet, ...]:
    base = _base_key(raw_key, salt)
    keys = [Fernet(_purpose_key(base, purpose))]
    if drop_legacy:
        return tuple(keys)
    keys.append(Fernet(base))
    if salt is not None:
        const_base = _base_key(raw_key)
        if const_base != base:
            keys.extend([Fernet(_purpose_key(const_base, purpose)), Fernet(const_base)])
    legacy = _legacy_key(raw_key)
    if legacy != base:
        keys.append(Fernet(legacy))
    return tuple(keys)


def _fernet_key_material(key: str) -> bytes | None:
    """Decoded 32 key bytes when `key` is a syntactically valid Fernet key, else None."""
    candidate = (key or "").strip()
    if len(candidate) != 44:
        return None
    try:
        raw = base64.urlsafe_b64decode(candidate.encode("utf-8"))
    except (ValueError, TypeError):
        return None
    if len(raw) != 32:
        return None
    try:
        Fernet(candidate.encode("utf-8"))
    except (ValueError, TypeError):
        return None
    return raw


def _key_bytes_have_entropy(raw: bytes) -> bool:
    """Reject decoded keys with too few distinct bytes, low Shannon entropy, or a repeated block."""
    if len(set(raw)) < MIN_FERNET_DISTINCT_BYTES:
        return False
    counts = Counter(raw)
    total = len(raw)
    bits = -sum((count / total) * math.log2(count / total) for count in counts.values())
    if bits < MIN_FERNET_ENTROPY_BITS:
        return False
    for unit in range(1, len(raw) // 2 + 1):
        if raw == raw[:unit] * (len(raw) // unit) + raw[: len(raw) % unit]:
            return False
    return True


def vault_key_is_strong(key: str) -> bool:
    """A Fernet key whose decoded bytes have enough entropy, or a strong passphrase.

    A string Fernet() accepts is not enough: the all-zero key and a repeated word are valid Fernet keys.
    """
    material = _fernet_key_material(key)
    if material is not None:
        return _key_bytes_have_entropy(material)
    return passphrase_has_enough_entropy(key)


def passphrase_has_enough_entropy(key: str) -> bool:
    """Reject short, low-variety or periodic passphrases (a Fernet key is validated separately)."""
    if len(key) < MIN_PASSPHRASE_LEN or len(set(key)) < MIN_PASSPHRASE_DISTINCT:
        return False
    counts = Counter(key)
    bits = -sum((n / len(key)) * math.log2(n / len(key)) for n in counts.values())
    if bits < MIN_PASSPHRASE_ENTROPY_BITS:
        return False
    return not any(key == key[:unit] * (len(key) // unit) + key[: len(key) % unit] for unit in range(1, len(key) // 2 + 1))


def _derive_fernet(purpose: str = PURPOSE_CREDENTIALS) -> MultiFernet:
    primary = (os.environ.get("INTEGRATION_ENCRYPTION_KEY") or "").strip()
    if _is_production() and is_placeholder(primary):
        raise RuntimeError(
            "INTEGRATION_ENCRYPTION_KEY must be set to a strong, dedicated secret outside local development."
        )

    if _is_production() and not vault_key_is_strong(primary):
        raise RuntimeError("INTEGRATION_ENCRYPTION_KEY has too little entropy; use a Fernet key or a long random string.")

    salt = _deployment_salt()
    drop_legacy = _drop_legacy_fallbacks()
    keys: list[Fernet] = []
    if primary:
        keys.extend(_fernets_for(primary, purpose, salt, drop_legacy))

    prev_raw = (os.environ.get("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS") or "").strip()
    for part in prev_raw.split(","):
        p = part.strip()
        if p and p != primary:
            keys.extend(_fernets_for(p, purpose, salt, drop_legacy))

    if not _is_production():
        legacy = (os.environ.get("SECRET_KEY") or "dev-insecure-change-me").strip()
        if legacy != primary:
            keys.extend(_fernets_for(legacy, purpose, salt, drop_legacy))

    if not keys:
        raise RuntimeError("No valid integration encryption key available.")
    return MultiFernet(keys)


def encrypt_credentials(secrets_dict: dict[str, Any], purpose: str = PURPOSE_CREDENTIALS) -> str:
    clean = {k: str(v) for k, v in (secrets_dict or {}).items() if v is not None and str(v).strip() != ""}
    payload = json.dumps(clean, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _derive_fernet(purpose).encrypt(payload).decode("utf-8")


def decrypt_credentials(token_str: str, purpose: str = PURPOSE_CREDENTIALS) -> dict[str, str]:
    if not token_str:
        return {}
    try:
        raw = _derive_fernet(purpose).decrypt(token_str.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (InvalidToken, ValueError, TypeError) as exc:
        _logger.warning("Credential decryption failed (%s); verify INTEGRATION_ENCRYPTION_KEY rotation keys", exc.__class__.__name__)
        return {}


def decrypt_credentials_strict(token_str: str) -> dict[str, str]:
    """Like decrypt_credentials but raises CredentialDecryptionError instead of returning {} on failure."""
    if not token_str:
        return {}
    try:
        raw = _derive_fernet().decrypt(token_str.encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
    except (InvalidToken, ValueError, TypeError) as exc:
        logging.getLogger("storyzenic.vault").error("Credential decryption failed (%s); refusing to overwrite stored secrets", exc.__class__.__name__)
        raise CredentialDecryptionError(
            "Stored credentials cannot be decrypted with the current INTEGRATION_ENCRYPTION_KEY; restore the key before editing secrets."
        ) from exc
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def rotate_credentials(token_str: str, purpose: str = PURPOSE_CREDENTIALS) -> str:
    """Re-encrypt an existing ciphertext under the current primary key."""
    if not token_str:
        return ""
    return _derive_fernet(purpose).rotate(token_str.encode("utf-8")).decode("utf-8")


def mask_secret(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) < 16:
        return "••••••••"
    return "••••••••" + v[-4:]


def encrypt_sensitive_field(value: str | None, force: bool = False) -> str | None:
    """Encrypt a single PII string with enc:v1: prefix when ENCRYPT_EMPLOYEE_BANK_PII=1 (or `force`)."""
    if value is None:
        return None
    raw = str(value).strip()
    if raw.startswith(_SENSITIVE_PREFIX):
        raise SensitiveFieldError("Value must not start with the reserved prefix 'enc:v1:'.")
    if not raw:
        return raw
    if not force and os.environ.get("ENCRYPT_EMPLOYEE_BANK_PII", "0").strip().lower() not in ("1", "true", "yes"):
        return raw
    tok = _derive_fernet(PURPOSE_BANK_PII).encrypt(raw.encode("utf-8")).decode("utf-8")
    return f"enc:v1:{tok}"


def decrypt_sensitive_field(value: str | None, strict: bool = False) -> str:
    """Transparently decrypt an enc:v1:-prefixed PII string (or return plaintext unchanged).

    Display paths keep the lenient default (empty string on failure); anything that writes the value back must pass
    ``strict=True`` so an undecryptable ciphertext raises instead of blanking stored data.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    if not raw.startswith(_SENSITIVE_PREFIX):
        return raw
    try:
        return _derive_fernet(PURPOSE_BANK_PII).decrypt(raw[len(_SENSITIVE_PREFIX):].encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        _logger.warning("PII field decryption failed (%s)", exc.__class__.__name__)
        if strict:
            raise SensitiveFieldError("Stored bank/wallet ciphertext cannot be decrypted with the current key.") from exc
        return ""


def summarize_masked_credentials(secrets_dict: dict[str, str]) -> str:
    if not secrets_dict:
        return ""
    parts = [f"{k}={mask_secret(v)}" for k, v in sorted(secrets_dict.items()) if v]
    return ", ".join(parts[:3])
