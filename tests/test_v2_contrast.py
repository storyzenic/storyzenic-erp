"""Phase 1 Exit Test: WCAG AA contrast audit on dark and light CSS design tokens."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _parse_block_vars(css: str, selector_pattern: str) -> dict[str, str]:
    m = re.search(selector_pattern + r"\s*\{([^}]+)\}", css)
    assert m, f"Missing CSS block for {selector_pattern}"
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", m.group(1)))


def _hex_to_rgb(hex_val: str) -> tuple[float, float, float]:
    h = hex_val.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    assert len(h) == 6, f"Expected 6-digit hex color, got {hex_val!r}"
    return tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def _luminance(hex_val: str) -> float:
    def ch(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (_hex_to_rgb(hex_val))
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast(fg_hex: str, bg_hex: str) -> float:
    l1, l2 = _luminance(fg_hex), _luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_dark_and_light_palette_tokens_meet_wcag_aa():
    css = (ROOT / "static" / "css" / "brand.css").read_text(encoding="utf-8")
    dark = _parse_block_vars(css, r":root,\s*\[data-theme=\"dark\"\]")
    light = _parse_block_vars(css, r"\[data-theme=\"light\"\]")

    for mode, tokens in (("dark", dark), ("light", light)):
        for bg_key in ("--bg-canvas", "--bg-surface", "--bg-elevated"):
            bg = tokens[bg_key]
            for fg_key in ("--text-primary", "--text-secondary", "--text-muted"):
                ratio = _contrast(tokens[fg_key], bg)
                assert ratio >= 4.5, f"{mode} {fg_key} ({tokens[fg_key]}) on {bg_key} ({bg}) = {ratio:.2f} < 4.5"

        accent_ratio = _contrast(tokens["--brand-ink"], tokens["--brand-yellow"])
        assert accent_ratio >= 4.5, f"{mode} --brand-ink on --brand-yellow = {accent_ratio:.2f} < 4.5"

        for st in ("--st-ok", "--st-warn", "--st-danger", "--st-info"):
            st_ratio = _contrast(tokens[st], tokens["--bg-surface"])
            assert st_ratio >= 4.5, f"{mode} {st} ({tokens[st]}) on --bg-surface = {st_ratio:.2f} < 4.5"
