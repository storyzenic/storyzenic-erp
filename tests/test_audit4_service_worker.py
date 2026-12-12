"""Audit remediation round 4 (L4): the service worker loads, and keeps one version of each static file."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_header_comment_does_not_end_early():
    # "*/api/*" in the header closed the comment, so the script threw on load and the browser never registered it.
    source = (ROOT / "static" / "sw.js").read_text(encoding="utf-8")
    assert re.sub(r"/\*.*?\*/", "", source, count=1, flags=re.S).lstrip().startswith("'use strict';")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_service_worker_keeps_one_version_per_file():
    out = subprocess.run(["node", str(ROOT / "tests/js/sw_prune.js"), str(ROOT / "static/sw.js")], check=True, capture_output=True, text=True)
    assert json.loads(out.stdout) == ["/static/css/brand.css?v=2", "/static/css/v3-mobile.css?v=1"]
