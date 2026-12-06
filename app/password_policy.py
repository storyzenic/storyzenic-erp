"""Shared password policy for self-service change, admin reset and owner bootstrap."""
from __future__ import annotations

import re

MIN_LENGTH = 10
BOOTSTRAP_MIN_LENGTH = 12
MAX_LENGTH = 256

_COMMON_PASSWORDS = frozenset(
    {
        "password", "password1", "password12", "password123", "password1234", "passw0rd123", "p@ssw0rd123",
        "qwertyuiop", "qwerty12345", "qwerty123456", "1234567890", "12345678910", "123456789012",
        "0987654321", "1q2w3e4r5t", "1qaz2wsx3edc", "iloveyou123", "letmein1234", "welcome1234",
        "welcome123", "admin12345", "administrator", "changeme123", "change-me-123", "abc1234567",
        "abcdefghij", "asdfghjkl1", "zxcvbnm123", "storyzenic", "storyzenic1", "storyzenic123",
        "storyzenic2026", "storyzenic!2026", "monkey1234", "dragon1234", "football123", "baseball123",
    }
)
_COMMON_STEMS = frozenset(
    {"password", "passw0rd", "qwerty", "qwertyuiop", "letmein", "welcome", "admin", "administrator", "iloveyou", "changeme",
     "storyzenic", "dragon", "monkey", "football", "baseball", "abc", "abcdef", "master", "login", "secret", "trustno"}
)
_SEQUENCES = ("0123456789", "abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm")


def _looks_sequential(lowered: str) -> bool:
    for seq in _SEQUENCES:
        for chunk in (seq, seq[::-1]):
            if len(lowered) >= 8 and lowered in chunk:
                return True
    return False


def validate_password(password: object, *, email: str = "", full_name: str = "", min_length: int = MIN_LENGTH) -> str | None:
    """Return a human-readable rejection reason, or None when the password is acceptable."""
    if not isinstance(password, str):
        return "Password must be a string."
    if len(password) < min_length:
        return f"Password must be at least {min_length} characters."
    if len(password) > MAX_LENGTH:
        return f"Password must be at most {MAX_LENGTH} characters."
    if any(ord(c) < 32 or ord(c) == 127 for c in password):
        return "Password must not contain control characters."
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS or len(set(lowered)) < 4 or _looks_sequential(lowered):
        return "Password is too common or too simple; choose something less guessable."
    bare = re.sub(r"[^a-z0-9]", "", lowered)
    stem = re.sub(r"[\d\W_]+$", "", lowered)
    if bare in _COMMON_PASSWORDS or stem in _COMMON_STEMS:
        return "Password is too common or too simple; choose something less guessable."
    local = (email or "").split("@", 1)[0].strip().lower()
    if len(local) >= 4 and local in lowered:
        return "Password must not contain your email address."
    for part in re.split(r"\s+", (full_name or "").strip().lower()):
        if len(part) >= 4 and part in lowered:
            return "Password must not contain your name."
    return None
