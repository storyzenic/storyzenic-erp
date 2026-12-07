"""Phase 1 E2E Tests: Super Admin Role Builder matrix, role creation/clone, preview, archive & a11y."""
from __future__ import annotations

import uuid

from tests.e2e.conftest import assert_a11y_and_shell_clean, login_e2e

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")


def test_role_builder_ui_preview_create_and_archive(e2e_page):
    base = e2e_page._sz_base_url
    login_e2e(e2e_page, *OWNER)

    e2e_page.goto(f"{base}/settings/roles", wait_until="networkidle")
    e2e_page.wait_for_selector("#role-matrix-table", timeout=10000)
    assert_a11y_and_shell_clean(e2e_page)

    # Preview currently selected role
    e2e_page.click("#btn-preview-role")
    e2e_page.wait_for_selector("#preview-banner", state="visible", timeout=5000)
    summary_text = e2e_page.text_content("#preview-summary") or ""
    assert "Sidebar modules" in summary_text
    assert "undefined" not in summary_text
    e2e_page.click("#btn-close-preview")

    # Create custom cloned role via UI modal
    role_code = f"e2e_role_{uuid.uuid4().hex[:5]}"
    role_name = f"E2E Role {role_code[-5:]}"
    e2e_page.click('button[data-modal-open="create-role-modal"]')
    e2e_page.wait_for_selector("#create-role-modal.open")
    e2e_page.fill("#new-role-code", role_code)
    e2e_page.fill("#new-role-name", role_name)
    with e2e_page.expect_navigation(wait_until="networkidle"):
        e2e_page.click('#create-role-form button[type="submit"]')

    # Select newly created role and archive it via UI
    new_val = e2e_page.evaluate(
        """(code) => {
            const sel = document.getElementById('role-selector');
            const opt = Array.from(sel.options).find(o => o.dataset.code === code);
            return opt ? opt.value : null;
        }""",
        role_code,
    )
    assert new_val is not None
    e2e_page.select_option("#role-selector", new_val)
    with e2e_page.expect_navigation(wait_until="networkidle"):
        e2e_page.click("#btn-archive-role")
    assert_a11y_and_shell_clean(e2e_page)
