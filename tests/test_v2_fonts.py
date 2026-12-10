"""Phase 1 Exit Test: Self-hosted fonts integrity, CSP enforcement, and zero Google Fonts references."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_self_hosted_font_manifest_hashes_match():
    manifest = (ROOT / "static" / "fonts" / "MANIFEST.md").read_text(encoding="utf-8")
    entries = re.findall(r"\|\s*`(static/fonts/[^`]+)`\s*\|[^|]+\|[^|]+\|[^|]+\|\s*`([0-9a-f]{64})`\s*\|", manifest)
    assert len(entries) >= 9, f"Expected all font + OFL entries in MANIFEST.md, got {len(entries)}"
    for rel_path, expected_sha in entries:
        fpath = ROOT / rel_path
        assert fpath.is_file(), f"Missing self-hosted font asset: {rel_path}"
        actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"Checksum mismatch for {rel_path}: {actual_sha} != {expected_sha}"


def test_zero_external_font_cdns_and_strict_csp(client):
    for folder in ("app", "templates", "static/css", "static/js"):
        for f in (ROOT / folder).rglob("*"):
            if f.is_file() and f.suffix in {".py", ".html", ".css", ".js"}:
                txt = f.read_text(encoding="utf-8", errors="replace")
                assert "fonts.googleapis.com" not in txt, f"External font link in {f}"
                assert "fonts.gstatic.com" not in txt, f"External font CDN in {f}"

    caddy = (ROOT / "Caddyfile").read_text(encoding="utf-8")
    assert "fonts.googleapis.com" not in caddy and "fonts.gstatic.com" not in caddy
    assert "font-src 'self'" in caddy

    resp = client.get("/login")
    assert resp.status_code == 200
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "font-src 'self'" in csp
    assert "fonts.googleapis.com" not in csp and "fonts.gstatic.com" not in csp
    html = resp.get_data(as_text=True)
    assert "/static/fonts/inter/InterVariable-latin.woff2" in html
