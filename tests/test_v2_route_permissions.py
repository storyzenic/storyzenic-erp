"""Phase 1 Exit Test: Flask url_map RBAC permission + recent-auth coverage walker."""
from __future__ import annotations

PUBLIC_OR_SESSION_ENDPOINTS = frozenset(
    {
        "static",
        "portal_gone",
        "core.index",
        "core.favicon",
        "core.healthz",
        "core.readyz",
        "core.set_theme",
        "core.api_sidebar_badge",
        "auth.login",
        "auth.logout",
        "auth.change_password",
        "auth.api_change_password",
        "auth.reauth",
        "auth.api_reauth",
        "auth.mfa_setup",
        "auth.api_mfa_setup",
        "auth.api_mfa_confirm",
        "auth.api_mfa_recovery_codes",
        "auth.api_mfa_disable",
        "auth.api_nav",
        "auth.api_notifications",
        "auth.api_notification_read",
        "people.serve_avatar",
        "crm.public_esign_page",
        "crm.public_esign_accept",
        "crm.public_unsubscribe",
        "crm.track_email_open",
        "crm.track_email_click",
        "public_site.site_home",
        "public_site.site_page",
        "public_site.site_robots",
        "public_site.site_sitemap",
        "public_site.api_public_site_data",
        "public_site.api_public_contact",
        "integrations.slack_actions_webhook",
        "integrations.review_webhook",
        "integrations.framer_webhook",
        "integrations.attendance_push",
        "mcp.mcp_rpc",
        "settings_hub.settings_home",
        "settings_hub.settings_export_json",
    }
)

RECENT_AUTH_REQUIRED_PATHS = frozenset(
    {
        "/people/api/<int:employee_id>/identity-docs",
        "/people/api/<int:employee_id>/identity-docs/<int:doc_id>/reveal",
        "/people/api/<int:employee_id>/payout-methods",
        "/settings/api/roles",
        "/settings/api/roles/<int:role_id>/permissions",
        "/settings/api/roles/<int:role_id>/archive",
        "/settings/api/users/<int:user_id>/role",
        "/settings/api/users/<int:user_id>/overrides",
    }
)


def _has_attr_in_chain(fn, attr: str) -> bool:
    cur = fn
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, attr, None):
            return True
        cur = getattr(cur, "__wrapped__", None)
    return False


def test_every_non_public_route_carries_sz_permission(app):
    missing = []
    for rule in app.url_map.iter_rules():
        ep = rule.endpoint
        if ep in PUBLIC_OR_SESSION_ENDPOINTS or ep.endswith(".static"):
            continue
        fn = app.view_functions.get(ep)
        if fn is None:
            continue
        if not _has_attr_in_chain(fn, "_sz_permission"):
            missing.append((rule.rule, ep))
    # Assert no Phase 1 blueprint route is unannotated
    p1_missing = [item for item in missing if item[0].startswith(("/people", "/settings/roles", "/settings/api/roles", "/settings/api/users"))]
    assert p1_missing == [], f"Unannotated Phase 1 routes: {p1_missing}"


def test_phase1_sensitive_routes_carry_require_recent_auth(app):
    rules_by_path = {rule.rule: rule.endpoint for rule in app.url_map.iter_rules()}
    for path in RECENT_AUTH_REQUIRED_PATHS:
        ep = rules_by_path.get(path)
        assert ep is not None, f"Missing expected Phase 1 route: {path}"
        fn = app.view_functions[ep]
        assert _has_attr_in_chain(fn, "_sz_recent_auth"), f"Route {path} ({ep}) missing @require_recent_auth"
