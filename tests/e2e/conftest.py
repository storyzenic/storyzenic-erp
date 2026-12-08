"""Playwright E2E harness for StoryZenic Digital ERP v2.0 (live local server, axe-core, origin audit)."""
from __future__ import annotations

import threading
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[2]
AXE_PATH = ROOT / "tests" / "e2e" / "vendor" / "axe.min.js"


@pytest.fixture(scope="session")
def e2e_server_url(app):
    """Serve the Flask test app over HTTP on 127.0.0.1 with an ephemeral port."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture(scope="session")
def _pw_browser():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def e2e_page(_pw_browser, e2e_server_url):
    """Fresh Chromium context & page with console error + third-party origin tracking."""
    context = _pw_browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page.set_default_timeout(60000)
    page.set_default_navigation_timeout(60000)
    page.add_init_script(path=str(AXE_PATH))
    console_errors: list[str] = []
    third_party_urls: list[str] = []

    def _on_console(msg):
        if msg.type == "error":
            console_errors.append(msg.text)

    def _on_pageerror(err):
        console_errors.append(str(err))

    def _on_request(req):
        url = req.url
        if url.startswith(("data:", "blob:", "about:")):
            return
        parsed = urlparse(url)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            third_party_urls.append(url)

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("request", _on_request)
    page._sz_console_errors = console_errors  # type: ignore[attr-defined]
    page._sz_third_party_urls = third_party_urls  # type: ignore[attr-defined]
    page._sz_base_url = e2e_server_url  # type: ignore[attr-defined]

    try:
        yield page
    finally:
        context.close()


def login_e2e(page, email: str, password: str) -> None:
    base = page._sz_base_url
    page.goto(f"{base}/login", wait_until="networkidle")
    page.fill('input[name="email"]', email)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


def assert_a11y_and_shell_clean(page) -> None:
    assert page._sz_third_party_urls == [], f"Third-party network requests: {page._sz_third_party_urls}"
    assert page._sz_console_errors == [], f"Browser console/page errors: {page._sz_console_errors}"
    overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 1")
    assert not overflow, "Horizontal overflow detected on viewport"

    res = page.evaluate(
        """async () => {
            const out = await axe.run(document, { runOnly: ['wcag2a', 'wcag2aa', 'wcag21aa'] });
            return out.violations
                .filter(v => v.impact === 'serious' || v.impact === 'critical')
                .map(v => ({
                    id: v.id,
                    impact: v.impact,
                    count: v.nodes.length,
                    help: v.help,
                    first_node: v.nodes[0] ? { html: v.nodes[0].html, target: v.nodes[0].target, summary: v.nodes[0].failureSummary } : null
                }));
        }"""
    )
    assert res == [], f"Serious/critical axe-core violations: {res}"
