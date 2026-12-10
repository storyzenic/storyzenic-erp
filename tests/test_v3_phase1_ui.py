"""ERP v3 Phase 1: UI template, flag parity, CSP/nonce, contrast, /time & /capacity tests."""
from __future__ import annotations

import re
from pathlib import Path

from tests.conftest import login_as
from tests.v3p0_support import EDITOR, OWNER, PM

ROOT = Path(__file__).resolve().parents[1]

INLINE_HANDLER_RE = re.compile(
    r"""(?<=[\s'"])on(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|keypress|mouse\w+|dblclick)=["']""",
    re.I,
)

TEN_STATUSES = (
    "to_do",
    "awaiting_assets",
    "in_progress",
    "in_review",
    "in_revision",
    "delivered",
    "client_feedback",
    "completed",
    "rejected",
    "on_hold",
)

CHIP_TOKEN_PAIRS = (
    ("--st-todo-chip-bg", "--st-todo-chip-fg"),
    ("--st-awaiting-chip-bg", "--st-awaiting-chip-fg"),
    ("--st-progress-chip-bg", "--st-progress-chip-fg"),
    ("--st-review-chip-bg", "--st-review-chip-fg"),
    ("--st-revision-chip-bg", "--st-revision-chip-fg"),
    ("--st-delivered-chip-bg", "--st-delivered-chip-fg"),
    ("--st-feedback-chip-bg", "--st-feedback-chip-fg"),
    ("--st-completed-chip-bg", "--st-completed-chip-fg"),
    ("--st-rejected-chip-bg", "--st-rejected-chip-fg"),
)


def _assert_clean_csp_and_no_inline_handlers(resp) -> str:
    html = resp.get_data(as_text=True)
    assert not INLINE_HANDLER_RE.search(html), "inline on*= handler found in rendered HTML"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src-attr 'none'" in csp
    header_nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    for tag in re.findall(r"<script\b[^>]*>", html, flags=re.I):
        if re.search(r"\bsrc=", tag, flags=re.I):
            continue
        assert f'nonce="{header_nonce}"' in tag, f"inline script missing response nonce: {tag}"
    return html


def _rel_lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    vals = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(c1: str, c2: str) -> float:
    l1, l2 = _rel_lum(c1), _rel_lum(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_phase1_static_templates_and_js_have_zero_inline_handlers():
    for tpl in ("production.html", "time.html", "capacity.html", "settings.html", "base.html"):
        text = (ROOT / "templates" / tpl).read_text(encoding="utf-8")
        assert not INLINE_HANDLER_RE.search(text), tpl

    for js_name in ("board-v3.js", "time-v3.js", "workload-v3.js"):
        js_text = (ROOT / "static" / "js" / js_name).read_text(encoding="utf-8")
        assert not INLINE_HANDLER_RE.search(js_text), js_name
        assert "eval(" not in js_text and "new Function" not in js_text, js_name


def test_board_v3_status_chips_pass_wcag_aa_contrast_in_both_themes():
    css = (ROOT / "static" / "css" / "board-v3.css").read_text(encoding="utf-8")
    dark_block = css.split("html[data-theme=\"light\"]")[0]
    light_block = css.split("html[data-theme=\"light\"]")[1].split("/* Status Chips")[0]

    for theme_name, block in (("dark", dark_block), ("light", light_block)):
        vars_map = dict(re.findall(r"(--st-[a-z0-9-]+)\s*:\s*(#[0-9A-Fa-f]{6})\s*;", block))
        for bg_tok, fg_tok in CHIP_TOKEN_PAIRS:
            assert bg_tok in vars_map and fg_tok in vars_map, (theme_name, bg_tok, fg_tok)
            ratio = _contrast_ratio(vars_map[bg_tok], vars_map[fg_tok])
            assert ratio >= 4.5, f"{theme_name} {bg_tok}/{fg_tok} contrast {ratio:.2f} < 4.5"

        # Outline chip (on_hold) against theme surface
        surface_hex = "#0F1218" if theme_name == "dark" else "#FFFFFF"
        hold_fg = vars_map["--st-hold-chip-fg"]
        assert _contrast_ratio(surface_hex, hold_fg) >= 4.5, f"{theme_name} on_hold contrast < 4.5"


def test_production_legacy_flag_preserves_v2_board(client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "legacy")
    login_as(client, *OWNER)

    resp = client.get("/production")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert 'data-tab="kanban"' in html
    assert "Deliverable Templates" in html
    assert "sz-b3-root" not in html
    assert "board-v3.css" not in html
    assert "board-v3.js" not in html


def test_production_v3_flag_renders_10_status_board_and_task_view(client, monkeypatch):
    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    login_as(client, *PM)

    resp = client.get("/production")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert "sz-b3-root" in html
    assert "board-v3.css" in html
    assert "board-v3.js" in html
    assert "b3-task-modal" in html
    assert "b3-transition-modal" in html
    assert "sz-b3-bulk-bar" in html
    for status_key in TEN_STATUSES:
        assert f'data-col-status="{status_key}"' in html
    assert 'data-col-status="completed"' in html and "sz-b3-col-collapsed" in html
    assert 'data-col-status="rejected"' in html


def test_time_page_renders_v3_tabs_and_preserves_v2_controls(client):
    login_as(client, *PM)
    pm_resp = client.get("/time")
    assert pm_resp.status_code == 200
    pm_html = _assert_clean_csp_and_no_inline_handlers(pm_resp)
    assert "sz-time-v3-root" in pm_html
    assert "board-v3.css" in pm_html
    assert "time-v3.js" in pm_html
    assert 'data-time-tab="my-week"' in pm_html
    assert 'data-time-tab="team"' in pm_html
    assert 'data-time-tab="reports"' in pm_html
    assert "time-edit-modal" in pm_html
    assert "manual-time-form" in pm_html

    # Editor without time.approve does not see Team tab
    login_as(client, *EDITOR)
    ed_resp = client.get("/time")
    assert ed_resp.status_code == 200
    ed_html = _assert_clean_csp_and_no_inline_handlers(ed_resp)
    assert 'data-time-tab="my-week"' in ed_html
    assert 'data-time-tab="team"' not in ed_html


def test_capacity_page_renders_workload_v3_matrix_and_banner(client):
    login_as(client, *PM)
    resp = client.get("/capacity")
    assert resp.status_code == 200
    html = _assert_clean_csp_and_no_inline_handlers(resp)
    assert "sz-wl-v3-root" in html
    assert "board-v3.css" in html
    assert "workload-v3.js" in html
    assert "Who can take the next video, who is overloaded this week, and how much new client work we can accept." in html
    assert 'data-wl-mode="2w"' in html
    assert 'data-wl-mode="8w"' in html
    assert "sz-wl-tray" in html
    assert "sz-wl-footer" in html
    assert "wl-cap-modal" in html


def test_settings_work_config_tab_gated_by_board_v3_flag(client, monkeypatch):
    login_as(client, *OWNER)

    monkeypatch.setenv("BOARD_STATUS_MODEL", "legacy")
    leg = client.get("/settings")
    assert leg.status_code == 200
    leg_html = _assert_clean_csp_and_no_inline_handlers(leg)
    assert 'data-stab="work-config"' not in leg_html

    monkeypatch.setenv("BOARD_STATUS_MODEL", "v3")
    v3 = client.get("/settings")
    assert v3.status_code == 200
    v3_html = _assert_clean_csp_and_no_inline_handlers(v3)
    assert 'data-stab="work-config"' in v3_html
    assert "data-ws-save=" in v3_html
    assert "data-wt-save=" in v3_html
    assert "data-st-save=" in v3_html

