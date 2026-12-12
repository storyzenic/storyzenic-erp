"""Remediation tests for audit area C (attendance, K40 sync agent, calendar sync, worker, automation)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from app.blueprints import attendance as att
from app.db import db_cursor, query_all, query_one
from tests.conftest import login_as

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
BD = ("bd@storyzenic.com", "BD!2026")


def _hdr(csrf: str) -> dict:
    return {"X-CSRF-Token": csrf}


def _mk_device(app, name: str, tz: str = "Asia/Dhaka", token: str | None = None, ip: str = "192.168.50.10") -> tuple[int, str]:
    raw = token or ("t" * 40 + name.replace(" ", "")[:8])
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM devices WHERE name = %s", (name,))
            cur.execute(
                "INSERT INTO devices (name, ip_address, port, timezone, api_token_hash) VALUES (%s, %s, 4370, %s, %s) RETURNING id",
                (name, ip, tz, att.hash_device_token(raw)),
            )
            return cur.fetchone()["id"], raw


def _mk_employee(app, code: str, name: str, badge: str | None = None, mode: str = "device") -> int:
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM employees WHERE employee_code = %s", (code,))
            cur.execute(
                "INSERT INTO employees (employee_code, full_name, work_email, attendance_mode, device_user_id, start_date) VALUES (%s, %s, %s, %s, %s, '2026-01-01') RETURNING id",
                (code, name, f"{code.lower()}@example.test", mode, badge),
            )
            return cur.fetchone()["id"]


def _day(app, emp_id: int, d: str):
    with app.app_context():
        return query_one("SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp_id, d))


def _ingest(app, dev_id: int, punches: list[dict], drift: int = 0) -> dict:
    with app.app_context():
        dev = query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))
        return att.ingest_raw_punches(dev, punches, clock_drift_seconds=drift)


def _p(badge: str, local: str, status: int = 0, source: str = "zk_k40") -> dict:
    return {"device_user_id": badge, "punch_time_local": local, "raw_status": status, "source": source}


class _FakeConn:
    def __init__(self, attendance=None, users=None, dev_time=None):
        self.users, self.fingers, self.records = 2, 2, 2
        self._att = attendance or []
        self._users = users or []
        self._time = dev_time or datetime(2026, 12, 5, 10, 5, 0)
        self.calls: list[str] = []

    def disable_device(self):
        self.calls.append("disable")

    def enable_device(self):
        self.calls.append("enable")

    def disconnect(self):
        self.calls.append("disconnect")

    def read_sizes(self):
        return True

    def get_time(self):
        return self._time

    def get_device_name(self):
        return "K40"

    def get_serialnumber(self):
        return "SN1"

    def get_firmware_version(self):
        return "FW"

    def get_users(self):
        return self._users

    def get_attendance(self):
        return self._att


def _fake_zk(conn):
    fake = MagicMock()
    fake.return_value.connect.return_value = conn
    return fake


# ---------------------------------------------------------------- C-01 / C-04 / C-11


@pytest.mark.parametrize(
    "bad_ip",
    ["127.0.0.1;touch /tmp/x", "10.0.0.1 && id", "-oProxyCommand=x", "$(id)", "a`b`", "127.0.0.1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "a b", ""],
)
def test_c01_device_ip_rejected_on_create_and_update(client, bad_ip):
    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C01 Bad", "ip_address": bad_ip})
    assert r.status_code == 400
    r2 = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": 1, "name": "C01 Bad", "ip_address": bad_ip})
    assert r2.status_code == 400


def test_c01_valid_hosts_accepted(client, app):
    csrf = login_as(client, *OWNER)
    for i, host in enumerate(("192.168.77.5", "k40.office.lan")):
        r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": f"C01 Good {i}", "ip_address": host})
        assert r.status_code == 201, r.get_json()


def test_c01_c11_pyzk_never_shells_out_and_revalidates(monkeypatch):
    from sync_agent import zk_pull

    fake = _fake_zk(_FakeConn())
    with patch("sync_agent.zk_pull.ZK", fake):
        zk_pull.probe_k40_device("192.168.9.9")
        zk_pull.pull_punches_from_k40("192.168.9.9")
        assert all(c.kwargs["ommit_ping"] is True for c in fake.call_args_list)
        fake.reset_mock()
        with pytest.raises(ValueError):
            zk_pull.probe_k40_device("1.2.3.4; rm -rf /")
        with pytest.raises(ValueError):
            zk_pull.pull_punches_from_k40("$(id)")
        fake.assert_not_called()


def test_c11_real_pyzk_connect_uses_no_subprocess(monkeypatch):
    from sync_agent import zk_pull

    monkeypatch.setenv("ZK_ALLOW_LOOPBACK", "1")
    import subprocess

    def boom(*a, **k):
        raise AssertionError("pyzk must not spawn a shell/ping")

    monkeypatch.setattr(subprocess, "call", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "system", boom)
    with pytest.raises(Exception) as exc_info:
        zk_pull.probe_k40_device("127.0.0.1", port=1, timeout=1)
    assert "AssertionError" not in type(exc_info.value).__name__


def test_c04_k40_allowed_networks_and_generic_errors(client, app, monkeypatch):
    from sync_agent import zk_pull

    monkeypatch.setenv("ZK_ALLOWED_NETWORKS", "192.168.0.0/16")
    assert zk_pull.validate_device_host("192.168.1.5") == "192.168.1.5"
    with pytest.raises(ValueError):
        zk_pull.validate_device_host("10.1.1.1")

    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C04 Dev", "ip_address": "192.168.4.4"})
    dev_id = r.get_json()["device"]["id"]
    fake = MagicMock()
    fake.return_value.connect.side_effect = OSError("connect to 10.9.9.9:4370 refused (secret-internal-host)")
    with patch("sync_agent.zk_pull.ZK", fake):
        probe = client.post(f"/attendance/api/devices/{dev_id}/test", headers=_hdr(csrf), json={})
        live = client.post(f"/attendance/api/devices/{dev_id}/live-sync", headers=_hdr(csrf), json={})
    for resp in (probe, live):
        assert resp.status_code == 502
        assert "secret-internal-host" not in resp.get_data(as_text=True)
    with app.app_context():
        assert "secret-internal-host" not in query_one("SELECT last_error FROM devices WHERE id = %s", (dev_id,))["last_error"]


def test_c04_pulse_bridge_requires_allowlist_and_never_leaks_key(client, app, monkeypatch):
    csrf = login_as(client, *OWNER)
    r = client.post(
        "/attendance/api/devices",
        headers=_hdr(csrf),
        json={"name": "C04 Pulse", "ip_address": "192.168.4.5", "pulse_bridge_url": "http://attacker.example:9999"},
    )
    dev_id = r.get_json()["device"]["id"]
    monkeypatch.setenv("ZKTECO_PULSE_API_KEY", "server-pulse-key")
    monkeypatch.delenv("ZKTECO_PULSE_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("ZKTECO_PULSE_URL", raising=False)
    with patch.object(att, "_fetch_pulse_logs", side_effect=AssertionError("must not be called")) as fetch:
        resp = client.post(f"/attendance/api/devices/{dev_id}/sync-pulse", headers=_hdr(csrf), json={"api_key": "caller-key"})
        assert resp.status_code == 400
        fetch.assert_not_called()

    monkeypatch.setenv("ZKTECO_PULSE_ALLOWED_HOSTS", "attacker.example:9999")
    monkeypatch.setenv("ZKTECO_PULSE_ALLOW_HTTP_KEY", "1")
    with patch.object(att, "_fetch_pulse_logs", return_value={"logs": []}) as fetch:
        ok = client.post(f"/attendance/api/devices/{dev_id}/sync-pulse", headers=_hdr(csrf), json={"api_key": "caller-key"})
        assert ok.status_code == 200
        assert fetch.call_args.args[1]["X-API-Key"] == "server-pulse-key"
    with patch.object(att, "_fetch_pulse_logs", side_effect=RuntimeError("dial tcp 10.0.0.7:5432 refused")):
        bad = client.post(f"/attendance/api/devices/{dev_id}/sync-pulse", headers=_hdr(csrf), json={})
        assert bad.status_code == 502 and "10.0.0.7" not in bad.get_data(as_text=True)


def test_c04_pulse_fetch_caps_response_and_blocks_redirects(monkeypatch):
    class Resp:
        def __init__(self, status, body):
            self.status, self._body = status, body

        def read(self, n=-1):
            return self._body[: n if n >= 0 else None]

    class Conn:
        resp = Resp(200, b"x" * (att.PULSE_MAX_RESPONSE_BYTES + 10))

        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            pass

        def getresponse(self):
            return Conn.resp

        def close(self):
            pass

    monkeypatch.setattr(att.http.client, "HTTPConnection", Conn)
    with pytest.raises(ValueError, match="too large"):
        att._fetch_pulse_logs("http://bridge.lan:8080", {})
    Conn.resp = Resp(302, b"")
    with pytest.raises(ValueError, match="redirect"):
        att._fetch_pulse_logs("http://bridge.lan:8080", {})


# ---------------------------------------------------------------- C-02


def test_c02_device_card_has_no_inline_js_with_template_values(client, app):
    payload = "x');alert(document.cookie);//"
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM devices WHERE name = %s", ("C02 Evil",))
            cur.execute(
                "INSERT INTO devices (name, ip_address, api_token_hash, pulse_bridge_url) VALUES (%s, %s, %s, %s)",
                ("C02 Evil", "192.168.2.2", att.hash_device_token("c02" * 15), f"http://h/{payload}"),
            )
    login_as(client, *OWNER)
    html = client.get("/attendance").get_data(as_text=True)
    assert "onclick=\"editDevice(" not in html
    assert "alert(document.cookie)" in html
    assert re.search(r"data-device='[^']*\\u0027\)", html) or "\\u0027" in html
    assert "'x');alert" not in html


def test_c02_device_name_charset_enforced(client):
    csrf = login_as(client, *OWNER)
    for bad in ("x');alert(1);//", "<script>", 'a"b', "n" * 81):
        r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": bad, "ip_address": "192.168.2.3"})
        assert r.status_code == 400


# ---------------------------------------------------------------- C-08 / C-09 / C-10


def test_c08_hash_device_token_refuses_placeholder_salt_outside_dev(monkeypatch):
    for salt in ("", "dev-salt", "change-me-device-salt"):
        monkeypatch.setenv("DEVICE_PUSH_SHARED_SALT", salt)
        monkeypatch.delenv("ALLOW_INSECURE_DEV", raising=False)
        with pytest.raises(RuntimeError):
            att.hash_device_token("tok")
    monkeypatch.setenv("DEVICE_PUSH_SHARED_SALT", "a-strong-salt-value-1234")
    assert len(att.hash_device_token("tok")) == 64
    monkeypatch.setenv("DEVICE_PUSH_SHARED_SALT", "")
    monkeypatch.setenv("ALLOW_INSECURE_DEV", "1")
    assert len(att.hash_device_token("tok")) == 64


def test_c08_agent_has_no_default_token(monkeypatch):
    from sync_agent import agent

    monkeypatch.delenv("DEVICE_TOKEN", raising=False)
    monkeypatch.delenv("DEVICE_TOKEN_FILE", raising=False)
    with pytest.raises(SystemExit):
        agent.main(["--ip", "192.168.1.5", "--once"])
    assert "dev-k40-token-2026" not in Path(agent.__file__).read_text()


def test_c09_push_validation_limits_and_partial_rejection(client, app):
    dev_id, token = _mk_device(app, "C09 Dev")
    h = {"X-Device-Token": token}
    assert client.post("/api/v1/attendance/push", json={"punches": []}).status_code == 401
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": "nope"}, json={"punches": []}).status_code == 403
    assert client.post("/api/v1/attendance/push", headers=h, data="[1,2]", content_type="application/json").status_code == 400
    assert client.post("/api/v1/attendance/push", headers=h, json={"punches": "x"}).status_code == 400
    too_many = [_p("7001", "2026-10-05T10:00:00")] * (att.MAX_PUNCHES_PER_REQUEST + 1)
    assert client.post("/api/v1/attendance/push", headers=h, json={"punches": too_many}).status_code == 413

    mixed = [
        _p("7001", "2026-10-05T10:00:00"),
        {"device_user_id": "7001", "punch_time_local": "not-a-date"},
        {"device_user_id": "7001", "punch_time_local": "2026-10-05T11:00:00", "raw_status": "abc"},
        "garbage",
        _p("7001", "1970-01-01T00:00:00"),
        _p("7001", "2999-01-01T00:00:00"),
    ]
    r = client.post("/api/v1/attendance/push", headers=h, json={"punches": mixed, "clock_drift_seconds": None})
    assert r.status_code == 200
    body = r.get_json()
    assert body["inserted"] == 1 and body["rejected"] == 5
    again = client.post("/api/v1/attendance/push", headers=h, json={"punches": [_p("7001", "2026-10-05T10:00:00")]}).get_json()
    assert again["inserted"] == 0 and again["duplicates"] == 1


def test_c09_mock_and_foreign_sources(client, app, monkeypatch):
    dev_id, token = _mk_device(app, "C09 Src")
    monkeypatch.setattr(att, "mock_attendance_allowed", lambda: False)
    r = client.post(
        "/api/v1/attendance/push",
        headers={"X-Device-Token": token},
        json={"punches": [_p("7002", "2026-10-05T10:00:00", source="mock"), _p("7002", "2026-10-05T10:30:00", source="manual")]},
    ).get_json()
    assert r["rejected"] == 1 and r["inserted"] == 1
    with app.app_context():
        rows = query_all("SELECT source FROM raw_punches WHERE device_id = %s AND device_user_id = '7002'", (dev_id,))
    assert [x["source"] for x in rows] == ["zk_k40"]


def test_c09_token_policy_uniqueness_and_throttle(client, app, monkeypatch):
    csrf = login_as(client, *OWNER)
    short = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C09 Short", "ip_address": "192.168.9.1", "device_token": "short"})
    assert short.status_code == 400
    tok = "k" * 40
    first = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C09 Tok A", "ip_address": "192.168.9.2", "device_token": tok})
    assert first.status_code == 201
    dup = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C09 Tok B", "ip_address": "192.168.9.3", "device_token": tok})
    assert dup.status_code == 409
    gen = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C09 Tok C", "ip_address": "192.168.9.4"})
    assert len(gen.get_json()["device_token"]) >= 40

    c2 = app.test_client()
    att.device_auth_throttle.reset()
    monkeypatch.setattr(att.device_auth_throttle, "max_failures", 3)
    codes = [c2.post("/api/v1/attendance/push", headers={"X-Device-Token": f"bad{i}"}, json={}).status_code for i in range(5)]
    assert codes[:3] == [403, 403, 403] and codes[3:] == [429, 429]
    att.device_auth_throttle.reset()


def test_c09_https_required_in_production(client, app, monkeypatch):
    _, token = _mk_device(app, "C09 Https")
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.delenv("DEVICE_PUSH_ALLOW_HTTP", raising=False)
    r = client.post("/api/v1/attendance/push", headers={"X-Device-Token": token}, json={"punches": []})
    assert r.status_code == 400
    r2 = client.post("/api/v1/attendance/push", headers={"X-Device-Token": token}, json={"punches": []}, environ_overrides={"wsgi.url_scheme": "https"})
    assert r2.status_code == 200


def _sign(secret: bytes, body: bytes, ts: str | None = None) -> str:
    material = (ts.encode() + b"." + body) if ts else body
    return "sha256=" + hmac.new(secret, material, hashlib.sha256).hexdigest()


def test_c10_webhook_requires_device_identity_in_signed_body(client, app, monkeypatch):
    monkeypatch.setenv("ZKTECO_PULSE_WEBHOOK_SECRET", "pulse-secret-c10")
    d1, t1 = _mk_device(app, "C10 One")
    d2, t2 = _mk_device(app, "C10 Two")
    secret = b"pulse-secret-c10"

    def post(body: dict, **headers):
        raw = json.dumps(body).encode()
        hdrs = {"X-ZKTeco-Signature": _sign(secret, raw)}
        hdrs.update(headers)
        return client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers=hdrs)

    punches = [{"badge_number": "7100", "punch_time": "2026-10-06 10:00:00"}]
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM devices")["c"] >= 2
    assert post({"punches": punches}).status_code == 400
    assert post({"punches": punches, "device_name": "No Such Device"}).status_code == 404
    ok = post({"punches": punches, "device_name": "C10 Two"})
    assert ok.status_code == 200 and ok.get_json()["inserted"] == 1
    with app.app_context():
        assert query_one("SELECT device_id FROM raw_punches WHERE device_user_id = '7100'")["device_id"] == d2
    assert post({"punches": punches, "device_name": "C10 Two"}, **{"X-Device-Token": "wrong-token"}).status_code == 403
    by_token = post({"punches": punches}, **{"X-Device-Token": t1})
    assert by_token.status_code == 200


def test_c10_webhook_timestamp_replay_window(client, app, monkeypatch):
    monkeypatch.setenv("ZKTECO_PULSE_WEBHOOK_SECRET", "pulse-secret-c10")
    _mk_device(app, "C10 Ts")
    secret = b"pulse-secret-c10"
    raw = json.dumps({"punches": [], "device_name": "C10 Ts"}).encode()
    now = int(datetime.now(timezone.utc).timestamp())
    fresh = client.post(
        "/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json",
        headers={"X-ZKTeco-Signature": _sign(secret, raw, str(now)), "X-ZKTeco-Timestamp": str(now)},
    )
    assert fresh.status_code == 200
    stale_ts = str(now - 3600)
    stale = client.post(
        "/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json",
        headers={"X-ZKTeco-Signature": _sign(secret, raw, stale_ts), "X-ZKTeco-Timestamp": stale_ts},
    )
    assert stale.status_code == 401
    monkeypatch.setenv("ZKTECO_PULSE_REQUIRE_TIMESTAMP", "1")
    missing = client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers={"X-ZKTeco-Signature": _sign(secret, raw)})
    assert missing.status_code == 401


# ---------------------------------------------------------------- C-12 / C-16 / C-42


def test_c12_live_sync_is_incremental_and_never_locks_device(client, app):
    csrf = login_as(client, *OWNER)
    dev_id = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C12 Dev", "ip_address": "192.168.12.1"}).get_json()["device"]["id"]
    t0 = datetime(2026, 9, 1, 10, 0, 0)
    conn = _FakeConn(attendance=[SimpleNamespace(user_id="8001", timestamp=t0 + timedelta(minutes=i), status=0) for i in range(3)], dev_time=datetime(2026, 9, 1, 12, 0, 0))
    with patch("sync_agent.zk_pull.ZK", _fake_zk(conn)):
        r1 = client.post(f"/attendance/api/devices/{dev_id}/live-sync", headers=_hdr(csrf), json={}).get_json()
    assert r1["inserted"] == 3
    assert "disable" not in conn.calls and conn.calls[-1] == "disconnect"
    with app.app_context():
        dev = query_one("SELECT last_punch_utc FROM devices WHERE id = %s", (dev_id,))
    assert dev["last_punch_utc"] == datetime(2026, 9, 1, 4, 2, tzinfo=timezone.utc)

    from sync_agent import zk_pull

    seen = {}
    real_pull = zk_pull.pull_punches_from_k40

    def spy(*a, **kw):
        seen.update(kw)
        return real_pull(*a, **kw)

    old_only = _FakeConn(attendance=[SimpleNamespace(user_id="8001", timestamp=t0 - timedelta(days=2), status=0)] + conn._att, dev_time=datetime(2026, 9, 1, 12, 30, 0))
    with patch("sync_agent.zk_pull.ZK", _fake_zk(old_only)), patch("sync_agent.zk_pull.pull_punches_from_k40", spy):
        with app.app_context():
            att.sync_live_k40_device(query_one("SELECT * FROM devices WHERE id = %s", (dev_id,)), include_users=False)
    assert seen["since_utc"] == datetime(2026, 9, 1, 3, 2, tzinfo=timezone.utc)


def test_c12_lock_device_is_opt_in_and_always_reenabled():
    from sync_agent import zk_pull

    conn = _FakeConn()
    with patch("sync_agent.zk_pull.ZK", _fake_zk(conn)):
        zk_pull.pull_punches_from_k40("192.168.1.9", lock_device=True)
    assert conn.calls == ["disable", "enable", "disconnect"]

    class Boom(_FakeConn):
        def get_attendance(self):
            raise OSError("socket died")

    boom = Boom()
    with patch("sync_agent.zk_pull.ZK", _fake_zk(boom)):
        with pytest.raises(OSError):
            zk_pull.pull_punches_from_k40("192.168.1.9", lock_device=True)
    assert boom.calls == ["disable", "enable", "disconnect"]


def test_c12_worker_polling_records_failures_and_respects_interval(app, monkeypatch):
    import worker

    dev_id, _ = _mk_device(app, "C12 Worker", ip="192.168.12.50")
    monkeypatch.setenv("ENABLE_DIRECT_K40_WORKER_SYNC", "1")
    monkeypatch.setenv("ZK_WORKER_MIN_INTERVAL_SECONDS", "300")
    calls = []

    def failing(dev, include_users=True, lock_device=False):
        calls.append(dev["id"])
        raise OSError("timeout to 10.1.1.1")

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET last_pull_at = NULL WHERE id = %s", (dev_id,))
            cur.execute("UPDATE devices SET last_pull_at = NOW() WHERE id <> %s", (dev_id,))
        monkeypatch.setattr(att, "sync_live_k40_device", failing)
        worker._poll_direct_k40_devices()
        worker._poll_direct_k40_devices()
        row = query_one("SELECT status, last_error FROM devices WHERE id = %s", (dev_id,))
    assert calls.count(dev_id) == 1
    assert row["status"] == "offline" and "10.1.1.1" not in row["last_error"]


def test_c12_chunked_ingest_handles_large_pulls(app):
    dev_id, _ = _mk_device(app, "C12 Chunk")
    base = datetime(2026, 8, 1, 6, 0, 0)
    punches = [_p("8100", (base + timedelta(minutes=5 * i)).isoformat()) for i in range(att.INGEST_CHUNK_SIZE + 50)]
    with app.app_context():
        dev = query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))
        res = att.ingest_punches_chunked(dev, punches)
    assert res["inserted"] == len(punches)


def test_c16_strict_watermark_and_clock_regression():
    from sync_agent import zk_pull

    ts = datetime(2026, 9, 1, 10, 0, 0)
    conn = _FakeConn(
        attendance=[SimpleNamespace(user_id="1", timestamp=ts, status=0), SimpleNamespace(user_id="2", timestamp=ts, status=0), SimpleNamespace(user_id="1", timestamp=ts - timedelta(seconds=1), status=0)],
        dev_time=datetime(2026, 9, 1, 12, 0, 0),
    )
    wm = datetime(2026, 9, 1, 4, 0, 0, tzinfo=timezone.utc)
    with patch("sync_agent.zk_pull.ZK", _fake_zk(conn)):
        out = zk_pull.pull_punches_from_k40("192.168.1.9", since_utc=wm)
    assert {p["device_user_id"] for p in out["punches"]} == {"1", "2"} and len(out["punches"]) == 2
    behind = _FakeConn(attendance=conn._att, dev_time=datetime(2026, 8, 1, 12, 0, 0))
    with patch("sync_agent.zk_pull.ZK", _fake_zk(behind)):
        out2 = zk_pull.pull_punches_from_k40("192.168.1.9", since_utc=wm)
    assert out2["watermark_reset"] is True and len(out2["punches"]) == 3


def test_c42_probe_uses_device_timezone_and_disconnect_is_guarded():
    from sync_agent import zk_pull

    class BadDisc(_FakeConn):
        def disconnect(self):
            raise OSError("already closed")

    conn = BadDisc(dev_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=9))
    with patch("sync_agent.zk_pull.ZK", _fake_zk(conn)):
        info = zk_pull.probe_k40_device("192.168.1.9", device_timezone="Asia/Tokyo")
        assert abs(info["clock_drift_seconds"]) < 5
        pulled = zk_pull.pull_punches_from_k40("192.168.1.9", device_timezone="Asia/Tokyo")
        assert "punches" in pulled


def test_c34_serial_failure_is_logged(caplog):
    from sync_agent import zk_pull

    class NoSerial(_FakeConn):
        def get_serialnumber(self):
            raise OSError("no serial")

    with caplog.at_level("WARNING"), patch("sync_agent.zk_pull.ZK", _fake_zk(NoSerial())):
        zk_pull.pull_punches_from_k40("192.168.1.9")
    assert any("serial/firmware" in r.message for r in caplog.records)


# ---------------------------------------------------------------- C-13 / C-14 / C-15


def test_c13_dedupe_key_is_independent_of_drift(app):
    dev_id, _ = _mk_device(app, "C13 Dev")
    stamp = datetime.now(timezone.utc).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0, second=0).isoformat()
    punch = _p("9001", stamp)
    r1 = _ingest(app, dev_id, [punch], drift=3)
    r2 = _ingest(app, dev_id, [punch], drift=5)
    r3 = _ingest(app, dev_id, [punch], drift=0)
    assert (r1["inserted"], r2["inserted"], r3["inserted"]) == (1, 0, 0)
    with app.app_context():
        row = query_one("SELECT punch_time_utc, corrected_time_utc, drift_seconds_applied FROM raw_punches WHERE device_user_id = '9001'")
    assert row["punch_time_utc"] - row["corrected_time_utc"] == timedelta(seconds=3) and row["drift_seconds_applied"] == 3


def test_c13_absurd_or_invalid_drift_is_not_applied(app):
    dev_id, _ = _mk_device(app, "C13 Drift")
    r = _ingest(app, dev_id, [_p("9002", "2026-10-07T10:00:00")], drift=10**12)
    assert r["inserted"] == 1 and r["clock_drift_warning"] is True
    r2 = _ingest(app, dev_id, [_p("9002", "2026-10-07T11:00:00")], drift="abc")
    assert r2["inserted"] == 1
    with app.app_context():
        rows = query_all("SELECT drift_seconds_applied FROM raw_punches WHERE device_user_id = '9002'")
        dev = query_one("SELECT clock_drift_seconds FROM devices WHERE id = %s", (dev_id,))
    assert {x["drift_seconds_applied"] for x in rows} == {0} and abs(dev["clock_drift_seconds"]) <= 2_000_000_000


def test_c14_shift_uses_business_timezone_not_device_timezone(app):
    dev_id, _ = _mk_device(app, "C14 Tokyo", tz="Asia/Tokyo")
    emp = _mk_employee(app, "C14-E", "C14 Person", badge="9101")
    # 11:05 JST == 08:05 Dhaka: before the 10:00 Dhaka shift start, so never "late". Device-tz shifts would call it 65 min late.
    _ingest(app, dev_id, [_p("9101", "2026-10-06T11:05:00"), _p("9101", "2026-10-06T21:30:00")])
    row = _day(app, emp, "2026-10-06")
    assert row["status"] == "present" and row["late_minutes"] == 0
    with app.app_context():
        with db_cursor(commit=True) as cur:
            before = att.recompute_attendance_day(cur, emp, date(2026, 10, 6), att.ZoneInfo("Asia/Tokyo"))
            after = att.recompute_attendance_day(cur, emp, date(2026, 10, 6))
    assert (before["status"], before["late_minutes"]) == (after["status"], after["late_minutes"])


def test_c15_rest_day_work_is_not_late_and_skips_late_automation(app, monkeypatch):
    dev_id, _ = _mk_device(app, "C15 Dev")
    emp = _mk_employee(app, "C15-E", "C15 Person", badge="9201")
    called = []
    monkeypatch.setattr("app.automation_engine.trigger_automations", lambda *a, **k: called.append(a))
    _ingest(app, dev_id, [_p("9201", "2026-11-13T14:00:00"), _p("9201", "2026-11-13T18:00:00")])  # Friday
    row = _day(app, emp, "2026-11-13")
    assert row["status"] == "weekend" and row["late_minutes"] == 0 and row["ot_minutes"] == row["worked_minutes"] == 240
    assert not called


def test_c15_early_arrival_does_not_inflate_overtime(app):
    dev_id, _ = _mk_device(app, "C15 Early")
    emp = _mk_employee(app, "C15-EA", "C15 Early", badge="9202")
    _ingest(app, dev_id, [_p("9202", "2026-11-10T06:30:00"), _p("9202", "2026-11-10T19:30:00")])
    row = _day(app, emp, "2026-11-10")
    assert row["worked_minutes"] == 13 * 60 and row["ot_minutes"] == 30


def test_c15_missing_out_waits_for_shift_end_plus_grace(app, monkeypatch):
    dev_id, _ = _mk_device(app, "C15 Miss")
    emp = _mk_employee(app, "C15-M", "C15 Missing", badge="9203")
    _ingest(app, dev_id, [_p("9203", "2026-11-11T10:05:00")])
    for now_local, expected in (("2026-11-11T15:00:00+06:00", "present"), ("2026-11-12T00:30:00+06:00", "missing_out")):
        monkeypatch.setattr(att, "utc_now", lambda v=now_local: datetime.fromisoformat(v).astimezone(timezone.utc))
        with app.app_context():
            with db_cursor(commit=True) as cur:
                assert att.recompute_attendance_day(cur, emp, date(2026, 11, 11))["status"] == expected


def test_c15_scalar_merge_setting_does_not_crash(app):
    dev_id, _ = _mk_device(app, "C15 Merge")
    emp = _mk_employee(app, "C15-MG", "C15 Merge", badge="9204")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT value_json FROM system_settings WHERE key = 'duplicate_punch_merge_minutes'")
            old = cur.fetchone()
            cur.execute(
                "INSERT INTO system_settings (key, value_json, description) VALUES ('duplicate_punch_merge_minutes', '3'::jsonb, 'x') ON CONFLICT (key) DO UPDATE SET value_json = '3'::jsonb"
            )
    try:
        _ingest(app, dev_id, [_p("9204", "2026-11-09T10:00:00"), _p("9204", "2026-11-09T10:01:00"), _p("9204", "2026-11-09T19:00:00")])
        assert _day(app, emp, "2026-11-09")["status"] == "present"
    finally:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                if old:
                    cur.execute("UPDATE system_settings SET value_json = %s::jsonb WHERE key = 'duplicate_punch_merge_minutes'", (json.dumps(old["value_json"]),))
                else:
                    cur.execute("DELETE FROM system_settings WHERE key = 'duplicate_punch_merge_minutes'")


def test_c15_adjacent_day_windows_do_not_overlap(app):
    dev_id, _ = _mk_device(app, "C15 Adj")
    emp = _mk_employee(app, "C15-ADJ", "C15 Adjacent", badge="9205")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_hours, ot_threshold_hours, ot_multiplier, crosses_midnight, weekly_holiday, is_default) VALUES ('C15 Early 03-12', '03:00', '12:00', 15, 4.5, 9, 1.25, FALSE, 'Friday', FALSE) ON CONFLICT (name) DO NOTHING")
            cur.execute("SELECT id FROM shifts WHERE name = 'C15 Early 03-12'")
            sid = cur.fetchone()["id"]
            cur.execute("INSERT INTO shift_assignments (employee_id, shift_id, effective_from) VALUES (%s, %s, '2026-10-01')", (emp, sid))
    # 23:30 Dhaka on the 4th: belongs to the 5th's early shift window (start-4h = 23:00), not to the 4th.
    _ingest(app, dev_id, [_p("9205", "2026-10-04T23:30:00"), _p("9205", "2026-10-05T11:00:00")])
    d5 = _day(app, emp, "2026-10-05")
    d4 = _day(app, emp, "2026-10-04")
    assert d5["first_in_utc"] == datetime(2026, 10, 4, 17, 30, tzinfo=timezone.utc)
    assert d4 is None or d4["first_in_utc"] is None or d4["first_in_utc"] != d5["first_in_utc"]


def test_c44_no_naive_utc_expressions_in_attendance_paths():
    src = Path(att.__file__).read_text()
    assert "AT TIME ZONE 'UTC'" not in src
    appr = Path("app/approvals.py").read_text()
    block = appr[appr.rindex('etype == "punch_correction"'): appr.index('etype == "retainer_adjustment"')]
    assert "AT TIME ZONE" not in block
    for rel in ("worker.py", "app/calendar_sync.py", "app/blueprints/calendar_mod.py", "app/automation_engine.py"):
        assert "AT TIME ZONE 'UTC'" not in Path(rel).read_text(), rel
    core = Path("app/blueprints/core.py").read_text()
    assert "start_at >= (NOW() AT TIME ZONE 'UTC')" not in core and "VALUES (%s, %s, %s, (NOW() AT TIME ZONE 'UTC'))" not in core


# ---------------------------------------------------------------- C-06 / C-22 corrections


def _recent_workday(back: int = 3) -> date:
    from app.utils import today_dhaka

    d = today_dhaka() - timedelta(days=back)
    while d.strftime("%A") == "Friday":
        d -= timedelta(days=1)
    return d


def _correction(client, csrf, emp, d, **over):
    body = {
        "employee_id": emp,
        "work_date": d.isoformat(),
        "correction_type": "missing_punch",
        "requested_in_utc": f"{d.isoformat()}T10:00:00",
        "requested_out_utc": f"{d.isoformat()}T19:00:00",
        "reason": "Forgot to punch",
    }
    body.update(over)
    return client.post("/attendance/api/corrections", headers=_hdr(csrf), json=body)


def test_c06_approved_correction_is_durable_and_goes_through_recompute(client, app):
    emp = _mk_employee(app, "C06-E", "C06 Person", badge="9301")
    dev_id, _ = _mk_device(app, "C06 Dev")
    d = _recent_workday(4)
    csrf = login_as(client, *PM)
    r = _correction(client, csrf, emp, d)
    assert r.status_code == 201, r.get_json()
    appr_id = r.get_json()["approval_id"]
    with app.app_context():
        payload = query_one("SELECT payload_json FROM approvals WHERE id = %s", (appr_id,))["payload_json"]
    assert payload["correction_type"] == "missing_punch" and payload["requested_in_utc"].startswith(f"{d.isoformat()}T04:00:00")
    assert payload["requested_out_utc"] is not None

    owner_csrf = login_as(client, *OWNER)
    ok = client.post(f"/admin/api/approvals/{appr_id}/decide", headers=_hdr(owner_csrf), json={"decision": "approved"})
    assert ok.status_code == 200, ok.get_json()
    row = _day(app, emp, d.isoformat())
    assert row["status"] in ("present", "late") and row["worked_minutes"] == 540 and row["ot_minutes"] == 0

    _ingest(app, dev_id, [_p("9301", f"{d.isoformat()}T10:30:00")])
    again = _day(app, emp, d.isoformat())
    assert again["first_in_utc"] == datetime.fromisoformat(f"{d.isoformat()}T04:00:00+00:00") and again["worked_minutes"] == 540


def test_c06_correction_on_payroll_locked_day_is_refused(client, app):
    emp = _mk_employee(app, "C06-L", "C06 Locked", badge="9302")
    d = _recent_workday(6)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO attendance_days (employee_id, work_date, status, locked_by_payroll) VALUES (%s, %s, 'absent', TRUE) ON CONFLICT (employee_id, work_date) DO UPDATE SET locked_by_payroll = TRUE, status = 'absent'",
                (emp, d),
            )
    csrf = login_as(client, *PM)
    appr_id = _correction(client, csrf, emp, d).get_json()["approval_id"]
    owner_csrf = login_as(client, *OWNER)
    bad = client.post(f"/admin/api/approvals/{appr_id}/decide", headers=_hdr(owner_csrf), json={"decision": "approved"})
    assert bad.status_code == 400 and "locked" in bad.get_json()["error"].lower()
    with app.app_context():
        assert query_one("SELECT status FROM approvals WHERE id = %s", (appr_id,))["status"] == "pending"
        assert query_one("SELECT status FROM punch_corrections WHERE employee_id = %s AND work_date = %s", (emp, d))["status"] == "pending"
    assert _day(app, emp, d.isoformat())["status"] == "absent"


def test_c22_correction_input_validation(client, app):
    emp = _mk_employee(app, "C22-E", "C22 Person", badge="9303")
    d = _recent_workday(8)
    csrf = login_as(client, *PM)
    from app.utils import today_dhaka

    cases = [
        ({"correction_type": "bogus"}, 400),
        ({"work_date": (today_dhaka() + timedelta(days=2)).isoformat()}, 400),
        ({"work_date": (today_dhaka() - timedelta(days=90)).isoformat()}, 400),
        ({"work_date": "garbage"}, 400),
        ({"requested_in_utc": f"{d.isoformat()}T19:00:00", "requested_out_utc": f"{d.isoformat()}T10:00:00"}, 400),
        ({"requested_in_utc": "nonsense"}, 400),
        ({"requested_in_utc": None, "requested_out_utc": None}, 400),
        ({"requested_in_utc": "2020-01-01T10:00:00", "requested_out_utc": None}, 400),
        ({"employee_id": 99999999}, 404),
        ({"employee_id": "abc"}, 400),
        ({"reason": ""}, 400),
    ]
    for over, code in cases:
        assert _correction(client, csrf, emp, d, **over).status_code == code, over
    assert _correction(client, csrf, emp, d).status_code == 201
    assert _correction(client, csrf, emp, d).status_code == 409


def test_c22_non_manager_cannot_file_for_other_employee(client, app):
    login_as(client, *OWNER)
    csrf = login_as(client, *EDITOR)
    other = _mk_employee(app, "C22-O", "C22 Other", badge="9304")
    d = _recent_workday(9)
    r = _correction(client, csrf, other, d)
    assert r.status_code == 201
    with app.app_context():
        own = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))
        pc = query_one("SELECT employee_id FROM punch_corrections WHERE id = %s", (r.get_json()["correction_id"],))
    assert pc["employee_id"] == own["id"] != other


# ---------------------------------------------------------------- C-17 / C-18 / C-49


def _punch_recent(app, dev_id, badge, d):
    _ingest(app, dev_id, [_p(badge, f"{d.isoformat()}T10:05:00"), _p(badge, f"{d.isoformat()}T19:05:00")])


def test_c17_live_sync_suggests_but_never_auto_maps(client, app):
    csrf = login_as(client, *OWNER)
    emp = _mk_employee(app, "C17-E", "Zed Unique Person")
    dev_id = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C17 Dev", "ip_address": "192.168.17.1"}).get_json()["device"]["id"]
    conn = _FakeConn(attendance=[], users=[SimpleNamespace(user_id="9501", name="zed unique person", uid=1)])
    with patch("sync_agent.zk_pull.ZK", _fake_zk(conn)):
        res = client.post(f"/attendance/api/devices/{dev_id}/live-sync", headers=_hdr(csrf), json={}).get_json()
    assert res["auto_mapped_users"] == 0
    assert res["suggested_mappings"] == [{"device_user_id": "9501", "terminal_name": "zed unique person", "employee_id": emp, "employee_name": "Zed Unique Person"}]
    with app.app_context():
        assert query_one("SELECT device_user_id FROM employees WHERE id = %s", (emp,))["device_user_id"] is None


def test_c17_ambiguous_names_yield_no_suggestion(app):
    _mk_employee(app, "C17-A1", "Twin Name")
    _mk_employee(app, "C17-A2", "Twin Name")
    with app.app_context():
        assert att._suggest_user_mappings([{"device_user_id": "9502", "name": "Twin Name"}]) == []


def test_c18_c49_map_user_flows(client, app):
    d1, _ = _mk_device(app, "C18 Term1")
    d2, _ = _mk_device(app, "C18 Term2")
    a = _mk_employee(app, "C18-A", "C18 Alpha")
    b = _mk_employee(app, "C18-B", "C18 Beta")
    day = _recent_workday(3)
    _punch_recent(app, d1, "9601", day)
    _punch_recent(app, d2, "9601", day)

    csrf = login_as(client, *PM)
    assert client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9601", "device_id": d1, "employee_id": 99999999}).status_code == 404
    assert client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "bad id!", "device_id": d1, "employee_id": a}).status_code == 400
    assert client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9601", "device_id": d1, "employee_id": "x"}).status_code == 400

    r1 = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9601", "device_id": d1, "employee_id": a})
    assert r1.status_code == 200
    r2 = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9601", "device_id": d2, "employee_id": b})
    assert r2.status_code == 200
    ra, rb = _day(app, a, day.isoformat()), _day(app, b, day.isoformat())
    assert ra["status"] in ("present", "late") and rb["status"] in ("present", "late")
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM device_user_map WHERE device_user_id = '9601'")["c"] == 2

    conflict = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9601", "device_id": d1, "employee_id": b})
    assert conflict.status_code == 202 and conflict.get_json()["pending_approval"] is True
    with app.app_context():
        assert query_one("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = '9601'", (d1,))["employee_id"] == a

    owner_csrf = login_as(client, *OWNER)
    ok = client.post(f"/admin/api/approvals/{conflict.get_json()['approval_id']}/decide", headers=_hdr(owner_csrf), json={"decision": "approved"})
    assert ok.status_code == 200, ok.get_json()
    with app.app_context():
        assert query_one("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = '9601'", (d1,))["employee_id"] == b
    assert _day(app, a, day.isoformat())["status"] == "absent"


def test_c18_global_remap_requires_approval_and_never_500s(client, app):
    a = _mk_employee(app, "C18-GA", "C18 GlobalA", badge="9602")
    b = _mk_employee(app, "C18-GB", "C18 GlobalB")
    csrf = login_as(client, *PM)
    r = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "9602", "employee_id": b})
    assert r.status_code == 202
    editor_csrf = login_as(client, *EDITOR)
    forbidden = client.post("/attendance/api/map-user", headers=_hdr(editor_csrf), json={"device_user_id": "9602", "employee_id": b})
    assert forbidden.status_code == 403
    with app.app_context():
        assert query_one("SELECT device_user_id FROM employees WHERE id = %s", (a,))["device_user_id"] == "9602"


# ---------------------------------------------------------------- C-19


def test_c19_mock_sync_disabled_unless_allowed_and_mock_punches_ignored(client, app, monkeypatch):
    csrf = login_as(client, *OWNER)
    monkeypatch.setattr(att, "mock_attendance_allowed", lambda: False)
    assert client.post("/attendance/api/mock-sync", headers=_hdr(csrf), json={}).status_code == 404

    dev_id, _ = _mk_device(app, "C19 Dev")
    emp = _mk_employee(app, "C19-E", "C19 Person", badge="9701")
    d = _recent_workday(5)
    monkeypatch.setattr(att, "mock_attendance_allowed", lambda: True)
    _ingest(app, dev_id, [_p("9701", f"{d.isoformat()}T10:00:00", source="mock")])
    assert _day(app, emp, d.isoformat())["status"] in ("present", "late", "missing_out")
    monkeypatch.setattr(att, "mock_attendance_allowed", lambda: False)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            assert att.recompute_attendance_day(cur, emp, d)["status"] == "absent"


# ---------------------------------------------------------------- C-20 / C-21 / C-43


def test_c20_register_fails_closed_for_unlinked_editor_and_hides_devices(client, app):
    _mk_employee(app, "C20-O", "C20 Visible Only To Managers", badge="9801")
    dev_id, _ = _mk_device(app, "C20 Secret Terminal")
    _ingest(app, dev_id, [_p("9801", f"{_recent_workday(2).isoformat()}T10:00:00")])
    with app.app_context():
        link = query_one("SELECT id, user_id FROM employees e WHERE user_id = (SELECT id FROM users WHERE email = %s)", (EDITOR[0],))
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE employees SET user_id = NULL WHERE id = %s", (link["id"],))
    try:
        login_as(client, *EDITOR)
        html = client.get("/attendance").get_data(as_text=True)
        assert "C20 Visible Only To Managers" not in html and "C20 Secret Terminal" not in html
    finally:
        with app.app_context():
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE employees SET user_id = %s WHERE id = %s", (link["user_id"], link["id"]))

    login_as(client, *ACCOUNTS)
    acc_html = client.get("/attendance").get_data(as_text=True)
    assert "C20 Visible Only To Managers" in acc_html
    assert "C20 Secret Terminal" not in acc_html and "ZKTeco K40 Devices" not in acc_html
    login_as(client, *OWNER)
    assert "C20 Secret Terminal" in client.get("/attendance").get_data(as_text=True)


def test_c21_comm_key_encrypted_never_exposed_and_used_for_connect(client, app):
    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C21 Dev", "ip_address": "192.168.21.1", "comm_key": 123456})
    assert r.status_code == 201 and "comm_key" not in r.get_json()["device"]
    dev_id = r.get_json()["device"]["id"]
    with app.app_context():
        row = query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))
        assert row["comm_key"] == 0 and row["comm_key_encrypted"] and "123456" not in row["comm_key_encrypted"]
        assert att.get_device_comm_key(row) == 123456
    listing = client.get("/attendance/api/devices").get_json()["devices"]
    mine = next(x for x in listing if x["id"] == dev_id)
    assert "comm_key" not in mine and "api_token_hash" not in mine and mine["has_comm_key"] is True
    assert "123456" not in client.get("/attendance").get_data(as_text=True)

    fake = _fake_zk(_FakeConn())
    with patch("sync_agent.zk_pull.ZK", fake):
        assert client.post(f"/attendance/api/devices/{dev_id}/test", headers=_hdr(csrf), json={}).status_code == 200
    assert fake.call_args.kwargs["password"] == 123456

    keep = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev_id, "name": "C21 Dev", "ip_address": "192.168.21.1"})
    assert keep.status_code == 200
    with app.app_context():
        assert att.get_device_comm_key(query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))) == 123456
    bad = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C21 Bad", "ip_address": "192.168.21.2", "comm_key": 1000000})
    assert bad.status_code == 400


def test_c21_agent_accepts_comm_key(monkeypatch):
    from sync_agent import agent

    seen = {}
    monkeypatch.setattr(agent, "run_sync_cycle", lambda *a, **k: seen.setdefault("args", a) and {"ok": True})
    monkeypatch.setenv("DEVICE_TOKEN", "tok-from-env")
    assert agent.main(["--erp-url", "http://localhost:5050", "--ip", "192.168.1.5", "--comm-key", "77", "--once"]) == 0
    assert seen["args"][1] == "tok-from-env" and seen["args"][-1] == 77


def test_c43_device_upsert_conflicts_token_persistence_and_audit(client, app):
    csrf = login_as(client, *OWNER)
    first = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C43 Dev", "ip_address": "192.168.43.1"})
    assert first.status_code == 201
    dev_id = first.get_json()["device"]["id"]
    assert client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "C43 Dev", "ip_address": "192.168.43.2"}).status_code == 409
    assert client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": "abc", "name": "C43 Dev", "ip_address": "192.168.43.2"}).status_code == 400
    new_token = "n" * 48
    upd = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev_id, "name": "C43 Dev", "ip_address": "192.168.43.1", "device_token": new_token, "comm_key": 5})
    assert upd.status_code == 200
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": new_token}, json={"punches": []}).status_code == 200
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": first.get_json()["device_token"]}, json={"punches": []}).status_code == 403
    with app.app_context():
        audit = query_one("SELECT new_data FROM audit_log WHERE action = 'device_updated' AND entity_id = %s ORDER BY id DESC LIMIT 1", (str(dev_id),))
    assert audit["new_data"]["token_rotated"] is True and audit["new_data"]["comm_key_changed"] is True
    assert client.post("/attendance/api/devices", headers=_hdr(login_as(client, *EDITOR)), json={"name": "x", "ip_address": "192.168.1.1"}).status_code == 403


# ---------------------------------------------------------------- Sync agent (C-07 / C-09 / C-16 / C-32 / C-34 / C-40 / C-41)


@pytest.fixture()
def agent_env(tmp_path, monkeypatch):
    from sync_agent import agent

    monkeypatch.setattr(agent, "QUEUE_FILE", tmp_path / "queue.json")
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(agent, "DEAD_LETTER_FILE", tmp_path / "dead.json")
    monkeypatch.setenv("DEVICE_TIMEZONE", "Asia/Dhaka")
    return agent


def _punches(n: int, start_min: int = 0) -> list[dict]:
    base = datetime(2026, 11, 1, 8, 0, 0)
    return [{"device_user_id": "1", "punch_time_local": (base + timedelta(minutes=start_min + i)).isoformat(), "raw_status": 0} for i in range(n)]


def test_c07_failed_pushes_do_not_grow_queue_or_repull(agent_env, monkeypatch):
    ag = agent_env
    pulls = []

    def pull(*a, **kw):
        pulls.append(kw.get("since_utc"))
        return {"punches": _punches(3), "clock_drift_seconds": 0, "record_count": 3}

    monkeypatch.setattr(ag, "pull_punches_from_k40", pull)
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(URLError("down")))
    for _ in range(3):
        res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
        assert res["ok"] is False and res["queued"] == 3
    assert len(json.loads(ag.QUEUE_FILE.read_text())) == 3
    assert pulls[0] is None and pulls[1] is not None
    assert ag.load_since_utc("192.168.1.5") == datetime(2026, 11, 1, 2, 2, tzinfo=timezone.utc)


def test_c07_permanent_http_error_is_dead_lettered_and_queue_continues(agent_env, monkeypatch):
    ag = agent_env
    punches = _punches(1200)
    poison = punches[10]["punch_time_local"]
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 0, "record_count": 1200})

    def push(url, token, payload):
        if any(p["punch_time_local"] == poison for p in payload["punches"]):
            raise HTTPError(url, 400, "bad", {}, None)
        return {"ok": True}

    monkeypatch.setattr(ag, "push_to_erp", push)
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is True and res["pushed"] == 1199 and res["dead_lettered"] == 1 and res["queued"] == 0
    dead = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert len(dead) == 1 and dead[0]["punches"][0]["punch_time_local"] == poison and ag.load_queue() == []


def test_c07_transient_http_error_stops_and_keeps_remaining(agent_env, monkeypatch):
    ag = agent_env
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": _punches(1200), "clock_drift_seconds": 0, "record_count": 1200})
    calls = []

    def push(url, token, payload):
        calls.append(1)
        if len(calls) == 2:
            raise HTTPError(url, 503, "busy", {}, None)
        return {"ok": True}

    monkeypatch.setattr(ag, "push_to_erp", push)
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is False and res["pushed"] == 500 and res["queued"] == 700 and len(calls) == 2


def test_c07_queue_is_flushed_even_when_device_unreachable(agent_env, monkeypatch):
    ag = agent_env
    ag.save_queue(_punches(2))
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: (_ for _ in ()).throw(OSError("power cut")))
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: {"ok": True})
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["pushed"] == 2 and res["queued"] == 0 and "pull_error" in res and ag.load_queue() == []


def test_c07_main_loop_survives_crashes(agent_env, monkeypatch):
    ag = agent_env
    monkeypatch.setenv("DEVICE_TOKEN", "t")
    results = iter([RuntimeError("boom"), {"ok": True}])
    slept = []

    def cycle(*a, **k):
        r = next(results)
        if isinstance(r, Exception):
            raise r
        return r

    def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(ag, "run_sync_cycle", cycle)
    monkeypatch.setattr(ag.time, "sleep", fake_sleep)
    with pytest.raises(KeyboardInterrupt):
        ag.main(["--erp-url", "http://localhost:5050", "--ip", "192.168.1.5", "--interval", "1"])
    assert len(slept) == 2 and slept[0] >= 30


def test_c09_agent_refuses_plain_http_to_remote_hosts(agent_env, monkeypatch):
    ag = agent_env
    with pytest.raises(ValueError):
        ag.validate_erp_url("http://erp.example.com")
    assert ag.validate_erp_url("https://erp.example.com/") == "https://erp.example.com"
    assert ag.validate_erp_url("http://127.0.0.1:5050") == "http://127.0.0.1:5050"
    monkeypatch.setenv("AGENT_ALLOW_INSECURE_HTTP", "1")
    assert ag.validate_erp_url("http://10.0.0.5:5050")
    with pytest.raises(ValueError):
        ag.run_sync_cycle("https://erp.example.com", "tok", mock=True)


def test_c16_agent_watermark_is_per_device_with_overlap(agent_env, monkeypatch):
    ag = agent_env
    seen = []
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **kw: seen.append(kw) or {"punches": _punches(2), "clock_drift_seconds": 0, "record_count": 2})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: {"ok": True})
    monkeypatch.setenv("TZ", "UTC")
    ag.run_sync_cycle("http://localhost:5050", "tok", "10.1.1.1")
    ag.run_sync_cycle("http://localhost:5050", "tok", "10.1.1.2")
    assert seen[1]["since_utc"] is None
    ag.run_sync_cycle("http://localhost:5050", "tok", "10.1.1.1")
    wm = ag.load_since_utc("10.1.1.1")
    assert seen[2]["since_utc"] == wm - timedelta(minutes=ag.OVERLAP_MINUTES) and seen[2]["device_timezone"] == "Asia/Dhaka"


def test_c41_queue_integrity_corruption_and_locking(agent_env):
    ag = agent_env
    ag.save_queue(_punches(2))
    assert len(ag.load_queue()) == 2
    assert not list(ag.QUEUE_FILE.parent.glob("*.tmp"))
    tampered = json.loads(ag.QUEUE_FILE.read_text()) + _punches(1, 99)
    ag.QUEUE_FILE.write_text(json.dumps(tampered))
    assert ag.load_queue() == []
    assert list(ag.QUEUE_FILE.parent.glob("queue.json.corrupt-*"))
    ag.QUEUE_FILE.write_text("{not json")
    assert ag.load_queue() == []
    assert len(list(ag.QUEUE_FILE.parent.glob("queue.json.corrupt-*"))) >= 1

    with ag._cycle_lock() as first:
        assert first is True
        res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
        assert res.get("skipped")


def test_c32_windows_installer_keeps_token_off_the_command_line():
    text = Path("sync_agent/install_windows_task.ps1").read_text()
    assert '--token "' not in text and "--token " not in text
    assert "DEVICE_TOKEN_FILE" in text and "icacls" in text
    assert "-ExecutionTimeLimit" in text and "-MultipleInstances IgnoreNew" in text
    assert "-AtStartup" in text and "ServiceAccount" in text
    assert "storyzenic.com" not in text and "192.168.1.201" not in text


def test_c40_no_hardcoded_defaults_in_agent_and_automation():
    assert "192.168.1.201" not in Path("sync_agent/agent.py").read_text()
    assert "ops@storyzenic.com" not in Path("app/automation_engine.py").read_text()
    assert "storyzenic.com" not in Path("app/blueprints/calendar_mod.py").read_text().split("def _ics_uid_domain")[1].split("def _ics_fold")[0]


# ---------------------------------------------------------------- Worker (C-37 / C-38 / C-45 / C-50)


def test_c37_materialization_skips_unmapped_and_waits_for_shift_end(app, monkeypatch):
    import worker

    mapped = _mk_employee(app, "C37-M", "C37 Mapped", badge="9901")
    unmapped = _mk_employee(app, "C37-U", "C37 Unmapped")
    target = date(2026, 9, 29)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE employee_id IN (%s, %s)", (mapped, unmapped))
    monkeypatch.setattr(worker, "utc_now", lambda: datetime(2026, 9, 29, 12, 0, tzinfo=timezone(timedelta(hours=6))))
    with app.app_context():
        worker._materialize_day(target, 120)
    assert _day(app, mapped, target.isoformat()) is None
    monkeypatch.setattr(worker, "utc_now", lambda: datetime(2026, 9, 30, 8, 0, tzinfo=timezone(timedelta(hours=6))))
    with app.app_context():
        done, skipped = worker._materialize_day(target, 120)
    assert done >= 1 and skipped >= 1
    assert _day(app, mapped, target.isoformat())["status"] == "absent"
    assert _day(app, unmapped, target.isoformat()) is None


def test_c37_backfills_recent_days(app):
    import worker

    emp = _mk_employee(app, "C37-B", "C37 Backfill", badge="9902")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE employee_id = %s", (emp,))
        worker.run_daily_absent_materialization()
        rows = query_all("SELECT work_date FROM attendance_days WHERE employee_id = %s", (emp,))
    assert len(rows) >= worker.ABSENT_BACKFILL_DAYS - 1


def test_c38_run_once_reports_unhealthy_when_lock_held_elsewhere(app):
    import psycopg
    import worker

    with psycopg.connect(worker.get_pool().conninfo, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (worker.LEADER_LOCK_KEY,))
        try:
            with app.app_context():
                assert worker.run_once() is False
        finally:
            other.execute("SELECT pg_advisory_unlock(%s)", (worker.LEADER_LOCK_KEY,))
    with app.app_context():
        worker.run_once()
        with psycopg.connect(worker.get_pool().conninfo, autocommit=True) as probe:
            assert probe.execute("SELECT pg_try_advisory_lock(%s)", (worker.LEADER_LOCK_KEY,)).fetchone()[0] is True
            probe.execute("SELECT pg_advisory_unlock(%s)", (worker.LEADER_LOCK_KEY,))


def test_c38_heartbeat_does_not_follow_symlinks_and_env_parsing(tmp_path, monkeypatch):
    import worker

    target = tmp_path / "victim.txt"
    target.write_text("keep")
    link = tmp_path / "hb"
    link.symlink_to(target)
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", str(link))
    worker.write_heartbeat()
    assert target.read_text() == "keep"
    monkeypatch.setattr(worker, "HEARTBEAT_FILE", str(tmp_path / "hb2"))
    worker.write_heartbeat()
    assert oct((tmp_path / "hb2").stat().st_mode & 0o777) == "0o600"
    monkeypatch.setenv("WORKER_POLL_SECONDS", "not-a-number")
    assert worker._env_int("WORKER_POLL_SECONDS", 60, minimum=5) == 60


def test_c34_worker_step_failure_is_recorded(monkeypatch):
    import worker

    assert worker._run_step("c34_fail", lambda: 1 / 0) is None
    assert worker.STEP_STATUS["c34_fail"]["ok"] is False and "last_failure" in worker.STEP_STATUS["c34_fail"]
    worker._run_step("c34_ok", lambda: 5)
    assert worker.STEP_STATUS["c34_ok"]["ok"] is True and "last_success" in worker.STEP_STATUS["c34_ok"]


def test_c45_retention_prunes_old_events_and_device_id_not_null(app):
    import worker

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_events WHERE provider = 'c45'")
            cur.execute("INSERT INTO integration_events (provider, event_type, status, created_at) VALUES ('c45', 'old', 'sent', NOW() - INTERVAL '400 days')")
            cur.execute("INSERT INTO integration_events (provider, event_type, status, created_at) VALUES ('c45', 'oldq', 'queued', NOW() - INTERVAL '400 days')")
            cur.execute("INSERT INTO integration_events (provider, event_type, status) VALUES ('c45', 'new', 'sent')")
        worker._last_retention_run = 0.0
        worker.run_retention_cleanup()
        kinds = {r["event_type"] for r in query_all("SELECT event_type FROM integration_events WHERE provider = 'c45'")}
        nullable = query_one("SELECT is_nullable FROM information_schema.columns WHERE table_name = 'raw_punches' AND column_name = 'device_id'")
    assert kinds == {"oldq", "new"}
    assert nullable["is_nullable"] == "NO"


def test_c50_due_feed_sync_honours_active_flag_and_backoff(app, monkeypatch):
    from app import calendar_sync as cs

    ics = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:c50-1\r\nSUMMARY:C50 Event\r\nDTSTART:20261210T100000Z\r\nDTEND:20261210T110000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_external_feeds WHERE name LIKE 'C50%'")
            ids = []
            for name in ("C50 Active", "C50 Paused", "C50 Failing"):
                cur.execute(
                    "INSERT INTO calendar_external_feeds (name, provider, feed_url_encrypted, is_active, next_sync_at) VALUES (%s, 'custom_ics', %s, %s, NULL) RETURNING id",
                    (name, cs.encrypt_feed_url(f"https://feeds.example.org/{name.split()[1]}.ics"), name != "C50 Paused"),
                )
                ids.append(cur.fetchone()["id"])
        calls = []

        def fake_http(url, **kw):
            calls.append(url)
            if "Failing" in url:
                return 500, b"nope"
            return 200, ics.encode()

        monkeypatch.setattr(cs, "safe_http_request", fake_http)
        cs.sync_due_feeds(limit=100)
        assert not any("Paused" in u for u in calls)
        rows = {r["name"]: r for r in query_all("SELECT * FROM calendar_external_feeds WHERE name LIKE 'C50%'")}
        assert rows["C50 Active"]["last_sync_status"] == "ok" and rows["C50 Active"]["next_sync_at"] > datetime.now(timezone.utc)
        assert rows["C50 Failing"]["consecutive_failures"] == 1 and rows["C50 Failing"]["next_sync_at"] > datetime.now(timezone.utc)
        before = len(calls)
        cs.sync_due_feeds(limit=100)
        assert len(calls) == before


def test_c50_worker_calendar_step_runs(app, monkeypatch):
    import worker
    from app import calendar_sync as cs

    monkeypatch.setattr(cs, "sync_due_feeds", lambda limit=20: 2)
    monkeypatch.setattr(cs, "sync_enabled_providers", lambda: {"google_calendar": 1})
    worker._last_provider_sync = 0.0
    with app.app_context():
        assert worker.run_calendar_sync() == {"feeds_ok": 2, "providers": 1}
        assert worker.run_calendar_sync() == {"feeds_ok": 2}


# ---------------------------------------------------------------- Automation (C-39 / C-40)


def _mk_rule(action: str, config: dict, trigger: str = "lead.created") -> int:
    from psycopg.types.json import Jsonb

    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO automation_rules (name, trigger_event, condition_json, action_type, action_config_json) VALUES (%s, %s, '{}'::jsonb, %s, %s) RETURNING id",
            (f"C39 {action}", trigger, action, Jsonb(config)),
        )
        return cur.fetchone()["id"]


def test_c39_automation_claiming_inline_lease_and_quiet_success(app):
    from app.automation_engine import process_pending_automation_runs, trigger_automations

    def my_run(rule_id: int, key: str):
        return query_one("SELECT id, status, next_retry_at FROM automation_runs WHERE rule_id = %s AND idempotency_key = %s", (rule_id, f"{key}:rule:{rule_id}"))

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM automation_rules WHERE name LIKE 'C39%'")
        rule = _mk_rule("notify_slack", {"channel": ""})
        before = query_one("SELECT COUNT(*) AS c FROM notifications WHERE title LIKE 'Workflow Executed%'")["c"]
        trigger_automations("lead.created", {"entity_id": 1}, idempotency_key_base="c39:defer", execute_inline=False)
        row = my_run(rule, "c39:defer")
        assert row["status"] == "queued" and row["next_retry_at"] is None
        process_pending_automation_runs()
        assert my_run(rule, "c39:defer")["status"] == "succeeded"
        trigger_automations("lead.created", {"entity_id": 2}, idempotency_key_base="c39:inline")
        assert my_run(rule, "c39:inline")["status"] == "succeeded"
        assert query_one("SELECT COUNT(*) AS c FROM notifications WHERE title LIKE 'Workflow Executed%'")["c"] == before
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO automation_runs (rule_id, trigger_event, idempotency_key, payload_json, status, next_retry_at) VALUES (%s, 'lead.created', 'c39:leased', '{}'::jsonb, 'queued', NOW() + INTERVAL '5 minutes') RETURNING id", (rule,))
            leased = cur.fetchone()["id"]
        process_pending_automation_runs()
        assert query_one("SELECT status FROM automation_runs WHERE id = %s", (leased,))["status"] == "queued"
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM automation_rules WHERE name LIKE 'C39%'")


def test_c39_c40_actions_without_required_config_fail_instead_of_defaulting(app):
    from app.automation_engine import _execute_rule_action

    with app.app_context():
        email_rule = {"id": 1, "name": "r", "trigger_event": "lead.created", "action_type": "send_email", "action_config_json": {}}
        with pytest.raises(ValueError, match="to_email"):
            _execute_rule_action(email_rule, {}, 1)
        act_rule = {"id": 1, "name": "r", "trigger_event": "lead.created", "action_type": "create_activity", "action_config_json": {}}
        with pytest.raises(ValueError, match="entity_id"):
            _execute_rule_action(act_rule, {}, 1)


def test_c39_late_automation_runs_after_commit_and_only_for_recent_days(app, monkeypatch):
    dev_id, _ = _mk_device(app, "C39 Dev")
    emp = _mk_employee(app, "C39-E", "C39 Late", badge="9951")
    captured = []
    monkeypatch.setattr("app.automation_engine.trigger_automations", lambda *a, **k: captured.append((a, k)) or [])
    d = _recent_workday(1)
    _ingest(app, dev_id, [_p("9951", f"{d.isoformat()}T11:30:00"), _p("9951", f"{d.isoformat()}T19:30:00")])
    assert captured and captured[0][1]["execute_inline"] is False and captured[0][0][1]["employee_id"] == emp
    captured.clear()
    _ingest(app, dev_id, [_p("9951", "2026-05-05T11:30:00"), _p("9951", "2026-05-05T19:30:00")])
    assert not captured


# ---------------------------------------------------------------- Calendar (C-03 .. C-36, C-46)

from app import calendar_sync as cs  # noqa: E402
from app.blueprints import calendar_mod as cm  # noqa: E402

VEVENT_TMPL = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{body}END:VCALENDAR\r\n"


def _ics(*events: str) -> str:
    return VEVENT_TMPL.format(body="".join(f"BEGIN:VEVENT\r\n{e}END:VEVENT\r\n" for e in events))


def _mk_feed(app, name: str, url: str = "https://feeds.example.org/secret-token-abc/basic.ics", provider: str = "custom_ics", active: bool = True) -> int:
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_external_feeds WHERE name = %s", (name,))
            cur.execute(
                "INSERT INTO calendar_external_feeds (name, provider, feed_url_encrypted, is_active) VALUES (%s, %s, %s, %s) RETURNING id",
                (name, provider, cs.encrypt_feed_url(url), active),
            )
            return cur.fetchone()["id"]


def _ext_events(app, **where) -> list[dict]:
    with app.app_context():
        return query_all("SELECT * FROM external_calendar_events WHERE " + " AND ".join(f"{k} = %s" for k in where), tuple(where.values()))


def test_c03_javascript_urls_are_never_stored_or_rendered(app, client):
    text = _ics("UID:c03-a\r\nSUMMARY:Evil\r\nDTSTART:20261210T100000Z\r\nURL:javascript:fetch('/x')\r\n", "UID:c03-b\r\nSUMMARY:Fine\r\nDTSTART:20261211T100000Z\r\nURL:https://example.org/e\r\n")
    parsed = {e["title"]: e for e in cs.parse_ics_events(text)}
    assert parsed["Evil"]["external_url"] == "" and parsed["Fine"]["external_url"] == "https://example.org/e"
    for bad in ("javascript:alert(1)", "data:text/html,x", "JaVaScRiPt:alert(1)", "//evil.example", "vbscript:x", " java\nscript:alert(1)"):
        assert cs.safe_external_url(bad) == ""
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE external_uid = 'c03-legacy'")
            cur.execute(
                "INSERT INTO external_calendar_events (provider, external_uid, title, start_at, end_at, external_url) VALUES ('custom_ics', 'c03-legacy', 'C03 Legacy', '2026-12-20T10:00:00Z', '2026-12-20T11:00:00Z', 'javascript:alert(1)')"
            )
    login_as(client, *OWNER)
    evs = client.get("/calendar/api/events?start=2026-12-19T00:00:00Z&end=2026-12-22T00:00:00Z&layers=external").get_json()["events"]
    legacy = next(e for e in evs if e["title"] == "C03 Legacy")
    assert not legacy["source_url"].lower().startswith("javascript") and legacy["source_url"] == "/integrations"
    page = client.get("/calendar").get_data(as_text=True)
    assert "function safeHref" in page and "href = safeHref(ev.source_url)" in page


def test_c05_feed_urls_are_encrypted_masked_and_manager_only(client, app):
    secret_url = "https://calendar.google.com/calendar/ical/private%40x/private-SECRETTOKEN123/basic.ics"
    csrf = login_as(client, *OWNER)
    r = client.post("/calendar/api/feeds", headers=_hdr(csrf), json={"name": "C05 Feed", "provider": "google_calendar", "feed_url": secret_url})
    assert r.status_code == 201
    assert "SECRETTOKEN123" not in r.get_data(as_text=True)
    fid = r.get_json()["feed"]["id"]
    listing = client.get("/calendar/api/integrations")
    assert listing.status_code == 200 and "SECRETTOKEN123" not in listing.get_data(as_text=True)
    feed = next(f for f in listing.get_json()["feeds"] if f["id"] == fid)
    assert "feed_url" not in feed and feed["url_hint"] == "https://calendar.google.com/…"
    with app.app_context():
        row = query_one("SELECT feed_url, feed_url_encrypted FROM calendar_external_feeds WHERE id = %s", (fid,))
        assert row["feed_url"] == "" and "SECRETTOKEN123" not in row["feed_url_encrypted"] and cs.get_feed_url({**row, "id": fid}) == secret_url
    for creds in (EDITOR, BD, ACCOUNTS):
        login_as(client, *creds)
        assert client.get("/calendar/api/integrations").status_code == 403


def test_c05_legacy_plaintext_urls_are_encrypted_on_use_and_errors_are_scrubbed(app, monkeypatch):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_external_feeds WHERE name = 'C05 Legacy'")
            cur.execute("INSERT INTO calendar_external_feeds (name, provider, feed_url) VALUES ('C05 Legacy', 'custom_ics', 'https://h.example.org/PRIVATEPATH999/x.ics') RETURNING id")
            fid = cur.fetchone()["id"]
        monkeypatch.setattr(cs, "safe_http_request", lambda url, **k: (_ for _ in ()).throw(RuntimeError(f"connect to {url} failed")))
        res = cs.sync_external_ics_feed(fid)
        row = query_one("SELECT feed_url, feed_url_encrypted, last_sync_message FROM calendar_external_feeds WHERE id = %s", (fid,))
    assert res["ok"] is False and "PRIVATEPATH999" not in res["error"] and "PRIVATEPATH999" not in row["last_sync_message"]
    assert row["feed_url"] == "" and row["feed_url_encrypted"]


def test_c23_non_managers_cannot_manage_feeds_or_provider_sync(client, app):
    fid = _mk_feed(app, "C23 Feed")
    for creds in (EDITOR, BD, ACCOUNTS):
        csrf = login_as(client, *creds)
        h = _hdr(csrf)
        assert client.post("/calendar/api/feeds", headers=h, json={"name": "x", "feed_url": "https://a.example.org/x.ics"}).status_code == 403
        assert client.post(f"/calendar/api/feeds/{fid}/sync", headers=h, json={"ics_content": "x"}).status_code == 403
        assert client.post(f"/calendar/api/feeds/{fid}/delete", headers=h, json={}).status_code == 403
        assert client.post(f"/calendar/api/feeds/{fid}/toggle", headers=h, json={"is_active": False}).status_code == 403
        assert client.post("/calendar/api/sync/google_calendar", headers=h, json={}).status_code == 403
    with app.app_context():
        assert query_one("SELECT id FROM calendar_external_feeds WHERE id = %s", (fid,)) is not None
    assert "openExternalSyncModal()" not in client.get("/calendar").get_data(as_text=True)
    csrf = login_as(client, *PM)
    assert client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"is_active": True}).status_code == 200


def test_c23_ics_override_ignored_outside_testing_and_uids_are_scoped_per_feed(client, app, monkeypatch):
    fa = _mk_feed(app, "C23 Feed A", "https://a.example.org/a.ics")
    fb = _mk_feed(app, "C23 Feed B", "https://b.example.org/b.ics")
    csrf = login_as(client, *OWNER)
    same_uid = lambda title: _ics(f"UID:shared-1@example\r\nSUMMARY:{title}\r\nDTSTART:20261212T100000Z\r\nDTEND:20261212T110000Z\r\n")  # noqa: E731
    assert client.post(f"/calendar/api/feeds/{fa}/sync", headers=_hdr(csrf), json={"ics_content": same_uid("From A")}).status_code == 200
    assert client.post(f"/calendar/api/feeds/{fb}/sync", headers=_hdr(csrf), json={"ics_content": same_uid("From B")}).status_code == 200
    assert {e["title"] for e in _ext_events(app, external_uid="shared-1@example")} == {"From A", "From B"}
    assert client.post(f"/calendar/api/feeds/{fa}/delete", headers=_hdr(csrf), json={}).status_code == 200
    assert {e["title"] for e in _ext_events(app, external_uid="shared-1@example")} == {"From B"}

    fetched = []
    monkeypatch.setattr(cs, "safe_http_request", lambda url, **k: fetched.append(url) or (200, same_uid("Network").encode()))
    # Outside TESTING a role that requires MFA is confined to enrolment (403) unless this is explicit local development.
    monkeypatch.setenv("ALLOW_INSECURE_DEV", "1")
    app.config["TESTING"] = False
    app.config["REQUIRE_MFA_DESIGNATIONS"] = ""
    try:
        r = client.post(f"/calendar/api/feeds/{fb}/sync", headers=_hdr(csrf), json={"ics_content": _ics("UID:evil\r\nSUMMARY:Injected\r\nDTSTART:20261212T100000Z\r\n")})
    finally:
        app.config["TESTING"] = True
        app.config.pop("REQUIRE_MFA_DESIGNATIONS", None)
    assert r.status_code == 200 and fetched == ["https://b.example.org/b.ics"]
    assert not _ext_events(app, external_uid="evil") and {e["title"] for e in _ext_events(app, external_uid="shared-1@example")} == {"Network"}


def test_c23_push_requires_event_ownership(client, app):
    csrf_pm = login_as(client, *PM)
    pm_ev = client.post("/calendar/api/events", headers=_hdr(csrf_pm), json={"title": "C23 PM Private", "category": "personal_reminder", "start_at": "2026-12-14T10:00:00+06:00", "notes": "secret notes"}).get_json()["event"]["id"]
    csrf_ed = login_as(client, *EDITOR)
    assert client.post(f"/calendar/api/events/{pm_ev}/push/google_calendar", headers=_hdr(csrf_ed), json={}).status_code == 403
    own = client.post("/calendar/api/events", headers=_hdr(csrf_ed), json={"title": "C23 Own", "start_at": "2026-12-14T10:00:00+06:00"}).get_json()["event"]["id"]
    with app.app_context():
        from app.adapters import upsert_connection

        upsert_connection("google_calendar", True, True, {}, {"access_token": "tok"}, None)
    assert client.post(f"/calendar/api/events/{own}/push/google_calendar", headers=_hdr(csrf_ed), json={}).status_code == 403
    csrf_pm = login_as(client, *PM)
    pm_own = client.post("/calendar/api/events", headers=_hdr(csrf_pm), json={"title": "C23 PM Own", "start_at": "2026-12-14T10:00:00+06:00"}).get_json()["event"]["id"]
    assert client.post(f"/calendar/api/events/{pm_own}/push/google_calendar", headers=_hdr(csrf_pm), json={}).status_code == 200
    assert client.post("/calendar/api/events/99999999/push/google_calendar", headers=_hdr(csrf_pm), json={}).status_code == 404


def test_c24_naive_times_are_studio_local_and_validation_returns_400(client, app):
    csrf = login_as(client, *OWNER)
    h = _hdr(csrf)
    r = client.post("/calendar/api/events", headers=h, json={"title": "C24 Eleven", "start_at": "2026-12-11T11:00", "end_at": "2026-12-11T12:00"})
    assert r.status_code == 201
    ev_id = r.get_json()["event"]["id"]
    with app.app_context():
        row = query_one("SELECT start_at FROM calendar_events WHERE id = %s", (ev_id,))
    assert row["start_at"] == datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)
    assert client.post("/calendar/api/events", headers=h, json={"title": "bad", "start_at": "garbage"}).status_code == 400
    assert client.post(f"/calendar/api/events/{ev_id}", headers=h, json={"end_at": "2026-12-11T01:00"}).status_code == 400
    assert client.post(f"/calendar/api/events/{ev_id}", headers=h, json={"start_at": "garbage"}).status_code == 400
    assert client.get("/calendar/api/events?start=junk").status_code == 400
    assert client.get("/calendar/api/events?start=2026-01-01T00:00:00Z&end=2026-12-31T00:00:00Z").status_code == 400
    page = client.get("/calendar").get_data(as_text=True)
    assert "function dhakaDay" in page and ".slice(0, 10) === key" not in page


def test_c24_all_day_items_are_anchored_to_dhaka_dates(client, app):
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM holidays WHERE holiday_date = '2026-12-27'")
            cur.execute("INSERT INTO holidays (holiday_date, name) VALUES ('2026-12-27', 'C24 Holiday')")
    login_as(client, *OWNER)
    evs = client.get("/calendar/api/events?start=2026-12-26T00:00:00Z&end=2026-12-29T00:00:00Z&layers=people").get_json()["events"]
    hol = next(e for e in evs if e["title"] == "Holiday: C24 Holiday")
    assert hol["date"] == "2026-12-27" and hol["start"].startswith("2026-12-26T18:00:00")
    ics = cm._build_ics([hol])
    assert "DTSTART;VALUE=DATE:20261227" in ics and "DTEND;VALUE=DATE:20261228" in ics


def test_c25_refresh_backoff_and_preserved_flags(app, monkeypatch):
    from app import adapters
    from app.adapters import refresh_expiring_oauth_tokens, upsert_connection

    calls = []
    monkeypatch.setattr(adapters, "refresh_oauth_token", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(RuntimeError("invalid_grant")))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = 'google_calendar'")
            cur.execute("DELETE FROM integration_events WHERE provider = 'google_calendar'")
        upsert_connection("google_calendar", True, False, {"client_id": "cid"}, {"client_secret": "cs", "refresh_token": "rt", "access_token": "at"}, None, auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
        assert refresh_expiring_oauth_tokens() == 0
        assert refresh_expiring_oauth_tokens() == 0
        row = query_one("SELECT refresh_failures, next_refresh_at, is_enabled FROM integration_connections WHERE provider = 'google_calendar'")
        failures = query_one("SELECT COUNT(*) AS c FROM integration_events WHERE provider = 'google_calendar' AND event_type = 'oauth_token_refresh_failed'")["c"]
    assert len(calls) == 1 and row["refresh_failures"] == 1 and row["next_refresh_at"] > datetime.now(timezone.utc) and failures == 1 and row["is_enabled"] is True


def test_c25_repeated_failures_disable_connection_and_missing_refresh_token_is_reported(app, monkeypatch):
    from app import adapters

    monkeypatch.setattr(adapters, "REFRESH_MAX_FAILURES", 2)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = 'outlook_365'")
        adapters.upsert_connection("outlook_365", True, False, {}, {"access_token": "at"}, None, auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
        adapters.refresh_expiring_oauth_tokens()
        row = query_one("SELECT refresh_failures FROM integration_connections WHERE provider = 'outlook_365'")
        assert row["refresh_failures"] == 1
        assert query_one("SELECT id FROM integration_events WHERE provider = 'outlook_365' AND error_message LIKE 'No refresh_token%'") is not None
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET next_refresh_at = NULL WHERE provider = 'outlook_365'")
        adapters.refresh_expiring_oauth_tokens()
        assert query_one("SELECT is_enabled FROM integration_connections WHERE provider = 'outlook_365'")["is_enabled"] is False
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = 'outlook_365'")


def test_c25_successful_live_refresh_keeps_sandbox_flag_and_updater(app, monkeypatch):
    from app import adapters

    monkeypatch.setattr(adapters, "_is_testing", lambda: False)
    monkeypatch.delenv("ALLOW_MOCK_OAUTH", raising=False)
    monkeypatch.setattr(adapters, "refresh_oauth_token", lambda *a, **k: {"access_token": "new-at", "expires_in": 3600})
    with app.app_context():
        owner_id = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = 'google_calendar'")
        adapters.upsert_connection("google_calendar", True, True, {"client_id": "cid"}, {"client_secret": "cs", "refresh_token": "rt"}, owner_id, auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
        assert adapters.refresh_expiring_oauth_tokens() == 1
        row = query_one("SELECT sandbox_mode, is_enabled, updated_by, refresh_failures FROM integration_connections WHERE provider = 'google_calendar'")
    assert row["sandbox_mode"] is True and row["is_enabled"] is True and row["updated_by"] == owner_id and row["refresh_failures"] == 0


def test_c26_sandbox_preview_not_persisted_and_unreadable_credentials_fail(app, monkeypatch):
    from app import adapters

    monkeypatch.setattr(cs, "_is_testing", lambda: False)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider IN ('google_calendar','clickup','outlook_365')")
            cur.execute("DELETE FROM external_calendar_events WHERE provider IN ('google_calendar','clickup','outlook_365')")
        for prov in ("google_calendar", "clickup", "outlook_365"):
            adapters.upsert_connection(prov, True, True, {}, {"access_token": "tok"}, None)
        for fn in (cs.sync_google_calendar, cs.sync_clickup_tasks, cs.sync_outlook_calendar):
            res = fn()
            assert res["ok"] is True and res["simulated"] is True and res["synced"] == 0 and res["preview"]
        assert query_one("SELECT COUNT(*) AS c FROM external_calendar_events WHERE provider IN ('google_calendar','clickup','outlook_365')")["c"] == 0

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET sandbox_mode = FALSE, credentials_encrypted = 'gAAAAAnot-a-valid-token' WHERE provider = 'google_calendar'")
        bad = cs.sync_google_calendar()
        assert bad["ok"] is False and bad["error"] == "credentials_unreadable"
        assert query_one("SELECT id FROM notifications WHERE title LIKE 'Calendar sync blocked: google_calendar%' ORDER BY id DESC LIMIT 1") is not None
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE integration_connections SET sandbox_mode = FALSE, credentials_encrypted = '' WHERE provider = 'clickup'")
        assert cs.sync_clickup_tasks()["ok"] is False


def test_c26_get_connection_raw_does_not_swallow_database_errors(app, monkeypatch):
    from app import adapters

    monkeypatch.setattr(adapters, "query_one", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    with app.app_context():
        with pytest.raises(RuntimeError):
            adapters.get_connection_raw("google_calendar")


def _enable_live(app, provider: str, cfg: dict | None = None):
    from app import adapters

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = %s", (provider,))
        adapters.upsert_connection(provider, True, False, cfg or {}, {"access_token": "tok-1"}, None)


def test_c27_google_pagination_malformed_events_and_reconciliation(app, monkeypatch):
    _enable_live(app, "google_calendar")
    monkeypatch.setattr(cs, "_is_testing", lambda: False)
    soon = datetime.now(timezone.utc) + timedelta(days=5)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE provider = 'google_calendar'")
            cur.execute("INSERT INTO external_calendar_events (provider, external_uid, title, start_at, end_at, last_seen_at) VALUES ('google_calendar', 'stale-1', 'Stale', %s, %s, NOW() - INTERVAL '2 days')", (soon, soon + timedelta(hours=1)))
    def ev(i, bad=False):
        s = "garbage" if bad else (soon + timedelta(hours=i)).isoformat()
        return {"id": f"g{i}", "summary": f"G{i}", "start": {"dateTime": s}, "end": {"dateTime": (soon + timedelta(hours=i + 1)).isoformat()}}

    pages = {"": {"items": [ev(1), ev(2)], "nextPageToken": "p2"}, "p2": {"items": [ev(3), ev(4, bad=True)]}}
    urls = []

    def fake(url, **kw):
        urls.append(url)
        token = re.search(r"pageToken=([^&]+)", url)
        return 200, json.dumps(pages[token.group(1) if token else ""]).encode()

    monkeypatch.setattr(cs, "safe_http_request", fake)
    try:
        with app.app_context():
            res = cs.sync_google_calendar()
        assert res["synced"] == 3 and res["skipped"] == 1 and res["removed"] == 0 and len(urls) == 2
        pages["p2"]["items"] = [ev(3)]
        with app.app_context():
            res2 = cs.sync_google_calendar()
        assert res2["synced"] == 3 and res2["removed"] == 1 and not _ext_events(app, external_uid="stale-1")
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE provider = 'google_calendar'")
            cur.execute("DELETE FROM integration_connections WHERE provider = 'google_calendar'")


def test_c27_rate_limit_and_refresh_on_401(app, monkeypatch):
    _enable_live(app, "google_calendar")
    monkeypatch.setattr(cs, "_is_testing", lambda: False)
    monkeypatch.setattr(cs, "safe_http_request", lambda *a, **k: (429, b"slow down"))
    with app.app_context():
        res = cs.sync_google_calendar()
    assert res["ok"] is False and "rate limited" in res["error"]

    seen = []

    def fake(url, **kw):
        seen.append(kw["headers"]["Authorization"])
        return (401, b"expired") if len(seen) == 1 else (200, b'{"items": []}')

    monkeypatch.setattr(cs, "safe_http_request", fake)
    monkeypatch.setattr(cs, "refresh_connection_now", lambda provider: True)
    monkeypatch.setattr(cs, "_token_of", lambda provider: "fresh-token")
    with app.app_context():
        out = cs.sync_google_calendar()
    assert out["ok"] is True and seen == ["Bearer tok-1", "Bearer fresh-token"]


def test_c27_clickup_and_outlook_pagination(app, monkeypatch):
    monkeypatch.setattr(cs, "_is_testing", lambda: False)
    _enable_live(app, "clickup", {"list_id": "L1"})
    due = int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp() * 1000)
    task = lambda i: {"id": f"t{i}", "name": f"T{i}", "due_date": str(due), "status": {"status": "open"}}  # noqa: E731
    pages = {0: {"tasks": [task(1), task(2)], "last_page": False}, 1: {"tasks": [task(3), {"name": "no id", "due_date": str(due)}], "last_page": True}}
    monkeypatch.setattr(cs, "safe_http_request", lambda url, **k: (200, json.dumps(pages[int(re.search(r"page=(\d+)", url).group(1))]).encode()))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE provider = 'clickup'")
    try:
        with app.app_context():
            res = cs.sync_clickup_tasks()
        assert res["synced"] == 3 and res["skipped"] == 1 and res["truncated"] is False

        _enable_live(app, "outlook_365")
        start = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.0000000")
        item = lambda i: {"id": f"o{i}", "subject": f"O{i}", "start": {"dateTime": start}, "end": {"dateTime": start}}  # noqa: E731
        seq = [{"value": [item(1)], "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/calendarview?page=2"}, {"value": [item(2)]}]
        urls = []

        def graph(url, **kw):
            urls.append(url)
            return 200, json.dumps(seq[len(urls) - 1]).encode()

        monkeypatch.setattr(cs, "safe_http_request", graph)
        with app.app_context():
            out = cs.sync_outlook_calendar()
        assert out["synced"] == 2 and len(urls) == 2 and urls[1].endswith("page=2")
        seq[0]["@odata.nextLink"] = "https://evil.example/steal"
        urls.clear()
        with app.app_context():
            out2 = cs.sync_outlook_calendar()
        assert len(urls) == 1 and out2["truncated"] is True
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE provider IN ('clickup', 'outlook_365')")
            cur.execute("DELETE FROM integration_connections WHERE provider IN ('clickup', 'outlook_365')")


def test_c28_reconcile_cancelled_inactive_and_status_filter(client, app):
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM external_calendar_events WHERE start_at < '2026-12-17T00:00:00Z' AND end_at > '2026-12-14T00:00:00Z'")
    fid = _mk_feed(app, "C28 Feed", "https://c28.example.org/f.ics")
    try:
        csrf = login_as(client, *OWNER)
        two = _ics("UID:c28-a\r\nSUMMARY:C28 Keep\r\nDTSTART:20261215T100000Z\r\n", "UID:c28-b\r\nSUMMARY:C28 Gone\r\nDTSTART:20261215T120000Z\r\n", "UID:c28-c\r\nSUMMARY:C28 Cancelled\r\nDTSTART:20261215T140000Z\r\nSTATUS:CANCELLED\r\n")
        assert client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": two}).get_json()["synced"] == 3
        titles = lambda: {e["title"] for e in client.get("/calendar/api/events?start=2026-12-14T00:00:00Z&end=2026-12-17T00:00:00Z&layers=external").get_json()["events"]}  # noqa: E731
        assert titles() == {"C28 Keep", "C28 Gone"}
        one = _ics("UID:c28-a\r\nSUMMARY:C28 Keep\r\nDTSTART:20261215T100000Z\r\n")
        res = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": one}).get_json()
        assert res["removed"] == 2 and titles() == {"C28 Keep"}
        bad = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": "not a calendar"})
        assert bad.status_code == 400 and titles() == {"C28 Keep"}
        assert client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"is_active": False}).status_code == 200
        assert titles() == set()
        inactive = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": one})
        assert inactive.status_code == 400 and "inactive" in inactive.get_json()["error"].lower()
        client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"is_active": True})
        assert titles() == {"C28 Keep"}
    finally:
        with app.app_context(), db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE feed_id = %s", (fid,))
            cur.execute("DELETE FROM calendar_external_feeds WHERE id = %s", (fid,))


def test_c29_ics_parser_valarm_timezones_and_all_day():
    text = _ics(
        "UID:v1\r\nSUMMARY:Real Title\r\nDESCRIPTION:Real description\r\nDTSTART;TZID=\"America/New_York\":20261210T100000\r\nDTEND;TZID=\"America/New_York\":20261210T110000\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nSUMMARY:Alarm Summary\r\nDESCRIPTION:Reminder\r\nEND:VALARM\r\n",
        "UID:v2\r\nSUMMARY:Windows Zone\r\nDTSTART;TZID=Pacific Standard Time:20261210T100000\r\n",
        "UID:v3\r\nSUMMARY:Floating\r\nDTSTART:20261210T100000\r\n",
        "UID:v4\r\nSUMMARY:All Day\r\nDTSTART;VALUE=DATE:20261225\r\nDTEND;VALUE=DATE:20261226\r\n",
        "UID:v5\r\nSUMMARY:Path\\\\new\\, with\\; escapes\\nline2\r\nDTSTART:20261210T100000Z\r\nDURATION:PT90M\r\n",
    )
    ev = {e["external_uid"]: e for e in cs.parse_ics_events(text.replace("BEGIN:VEVENT", "begin:vevent", 1))}
    assert ev["v1"]["title"] == "Real Title" and ev["v1"]["description"] == "Real description"
    assert ev["v1"]["start_at"] == datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    assert ev["v2"]["start_at"] == datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
    assert ev["v3"]["start_at"] == datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)
    assert ev["v4"]["all_day"] and ev["v4"]["start_at"] == datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc) and ev["v4"]["end_at"] - ev["v4"]["start_at"] == timedelta(days=1)
    assert ev["v5"]["title"] == "Path\\new, with; escapes\nline2" and ev["v5"]["end_at"] - ev["v5"]["start_at"] == timedelta(minutes=90)


def test_c29_rrule_expansion_exdate_override_and_bounds():
    text = _ics(
        "UID:rr\r\nSUMMARY:Standup\r\nDTSTART:20261201T100000Z\r\nDTEND:20261201T103000Z\r\nRRULE:FREQ=WEEKLY;BYDAY=TU,TH;COUNT=6\r\nEXDATE:20261203T100000Z\r\n",
        "UID:rr\r\nSUMMARY:Standup Moved\r\nDTSTART:20261208T120000Z\r\nDTEND:20261208T123000Z\r\nRECURRENCE-ID:20261208T100000Z\r\n",
        "UID:mo\r\nSUMMARY:Monthly\r\nDTSTART:20261115T090000Z\r\nRRULE:FREQ=MONTHLY;COUNT=3\r\n",
        "UID:endless\r\nSUMMARY:Daily\r\nDTSTART:20261201T090000Z\r\nRRULE:FREQ=DAILY\r\n",
    )
    win0, win1 = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2027, 3, 1, tzinfo=timezone.utc)
    out = cs.parse_ics_events(text, win0, win1)
    standups = sorted((e for e in out if e["external_uid"].startswith("rr::")), key=lambda e: e["start_at"])
    assert [e["start_at"].strftime("%m-%d %H:%M") for e in standups] == ["12-01 10:00", "12-08 12:00", "12-10 10:00", "12-15 10:00", "12-17 10:00"]
    assert standups[1]["title"] == "Standup Moved" and standups[0]["end_at"] - standups[0]["start_at"] == timedelta(minutes=30)
    assert len([e for e in out if e["external_uid"].startswith("mo::")]) == 3
    daily = [e for e in out if e["external_uid"].startswith("endless::")]
    assert 0 < len(daily) <= cs.MAX_INSTANCES_PER_RULE and max(e["start_at"] for e in daily) <= win1


def test_c30_feed_token_hardening(client, app, monkeypatch):
    csrf = login_as(client, *OWNER)
    issued = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    assert issued["prefix"] == "szcal_" and issued["expires_at"]
    with app.app_context():
        row = query_one("SELECT token_prefix, expires_at, last_used_at FROM calendar_feed_tokens WHERE user_id = (SELECT id FROM users WHERE email = %s)", (OWNER[0],))
    assert row["token_prefix"] == "szcal_" and row["expires_at"] > datetime.now(timezone.utc) + timedelta(days=80)

    seen = {}
    real = cm.collect_unified_events
    monkeypatch.setattr(cm, "collect_unified_events", lambda user, s, e, layers=None, warnings=None: seen.setdefault("layers", layers) and real(user, s, e, layers))
    anon = app.test_client()
    feed = anon.get(issued["feed_url"])
    assert feed.status_code == 200 and "private" in feed.headers["Cache-Control"] and "no-store" in feed.headers["Cache-Control"]
    assert "noindex" in feed.headers["X-Robots-Tag"]
    assert seen["layers"] == cm.FEED_TOKEN_LAYERS and not (seen["layers"] & cm.FEED_TOKEN_EXCLUDED_LAYERS)
    with app.app_context():
        assert query_one("SELECT last_used_at FROM calendar_feed_tokens WHERE user_id = (SELECT id FROM users WHERE email = %s)", (OWNER[0],))["last_used_at"] is not None
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE calendar_feed_tokens SET expires_at = NOW() - INTERVAL '1 day' WHERE user_id = (SELECT id FROM users WHERE email = %s)", (OWNER[0],))
    assert anon.get(issued["feed_url"]).status_code == 404

    again = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    assert anon.get(again["feed_url"]).status_code == 200
    assert client.post("/calendar/api/feed-token/revoke", headers=_hdr(csrf), json={}).get_json()["revoked"] is True
    assert anon.get(again["feed_url"]).status_code == 404


def test_c30_feed_token_failures_are_throttled(app, monkeypatch):
    cm.feed_token_throttle.reset()
    monkeypatch.setattr(cm.feed_token_throttle, "max_failures", 3)
    anon = app.test_client()
    codes = [anon.get(f"/calendar/feed/szcal_bad{i}.ics").status_code for i in range(5)]
    assert codes == [404, 404, 404, 429, 429]
    cm.feed_token_throttle.reset()


def test_c31_outbound_caps_dns_timeout_and_event_limits(app, monkeypatch):
    import socket
    import time as _time
    from app import adapters

    class Resp:
        status = 200
        size = 10**6

        def __init__(self):
            self.left = Resp.size

        def read(self, n=-1):
            take = self.left if n < 0 else min(n, self.left)
            self.left -= take
            return b"x" * take

    class Conn:
        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            pass

        def getresponse(self):
            return Resp()

        def close(self):
            pass

    monkeypatch.setattr(adapters, "_resolve_and_validate_url", lambda url: ("http", "h.test", 80, "1.2.3.4", "/|h.test"))
    monkeypatch.setattr(adapters.http.client, "HTTPConnection", Conn)
    with pytest.raises(ValueError, match="exceeded"):
        adapters.safe_http_request("http://h.test/", method="GET", max_bytes=100)
    Resp.size = 8
    code, body = adapters.safe_http_request("http://h.test/", method="GET", max_bytes=10)
    assert code == 200 and len(body) == 8

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: _time.sleep(0.6))
    with pytest.raises(ValueError, match="timed out"):
        adapters._getaddrinfo_with_timeout("slow.example", 80, timeout=0.05)

    monkeypatch.setattr(cs, "MAX_EVENTS_PER_SYNC", 3)
    big = _ics(*[f"UID:big{i}\r\nSUMMARY:Big {i}\r\nDTSTART:2026121{i % 10}T100000Z\r\n" for i in range(8)])
    fid = _mk_feed(app, "C31 Feed", "https://c31.example.org/f.ics")
    with app.app_context():
        res = cs.sync_external_ics_feed(fid, big)
    assert res["synced"] == 3 and res["truncated"] is True and res["removed"] == 0
    monkeypatch.setattr(cs, "MAX_FEED_BYTES", 50)
    with app.app_context():
        assert cs.sync_external_ics_feed(fid, big)["ok"] is False


def test_c33_ics_export_strips_control_characters_and_uses_configured_domain(app):
    nasty = "Title\rATTACH:http://evil\u2028X\x0bY\r\nLine2,semi;colon"
    with app.test_request_context():
        app.config["APP_BASE_URL"] = "https://erp.acme.example"
        try:
            ics = cm._build_ics([{"id": "custom-1", "title": nasty, "start": "2026-12-10T10:00:00+00:00", "end": "2026-12-10T11:00:00+00:00", "all_day": False, "location": "a\rb"}])
        finally:
            app.config["APP_BASE_URL"] = "http://localhost:5050"
    assert "\r" not in ics.replace("\r\n", "") and "\u2028" not in ics and "\x0b" not in ics
    assert "ATTACH:http" not in "\n".join(ln for ln in ics.split("\r\n") if ln.startswith("ATTACH"))
    assert "UID:custom-1@erp.acme.example" in ics and "storyzenic.com" not in ics


def test_c34_external_layer_failure_is_logged_and_reported(client, app, monkeypatch, caplog):
    real = cm.query_all

    def flaky(sql, params=None):
        if "external_calendar_events" in sql:
            raise RuntimeError("schema drift")
        return real(sql, params)

    monkeypatch.setattr(cm, "query_all", flaky)
    login_as(client, *OWNER)
    with caplog.at_level("ERROR"):
        body = client.get("/calendar/api/events?layers=external").get_json()
    assert body["ok"] is True and body["warnings"] == ["external layer unavailable"]
    assert any("External calendar layer query failed" in r.message for r in caplog.records)


def test_c35_event_validation(client, app):
    csrf = login_as(client, *OWNER)
    h = _hdr(csrf)
    base = {"title": "C35", "start_at": "2026-12-16T10:00:00+06:00"}
    assert client.post("/calendar/api/events", headers=h, json={**base, "linked_entity_id": "abc"}).status_code == 400
    assert client.post("/calendar/api/events", headers=h, json={**base, "linked_entity_id": "١٢٣"}).status_code == 400
    assert client.post("/calendar/api/events", headers=h, json={**base, "linked_entity_type": "bogus"}).status_code == 400
    assert client.post("/calendar/api/events", headers=h, json={**base, "title": "t" * 241}).status_code == 400
    assert client.post("/calendar/api/events", headers=h, json={**base, "notes": "n" * 4001}).status_code == 400
    assert client.post("/calendar/api/events", headers=h, json={**base, "attendee_ids": "x"}).status_code == 400
    with app.app_context():
        real_emp = query_one("SELECT id FROM employees ORDER BY id LIMIT 1")["id"]
    ok = client.post("/calendar/api/events", headers=h, json={**base, "all_day": "false", "attendee_ids": [real_emp, 99999999, "٣"], "notes": "keep me", "location_or_link": "room"})
    assert ok.status_code == 201
    ev = ok.get_json()["event"]
    assert ev["all_day"] is False and ev["attendee_ids"] == [real_emp]
    cleared = client.post(f"/calendar/api/events/{ev['id']}", headers=h, json={"notes": "", "location_or_link": None})
    assert cleared.get_json()["event"]["notes"] == "" and cleared.get_json()["event"]["location_or_link"] == ""
    assert client.post(f"/calendar/api/events/{ev['id']}", headers=h, json={"notes": "n" * 4001}).status_code == 400
    assert client.post(f"/calendar/api/events/{ev['id']}", headers=h, json={"start_at": "2026-12-17T10:00:00+06:00", "end_at": "2026-12-16T10:00:00+06:00"}).status_code == 400


def test_c36_editor_sees_neither_leave_type_nor_external_descriptions(client, app):
    emp = _mk_employee(app, "C36-E", "C36 Medical Leaver")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM leave_requests WHERE employee_id = %s", (emp,))
            cur.execute("INSERT INTO leave_requests (employee_id, leave_date, leave_type, status) VALUES (%s, '2026-12-22', 'unpaid', 'approved')", (emp,))
            cur.execute("DELETE FROM external_calendar_events WHERE external_uid = 'c36-ext'")
            cur.execute("INSERT INTO external_calendar_events (provider, external_uid, title, start_at, end_at, description) VALUES ('custom_ics', 'c36-ext', 'C36 External', '2026-12-22T10:00:00Z', '2026-12-22T11:00:00Z', 'PRIVATE-DESCRIPTION')")
    q = "/calendar/api/events?start=2026-12-21T00:00:00Z&end=2026-12-24T00:00:00Z&layers=people,external"
    login_as(client, *EDITOR)
    ed = client.get(q).get_json()["events"]
    assert any(e["title"] == "Leave: C36 Medical Leaver" for e in ed)
    assert "PRIVATE-DESCRIPTION" not in json.dumps(ed) and "unpaid" not in json.dumps(ed)
    login_as(client, *OWNER)
    ow = client.get(q).get_json()["events"]
    assert any(e["title"] == "Leave (unpaid): C36 Medical Leaver" for e in ow) and "PRIVATE-DESCRIPTION" in json.dumps(ow)


def test_c46_provider_push_is_idempotent_and_withholds_notes_by_default(app, monkeypatch):
    from app import adapters

    monkeypatch.setattr(cs, "_sandbox_or_testing", lambda conn: False)
    with app.app_context():
        owner_id = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider IN ('google_calendar','clickup')")
            cur.execute(
                "INSERT INTO calendar_events (title, start_at, end_at, notes, location_or_link, created_by) VALUES ('C46 Event', '2026-12-18T04:00:00Z', '2026-12-18T05:00:00Z', 'INTERNAL NOTES', 'Room 1', %s) RETURNING id",
                (owner_id,),
            )
            ev_id = cur.fetchone()["id"]
        adapters.upsert_connection("google_calendar", True, False, {"calendar_id": "primary"}, {"access_token": "tok"}, None)
        adapters.upsert_connection("clickup", True, False, {"list_id": "L9"}, {"access_token": "tok"}, None)
        calls = []

        def fake(url, method="GET", data=None, headers=None, timeout=10, **kw):
            calls.append((method, url, json.loads(data) if data else None))
            if "clickup" in url:
                return 200, json.dumps({"id": "cu-1", "url": "https://app.clickup.com/t/cu-1"}).encode()
            if method == "POST" and len(calls) == 3:
                return 409, b"exists"
            body = json.loads(data)
            return 200, json.dumps({"id": body.get("id") or "sevt-existing", "htmlLink": "javascript:alert(1)"}).encode()

        monkeypatch.setattr(cs, "safe_http_request", fake)
        first = cs.push_studio_event_to_provider(ev_id, "google_calendar")
        second = cs.push_studio_event_to_provider(ev_id, "google_calendar")
        assert first["ok"] and second["ok"]
        assert calls[0][0] == "POST" and calls[0][2]["id"] == f"sevt{ev_id:08d}" and calls[0][2]["description"] == ""
        assert calls[1][0] == "PATCH" and calls[1][1].endswith(f"/events/sevt{ev_id:08d}")
        assert first["external_refs"]["google_calendar_url"] == ""
        with_notes = cs.push_studio_event_to_provider(ev_id, "google_calendar", include_notes=True)
        assert with_notes["ok"] and calls[-1][2]["description"] == "INTERNAL NOTES"

        cs.push_studio_event_to_provider(ev_id, "clickup")
        cs.push_studio_event_to_provider(ev_id, "clickup")
        cu = [c for c in calls if "clickup" in c[1]]
        assert [c[0] for c in cu] == ["POST", "PUT"] and "INTERNAL NOTES" not in json.dumps(cu)
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_events WHERE id = %s", (ev_id,))
            cur.execute("DELETE FROM integration_connections WHERE provider IN ('google_calendar','clickup')")
