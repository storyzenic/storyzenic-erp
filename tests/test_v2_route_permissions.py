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
        "integrations.webhook_slack_interactive",
        "integrations.webhook_slack_events",
        "integrations.webhook_telegram_events",
        "integrations.review_webhook",
        "integrations.framer_webhook",
        "integrations.attendance_push",
        "integrations.webhook_clickup_events",
        "integrations.webhook_generic_inbound",
        "mcp.mcp_rpc",
        "settings_hub.settings_home",
        "settings_hub.settings_export_json",
    }
)

RECENT_AUTH_REQUIRED_PATHS = frozenset(
    {
        ("POST", "/people/api/<int:employee_id>/identity-docs"),
        ("GET", "/people/api/<int:employee_id>/identity-docs/<int:doc_id>/reveal"),
        ("POST", "/people/api/<int:employee_id>/payout-methods"),
        ("POST", "/settings/api/roles"),
        ("PUT", "/settings/api/roles/<int:role_id>/permissions"),
        ("POST", "/settings/api/roles/<int:role_id>/archive"),
        ("PUT", "/settings/api/users/<int:user_id>/role"),
        ("PUT", "/settings/api/users/<int:user_id>/overrides"),
        # Phase 2 R routes
        ("PATCH", "/attendance/api/channels/<int:channel_id>"),
        ("POST", "/attendance/api/identities"),
        ("POST", "/attendance/api/outages"),
        ("POST", "/attendance/api/holidays/emergency"),
        ("POST", "/attendance/api/late-explanations/<int:exp_id>/decide"),
        ("POST", "/attendance/api/overtime/<int:cand_id>/decide"),
        ("POST", "/attendance/api/overtime/bulk-decide"),
        ("POST", "/attendance/api/off-day-awards/<int:award_id>/verify"),
        ("POST", "/people/api/red-flags"),
        ("POST", "/people/api/red-flags/<int:flag_id>/confirm"),
        ("POST", "/people/api/red-flags/<int:flag_id>/unblock"),
        ("POST", "/people/api/red-flags/<int:flag_id>/void"),
        ("POST", "/settings/api/hr/policy-versions"),
        # Phase 3 R routes
        ("POST", "/payroll/api/runs/<int:run_id>/rebuild"),
        ("POST", "/payroll/api/runs/<int:run_id>/verify"),
        ("POST", "/payroll/api/holds/<int:hold_id>/pay"),
        # Phase 4 R routes
        ("POST", "/integrations/api/inbound-webhooks"),
        ("POST", "/integrations/api/inbound-webhooks/<int:ep_id>/rotate"),
        ("POST", "/integrations/api/clickup/bindings"),
        ("PATCH", "/integrations/api/clickup/bindings/<int:binding_id>"),
        # Phase 5 R routes
        ("POST", "/crm/api/organizations/<int:org_id>/merge"),
        ("POST", "/outreach/api/mailboxes"),
        ("PATCH", "/outreach/api/mailboxes/<int:mailbox_id>"),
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
    p_missing = [
        item
        for item in missing
        if item[0].startswith(("/people", "/attendance", "/payroll", "/settings/roles", "/settings/api/roles", "/settings/api/users", "/settings/api/hr"))
    ]
    assert p_missing == [], f"Unannotated Phase 1/2/3 routes: {p_missing}"


def test_phase1_and_2_sensitive_routes_carry_require_recent_auth(app):
    rules_by_method_path = {}
    for rule in app.url_map.iter_rules():
        for m in rule.methods:
            rules_by_method_path[(m, rule.rule)] = rule.endpoint
    for method, path in RECENT_AUTH_REQUIRED_PATHS:
        ep = rules_by_method_path.get((method, path))
        assert ep is not None, f"Missing expected route: {method} {path}"
        fn = app.view_functions[ep]
        assert _has_attr_in_chain(fn, "_sz_recent_auth"), f"Route {method} {path} ({ep}) missing @require_recent_auth"
