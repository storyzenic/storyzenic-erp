"""Published placeholder secrets that must never be accepted outside local development."""
from __future__ import annotations

INSECURE_PLACEHOLDERS = frozenset(
    {
        "",
        "dev-insecure-change-me",
        "change-me",
        "replace-me",
        "storyzenic-dev-secret",
        "storyzenic_dev_pass",
        "dev-salt",
        "dev-k40-token-2026",
    }
)
PLACEHOLDER_PREFIXES = ("change-me", "changeme", "replace-me", "replace_me")


def is_placeholder(value: str | None) -> bool:
    """True for empty values, known dev defaults and anything shipped as a `change-me-*` template value."""
    candidate = (value or "").strip().lower()
    return candidate in INSECURE_PLACEHOLDERS or candidate.startswith(PLACEHOLDER_PREFIXES)
