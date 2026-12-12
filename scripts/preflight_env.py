"""Production environment preflight: refuse to start the stack with placeholder or unusable secrets."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.crypto_vault import passphrase_has_enough_entropy, vault_key_is_strong  # noqa: E402
from app.secret_placeholders import is_placeholder  # noqa: E402
from app.site_urls import site_url_problems  # noqa: E402

URL_SAFE_PASSWORD = re.compile(r"^[A-Za-z0-9._~-]+$")
URL_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
MIN_DB_PASSWORD_LENGTH = 16
DEV_ONLY_FLAGS = ("ALLOW_MOCK_ATTENDANCE", "ALLOW_INSECURE_DEV", "ALLOW_SEED_HOST", "ZK_ALLOW_LOOPBACK", "ALLOW_MOCK_OAUTH")
# Each flag falls back to its safe default on an unknown value, so a typo would silently leave a feature off.
FEATURE_FLAGS = {
    "RBAC_ENGINE": ("legacy", "dynamic"),
    "ATTENDANCE_ENGINE": ("legacy", "shadow", "v2"),
    "PAYROLL_ENGINE": ("legacy", "v2"),
    "QUICK_WINS_V3": ("off", "on"),
    "BOARD_STATUS_MODEL": ("legacy", "v3"),
    "GAMIFICATION_ENGINE": ("off", "shadow", "on"),
    "CALENDLY_WEBHOOKS": ("off", "on"),
    "CRM_UI": ("v2", "v3"),
}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver"}  # noqa: S104 - host names to reject, not a bind address  # nosec B104  # host names to reject, not a bind address


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")


def _check_urls_and_hosts(env: dict[str, str], problems: list[str]) -> None:
    app_domain = (env.get("APP_DOMAIN") or "").strip().lower().rstrip(".")
    problems.extend(site_url_problems(env))
    base_host = _host_of((env.get("APP_BASE_URL") or "").strip())
    if app_domain and base_host and base_host != app_domain:
        problems.append(f"APP_BASE_URL host ({base_host}) must equal APP_DOMAIN ({app_domain}).")
    allowed = (env.get("ALLOWED_APP_HOSTS") or "").strip()
    if allowed:
        hosts = {h.strip().lower().rstrip(".") for h in allowed.split(",") if h.strip()}
        if app_domain and app_domain not in hosts:
            problems.append(f"ALLOWED_APP_HOSTS must contain APP_DOMAIN ({app_domain}); otherwise every ERP route answers 404.")
        if not app_domain and base_host and base_host not in hosts:
            problems.append(f"ALLOWED_APP_HOSTS must contain the APP_BASE_URL host ({base_host}).")
    origins = [o.strip() for o in (env.get("ALLOWED_ORIGINS") or "").split(",") if o.strip()]
    for origin in origins:
        parsed = urlparse(origin)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() in LOCAL_HOSTS:
            problems.append(f"ALLOWED_ORIGINS entry {origin!r} must be an https origin of a real host.")


def _flag(env: dict[str, str], name: str) -> str:
    return (env.get(name) or "").strip().lower()


def check_flag_combinations(env: dict[str, str] | None = None) -> list[str]:
    """Flag settings that start fine but probably do not do what the operator expects (printed, never blocking)."""
    env = dict(os.environ if env is None else env)
    warnings: list[str] = []
    if _flag(env, "GAMIFICATION_ENGINE") == "on" and _flag(env, "PAYROLL_ENGINE") != "v2":
        warnings.append("GAMIFICATION_ENGINE=on pays points only through PAYROLL_ENGINE=v2; with the legacy engine no incentive reaches a payslip.")
    if _flag(env, "CALENDLY_WEBHOOKS") == "on" and not (env.get("CALENDLY_WEBHOOK_SIGNING_KEY") or "").strip():
        warnings.append("CALENDLY_WEBHOOKS=on without CALENDLY_WEBHOOK_SIGNING_KEY: save the signing key in Integrations, or every Calendly webhook is refused.")
    return warnings


def check_environment(env: dict[str, str] | None = None) -> list[str]:
    env = dict(os.environ if env is None else env)
    problems: list[str] = []

    for name in ("POSTGRES_PASSWORD", "APP_DB_PASSWORD"):
        value = (env.get(name) or "").strip()
        if not value:
            problems.append(f"{name} must be set.")
            continue
        if is_placeholder(value):
            problems.append(f"{name} is a published placeholder/dev value.")
        if len(value) < MIN_DB_PASSWORD_LENGTH:
            problems.append(f"{name} must be at least {MIN_DB_PASSWORD_LENGTH} characters.")
        if not URL_SAFE_PASSWORD.match(value):
            problems.append(f"{name} must be URL-safe (letters, digits, '.', '_', '~', '-') because it is embedded in DATABASE_URL.")

    owner_pw = (env.get("POSTGRES_PASSWORD") or "").strip()
    app_pw = (env.get("APP_DB_PASSWORD") or "").strip()
    if owner_pw and owner_pw == app_pw:
        problems.append("APP_DB_PASSWORD must differ from POSTGRES_PASSWORD.")
    owner = (env.get("POSTGRES_USER") or "").strip()
    app_user = (env.get("APP_DB_USER") or "storyzenic_app").strip()
    if owner and owner == app_user:
        problems.append("APP_DB_USER must not be the bootstrap/owner role (POSTGRES_USER).")

    for name in ("POSTGRES_USER", "POSTGRES_DB", "APP_DB_USER"):
        value = (env.get(name) or "").strip()
        if value and not URL_SAFE_IDENTIFIER.match(value):
            problems.append(f"{name} must match [A-Za-z_][A-Za-z0-9_]* because it is embedded unescaped in DATABASE_URL.")

    for name in DEV_ONLY_FLAGS:
        if _truthy(env.get(name)):
            problems.append(f"{name} is a development-only flag and must not be enabled in production.")
    if _truthy(env.get("DEVICE_PUSH_ALLOW_HTTP")):
        problems.append("DEVICE_PUSH_ALLOW_HTTP=1 lets device tokens travel over plain http; unset it unless the bridge is on an isolated LAN.")
    if _truthy(env.get("ZKTECO_PULSE_ALLOW_HTTP_KEY")):
        problems.append("ZKTECO_PULSE_ALLOW_HTTP_KEY=1 sends the bridge API key over plain http to public hosts; unset it.")

    for name, allowed in FEATURE_FLAGS.items():
        value = _flag(env, name)
        if value and value not in allowed:
            problems.append(f"{name} must be one of: {', '.join(allowed)}.")

    _check_urls_and_hosts(env, problems)

    secret_key = (env.get("SECRET_KEY") or "").strip()
    enc_key = (env.get("INTEGRATION_ENCRYPTION_KEY") or "").strip()
    for name, value, minimum in (
        ("SECRET_KEY", secret_key, 32),
        ("INTEGRATION_ENCRYPTION_KEY", enc_key, 32),
        ("DEVICE_PUSH_SHARED_SALT", (env.get("DEVICE_PUSH_SHARED_SALT") or "").strip(), 16),
    ):
        if not value or is_placeholder(value) or len(value) < minimum:
            problems.append(f"{name} must be a non-placeholder secret of at least {minimum} characters.")
    if secret_key and len(secret_key) >= 32 and not is_placeholder(secret_key) and not passphrase_has_enough_entropy(secret_key):
        problems.append("SECRET_KEY has too little entropy (short alphabet, repeated pattern); generate it with `openssl rand -hex 32`.")
    if enc_key and len(enc_key) >= 32 and not is_placeholder(enc_key) and not vault_key_is_strong(enc_key):
        problems.append("INTEGRATION_ENCRYPTION_KEY has too little entropy; use a Fernet key or a long random string.")
    if secret_key and secret_key == enc_key:
        problems.append("INTEGRATION_ENCRYPTION_KEY must differ from SECRET_KEY.")
    framer = (env.get("FRAMER_WEBHOOK_SECRET") or "").strip()
    if framer and is_placeholder(framer):
        problems.append("FRAMER_WEBHOOK_SECRET must be empty or a real secret.")
    return problems


def main() -> int:
    problems = check_environment()
    if problems:
        for problem in problems:
            print(f"[preflight] ERROR: {problem}", file=sys.stderr)
        return 1
    for warning in check_flag_combinations():
        print(f"[preflight] WARNING: {warning}", file=sys.stderr)
    print("[preflight] Environment OK.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
