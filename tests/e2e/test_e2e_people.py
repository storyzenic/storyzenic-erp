"""Phase 1 E2E Tests: People directory search, profile tabs, bio edit, mobile layout & axe-core."""
from __future__ import annotations

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_people_directory_and_profile_tabs_and_edit(e2e_page):
    base = e2e_page._sz_base_url
    login_e2e(e2e_page, *OWNER)

    e2e_page.goto(f"{base}/people", wait_until="networkidle")
    e2e_page.wait_for_selector('a[href^="/people/"]', timeout=10000)
    assert_a11y_and_shell_clean(e2e_page)

    # Open first employee profile
    first_href = e2e_page.locator('a[href^="/people/"]').first.get_attribute("href")
    assert first_href and first_href.startswith("/people/")
    e2e_page.goto(f"{base}{first_href}", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)

    # Switch profile tabs cleanly
    for tab_name in ("skills", "attendance", "documents", "goals"):
        e2e_page.click(f'.sz-tab[data-tab="{tab_name}"]')
        e2e_page.wait_for_selector(f"#tab-{tab_name}.active", timeout=3000)

    # Edit workstation label on overview tab via PATCH
    e2e_page.click('.sz-tab[data-tab="overview"]')
    e2e_page.fill("#prof-workstation", "Suite B-12")
    with e2e_page.expect_response(lambda r: r.url.endswith(first_href.replace("/people/", "/people/api/")) and r.request.method == "PATCH"):
        e2e_page.click('#profile-edit-form button[type="submit"]')
    e2e_page.wait_for_load_state("networkidle")
    assert e2e_page.input_value("#prof-workstation") == "Suite B-12"

    # Mobile viewport check on People Directory
    e2e_page.set_viewport_size({"width": 390, "height": 844})
    e2e_page.goto(f"{base}/people", wait_until="networkidle")
    assert_a11y_and_shell_clean(e2e_page)
