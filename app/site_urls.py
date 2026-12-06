"""Environment-driven public/app base URLs (no hardcoded production domains)."""
from __future__ import annotations

import os
from typing import Mapping
from urllib.parse import urlparse

LOCAL_FALLBACK_URL = "http://localhost:5050"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", "testserver"}  # noqa: S104 - host names to recognise, not a bind address  # nosec B104  # host names to reject, not a bind address


def is_production() -> bool:
    return (os.environ.get("FLASK_ENV") or os.environ.get("ENV") or "").strip().lower() == "production"


def app_base_url() -> str:
    return (os.environ.get("APP_BASE_URL") or LOCAL_FALLBACK_URL).strip().rstrip("/")


def public_site_url() -> str:
    return (os.environ.get("PUBLIC_SITE_URL") or app_base_url()).strip().rstrip("/")


def public_site_host() -> str:
    return (urlparse(public_site_url()).hostname or "localhost").lower()


def default_sender_email() -> str:
    explicit = (os.environ.get("EMAIL_FROM") or "").strip()
    if explicit:
        return explicit
    host = public_site_host().removeprefix("www.")
    return f"noreply@{host}"


def site_url_problems(env: Mapping[str, str]) -> list[str]:
    """Problems with APP_BASE_URL and PUBLIC_SITE_URL. Both are required https URLs of a real host."""
    problems: list[str] = []
    for name in ("APP_BASE_URL", "PUBLIC_SITE_URL"):
        raw = (env.get(name) or "").strip()
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        if not raw or parsed.scheme != "https" or not host or host in _LOCAL_HOSTS:
            problems.append(f"{name} must be set to the public https URL.")
    return problems


def validate_site_urls_for_production(strict: bool = False) -> None:
    """Refuse to boot in production (FLASK_ENV=production or `strict` outside dev mode) when the site URLs are unusable.

    APP_BASE_URL / PUBLIC_SITE_URL must be real https URLs, and ALLOWED_ORIGINS (when set) https-only.
    """
    if not (strict or is_production()):
        return
    problems = site_url_problems(os.environ)
    if problems:
        raise RuntimeError(problems[0])
    origins = [o.strip() for o in (os.environ.get("ALLOWED_ORIGINS") or "").split(",") if o.strip()]
    for origin in origins:
        parsed = urlparse(origin)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() in _LOCAL_HOSTS:
            raise RuntimeError("ALLOWED_ORIGINS must contain only https origins on real hosts in production.")
