"""Phase 1 Exit Test: Dynamic vs Legacy RBAC parity across seeded users, modules, overrides & grep checks."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from app.db import db_cursor, query_one
from app.permissions import decide
from app.rbac import _ROLE_CODE_TO_LEGACY_DESIG, legacy_decide
from app.utils import utc_now

ROOT = Path(__file__).resolve().parents[1]

STAFF_EMAILS = (
    "owner@storyzenic.com",
    "accounts@storyzenic.com",
    "pm@storyzenic.com",
    "editor@storyzenic.com",
    "bd@storyzenic.com",
)
LEGACY_MODULES = (
    "dashboard", "clients", "crm", "production", "assets", "attendance",
    "leave", "payroll", "accounting", "expenses", "subscriptions", "time",
    "bi", "wiki", "automations", "integrations", "settings", "admin",
)
LEGACY_ACTIONS = ("view", "create", "edit", "approve")


def _load_auth_user(email: str) -> dict:
    return query_one(
        """
        SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa, r.archived_at AS role_archived_at
        FROM users u
        LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.email = %s
        """,
        (email,),
    )


def test_dynamic_engine_matches_legacy_matrix_for_all_staff(app):
    with app.app_context():
        for email in STAFF_EMAILS:
            user = _load_auth_user(email)
            assert user is not None and user["role_id"] is not None
            legacy_user = {**user, "designation_code": _ROLE_CODE_TO_LEGACY_DESIG.get(user["role_code"], "")}
            for mod in LEGACY_MODULES:
                for act in LEGACY_ACTIONS:
                    old_ok = legacy_decide(legacy_user, mod, act).allowed
                    new_dec = decide(user, mod, act)
                    assert new_dec.allowed == old_ok, (
                        f"Parity mismatch for {email} ({user['role_code']}) on {mod}.{act}: "
                        f"legacy={old_ok}, dynamic={new_dec}"
                    )


def test_override_deny_beats_role_grant_and_expired_override_is_ignored(app):
    with app.app_context():
        pm = _load_auth_user("pm@storyzenic.com")
        assert decide(pm, "crm", "view").allowed is True
        future = utc_now() + timedelta(days=2)
        past = utc_now() - timedelta(minutes=5)
        try:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO user_permission_overrides (user_id, module_key, action, effect, reason, granted_by, expires_at)
                    VALUES (%s, 'crm', 'view', 'deny', 'Parity deny probe', 1, %s)
                    ON CONFLICT (user_id, module_key, action)
                    DO UPDATE SET effect = 'deny', expires_at = EXCLUDED.expires_at
                    """,
                    (pm["id"], future),
                )
            assert decide(pm, "crm", "view").allowed is False

            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    UPDATE user_permission_overrides SET expires_at = %s
                    WHERE user_id = %s AND module_key = 'crm' AND action = 'view'
                    """,
                    (past, pm["id"]),
                )
            assert decide(pm, "crm", "view").allowed is True
        finally:
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM user_permission_overrides WHERE user_id = %s AND module_key = 'crm' AND action = 'view'", (pm["id"],))


def test_ci_grep_no_legacy_rbac_checks_outside_rbac_py():
    for f in (ROOT / "app").rglob("*.py"):
        rel = f.relative_to(ROOT).as_posix()
        txt = f.read_text(encoding="utf-8")
        if rel != "app/rbac.py":
            assert "require_roles(" not in txt, f"Found forbidden require_roles( in {rel}"
        if rel not in ("app/rbac.py", "app/permissions.py"):
            assert "designation_code" not in txt, f"Found forbidden designation_code in {rel}"
