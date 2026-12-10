"""Round-2 remediation tests for area C (attendance / K40 / sync agent / worker / calendar / automation), R-C-01 .. R-C-38."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import threading
import time
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from app.blueprints import attendance as att
from app.db import db_cursor, query_all, query_one
from tests.conftest import login_as
from tests.test_remediation_c import OWNER, PM, _day, _hdr, _ingest, _mk_device, _mk_employee, _p

ROOT = Path(__file__).resolve().parent.parent


def _recent_local(minutes_ago: int = 5) -> str:
    return (datetime.now(timezone.utc).astimezone(att.DHAKA_TZ) - timedelta(minutes=minutes_ago)).replace(tzinfo=None, microsecond=0).isoformat()


# ====================================================================================================================
# Sync agent (R-C-01, 04, 13, 15, 16, 17, 18, 37)
# ====================================================================================================================


@pytest.fixture()
def agent(tmp_path, monkeypatch):
    from sync_agent import agent as ag

    monkeypatch.setattr(ag, "QUEUE_FILE", tmp_path / "queue.json")
    monkeypatch.setattr(ag, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(ag, "DEAD_LETTER_FILE", tmp_path / "dead.json")
    monkeypatch.setenv("DEVICE_TIMEZONE", "Asia/Dhaka")
    return ag


def _punches(n: int, start_min: int = 0) -> list[dict]:
    base = datetime(2026, 11, 1, 8, 0, 0)
    return [{"device_user_id": "1", "punch_time_local": (base + timedelta(minutes=start_min + i)).isoformat(), "raw_status": 0} for i in range(n)]


class _FakeHttpError(HTTPError):
    def __init__(self, code: int, body: bytes = b"{}"):
        import io

        super().__init__("http://erp.test/api/v1/attendance/push", code, "x", {}, io.BytesIO(body))


@pytest.mark.parametrize("code", [401, 403, 404, 405])
def test_rc01_auth_and_config_errors_keep_the_queue_and_never_dead_letter(agent, monkeypatch, code):
    ag = agent
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": _punches(30), "clock_drift_seconds": 0, "record_count": 30})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(_FakeHttpError(code)))
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is False and res["queued"] == 30 and "dead_lettered" not in res and "HTTP" in res["error"]
    assert not ag.DEAD_LETTER_FILE.exists()
    assert len(ag.load_queue()) == 30
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: {"ok": True})
    res2 = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res2["ok"] is True and res2["pushed"] == 30 and res2["queued"] == 0


def test_rc01_https_required_400_is_a_config_error_not_a_poison_chunk(agent, monkeypatch):
    ag = agent
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": _punches(5), "clock_drift_seconds": 0, "record_count": 5})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(_FakeHttpError(400, b'{"error": "HTTPS is required for device ingestion"}')))
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is False and res["queued"] == 5 and not ag.DEAD_LETTER_FILE.exists()


def test_rc01_poison_chunk_is_bisected_down_to_the_single_bad_punch(agent, monkeypatch):
    ag = agent
    punches = _punches(40)
    poison = punches[17]["punch_time_local"]
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 0, "record_count": 40})
    sent: list[int] = []

    def push(url, token, payload):
        if any(p["punch_time_local"] == poison for p in payload["punches"]):
            raise _FakeHttpError(422)
        sent.extend(range(len(payload["punches"])))
        return {"ok": True}

    monkeypatch.setattr(ag, "push_to_erp", push)
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is True and res["pushed"] == 39 and res["dead_lettered"] == 1 and res["queued"] == 0
    assert res["dead_letter_total"] == 1
    dead = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert [p["punch_time_local"] for e in dead for p in e["punches"]] == [poison]


def test_rc01_dead_letter_is_never_truncated_and_can_be_replayed(agent, monkeypatch):
    ag = agent
    for i in range(210):
        ag._dead_letter([{"device_user_id": "1", "punch_time_local": f"2026-11-01T08:{i % 60:02d}:00"}], f"r{i}")
    assert len(json.loads(ag.DEAD_LETTER_FILE.read_text())) == 210
    assert ag.dead_letter_count() == 210
    requeued = ag.replay_dead_letter()
    assert requeued == 210 and ag.dead_letter_count() == 0
    assert 0 < len(ag.load_queue()) <= 210


def test_rc01_redirects_are_refused_so_the_token_header_is_never_forwarded():
    import urllib.request

    from sync_agent import agent as ag

    handler = next(h for h in ag._OPENER.handlers if isinstance(h, ag._NoRedirectHandler))
    req = urllib.request.Request("https://erp.example/api/v1/attendance/push", data=b"{}", method="POST", headers={"X-Device-Token": "secret"})
    with pytest.raises(HTTPError) as exc:
        handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/")
    assert exc.value.code == 302
    assert ag._classify_http(_FakeHttpError(302)) == "fatal"


def test_rc04_crash_between_mac_and_queue_write_does_not_quarantine_the_queue(agent, monkeypatch):
    ag = agent
    ag.save_queue(_punches(3))
    real_write = ag._atomic_write_json

    def crash_on_queue(path, data, indent=None):
        if path == ag.QUEUE_FILE:
            raise OSError("power cut")
        return real_write(path, data, indent)

    monkeypatch.setattr(ag, "_atomic_write_json", crash_on_queue)
    with pytest.raises(OSError):
        ag.save_queue(_punches(5))
    monkeypatch.setattr(ag, "_atomic_write_json", real_write)
    assert len(ag.load_queue()) == 3
    assert not list(ag.QUEUE_FILE.parent.glob("queue.json.corrupt-*"))
    ag.save_queue(_punches(5))
    assert len(ag.load_queue()) == 5


def test_rc04_missing_mac_or_key_fails_closed_and_resets_watermarks(agent):
    ag = agent
    ag.save_queue(_punches(3))
    ag.save_since_utc(datetime(2026, 11, 1, 2, 0, tzinfo=timezone.utc), "dev1")
    ag._mac_path(ag.QUEUE_FILE).unlink()
    assert ag.load_queue() == []
    assert list(ag.QUEUE_FILE.parent.glob("queue.json.corrupt-*"))
    assert ag.load_since_utc("dev1") is None

    ag.save_queue(_punches(2))
    ag.save_since_utc(datetime(2026, 11, 1, 2, 0, tzinfo=timezone.utc), "dev1")
    (ag.QUEUE_FILE.parent / "queue.key").write_bytes(b"short")
    assert ag.load_queue() == []
    assert ag.load_since_utc("dev1") is None
    ag.save_queue(_punches(2))
    assert len((ag.QUEUE_FILE.parent / "queue.key").read_bytes()) >= 32 and len(ag.load_queue()) == 2


def test_rc15_idle_cycle_still_contacts_the_erp_with_a_heartbeat(agent, monkeypatch):
    ag = agent
    seen: list[dict] = []
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": [], "clock_drift_seconds": 7, "record_count": 123})
    monkeypatch.setattr(ag, "push_to_erp", lambda url, tok, payload: seen.append(payload) or {"ok": True})
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["ok"] is True and res["pushed"] == 0
    assert seen == [{"punches": [], "clock_drift_seconds": 7, "record_count": 123}]
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(URLError("down")))
    assert ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")["ok"] is False


def test_rc16_failed_pull_reports_pull_error_not_zero_drift_and_drift_travels_with_punches(agent, monkeypatch):
    ag = agent
    payloads: list[dict] = []
    recent = datetime.now(timezone.utc).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0)
    fresh = [{"device_user_id": "1", "punch_time_local": (recent - timedelta(minutes=20 - i)).isoformat(), "raw_status": 0} for i in range(2)]
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": fresh, "clock_drift_seconds": 45, "record_count": 2})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(URLError("down")))
    ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert [p["clock_drift_seconds"] for p in ag.load_queue()] == [45, 45]

    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: (_ for _ in ()).throw(OSError("K40 unreachable")))
    monkeypatch.setattr(ag, "push_to_erp", lambda url, tok, payload: payloads.append(payload) or {"ok": True})
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["pushed"] == 2 and "pull_error" in res
    assert "clock_drift_seconds" not in payloads[0] and payloads[0]["pull_error"].startswith("OSError")
    assert [p["clock_drift_seconds"] for p in payloads[0]["punches"]] == [45, 45]


def test_rc17_server_rejections_are_dead_lettered_not_forgotten(agent, monkeypatch):
    ag = agent
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": _punches(4), "clock_drift_seconds": 0, "record_count": 4})
    monkeypatch.setattr(
        ag, "push_to_erp",
        lambda *a, **k: {"ok": True, "rejected": 1, "rejected_details": [{"index": 2, "reason": "invalid_device_user_id"}]},
    )
    res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert res["rejected"] == 1 and res["dead_lettered"] == 1
    dead = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert dead[0]["reason"] == "server_rejected:invalid_device_user_id" and dead[0]["punches"][0]["punch_time_local"] == _punches(4)[2]["punch_time_local"]


def test_rc18_server_500_bisects_and_a_single_stuck_punch_is_quarantined_after_attempt_cap(agent, monkeypatch):
    ag = agent
    punches = _punches(8)
    stuck = punches[3]["punch_time_local"]
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 0, "record_count": 8})

    def push(url, token, payload):
        if any(p["punch_time_local"] == stuck for p in payload["punches"]):
            raise _FakeHttpError(500)
        return {"ok": True}

    monkeypatch.setattr(ag, "push_to_erp", push)
    first = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
    assert first["ok"] is False and first["pushed"] >= 3
    for _ in range(ag.MAX_PUNCH_ATTEMPTS):
        res = ag.run_sync_cycle("http://localhost:5050", "tok", "192.168.1.5")
        if res.get("dead_lettered"):
            break
    assert res["dead_lettered"] == 1 and res["queued"] == 0
    dead = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert dead[0]["punches"][0]["punch_time_local"] == stuck and "_attempts" not in dead[0]["punches"][0]


def test_rc13_windows_installer_runs_from_a_locked_dir_and_validates_inputs():
    text = (ROOT / "sync_agent/install_windows_task.ps1").read_text()
    assert "agent-app" in text and "Copy-Item" in text and 'cd /d "$AppDir"' in text and "$RepoRoot" in text
    assert "IsPathRooted" in text and "PythonExe" in text
    assert "DEVICE_COMM_KEY_FILE" in text and "set DEVICE_COMM_KEY=" not in text
    assert "ValidateSet(\"tcp\", \"udp\")" in text and "-Transport" in text or "$Transport" in text
    assert "DeviceTimezone -notmatch" in text and "ErpUrl -notmatch" in text


def test_rc13_agent_reads_comm_key_from_a_file_and_replays_dead_letter(agent, tmp_path, capsys, monkeypatch):
    ag = agent
    key_file = tmp_path / "ck.txt"
    key_file.write_text("4242")
    seen = {}
    monkeypatch.setattr(ag, "run_sync_cycle", lambda *a, **k: seen.setdefault("args", a) and {"ok": True})
    ag.main(["--erp-url", "http://localhost:5050", "--ip", "192.168.1.5", "--token", "tok", "--comm-key-file", str(key_file), "--once"])
    assert seen["args"][-1] == 4242
    ag._dead_letter(_punches(2), "t")
    assert ag.main(["--replay-dead-letter"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {"requeued": 2}


def test_rc37_k40_plaintext_protocol_residual_risk_is_documented_in_code():
    assert "plaintext" in Path(ROOT / "sync_agent/zk_pull.py").read_text().split('"""')[1]


# ====================================================================================================================
# Device host / port validation (R-C-02)
# ====================================================================================================================


@pytest.mark.parametrize("host", ["127.1", "2130706433", "0x7f.1", "0177.0.0.1", "2852039166", "0.0.0.5", "0x7f000001", "169.254.1.1"])
def test_rc02_numeric_and_alternate_spellings_of_blocked_addresses_are_rejected(host):
    from sync_agent.zk_pull import validate_device_host

    with pytest.raises(ValueError):
        validate_device_host(host)


def test_rc02_hostnames_resolving_to_blocked_ranges_are_rejected_and_pinned(monkeypatch):
    import socket

    from sync_agent import zk_pull

    def fake_gai(host, port, *a, **k):
        table = {"evil.example": ["127.0.0.1"], "meta.example": ["169.254.169.254"], "mixed.example": ["192.168.1.9", "10.0.0.1"], "k40.office": ["192.168.1.9"]}
        if host not in table:
            raise socket.gaierror("nope")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a_, 0)) for a_ in table[host]]

    monkeypatch.setattr(socket, "getaddrinfo", fake_gai)
    monkeypatch.setenv("ZK_ALLOWED_NETWORKS", "192.168.0.0/16")
    for bad in ("evil.example", "meta.example", "mixed.example"):
        with pytest.raises(ValueError):
            zk_pull.validate_device_host(bad, resolve=True)
        with pytest.raises(ValueError):
            zk_pull.resolve_device_host(bad)
    assert zk_pull.validate_device_host("k40.office", resolve=True) == "k40.office"
    assert zk_pull.resolve_device_host("k40.office") == "192.168.1.9"
    assert zk_pull.validate_device_host("unresolvable.lan", resolve=True) == "unresolvable.lan"
    with pytest.raises(ValueError):
        zk_pull.resolve_device_host("unresolvable.lan")


def test_rc02_connect_pins_the_resolved_ip(monkeypatch):
    import socket
    from unittest.mock import MagicMock

    from sync_agent import zk_pull

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.9", 0))])
    fake = MagicMock()
    fake.return_value.connect.return_value = object()
    with patch("sync_agent.zk_pull.ZK", fake):
        zk_pull._connect("k40.office", 4370, 0, "tcp", 5)
    assert fake.call_args.args[0] == "192.168.1.9"


def test_rc02_port_allow_list(client, monkeypatch):
    from sync_agent.zk_pull import validate_device_port

    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "RC02 Port", "ip_address": "192.168.77.20", "port": 5432})
    assert r.status_code == 400 and "port" in r.get_json()["error"].lower()
    assert client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "RC02 Port OK", "ip_address": "192.168.77.21", "port": 4370}).status_code == 201
    with pytest.raises(ValueError):
        validate_device_port(22)
    monkeypatch.setenv("ZK_ALLOWED_PORTS", "4370,5000-5002")
    assert validate_device_port(5001) == 5001
    monkeypatch.setenv("ZK_ALLOWED_PORTS", "*")
    assert validate_device_port(9) == 9


# ====================================================================================================================
# Badge namespaces (R-C-03)
# ====================================================================================================================


def test_rc03_legacy_global_badge_applies_only_to_flagged_devices(app, client):
    emp = _mk_employee(app, "RC03-E", "RC03 Person", badge="8301")
    legacy_dev, _ = _mk_device(app, "RC03 Legacy")
    new_dev, _ = _mk_device(app, "RC03 Second")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET legacy_badge_fallback = FALSE WHERE id = %s", (new_dev,))
    day = _recent_local(60)[:10]
    r1 = _ingest(app, legacy_dev, [_p("8301", f"{day}T10:00:00")])
    r2 = _ingest(app, new_dev, [_p("8301", f"{day}T10:30:00")])
    assert r1["unmapped_user_ids"] == [] and r2["unmapped_user_ids"] == ["8301"]
    row = _day(app, emp, day)
    assert row["first_in_utc"] is not None and row["last_out_utc"] == row["first_in_utc"]

    csrf = login_as(client, *OWNER)
    page = client.get("/attendance").get_data(as_text=True)
    assert "RC03 Second" in page and "8301" in page
    mapped = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "8301", "employee_id": emp, "device_id": new_dev})
    assert mapped.status_code == 200 and mapped.get_json() == {"ok": True}
    row2 = _day(app, emp, day)
    assert row2["last_out_utc"] > row2["first_in_utc"]


def test_rc03_api_registered_devices_never_use_the_legacy_fallback_and_migration_columns_exist(client, app):
    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "RC03 Api Dev", "ip_address": "192.168.77.30"})
    dev_id = r.get_json()["device"]["id"]
    with app.app_context():
        assert query_one("SELECT legacy_badge_fallback FROM devices WHERE id = %s", (dev_id,))["legacy_badge_fallback"] is False
    sql = (ROOT / "migrations/032_c2_attendance_calendar_round2.sql").read_text()
    assert "INSERT INTO device_user_map" in sql and "legacy_badge_fallback" in sql


# ====================================================================================================================
# Ingest bounds, deferral, heartbeat, drift (R-C-05, 15, 16, 18, 34)
# ====================================================================================================================


def test_rc05_ancient_and_pre_watermark_punches_are_rejected(app):
    dev_id, _ = _mk_device(app, "RC05 Old")
    old = (datetime.now(timezone.utc) - timedelta(days=att.DEFAULT_MAX_PUNCH_AGE_DAYS + 30)).astimezone(att.DHAKA_TZ).replace(tzinfo=None).isoformat(timespec="seconds")
    res = _ingest(app, dev_id, [_p("8501", old), _p("8501", _recent_local(10))])
    assert res["inserted"] == 1 and res["rejected"] == 1 and res["rejected_details"][0]["reason"] == "timestamp_too_old"
    with app.app_context():
        dev = query_one("SELECT last_punch_utc FROM devices WHERE id = %s", (dev_id,))
        assert dev["last_punch_utc"] is not None
    stale = (dev["last_punch_utc"] - timedelta(days=att.MAP_RECOMPUTE_DAYS + 5)).astimezone(att.DHAKA_TZ).replace(tzinfo=None).isoformat(timespec="seconds")
    res2 = _ingest(app, dev_id, [_p("8501", stale)])
    assert res2["rejected"] == 1 and res2["inserted"] == 0


def test_rc05_oversized_recompute_sets_are_deferred_to_the_worker(app, monkeypatch):
    import worker

    monkeypatch.setattr(att, "MAX_INLINE_RECOMPUTE_DATES", 2)
    dev_id, _ = _mk_device(app, "RC05 Defer")
    emp = _mk_employee(app, "RC05-E", "RC05 Defer", badge="8502")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))
    now_local = datetime.now(timezone.utc).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0, second=0)
    punches = [_p("8502", (now_local - timedelta(days=d, hours=1)).isoformat()) for d in range(5, 10)]
    res = _ingest(app, dev_id, punches)
    assert res["inserted"] == 5 and res["recomputed_days"] == 2 and res["deferred_days"] > 0
    with app.app_context():
        queued = query_one("SELECT COUNT(*) AS c FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))["c"]
        assert queued == res["deferred_days"]
        assert worker.drain_attendance_recompute_queue() >= queued
        assert query_one("SELECT COUNT(*) AS c FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))["c"] == 0


def test_rc15_empty_heartbeat_is_accepted_and_refreshes_liveness(client, app):
    dev_id, token = _mk_device(app, "RC15 Beat")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET status = 'stale', last_sync_at = NOW() - INTERVAL '3 hours', clock_drift_seconds = 5 WHERE id = %s", (dev_id,))
    r = client.post("/api/v1/attendance/push", headers={"X-Device-Token": token}, json={"punches": [], "clock_drift_seconds": 12, "record_count": 77})
    assert r.status_code == 200 and r.get_json()["inserted"] == 0
    with app.app_context():
        row = query_one("SELECT status, clock_drift_seconds, last_record_count, last_sync_at FROM devices WHERE id = %s", (dev_id,))
    assert row["status"] == "online" and row["clock_drift_seconds"] == 12 and row["last_record_count"] == 77
    assert row["last_sync_at"] > datetime.now(timezone.utc) - timedelta(minutes=2)


def test_rc16_pull_error_marks_device_offline_and_keeps_known_drift(client, app):
    dev_id, token = _mk_device(app, "RC16 Err")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET clock_drift_seconds = 300, status = 'warning' WHERE id = %s", (dev_id,))
    r = client.post("/api/v1/attendance/push", headers={"X-Device-Token": token}, json={"punches": [], "pull_error": "OSError: K40 unreachable\n<script>"})
    assert r.status_code == 200
    with app.app_context():
        row = query_one("SELECT status, clock_drift_seconds, last_error FROM devices WHERE id = %s", (dev_id,))
    assert row["status"] == "offline" and row["clock_drift_seconds"] == 300 and "<script>" not in row["last_error"] and "unreachable" in row["last_error"]
    ok = client.post("/api/v1/attendance/push", headers={"X-Device-Token": token}, json={"punches": [], "clock_drift_seconds": 1})
    assert ok.status_code == 200
    with app.app_context():
        row2 = query_one("SELECT status, last_error FROM devices WHERE id = %s", (dev_id,))
    assert row2["status"] == "online" and row2["last_error"] == ""


def test_rc16_per_punch_drift_overrides_the_request_drift(app):
    dev_id, _ = _mk_device(app, "RC16 PerPunch")
    stamp = _recent_local(30)
    p1 = _p("8601", stamp)
    p1["clock_drift_seconds"] = 90
    with app.app_context():
        dev = query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))
        att.ingest_raw_punches(dev, [p1], clock_drift_seconds=5)
        row = query_one("SELECT drift_seconds_applied FROM raw_punches WHERE device_id = %s AND device_user_id = '8601'", (dev_id,))
    assert row["drift_seconds_applied"] == 90


def test_rc18_one_failing_day_does_not_abort_the_batch(app, monkeypatch):
    dev_id, _ = _mk_device(app, "RC18 Iso")
    good = _mk_employee(app, "RC18-G", "RC18 Good", badge="8701")
    bad = _mk_employee(app, "RC18-B", "RC18 Bad", badge="8702")
    real = att.recompute_attendance_day

    def flaky(cur, employee_id, work_date, shift_tz=None):
        if employee_id == bad:
            raise RuntimeError("boom")
        return real(cur, employee_id, work_date, shift_tz)

    monkeypatch.setattr(att, "recompute_attendance_day", flaky)
    stamp = _recent_local(90)
    res = _ingest(app, dev_id, [_p("8701", stamp), _p("8702", stamp)])
    assert res["inserted"] == 2 and res["recompute_failures"] >= 1 and res["deferred_days"] >= 1
    assert _day(app, good, stamp[:10]) is not None
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM raw_punches WHERE device_id = %s", (dev_id,))["c"] == 2
        assert query_one("SELECT COUNT(*) AS c FROM attendance_recompute_queue WHERE employee_id = %s", (bad,))["c"] >= 1


def test_rc34_device_timezone_is_frozen_once_punches_exist(client, app):
    csrf = login_as(client, *OWNER)
    r = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "RC34 TZ", "ip_address": "192.168.77.40", "timezone": "Asia/Dhaka"})
    dev = r.get_json()["device"]
    ok = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev["id"], "name": "RC34 TZ", "ip_address": "192.168.77.40", "timezone": "Asia/Tokyo"})
    assert ok.status_code == 200
    _ingest(app, dev["id"], [_p("8801", _recent_local(20))])
    blocked = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev["id"], "name": "RC34 TZ", "ip_address": "192.168.77.40", "timezone": "Asia/Dhaka"})
    assert blocked.status_code == 409
    same = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev["id"], "name": "RC34 TZ", "ip_address": "192.168.77.40", "timezone": "Asia/Tokyo"})
    assert same.status_code == 200


# ====================================================================================================================
# Device registration UX / token rotation (R-C-06)
# ====================================================================================================================


def test_rc06_token_is_shown_in_a_persistent_modal_and_can_be_rotated(client, app):
    csrf = login_as(client, *OWNER)
    html = client.get("/attendance").get_data(as_text=True)
    assert 'id="k40-token-modal"' in html and 'id="k40-token-copy"' in html and 'id="k40-token-done"' in html
    assert "Saved! Token:" not in html and 'name="rotate_token"' in html

    created = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "RC06 Dev", "ip_address": "192.168.77.50"}).get_json()
    old_token = created["device_token"]
    dev_id = created["device"]["id"]
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": old_token}, json={"punches": []}).status_code == 200
    kept = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev_id, "name": "RC06 Dev", "ip_address": "192.168.77.50"}).get_json()
    assert "device_token" not in kept
    rotated = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"id": dev_id, "name": "RC06 Dev", "ip_address": "192.168.77.50", "rotate_token": True}).get_json()
    assert rotated["device_token"].startswith("szk40_") and rotated["device_token"] != old_token
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": old_token}, json={"punches": []}).status_code == 403
    assert client.post("/api/v1/attendance/push", headers={"X-Device-Token": rotated["device_token"]}, json={"punches": []}).status_code == 200


# ====================================================================================================================
# Throttle (R-C-14, R-C-38)
# ====================================================================================================================


def test_rc14_ipv6_addresses_share_a_slash_64_bucket_and_locked_keys_survive_eviction():
    from app.throttle import FailureThrottle, client_key

    assert client_key("2001:db8:1:2:aaaa::1") == client_key("2001:db8:1:2:bbbb::9") != client_key("2001:db8:1:3::1")
    assert client_key("::ffff:10.1.2.3") == "10.1.2.3" and client_key(None) == "unknown"
    t = FailureThrottle(max_failures=2, window_seconds=300, max_keys=3)
    t.record_failure("locked")
    t.record_failure("locked")
    assert t.blocked("locked")
    for i in range(10):
        t.record_failure(f"spray{i}")
    assert t.blocked("locked")


def test_rc14_shared_throttle_is_visible_across_instances(app):
    from app.throttle import SharedFailureThrottle

    a = SharedFailureThrottle("rc14", max_failures=3, window_seconds=300)
    b = SharedFailureThrottle("rc14", max_failures=3, window_seconds=300)
    a.reset()
    for _ in range(3):
        a.record_failure("2001:db8::1")
    assert b.blocked("2001:db8::ffff") and not b.blocked("203.0.113.9")
    b.reset()
    assert not a.blocked("2001:db8::1")


def test_rc38_dev_compose_does_not_trust_forwarded_headers_by_default():
    text = (ROOT / "docker-compose.yml").read_text()
    assert "TRUST_PROXY: ${TRUST_PROXY:-0}" in text and "${TRUST_PROXY:-1}" not in text


# ====================================================================================================================
# ZKTeco-Pulse webhook (R-C-19)
# ====================================================================================================================


def _sign(secret: bytes, raw: bytes, ts: str | None = None) -> str:
    material = (ts.encode() + b"." + raw) if ts else raw
    return "sha256=" + hmac.new(secret, material, hashlib.sha256).hexdigest()


def test_rc19_replayed_signed_webhook_does_not_refresh_device_status(client, app, monkeypatch):
    monkeypatch.setenv("ZKTECO_PULSE_WEBHOOK_SECRET", "pulse-secret-rc19")
    dev_id, _ = _mk_device(app, "RC19 Dev")
    raw = json.dumps({"device_name": "RC19 Dev", "punches": [{"badge_number": "8901", "punch_time": _recent_local(15).replace("T", " ")}]}).encode()
    hdr = {"X-ZKTeco-Signature": _sign(b"pulse-secret-rc19", raw)}
    first = client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers=hdr)
    assert first.status_code == 200 and first.get_json()["inserted"] == 1
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE devices SET status = 'stale', last_sync_at = NOW() - INTERVAL '2 hours' WHERE id = %s", (dev_id,))
    replay = client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers=hdr)
    assert replay.status_code == 200 and replay.get_json()["replay"] is True
    with app.app_context():
        row = query_one("SELECT status FROM devices WHERE id = %s", (dev_id,))
    assert row["status"] == "stale"


def test_rc19_timestamp_is_required_by_default_in_production(client, app, monkeypatch):
    monkeypatch.setenv("ZKTECO_PULSE_WEBHOOK_SECRET", "pulse-secret-rc19")
    _mk_device(app, "RC19 Prod")
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("DEVICE_PUSH_ALLOW_HTTP", "1")
    monkeypatch.delenv("ZKTECO_PULSE_REQUIRE_TIMESTAMP", raising=False)
    raw = json.dumps({"device_name": "RC19 Prod", "punches": []}).encode()
    r = client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers={"X-ZKTeco-Signature": _sign(b"pulse-secret-rc19", raw)})
    assert r.status_code == 401
    monkeypatch.setenv("ZKTECO_PULSE_REQUIRE_TIMESTAMP", "0")
    r2 = client.post("/api/v1/webhooks/zkteco-pulse", data=raw, content_type="application/json", headers={"X-ZKTeco-Signature": _sign(b"pulse-secret-rc19", raw)})
    assert r2.status_code == 200


def test_rc19_pulse_allow_list_is_host_and_port_and_key_is_not_sent_over_plain_http(monkeypatch):
    from urllib.parse import urlparse

    monkeypatch.setenv("ZKTECO_PULSE_ALLOWED_HOSTS", "bridge.lan, other.lan:9000")
    monkeypatch.delenv("ZKTECO_PULSE_URL", raising=False)
    assert att._pulse_origin_allowed(urlparse("http://bridge.lan/x"))
    assert not att._pulse_origin_allowed(urlparse("http://bridge.lan:8080/x"))
    assert att._pulse_origin_allowed(urlparse("http://other.lan:9000/x"))
    assert att._pulse_origin_allowed(urlparse("https://bridge.lan/x")) and not att._pulse_origin_allowed(urlparse("http://evil.lan/x"))
    assert att._pulse_key_may_be_sent(urlparse("https://public.example/x"))
    assert att._pulse_key_may_be_sent(urlparse("http://192.168.1.5:8080/x")) and att._pulse_key_may_be_sent(urlparse("http://127.0.0.1:8080/x"))
    assert not att._pulse_key_may_be_sent(urlparse("http://bridge.example.com/x"))
    monkeypatch.setenv("ZKTECO_PULSE_ALLOW_HTTP_KEY", "1")
    assert att._pulse_key_may_be_sent(urlparse("http://bridge.example.com/x"))


# ====================================================================================================================
# Corrections (R-C-24), JSON bodies (R-C-28), register (R-C-32), business timezone (R-C-33)
# ====================================================================================================================


def _workday(back: int = 3) -> date:
    d = att.business_today() - timedelta(days=back)
    while d.strftime("%A") == "Friday":
        d -= timedelta(days=1)
    return d


def _distinct_workdays(back: int, count: int) -> list[date]:
    """`count` different non-Friday dates walking back from `back` days ago.

    Two `_workday()` calls can collide: on a Thursday, 6 days back is Friday and steps onto the same date as 7 back.
    """
    out: list[date] = []
    d = att.business_today() - timedelta(days=back)
    while len(out) < count:
        if d.strftime("%A") != "Friday":
            out.append(d)
        d -= timedelta(days=1)
    return out


def test_rc24_correction_and_approval_are_created_atomically(client, app, monkeypatch):
    emp = _mk_employee(app, "RC24-E", "RC24 Person", badge="9401")
    d = _workday(5)
    csrf = login_as(client, *PM)
    monkeypatch.setattr(att, "create_approval_request", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("approval insert failed")))
    body = {"employee_id": emp, "work_date": d.isoformat(), "requested_in_utc": f"{d.isoformat()}T10:00:00", "reason": "forgot"}
    try:
        r = client.post("/attendance/api/corrections", headers=_hdr(csrf), json=body)
        assert r.status_code == 500
    except RuntimeError as exc:
        assert "approval insert failed" in str(exc)
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM punch_corrections WHERE employee_id = %s", (emp,))["c"] == 0


def test_rc24_expired_or_orphaned_pending_corrections_are_released(app):
    import worker

    emp = _mk_employee(app, "RC24-X", "RC24 Expire", badge="9402")
    d1, d2 = _distinct_workdays(6, 2)
    with app.app_context():
        uid = query_one("SELECT id FROM users WHERE email = %s", (PM[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO punch_corrections (employee_id, work_date, requested_in_utc, reason, creator_id) VALUES (%s, %s, NOW(), 'a', %s) RETURNING id",
                (emp, d1, uid),
            )
            expired_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, creator_id, expires_at) VALUES ('punch_correction', %s, 'missing_punch', '{}'::jsonb, %s, NOW() - INTERVAL '1 day')",
                (expired_id, uid),
            )
            cur.execute(
                "INSERT INTO punch_corrections (employee_id, work_date, requested_in_utc, reason, creator_id, created_at) VALUES (%s, %s, NOW(), 'b', %s, NOW() - INTERVAL '3 hours') RETURNING id",
                (emp, d2, uid),
            )
            orphan_id = cur.fetchone()["id"]
        assert worker.expire_stale_punch_corrections() >= 2
        rows = {r["id"]: r["status"] for r in query_all("SELECT id, status FROM punch_corrections WHERE id IN (%s, %s)", (expired_id, orphan_id))}
        assert rows == {expired_id: "rejected", orphan_id: "rejected"}
        assert query_one("SELECT status FROM approvals WHERE entity_type = 'punch_correction' AND entity_id = %s", (expired_id,))["status"] == "rejected"


def test_rc24_time_fix_replaces_the_wrong_raw_punches(app):
    dev_id, _ = _mk_device(app, "RC24 Fix Dev")
    emp = _mk_employee(app, "RC24-F", "RC24 Fix", badge="9403")
    d = _workday(8)
    _ingest(app, dev_id, [_p("9403", f"{d.isoformat()}T13:30:00"), _p("9403", f"{d.isoformat()}T16:00:00")])
    before = _day(app, emp, d.isoformat())
    assert before["worked_minutes"] == 150
    with app.app_context():
        uid = query_one("SELECT id FROM users WHERE email = %s", (PM[0],))["id"]
        approver = query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO punch_corrections (employee_id, work_date, requested_in_utc, requested_out_utc, reason, correction_type, status, creator_id, approver_id, decided_at)
                VALUES (%s, %s, %s, %s, 'wrong punches', 'time_fix', 'approved', %s, %s, NOW())
                """,
                (emp, d, datetime.combine(d, datetime.min.time(), tzinfo=att.DHAKA_TZ).replace(hour=10).astimezone(timezone.utc),
                 datetime.combine(d, datetime.min.time(), tzinfo=att.DHAKA_TZ).replace(hour=19).astimezone(timezone.utc), uid, approver),
            )
            after = att.recompute_attendance_day(cur, emp, d)
    assert after["worked_minutes"] == 9 * 60 and after["first_in_utc"].astimezone(att.DHAKA_TZ).hour == 10


def test_rc28_non_object_json_bodies_return_400_not_500(client, app):
    csrf = login_as(client, *OWNER)
    for path in ("/attendance/api/devices", "/attendance/api/corrections", "/attendance/api/map-user"):
        for raw in ("[1]", '"x"', "5"):
            r = client.post(path, headers=_hdr(csrf), data=raw, content_type="application/json")
            assert r.status_code == 400, (path, raw, r.status_code)


def test_rc32_register_is_range_filtered_paginated_and_ot_summary_is_aggregated(client, app, monkeypatch):
    emp = _mk_employee(app, "RC32-E", "RC32 Overtimer", badge="9591")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE employee_id = %s", (emp,))
            for i in range(130):
                cur.execute(
                    "INSERT INTO attendance_days (employee_id, work_date, worked_minutes, ot_minutes, status, source) VALUES (%s, %s, 600, 30, 'present', 'device')",
                    (emp, date(2025, 1, 1) + timedelta(days=i)),
                )
    login_as(client, *OWNER)
    default = client.get("/attendance").get_data(as_text=True)
    assert "2025-01-0" not in default
    ranged = client.get("/attendance?from=2025-01-01&to=2025-12-31").get_data(as_text=True)
    assert "130 day record(s) in range" in ranged and "Older" in ranged
    page2 = client.get("/attendance?from=2025-01-01&to=2025-12-31&page=2").get_data(as_text=True)
    assert "Newer" in page2 and "2025-01-01" in page2
    assert "RC32 Overtimer" in ranged and f"{130 * 30}m" in ranged
    assert client.get("/attendance?from=garbage&to=also-bad&page=x").status_code == 200


def test_rc33_legacy_comm_keys_are_encrypted_and_zeroed_and_business_tz_is_used(app, monkeypatch):
    import worker
    from zoneinfo import ZoneInfo

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM devices WHERE name = 'RC33 Legacy'")
            cur.execute(
                "INSERT INTO devices (name, ip_address, port, comm_key, timezone, api_token_hash) VALUES ('RC33 Legacy', '192.168.77.60', 4370, 123456, 'Asia/Dhaka', %s) RETURNING id",
                (att.hash_device_token("r" * 40),),
            )
            dev_id = cur.fetchone()["id"]
        out = worker.migrate_legacy_secrets()
        row = query_one("SELECT * FROM devices WHERE id = %s", (dev_id,))
        assert out["comm_keys"] >= 1 and row["comm_key"] == 0 and row["comm_key_encrypted"] and "123456" not in row["comm_key_encrypted"]
        assert att.get_device_comm_key(row) == 123456
        monkeypatch.setattr(att, "_business_tz", lambda: ZoneInfo("Pacific/Kiritimati"))
        assert att.business_today() == datetime.now(timezone.utc).astimezone(ZoneInfo("Pacific/Kiritimati")).date()


# ====================================================================================================================
# Worker (R-C-11, 20, 29, 30, 31) and automation (R-C-20, 21)
# ====================================================================================================================


def test_rc11_stuck_step_is_detected_and_leader_lock_connects_with_a_timeout():
    import worker

    worker._current_step["name"], worker._current_step["started"] = "calendar_sync", time.monotonic() - 1000
    try:
        assert worker.stuck_step(limit=900) == "calendar_sync"
        assert worker.stuck_step(limit=5000) is None
    finally:
        worker._current_step["name"] = None
    assert worker.stuck_step() is None
    src = (ROOT / "worker.py").read_text()
    assert "connect_timeout=10" in src and "os._exit(" in src and "start_watchdog()" in src


def test_rc30_healthcheck_flags_non_core_steps_that_keep_failing(tmp_path):
    from scripts import worker_healthcheck as hc

    now = time.time()
    steps = {
        "sla_check": {"ok": True, "last_success": now},
        "oauth_refresh": {"ok": False, "last_success": now - 7200, "last_failure": now},
        "calendar_sync": {"ok": False, "last_success": now - 60},
        "retention": {"ok": False, "first_seen": now - 5000},
    }
    assert hc.failing_steps(steps, now, 1800) == ["oauth_refresh", "retention"]
    hb = tmp_path / "hb"
    hb.write_text(json.dumps({"ts": now, "steps": steps}) + " ok=1 failed=3")
    assert hc.is_healthy(str(hb), now=now) is False
    hb.write_text(json.dumps({"ts": now, "steps": {"sla_check": {"ok": True}}}) + " ok=1 failed=0")
    assert hc.is_healthy(str(hb), now=now) is True
    assert hc.parse_heartbeat("garbage") == {}


def test_rc30_standby_replica_writes_a_healthy_heartbeat(tmp_path, monkeypatch):
    import worker

    monkeypatch.setattr(worker, "HEARTBEAT_FILE", str(tmp_path / "hb"))
    worker.write_heartbeat(standby=True)
    assert json.loads((tmp_path / "hb").read_text().rsplit(" ok=", 1)[0])["standby"] is True


def test_rc29_purges_are_batched_unified_and_keep_dead_letters(app, monkeypatch):
    import worker

    monkeypatch.setattr(worker, "PURGE_BATCH_ROWS", 2)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_events WHERE provider = 'rc29'")
            for i in range(5):
                cur.execute("INSERT INTO integration_events (provider, event_type, status, created_at) VALUES ('rc29', %s, 'sent', NOW() - INTERVAL '900 days')", (f"old{i}",))
            cur.execute("INSERT INTO integration_events (provider, event_type, status, created_at) VALUES ('rc29', 'dead', 'dead_letter', NOW() - INTERVAL '900 days')")
            cur.execute("INSERT INTO integration_events (provider, event_type, status, created_at) VALUES ('rc29', 'queued', 'queued', NOW() - INTERVAL '900 days')")
        out = worker.cleanup_retention()
        left = {r["event_type"] for r in query_all("SELECT event_type FROM integration_events WHERE provider = 'rc29'")}
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_events WHERE provider = 'rc29'")
    assert left == {"dead", "queued"} and out["integration_events"] >= 5
    with pytest.raises(ValueError):
        worker._purge("users", "TRUE")
    monkeypatch.setenv("INTEGRATION_EVENT_RETENTION_DAYS", "200")
    monkeypatch.delenv("RETENTION_INTEGRATION_EVENTS_DAYS", raising=False)
    assert worker._integration_events_days() == 200
    monkeypatch.setenv("RETENTION_INTEGRATION_EVENTS_DAYS", "45")
    assert worker._integration_events_days() == 45


def test_rc20_purged_automation_runs_leave_tombstones_so_triggers_do_not_refire(app):
    import worker
    from app.automation_engine import trigger_automations

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM automation_rules WHERE name = 'RC20 Rule'")
            cur.execute(
                "INSERT INTO automation_rules (name, trigger_event, action_type, action_config_json, is_enabled) VALUES ('RC20 Rule', 'invoice.overdue', 'create_activity', %s::jsonb, TRUE) RETURNING id",
                (json.dumps({"entity_type": "lead", "entity_id": 1}),),
            )
            rid = cur.fetchone()["id"]
        payload = {"entity_type": "invoice", "entity_id": 1, "invoice_id": 1}
        first = trigger_automations("invoice.overdue", payload, idempotency_key_base="rc20:inv:1", execute_inline=False)
        assert len(first) >= 1
        assert trigger_automations("invoice.overdue", payload, idempotency_key_base="rc20:inv:1", execute_inline=False) == []
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE automation_runs SET status = 'succeeded', created_at = NOW() - INTERVAL '400 days' WHERE rule_id = %s", (rid,))
        assert worker.purge_expired_operational_rows()["automation_runs"] >= 1
        assert query_one("SELECT COUNT(*) AS c FROM automation_runs WHERE rule_id = %s", (rid,))["c"] == 0
        assert query_one("SELECT COUNT(*) AS c FROM automation_run_tombstones WHERE idempotency_key LIKE %s", (f"rc20:inv:1:rule:{rid}",))["c"] == 1
        assert trigger_automations("invoice.overdue", payload, idempotency_key_base="rc20:inv:1", execute_inline=False) == []
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM automation_rules WHERE id = %s", (rid,))


def test_rc21_recorded_only_webhooks_are_labelled_and_validated(client, app):
    from app.automation_engine import RECORDED_ONLY_NOTE, execute_automation_run

    csrf = login_as(client, *OWNER)
    bad = client.post("/api/automations/rules", headers=_hdr(csrf), json={"name": "RC21 Bad", "trigger_event": "lead.created", "action_type": "webhook_post", "action_config_json": {"url": "ftp://x"}})
    assert bad.status_code == 400
    ok = client.post("/api/automations/rules", headers=_hdr(csrf), json={"name": "RC21 Hook", "trigger_event": "lead.created", "action_type": "webhook_post", "action_config_json": {"url": "https://hooks.example.org/x"}})
    assert ok.status_code == 201 and "warning" in ok.get_json()
    rule_id = ok.get_json()["rule"]["id"]
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO automation_runs (rule_id, trigger_event, payload_json, status) VALUES (%s, 'lead.created', '{}'::jsonb, 'queued') RETURNING id", (rule_id,))
            run_id = cur.fetchone()["id"]
        res = execute_automation_run(run_id)
        assert res["ok"] is True
        assert query_one("SELECT last_error FROM automation_runs WHERE id = %s", (run_id,))["last_error"] == RECORDED_ONLY_NOTE
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM automation_rules WHERE id = %s", (rule_id,))


def test_rc31_device_session_lock_rejects_a_second_concurrent_session(app):
    with app.app_context():
        with att.device_session_lock(987654):
            seen: list[str] = []

            def other() -> None:
                with app.app_context():
                    try:
                        with att.device_session_lock(987654):
                            seen.append("entered")
                    except att.DeviceBusyError:
                        seen.append("busy")

            t = threading.Thread(target=other)
            t.start()
            t.join(10)
        assert seen == ["busy"]
        with att.device_session_lock(987654):
            pass


def test_rc31_recompute_takes_a_per_employee_day_advisory_lock():
    src = Path(att.__file__).read_text()
    assert "pg_advisory_xact_lock(%s, %s)" in src.split("def recompute_attendance_day")[1].split("def _sanitize_drift")[0]


def test_rc05_env_overrides_are_read_at_call_time(monkeypatch):
    monkeypatch.setenv("ATTENDANCE_MAX_PUNCH_AGE_DAYS", "7")
    assert att._max_punch_age_days() == 7
    monkeypatch.setenv("ATTENDANCE_MAX_PUNCH_AGE_DAYS", "junk")
    assert att._max_punch_age_days() == att.DEFAULT_MAX_PUNCH_AGE_DAYS
    assert os.environ.get("ATTENDANCE_MAX_PUNCH_AGE_DAYS") == "junk"


# ====================================================================================================================
# Calendar / OAuth / outbound HTTP (R-C-07 .. 10, 12, 22, 23, 25 .. 28, 35, 36)
# ====================================================================================================================

from app import adapters as ad  # noqa: E402
from app import calendar_sync as cs  # noqa: E402
from app.blueprints import calendar_mod as cm  # noqa: E402
from tests.test_remediation_c import EDITOR, _ics, _mk_feed  # noqa: E402


def _cleanup_calendar(app) -> None:
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_external_feeds WHERE name LIKE 'RC%'")
            cur.execute("DELETE FROM calendar_events WHERE title LIKE 'RC2%'")


def _owner_id(app) -> int:
    with app.app_context():
        return query_one("SELECT id FROM users WHERE email = %s", (OWNER[0],))["id"]


def _reset_conn(app, provider: str) -> None:
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM integration_connections WHERE provider = %s", (provider,))
            cur.execute("DELETE FROM calendar_provider_sync_state WHERE provider = %s", (provider,))


def test_rc07_provider_without_expires_in_is_stored_as_non_expiring_and_never_auto_disabled(client, app, monkeypatch):
    from app.blueprints import integrations as integ

    _reset_conn(app, "clickup")
    csrf = login_as(client, *OWNER)
    with app.app_context():
        ad.upsert_connection("clickup", True, False, {"client_id": "cid"}, {"client_secret": "cs"}, _owner_id(app))
    start = client.get("/integrations/oauth/clickup/start?mode=live")
    assert start.status_code == 302
    with app.app_context():
        state = query_one("SELECT state FROM oauth_states WHERE provider = 'clickup' ORDER BY created_at DESC LIMIT 1")["state"]
    monkeypatch.setattr(integ, "exchange_oauth_code", lambda **k: {"access_token": "never-expires"})
    cb = client.get(f"/integrations/oauth/clickup/callback?code=abc&state={state}")
    assert cb.status_code == 302 and csrf
    with app.app_context():
        row = query_one("SELECT token_expires_at, is_enabled, sandbox_mode FROM integration_connections WHERE provider = 'clickup'")
        assert row["token_expires_at"] is None and row["is_enabled"] is True and row["sandbox_mode"] is False
        assert ad.refresh_expiring_oauth_tokens() == 0
        for _ in range(3):
            ad.refresh_expiring_oauth_tokens()
        assert query_one("SELECT is_enabled, refresh_failures FROM integration_connections WHERE provider = 'clickup'") == {"is_enabled": True, "refresh_failures": 0}
        ad.upsert_connection("clickup", True, False, {}, None, None, auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        assert query_one("SELECT token_expires_at FROM integration_connections WHERE provider = 'clickup'")["token_expires_at"] is not None
        ad.upsert_connection("clickup", True, False, {}, None, None, auth_mode="oauth2", clear_token_expiry=True)
        assert query_one("SELECT token_expires_at FROM integration_connections WHERE provider = 'clickup'")["token_expires_at"] is None
    _reset_conn(app, "clickup")


def test_rc07_google_authorize_url_requests_offline_access_and_outlook_scopes_are_space_delimited(client, app):
    from urllib.parse import parse_qs, urlparse

    login_as(client, *OWNER)
    for provider in ("google_calendar", "outlook_365"):
        _reset_conn(app, provider)
        with app.app_context():
            ad.upsert_connection(provider, True, False, {"client_id": "cid"}, {"client_secret": "cs"}, _owner_id(app))
    g = client.get("/integrations/oauth/google_calendar/start?mode=live")
    q = parse_qs(urlparse(g.headers["Location"]).query)
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"] and q["code_challenge_method"] == ["S256"]
    o = client.get("/integrations/oauth/outlook_365/start?mode=live")
    scopes = parse_qs(urlparse(o.headers["Location"]).query)["scope"][0].split(" ")
    assert {"Calendars.Read", "offline_access", "Mail.Send"} <= set(scopes)
    assert "," not in ad.oauth_scope_param(ad.PROVIDER_META["outlook_365"])
    assert ad.oauth_scope_param(ad.PROVIDER_META["slack"]) == "chat:write,channels:read"
    for provider in ("google_calendar", "outlook_365"):
        _reset_conn(app, provider)


def test_rc08_outlook_catalog_scopes_cover_calendar_pull_and_refresh():
    scopes = ad.PROVIDER_META["outlook_365"]["scopes"].split(" ")
    assert "Calendars.Read" in scopes and "offline_access" in scopes and "," not in ad.PROVIDER_META["outlook_365"]["scopes"]


def test_rc07_rc35_transient_refresh_errors_never_disable_but_revoked_grants_do(app, monkeypatch):
    _reset_conn(app, "google_calendar")
    monkeypatch.setattr(ad, "REFRESH_MAX_FAILURES", 3)
    with app.app_context():
        ad.upsert_connection(
            "google_calendar", True, False, {"client_id": "cid"}, {"client_secret": "cs", "refresh_token": "rt", "access_token": "at"}, None,
            auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        monkeypatch.setattr(ad, "refresh_oauth_token", lambda *a, **k: (_ for _ in ()).throw(ad.OAuthRefreshError(503, "")))
        for _ in range(6):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE integration_connections SET next_refresh_at = NULL WHERE provider = 'google_calendar'")
            ad.refresh_expiring_oauth_tokens()
        row = query_one("SELECT is_enabled, refresh_failures, refresh_transient_failures FROM integration_connections WHERE provider = 'google_calendar'")
        assert row["is_enabled"] is True and row["refresh_failures"] == 0 and row["refresh_transient_failures"] == 6
        monkeypatch.setattr(ad, "refresh_oauth_token", lambda *a, **k: (_ for _ in ()).throw(ad.OAuthRefreshError(400, "invalid_grant")))
        for _ in range(3):
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE integration_connections SET next_refresh_at = NULL WHERE provider = 'google_calendar'")
            ad.refresh_expiring_oauth_tokens()
        assert query_one("SELECT is_enabled FROM integration_connections WHERE provider = 'google_calendar'")["is_enabled"] is False
    assert ad.is_transient_refresh_error(OSError("x")) and ad.is_transient_refresh_error(ad.OAuthRefreshError(429, ""))
    assert not ad.is_transient_refresh_error(ad.OAuthRefreshError(400, "invalid_grant")) and not ad.is_transient_refresh_error(ad.OAuthRefreshError(503, "invalid_grant"))
    _reset_conn(app, "google_calendar")


def test_rc35_refresh_is_serialized_and_a_waiter_reuses_the_fresh_token(app, monkeypatch):
    _reset_conn(app, "google_calendar")
    calls: list[int] = []
    monkeypatch.setattr(ad, "refresh_oauth_token", lambda *a, **k: calls.append(1) or {"access_token": "should-not-be-needed", "expires_in": 3600})
    with app.app_context():
        ad.upsert_connection(
            "google_calendar", True, False, {"client_id": "cid"}, {"client_secret": "cs", "refresh_token": "rt", "access_token": "old"}, None,
            auth_mode="oauth2", token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    outcome: dict = {}
    started = threading.Event()

    def waiter() -> None:
        with app.app_context():
            started.set()
            outcome["ok"] = ad.refresh_connection_now("google_calendar")

    with app.app_context():
        with ad._provider_refresh_lock("google_calendar"):
            t = threading.Thread(target=waiter)
            t.start()
            started.wait(5)
            time.sleep(0.6)
            ad.upsert_connection("google_calendar", True, False, {"client_id": "cid"}, {"access_token": "fresh-from-other-process"}, None, auth_mode="oauth2")
        t.join(15)
    assert outcome["ok"] is True and calls == []
    _reset_conn(app, "google_calendar")


def test_rc09_hostile_ics_is_bounded_in_time_and_event_count(monkeypatch):
    big = _ics(*[f"UID:dos{i}\r\nSUMMARY:Daily {i}\r\nDTSTART:20150101T090000Z\r\nRRULE:FREQ=DAILY\r\n" for i in range(2000)])
    started = time.monotonic()
    events = cs.parse_ics_events(big)
    assert time.monotonic() - started < 5.0
    assert len(events) > 0 and all(e["start_at"] >= datetime.now(timezone.utc) - timedelta(days=31) for e in events)

    monkeypatch.setattr(cs, "MAX_VEVENTS_PER_FEED", 10)
    parsed, stats = cs.parse_ics_events_ex(_ics(*[f"UID:v{i}\r\nSUMMARY:V {i}\r\nDTSTART:20261201T090000Z\r\n" for i in range(50)]))
    assert len(parsed) == 10 and stats["truncated"] is True
    monkeypatch.setattr(cs, "RRULE_TOTAL_ITERATION_BUDGET", 3)
    _, stats2 = cs.parse_ics_events_ex(_ics(*[f"UID:b{i}\r\nSUMMARY:B {i}\r\nDTSTART:20261201T090000Z\r\nRRULE:FREQ=DAILY;COUNT=400\r\n" for i in range(5)]))
    assert stats2["truncated"] is True
    with pytest.raises(TimeoutError):
        cs.parse_ics_events_ex(_ics("UID:t\r\nSUMMARY:T\r\nDTSTART:20261201T090000Z\r\n"), deadline=time.monotonic() - 1)


def test_rc09_daily_rules_with_old_dtstart_still_reach_the_window():
    text = _ics("UID:old\r\nSUMMARY:Ancient daily\r\nDTSTART:20100101T090000Z\r\nRRULE:FREQ=DAILY\r\n")
    now = datetime.now(timezone.utc)
    out = cs.parse_ics_events(text, now, now + timedelta(days=10))
    assert 9 <= len(out) <= 12


def test_rc09_adding_a_feed_does_not_sync_inline(client, app, monkeypatch):
    csrf = login_as(client, *OWNER)
    monkeypatch.setattr(cs, "sync_external_ics_feed", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run in the request")))
    r = client.post("/calendar/api/feeds", headers=_hdr(csrf), json={"name": "RC09 Feed", "feed_url": "https://rc09.example.org/f.ics", "sync_now": True})
    assert r.status_code == 201 and r.get_json()["sync"] == {"queued": True}
    with app.app_context():
        row = query_one("SELECT next_sync_at FROM calendar_external_feeds WHERE id = %s", (r.get_json()["feed"]["id"],))
    assert row["next_sync_at"] is None
    _cleanup_calendar(app)


def test_rc10_slow_drip_response_is_cut_off_by_the_total_deadline(monkeypatch):
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve() -> None:
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        try:
            while not stop.is_set():
                conn.sendall(b"x")
                time.sleep(0.15)
        except OSError:
            return
        finally:
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    monkeypatch.setattr(ad, "_resolve_and_validate_url", lambda url: ("http", "h.test", port, "127.0.0.1", f"/|h.test:{port}"))
    monkeypatch.setattr(ad, "HTTP_TOTAL_DEADLINE_SEC", 1)
    started = time.monotonic()
    try:
        with pytest.raises(ValueError, match="deadline"):
            ad.safe_http_request("http://h.test/feed.ics", method="GET", timeout=10, max_bytes=10**7)
        assert time.monotonic() - started < 6
    finally:
        stop.set()
        srv.close()


def _rrule(rule: str, dtstart: str = "20260101T100000Z", end: datetime | None = None, extra: str = "") -> list[datetime]:
    text = _ics(f"UID:rr\r\nSUMMARY:R\r\nDTSTART:{dtstart}\r\nRRULE:{rule}\r\n{extra}")
    return [e["start_at"] for e in sorted(cs.parse_ics_events(text, datetime(2026, 1, 1, tzinfo=timezone.utc), end or datetime(2026, 12, 31, tzinfo=timezone.utc)), key=lambda e: e["start_at"])]


def test_rc12_date_only_until_is_inclusive():
    text = _ics("UID:u\r\nSUMMARY:U\r\nDTSTART;VALUE=DATE:20260105\r\nRRULE:FREQ=DAILY;UNTIL=20260107\r\n")
    out = cs.parse_ics_events(text, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc))
    days = sorted(e["start_at"].astimezone(cs.DHAKA_TZ).strftime("%m-%d") for e in out)
    assert days == ["01-05", "01-06", "01-07"]


def test_rc12_monthly_and_yearly_byday_ordinals_setpos_and_negative_monthday():
    assert [d.strftime("%m-%d") for d in _rrule("FREQ=MONTHLY;BYDAY=2TU")][:4] == ["01-13", "02-10", "03-10", "04-14"]
    assert [d.strftime("%m-%d") for d in _rrule("FREQ=MONTHLY;BYMONTHDAY=-1")][:4] == ["01-31", "02-28", "03-31", "04-30"]
    assert [d.strftime("%m-%d") for d in _rrule("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=3")] == ["01-30", "02-27", "03-31"]
    assert [d.strftime("%Y-%m-%d") for d in _rrule("FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU", end=datetime(2029, 1, 1, tzinfo=timezone.utc))] == ["2026-03-29", "2027-03-28", "2028-03-26"]
    assert [d.strftime("%d %H") for d in _rrule("FREQ=HOURLY;INTERVAL=6;COUNT=5")] == ["01 10", "01 16", "01 22", "02 04", "02 10"]
    assert [d.strftime("%m-%d") for d in _rrule("FREQ=WEEKLY;BYDAY=MO;INTERVAL=2", end=datetime(2026, 3, 1, tzinfo=timezone.utc))] == ["01-12", "01-26", "02-09", "02-23"]


def test_rc12_unsupported_rule_parts_are_flagged_not_silently_dropped():
    text = _ics("UID:w\r\nSUMMARY:Weeknum\r\nDTSTART:20260105T100000Z\r\nRRULE:FREQ=YEARLY;BYWEEKNO=20\r\n")
    ev = cs.parse_ics_events(text, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert len(ev) == 1 and "partially supported" in ev[0]["description"]
    assert cs.rrule_support_note({"FREQ": "DAILY"}) == "" and "FREQ=FOO" in cs.rrule_support_note({"FREQ": "FOO"})


def _enable_live(app, *providers: str) -> None:
    with app.app_context():
        for p in providers:
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM integration_connections WHERE provider = %s", (p,))
                cur.execute("DELETE FROM calendar_provider_sync_state WHERE provider = %s", (p,))
            ad.upsert_connection(p, True, False, {}, {"access_token": "tok"}, None)


def test_rc22_one_failing_provider_does_not_block_the_others_and_backs_off(app, monkeypatch):
    _enable_live(app, "google_calendar", "clickup", "outlook_365")
    calls: list[str] = []
    monkeypatch.setattr(cs, "sync_google_calendar", lambda *a, **k: calls.append("g") or (_ for _ in ()).throw(OSError("dns failure")))
    monkeypatch.setattr(cs, "sync_clickup_tasks", lambda *a, **k: calls.append("c") or {"ok": True, "synced": 4})
    monkeypatch.setattr(cs, "sync_outlook_calendar", lambda *a, **k: calls.append("o") or {"ok": False, "error": "HTTP 500"})
    with app.app_context():
        first = cs.sync_enabled_providers()
        assert first == {"google_calendar": -1, "clickup": 4, "outlook_365": -1} and calls == ["g", "c", "o"]
        state = query_one("SELECT consecutive_failures, next_sync_at FROM calendar_provider_sync_state WHERE provider = 'google_calendar'")
        assert state["consecutive_failures"] == 1 and state["next_sync_at"] > datetime.now(timezone.utc)
        calls.clear()
        assert cs.sync_enabled_providers() == {"clickup": 4} and calls == ["c"]
        assert query_one("SELECT consecutive_failures FROM calendar_provider_sync_state WHERE provider = 'clickup'")["consecutive_failures"] == 0
    for p in ("google_calendar", "clickup", "outlook_365"):
        _reset_conn(app, p)


def test_rc22_non_object_provider_json_is_a_clean_failure(app, monkeypatch):
    _enable_live(app, "google_calendar")
    monkeypatch.setattr(cs, "safe_http_request", lambda *a, **k: (200, b"[1, 2, 3]"))
    monkeypatch.setattr(cs, "_sandbox_or_testing", lambda conn: False)
    with app.app_context():
        res = cs.sync_google_calendar()
    assert res["ok"] is False and "invalid JSON" in res["error"]
    _reset_conn(app, "google_calendar")


def test_rc23_empty_or_collapsing_feeds_do_not_wipe_existing_events(client, app):
    fid = _mk_feed(app, "RC23 Feed", "https://rc23.example.org/f.ics")
    csrf = login_as(client, *OWNER)
    six = _ics(*[f"UID:rc23-{i}\r\nSUMMARY:RC23 {i}\r\nDTSTART:2027061{i}T100000Z\r\n" for i in range(6)])
    assert client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": six}).get_json()["synced"] == 6
    empty = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": _ics()}).get_json()
    assert empty["ok"] is True and empty["removed"] == 0 and empty["deletions_withheld"] is True
    with app.app_context():
        assert query_one("SELECT COUNT(*) AS c FROM external_calendar_events WHERE feed_id = %s", (fid,))["c"] == 6
    two = _ics(*[f"UID:rc23-{i}\r\nSUMMARY:RC23 {i}\r\nDTSTART:2027061{i}T100000Z\r\n" for i in range(2)])
    shrunk = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": two}).get_json()
    assert shrunk["removed"] == 0 and shrunk["deletions_withheld"] is True
    forced = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": two, "confirm_prune": True}).get_json()
    assert forced["removed"] == 4
    four = _ics(*[f"UID:rc23-{i}\r\nSUMMARY:RC23 {i}\r\nDTSTART:2027061{i}T100000Z\r\n" for i in range(2)] + ["UID:rc23-x\r\nSUMMARY:X\r\nDTSTART:20270619T100000Z\r\n", "UID:rc23-y\r\nSUMMARY:Y\r\nDTSTART:20270619T110000Z\r\n"])
    client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": four})
    normal = client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": two}).get_json()
    assert normal["removed"] == 2 and normal["deletions_withheld"] is False
    _cleanup_calendar(app)


def test_rc25_pushing_to_shared_provider_credentials_needs_integration_rights(client, app):
    csrf_ed = login_as(client, *EDITOR)
    own = client.post("/calendar/api/events", headers=_hdr(csrf_ed), json={"title": "RC25 Own", "start_at": "2027-06-14T10:00:00+06:00"}).get_json()["event"]["id"]
    assert client.post(f"/calendar/api/events/{own}/push/google_calendar", headers=_hdr(csrf_ed), json={"include_notes": True}).status_code == 403
    csrf_pm = login_as(client, *PM)
    private = client.post("/calendar/api/events", headers=_hdr(csrf_pm), json={"title": "RC25 Private", "category": "personal_reminder", "start_at": "2027-06-14T10:00:00+06:00"}).get_json()["event"]["id"]
    finance = client.post("/calendar/api/events", headers=_hdr(csrf_pm), json={"title": "RC25 Pay", "category": "payment_milestone", "start_at": "2027-06-14T10:00:00+06:00"}).get_json()["event"]["id"]
    for ev in (private, finance):
        assert client.post(f"/calendar/api/events/{ev}/push/clickup", headers=_hdr(csrf_pm), json={}).status_code == 400
    _cleanup_calendar(app)


def _restricted_feed_events(app, client, csrf) -> int:
    fid = _mk_feed(app, "RC26 Private Feed", "https://rc26.example.org/f.ics")
    assert client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"is_active": True, "visibility": "restricted"}).get_json()["feed"]["visibility"] == "restricted"
    text = _ics("UID:rc26\r\nSUMMARY:Dentist appointment\r\nLOCATION:Clinic Road 5\r\nDTSTART:20270616T100000Z\r\nDTEND:20270616T110000Z\r\n")
    assert client.post(f"/calendar/api/feeds/{fid}/sync", headers=_hdr(csrf), json={"ics_content": text}).get_json()["synced"] == 1
    return fid


def test_rc26_restricted_calendars_show_busy_to_non_hr_roles_and_stay_out_of_token_feeds(client, app):
    csrf = login_as(client, *OWNER)
    _restricted_feed_events(app, client, csrf)
    url = "/calendar/api/events?start=2027-06-15T00:00:00Z&end=2027-06-18T00:00:00Z&layers=external"
    owner_ev = client.get(url).get_json()["events"]
    assert [e["title"] for e in owner_ev] == ["Dentist appointment"]
    login_as(client, *EDITOR)
    ed_ev = client.get(url).get_json()["events"]
    assert [e["title"] for e in ed_ev] == ["Busy"] and ed_ev[0]["location"] == "" and "Clinic" not in json.dumps(ed_ev)
    csrf = login_as(client, *OWNER)
    issued = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    ics = app.test_client().get(issued["feed_url"]).get_data(as_text=True)
    assert "Dentist" not in ics and "Clinic" not in ics
    bad = client.post("/calendar/api/feeds", headers=_hdr(csrf), json={"name": "RC26 Bad", "feed_url": "https://x.example.org/f.ics", "visibility": "everyone"})
    assert bad.status_code == 400
    _cleanup_calendar(app)


def test_rc26_google_and_outlook_pulls_default_to_restricted():
    assert cs._provider_visibility("google_calendar", {"config_json": {}}) == "restricted"
    assert cs._provider_visibility("outlook_365", None) == "restricted"
    assert cs._provider_visibility("google_calendar", {"config_json": {"calendar_visibility": "shared"}}) == "shared"
    assert cs._provider_visibility("clickup", None) == "shared"


def test_rc27_feed_tokens_are_bound_to_session_generation_rotate_with_overlap_and_throttle_last_used(client, app):
    csrf = login_as(client, *PM)
    first = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    anon = app.test_client()
    assert anon.get(first["feed_url"]).status_code == 200
    with app.app_context():
        used = query_one("SELECT last_used_at FROM calendar_feed_tokens WHERE user_id = (SELECT id FROM users WHERE email = %s)", (PM[0],))["last_used_at"]
    assert anon.get(first["feed_url"]).status_code == 200
    with app.app_context():
        assert query_one("SELECT last_used_at FROM calendar_feed_tokens WHERE user_id = (SELECT id FROM users WHERE email = %s)", (PM[0],))["last_used_at"] == used

    second = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    assert second["previous_url_valid_days"] == cm.FEED_TOKEN_OVERLAP_DAYS
    assert anon.get(first["feed_url"]).status_code == 200 and anon.get(second["feed_url"]).status_code == 200
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE calendar_feed_tokens SET prev_valid_until = NOW() - INTERVAL '1 minute' WHERE user_id = (SELECT id FROM users WHERE email = %s)", (PM[0],))
    assert anon.get(first["feed_url"]).status_code == 404 and anon.get(second["feed_url"]).status_code == 200

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE users SET session_version = session_version + 1 WHERE email = %s", (PM[0],))
    assert anon.get(second["feed_url"]).status_code == 404
    csrf = login_as(client, *PM)
    third = client.post("/calendar/api/feed-token", headers=_hdr(csrf), json={}).get_json()
    assert anon.get(third["feed_url"]).status_code == 200
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE calendar_feed_tokens SET issued_designation_id = -1 WHERE user_id = (SELECT id FROM users WHERE email = %s)", (PM[0],))
    assert anon.get(third["feed_url"]).status_code == 404
    login_as(client, *PM)
    client.post("/calendar/api/feed-token/revoke", headers=_hdr(csrf), json={})


def test_rc27_secret_path_tokens_are_scrubbed_from_error_logs():
    from app.utils import scrub_secret_path

    assert scrub_secret_path("/calendar/feed/szcal_SECRET123.ics") == "/calendar/feed/<redacted>"
    assert "szcal_SECRET" not in scrub_secret_path("/crm/email/track/abc/szcal_SECRET")
    assert "scrub_secret_path(request.path)" in (ROOT / "app/__init__.py").read_text()


def test_rc28_calendar_routes_reject_non_object_json(client, app):
    csrf = login_as(client, *OWNER)
    for path in ("/calendar/api/events", "/calendar/api/feeds", "/calendar/api/events/1", "/calendar/api/feeds/1/toggle", "/calendar/api/feeds/1/sync", "/calendar/api/events/1/push/clickup"):
        for raw in ("[1]", '"x"', "5"):
            r = client.post(path, headers=_hdr(csrf), data=raw, content_type="application/json")
            assert r.status_code == 400, (path, raw, r.status_code)
    assert client.post("/calendar/api/events", headers=_hdr(csrf), json={"title": 5}).status_code == 400
    ev = client.post("/calendar/api/events", headers=_hdr(csrf), json={"title": "RC28 Ok", "start_at": "2027-06-14T10:00:00+06:00"}).get_json()["event"]["id"]
    assert client.post(f"/calendar/api/events/{ev}", headers=_hdr(csrf), json={"title": ["x"]}).status_code == 400
    _cleanup_calendar(app)


def test_rc36_feed_hint_hides_the_path_https_is_required_and_legacy_urls_are_migrated(client, app, monkeypatch):
    assert cs.feed_url_hint("https://cal.example.com/ical/SECRET-SEGMENT/basic.ics?token=abc") == "https://cal.example.com/…"
    assert cs.feed_url_hint("webcal://cal.example.com/x/secret") == "https://cal.example.com/…" and cs.feed_url_hint("") == ""
    csrf = login_as(client, *OWNER)
    refused = client.post("/calendar/api/feeds", headers=_hdr(csrf), json={"name": "RC36 Http", "feed_url": "http://cal.example.com/secret.ics"})
    assert refused.status_code == 400
    ok = client.post("/calendar/api/feeds", headers=_hdr(csrf), json={"name": "RC36 Webcal", "feed_url": "webcal://cal.example.com/secret.ics"})
    assert ok.status_code == 201 and "secret.ics" not in ok.get_data(as_text=True)

    fid = _mk_feed(app, "RC36 Plain", "https://placeholder.example.org/x.ics")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE calendar_external_feeds SET feed_url = 'http://legacy.example.org/secret-token/f.ics', feed_url_encrypted = '' WHERE id = %s", (fid,))
        monkeypatch.setattr(cs, "_is_testing", lambda: False)
        res = cs.sync_external_ics_feed(fid)
        assert res["ok"] is False and "https" in res["error"]
        sync_row = query_one("SELECT feed_url, feed_url_encrypted FROM calendar_external_feeds WHERE id = %s", (fid,))
        assert sync_row["feed_url"] == "" and sync_row["feed_url_encrypted"]
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE calendar_external_feeds SET feed_url = 'http://legacy.example.org/secret-token/f.ics', feed_url_encrypted = '' WHERE id = %s", (fid,))
        assert cs.migrate_legacy_feed_urls() >= 1
        row = query_one("SELECT feed_url, feed_url_encrypted FROM calendar_external_feeds WHERE id = %s", (fid,))
        assert row["feed_url"] == "" and row["feed_url_encrypted"] and "secret-token" not in row["feed_url_encrypted"]
        assert cs.get_feed_url(row | {"id": fid}) == "http://legacy.example.org/secret-token/f.ics"
    _cleanup_calendar(app)
