"""ERP v3 Phase 6: Responsive 375px Mobile Polish, Bottom Nav, PWA Shell & CSP Tests."""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests.conftest import login_as
from tests.v3p0_support import BD, EDITOR, OWNER, PM

ROOT = Path(__file__).resolve().parents[1]

INLINE_HANDLER_RE = re.compile(
    r"""(?<=[\s'"])on(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|keypress|mouse\w+|dblclick)=["']""",
    re.I,
)

PHASE6_TEMPLATES = (
    "base.html",
    "production.html",
    "time.html",
    "admin.html",
    "attendance.html",
    "crm_pipeline.html",
    "overview.html",
    "inbox.html",
)

CORE_MOBILE_ROUTES = (
    "/",
    "/overview",
    "/production",
    "/time",
    "/admin",
    "/attendance",
    "/crm/pipeline",
    "/inbox",
)


def _assert_clean_csp_and_no_inline_handlers(resp) -> str:
    html = resp.get_data(as_text=True)
    html_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    assert not INLINE_HANDLER_RE.search(html_no_scripts), "inline on*= handler found in rendered HTML"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src-attr 'none'" in csp
    header_nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    for tag in re.findall(r"<script\b[^>]*>", html, flags=re.I):
        if re.search(r"\bsrc=", tag, flags=re.I):
            continue
        assert f'nonce="{header_nonce}"' in tag, f"inline script missing response nonce: {tag}"
    return html


def test_phase6_templates_and_js_have_zero_inline_handlers():
    for tpl in PHASE6_TEMPLATES:
        text = (ROOT / "templates" / tpl).read_text(encoding="utf-8")
        no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.S | re.I)
        assert not INLINE_HANDLER_RE.search(no_scripts), tpl

    for js_name in ("v3-mobile.js", "../sw.js"):
        js_path = (ROOT / "static" / "js" / js_name).resolve()
        js_text = js_path.read_text(encoding="utf-8")
        assert not INLINE_HANDLER_RE.search(js_text), js_name
        assert "eval(" not in js_text and "new Function" not in js_text


def test_mobile_css_has_breakpoints_table_cards_tap_targets_and_reduced_motion():
    css = (ROOT / "static" / "css" / "v3-mobile.css").read_text(encoding="utf-8")
    assert "@media (max-width: 1024px)" in css
    assert "@media (max-width: 640px)" in css
    assert "min-height: 44px" in css
    assert "min-width: 44px" in css
    assert "overflow-x: clip" in css
    assert ".sz-mobile-bottom-nav" in css
    assert "data-label" in css
    assert "prefers-reduced-motion: reduce" in css
    assert 'html[data-theme="light"]' in css


def test_pwa_manifest_valid_and_icons_exist(client):
    resp = client.get("/static/manifest.webmanifest")
    assert resp.status_code == 200
    data = json.loads(resp.get_data(as_text=True))

    assert data["name"] == "StoryZenic Digital ERP"
    assert data["short_name"] == "StoryZenic"
    assert data["start_url"] == "/"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#090b0f"
    assert data["background_color"] == "#090b0f"

    icons = data.get("icons") or []
    assert len(icons) >= 1
    for ic in icons:
        src = ic.get("src", "")
        assert src.startswith("/static/"), f"Icon must be under /static/: {src}"
        rel_path = src.removeprefix("/")
        assert (ROOT / rel_path).is_file(), f"Manifest icon missing on disk: {rel_path}"
        r_icon = client.get(src)
        assert r_icon.status_code == 200, src


def test_service_worker_caches_static_shell_only_and_bypasses_api_and_html(client):
    resp = client.get("/static/sw.js")
    assert resp.status_code == 200
    sw = resp.get_data(as_text=True)

    # Precache entries must all be static assets present on disk (no HTML, no /api/).
    precache_urls = re.findall(r"'(/static/[^']+)'", sw)
    assert len(precache_urls) >= 5
    for asset_url in precache_urls:
        assert "/api/" not in asset_url
        assert (ROOT / asset_url.removeprefix("/")).is_file(), f"Missing precache asset: {asset_url}"

    # Explicit network-only guards: non-GET, /api/*, HTML navigations/documents, and text/html responses.
    assert "request.method !== 'GET'" in sw
    assert "indexOf('/api/')" in sw
    assert "request.mode === 'navigate'" in sw
    assert "request.destination === 'document'" in sw
    assert "indexOf('text/html')" in sw
    assert "p.indexOf('/static/') !== 0" in sw
    assert "p === '/static/sw.js'" in sw


def test_pwa_links_and_bottom_nav_on_authenticated_pages_and_absent_on_login(client, monkeypatch):
    # Unauthenticated login page must not expose authenticated bottom navigation.
    r_login = client.get("/login")
    assert r_login.status_code == 200
    login_html = _assert_clean_csp_and_no_inline_handlers(r_login)
    assert "sz-mobile-bottom-nav" not in login_html

    # Authenticated pages render manifest, mobile assets, bottom nav, and More drawer cleanly in both v2 and v3.
    for mode in ("v2", "v3"):
        monkeypatch.setenv("QUICK_WINS_V3", "on" if mode == "v3" else "off")
        monkeypatch.setenv("BOARD_STATUS_MODEL", "v3" if mode == "v3" else "legacy")
        monkeypatch.setenv("CRM_UI", mode)
        login_as(client, *OWNER)

        for path in CORE_MOBILE_ROUTES:
            resp = client.get(path)
            assert resp.status_code == 200, (mode, path)
            html = _assert_clean_csp_and_no_inline_handlers(resp)
            assert "manifest.webmanifest" in html
            assert "css/v3-mobile.css" in html
            assert "js/v3-mobile.js" in html
            assert 'id="sz-mobile-bottom-nav"' in html
            assert 'id="sz-mobile-more-drawer"' in html
            assert 'id="sz-mobile-more-btn"' in html
            assert 'data-mnav="home"' in html
            assert 'data-mnav="tasks"' in html
            assert 'data-mnav="inbox"' in html
            assert 'data-mnav="time"' in html

        # Inbox script block must actually be rendered (regression guard for {% block extra_scripts %}).
        inbox_html = client.get("/inbox").get_data(as_text=True)
        assert "inbox-mark-all-btn" in inbox_html
        assert "/inbox/api/notifications/read" in inbox_html


def test_mobile_bottom_nav_and_more_drawer_respect_role_permissions(client):
    # Editor has production + inbox + time, no overview (Home points to '/'), no accounting in More.
    login_as(client, *EDITOR)
    ed_html = client.get("/").get_data(as_text=True)
    assert 'id="sz-mobile-bottom-nav"' in ed_html
    assert 'href="/"' in ed_html
    assert 'data-mnav="tasks"' in ed_html
    assert 'data-mnav="inbox"' in ed_html
    assert 'data-mnav="time"' in ed_html
    assert 'href="/accounting"' not in ed_html

    # BD has inbox + CRM in More drawer, no production/time/accounting.
    login_as(client, *BD)
    bd_html = client.get("/").get_data(as_text=True)
    assert 'id="sz-mobile-bottom-nav"' in bd_html
    assert 'data-mnav="inbox"' in bd_html
    assert 'data-mnav="tasks"' not in bd_html
    assert 'href="/crm"' in bd_html
    assert 'href="/accounting"' not in bd_html

    # PM sees all 5 bottom nav items and attendance/leave quick actions.
    login_as(client, *PM)
    att_html = _assert_clean_csp_and_no_inline_handlers(client.get("/attendance"))
    assert "/leave-calendar" in att_html
    assert 'data-action="goto-late-exp"' in att_html
    admin_html = _assert_clean_csp_and_no_inline_handlers(client.get("/admin"))
    assert 'id="tab-approvals"' in admin_html
    assert 'data-label="Code"' in admin_html
    assert 'data-label="ID"' in (ROOT / "templates" / "admin.html").read_text(encoding="utf-8")
