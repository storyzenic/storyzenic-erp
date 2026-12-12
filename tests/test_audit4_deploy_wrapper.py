"""Audit remediation round 4, commit 5 (H5): sz-deploy keeps the rate-limited Caddy build and refuses a broken config."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_remediation2_e import _generate_deploy_wrapper

PROD = "compose -f docker-compose.prod.yml"
BOTH = f"{PROD} -f docker-compose.ratelimit.yml"
VALIDATE = "run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile"
UP = "up -d --build --remove-orphans"


@pytest.fixture
def deploy(tmp_path):
    """Run the generated wrapper against a fake checkout; docker, git and the file owner are stubbed."""
    app = tmp_path / "app"
    (app / "caddy" / "conf.d").mkdir(parents=True)
    for name in ("docker-compose.prod.yml", "Dockerfile", "docker-compose.ratelimit.yml", "Dockerfile.caddy"):
        (app / name).write_text("x\n", encoding="utf-8")
        (app / name).chmod(0o644)
    app.chmod(0o755)
    stubs, log = tmp_path / "bin", tmp_path / "docker.log"
    stubs.mkdir()
    for name, body in {
        "docker": f'[ "$1" = image ] || echo "$*" >> "{log}"\ncase "$*" in *validate*) exit "${{STUB_VALIDATE:-0}}";; esac',
        "git": "echo abc1234",
        "stat": 'case "$*" in *"${STUB_FOREIGN:-none}") echo 1000;; *) echo 0;; esac',
    }.items():
        (stubs / name).write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        (stubs / name).chmod(0o755)
    wrapper = _generate_deploy_wrapper(tmp_path, str(app))
    wrapper.write_text(wrapper.read_text().replace("/usr/bin/docker", str(stubs / "docker")).replace("/usr/bin/git", str(stubs / "git")))

    def run(**env):
        proc = subprocess.run(["bash", str(wrapper)], env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", **env}, capture_output=True, text=True)
        return proc, (log.read_text().splitlines() if log.exists() else [])

    return run, app


def _enable(app: Path) -> Path:
    conf = app / "caddy" / "conf.d" / "ratelimit.caddy"
    conf.write_text("route { }\n", encoding="utf-8")
    conf.chmod(0o644)
    return conf


def test_stock_deploy_validates_caddy_then_starts(deploy):
    run, _ = deploy
    proc, calls = run()
    assert proc.returncode == 0, proc.stderr
    assert calls == [f"{PROD} {VALIDATE}", f"{PROD} {UP}"]


def test_active_rate_limit_uses_the_override_for_every_step(deploy):
    run, app = deploy
    _enable(app)
    proc, calls = run()
    assert proc.returncode == 0, proc.stderr
    assert calls == [f"{BOTH} build caddy", f"{BOTH} {VALIDATE}", f"{BOTH} {UP}"]


def test_refused_caddy_config_stops_before_anything_restarts(deploy):
    run, _ = deploy
    proc, calls = run(STUB_VALIDATE="1")
    assert proc.returncode != 0 and "nothing was restarted" in proc.stderr
    assert not any(UP in call for call in calls)


def test_override_files_follow_the_root_ownership_rule(deploy):
    run, app = deploy
    conf = _enable(app)
    proc, calls = run(STUB_FOREIGN="Dockerfile.caddy")
    assert proc.returncode != 0 and "Dockerfile.caddy" in proc.stderr and calls == []
    conf.chmod(0o666)
    proc, calls = run()
    assert proc.returncode != 0 and "ratelimit.caddy" in proc.stderr and calls == []


def test_hsts_covers_subdomains_on_the_erp_domain_only():
    # L8: includeSubDomains on the public marketing domain would force HTTPS on every other host under it.
    caddy = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text(encoding="utf-8")
    shared, rest = caddy.split("\n{$APP_DOMAIN} {", 1)
    erp, public = rest.split("\n{$PUBLIC_SITE_DOMAIN}, www.{$PUBLIC_SITE_DOMAIN} {", 1)
    assert "Strict-Transport-Security" not in shared
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains"' in erp
    assert 'Strict-Transport-Security "max-age=31536000"' in public and "includeSubDomains" not in public
