"""Phase 1 E2E Tests: Design system shell, sidebar, Ctrl+K palette, mobile viewport & /portal 410."""
from __future__ import annotations

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_shell_navigation_palette_sidebar_and_portal_410(e2e_page):
    base = e2e_page._sz_base_url

    # 1. Retired portal returns 410 without third-party errors
    resp_portal = e2e_page.goto(f"{base}/portal", wait_until="domcontentloaded")
    assert resp_portal is not None and resp_portal.status == 410
    # 410 status emits a Chromium resource error line; clear before verifying app shell cleanliness
    e2e_page._sz_console_errors.clear()

    # 2. Login on Desktop (1280x800) & wait for dynamic sidebar nav hydration
    login_e2e(e2e_page, *OWNER)
    e2e_page.wait_for_selector("a.br-nav-item[href='/people']", timeout=10000)
    assert_a11y_and_shell_clean(e2e_page)

    # 3. Toggle sidebar mini via `[` shortcut & toggle back
    e2e_page.keyboard.press("[")
    assert e2e_page.evaluate("() => document.body.classList.contains('br-side-mini')") is True
    e2e_page.keyboard.press("[")
    assert e2e_page.evaluate("() => document.body.classList.contains('br-side-mini')") is False

    # 4. Open Ctrl+K command palette, test @ people prefix, close with Esc
    e2e_page.keyboard.press("Control+k")
    e2e_page.wait_for_selector("#sz-cmd-modal.open")
    e2e_page.fill("#sz-cmd-input", "@editor")
    e2e_page.wait_for_timeout(300)
    e2e_page.wait_for_selector("#sz-cmd-results .sz-cmd-item", timeout=5000)
    e2e_page.keyboard.press("Escape")

    # 5. Mobile viewport (390x844) layout + axe-core + zero horizontal overflow
    e2e_page.set_viewport_size({"width": 390, "height": 844})
    e2e_page.reload(wait_until="networkidle")
    e2e_page.wait_for_selector("a.br-nav-item[href='/people']", timeout=10000)
    assert_a11y_and_shell_clean(e2e_page)
