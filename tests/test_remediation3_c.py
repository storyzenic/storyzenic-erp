"""Round-3 remediation tests for area C (attendance, K40 sync agent, calendar, worker)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from urllib.error import URLError
from zoneinfo import ZoneInfo

import pytest

from app.blueprints import attendance as att
from app.db import db_cursor, query_one
from tests.conftest import login_as
from tests.test_remediation_c import OWNER, PM, _day, _hdr, _ics, _ingest, _mk_device, _mk_employee, _mk_feed, _p

UTC = timezone.utc


def _recent_local(minutes_ago: int = 30) -> str:
    return (datetime.now(UTC).astimezone(att.DHAKA_TZ) - timedelta(minutes=minutes_ago)).replace(tzinfo=None, microsecond=0).isoformat()


@pytest.fixture()
def agent(tmp_path, monkeypatch):
    from sync_agent import agent as ag

    monkeypatch.setattr(ag, "QUEUE_FILE", tmp_path / "queue.json")
    monkeypatch.setattr(ag, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(ag, "DEAD_LETTER_FILE", tmp_path / "dead.json")
    monkeypatch.setenv("DEVICE_TIMEZONE", "Asia/Dhaka")
    return ag


def _agent_punches(n: int, start: datetime | None = None) -> list[dict]:
    base = start or (datetime.now(UTC).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0) - timedelta(minutes=n + 5))
    return [{"device_user_id": "1", "punch_time_local": (base + timedelta(minutes=i)).isoformat(), "raw_status": 0} for i in range(n)]


# ---------------------------------------------------------------- R3-C-01


def test_r3_c01_server_returns_every_rejection_past_the_old_cap_of_20(app):
    dev_id, _ = _mk_device(app, "R3C01 Dev")
    punches = [_p(f"bad {i}", _recent_local(40)) for i in range(25)]
    res = _ingest(app, dev_id, punches)
    assert res["rejected"] == 25
    assert len(res["rejected_details"]) == 25
    assert res["rejected_indices"] == list(range(25))
    assert att.MAX_REJECTED_DETAILS >= att.MAX_PUNCHES_PER_REQUEST


def test_r3_c01_agent_dead_letters_the_chunk_when_the_rejection_list_is_truncated(agent, monkeypatch):
    ag = agent
    punches = _agent_punches(25)
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 0, "record_count": 25})
    monkeypatch.setattr(
        ag,
        "push_to_erp",
        lambda *a, **k: {"ok": True, "rejected": 25, "rejected_details": [{"index": i, "reason": "timestamp_too_old"} for i in range(20)]},
    )
    res = ag.run_sync_cycle("http://127.0.0.1:5050", "tok", "192.168.1.5")
    assert res["queued"] == 0 and res["dead_lettered"] == 25
    stored = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert sum(len(e["punches"]) for e in stored) == 25


# ---------------------------------------------------------------- R3-C-02


def test_r3_c02_token_issue_needs_recent_auth_and_alerts_the_owner(client, app):
    csrf = login_as(client, *OWNER)
    with client.session_transaction() as sess:
        sess["auth_at"] = 1
    stale = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "R3C02 Stale", "ip_address": "192.168.70.2"})
    assert stale.status_code == 403 and stale.get_json()["reauth_required"] is True

    csrf = login_as(client, *OWNER)
    created = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "R3C02 Dev", "ip_address": "192.168.70.3"})
    assert created.status_code == 201
    with app.app_context():
        note = query_one("SELECT title FROM notifications WHERE title LIKE %s ORDER BY id DESC LIMIT 1", ("Device token issued: R3C02 Dev",))
    assert note is not None


def test_r3_c02_first_mapping_on_an_api_device_needs_approval_unless_it_is_the_badge_owner(client, app):
    csrf = login_as(client, *OWNER)
    created = client.post("/attendance/api/devices", headers=_hdr(csrf), json={"name": "R3C02 Map", "ip_address": "192.168.70.4"})
    dev_id = created.get_json()["device"]["id"]
    owner_emp = _mk_employee(app, "R3C02-O", "R3C02 Owner", badge="r3c02")
    other = _mk_employee(app, "R3C02-X", "R3C02 Other")
    _ingest(app, dev_id, [_p("r3c02", _recent_local(15))])

    csrf = login_as(client, *PM)
    blocked = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "r3c02", "device_id": dev_id, "employee_id": other})
    assert blocked.status_code == 202 and blocked.get_json()["pending_approval"] is True
    allowed = client.post("/attendance/api/map-user", headers=_hdr(csrf), json={"device_user_id": "r3c02", "device_id": dev_id, "employee_id": owner_emp})
    assert allowed.status_code == 200 and allowed.get_json() == {"ok": True}
    with app.app_context():
        row = query_one("SELECT employee_id FROM device_user_map WHERE device_id = %s AND device_user_id = 'r3c02'", (dev_id,))
    assert row["employee_id"] == owner_emp


# ---------------------------------------------------------------- R3-C-03


def test_r3_c03_clock_drift_warning_is_emitted_once_per_transition(app):
    dev_id, _ = _mk_device(app, "R3C03 Drift")
    _ingest(app, dev_id, [], drift=500)
    _ingest(app, dev_id, [], drift=500)
    with app.app_context():
        count = query_one("SELECT COUNT(*) AS c FROM notifications WHERE title = %s", ("Clock Drift Warning: R3C03 Drift",))["c"]
        status = query_one("SELECT status FROM devices WHERE id = %s", (dev_id,))["status"]
    assert count == 1 and status == "warning"


# ---------------------------------------------------------------- R3-C-04


def test_r3_c04_a_server_wide_http_500_does_not_count_punch_attempts(agent, monkeypatch):
    from urllib.error import HTTPError

    ag = agent
    punches = _agent_punches(6)
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 0, "record_count": 6})
    monkeypatch.setattr(ag, "push_to_erp", lambda url, token, payload: (_ for _ in ()).throw(HTTPError(url, 500, "down", {}, None)))
    res = ag.run_sync_cycle("http://127.0.0.1:5050", "tok", "192.168.1.5")
    assert res["ok"] is False and res["queued"] == 6 and "dead_lettered" not in res
    assert all("_attempts" not in p for p in ag.load_queue())


# ---------------------------------------------------------------- R3-C-05


def test_r3_c05_queue_overflow_is_dead_lettered_not_discarded(agent, monkeypatch):
    ag = agent
    monkeypatch.setattr(ag, "MAX_QUEUE_ITEMS", 3)
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": _agent_punches(5), "clock_drift_seconds": 0, "record_count": 5})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: {"ok": True, "rejected": 0})
    res = ag.run_sync_cycle("http://127.0.0.1:5050", "tok", "192.168.1.5")
    assert res["pushed"] == 3
    stored = json.loads(ag.DEAD_LETTER_FILE.read_text())
    assert stored[0]["reason"] == "queue_overflow" and len(stored[0]["punches"]) == 2


# ---------------------------------------------------------------- R3-C-06


def test_r3_c06_port_error_names_the_env_var_and_the_installer_exports_it():
    from pathlib import Path

    from sync_agent.zk_pull import validate_device_port

    with pytest.raises(ValueError, match="ZK_ALLOWED_PORTS"):
        validate_device_port(5005)
    text = Path("sync_agent/install_windows_task.ps1").read_text()
    assert "ZK_ALLOWED_PORTS" in text and "$DevicePort -ne 4370" in text
    assert "queue.json.corrupt-" in text


# ---------------------------------------------------------------- R3-C-07


def test_r3_c07_historical_punches_do_not_inherit_the_current_drift(app):
    dev_id, _ = _mk_device(app, "R3C07 Drift")
    old = (datetime.now(UTC) - timedelta(days=10)).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0).isoformat()
    res = _ingest(app, dev_id, [_p("r3c07", old)], drift=90)
    assert res["inserted"] == 1
    with app.app_context():
        row = query_one(
            "SELECT drift_seconds_applied, drift_unknown FROM raw_punches WHERE device_id = %s AND device_user_id = 'r3c07'",
            (dev_id,),
        )
    assert row["drift_seconds_applied"] == 0 and row["drift_unknown"] is True
    fresh = _ingest(app, dev_id, [_p("r3c07b", _recent_local(5))], drift=90)
    assert fresh["inserted"] == 1
    with app.app_context():
        row2 = query_one(
            "SELECT drift_seconds_applied, drift_unknown FROM raw_punches WHERE device_id = %s AND device_user_id = 'r3c07b'",
            (dev_id,),
        )
    assert row2["drift_seconds_applied"] == 90 and row2["drift_unknown"] is False


def test_r3_c07_agent_stamps_zero_drift_on_history_older_than_the_watermark(agent, monkeypatch):
    ag = agent
    old = datetime(2026, 1, 15, 9, 0, 0)
    recent = datetime.now(UTC).astimezone(att.DHAKA_TZ).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    punches = [
        {"device_user_id": "1", "punch_time_local": old.isoformat(), "raw_status": 0},
        {"device_user_id": "1", "punch_time_local": recent.isoformat(), "raw_status": 0},
    ]
    monkeypatch.setattr(ag, "pull_punches_from_k40", lambda *a, **k: {"punches": punches, "clock_drift_seconds": 120, "record_count": 2})
    monkeypatch.setattr(ag, "push_to_erp", lambda *a, **k: (_ for _ in ()).throw(URLError("down")))
    ag.run_sync_cycle("http://127.0.0.1:5050", "tok", "192.168.1.5")
    queued = {p["punch_time_local"]: p for p in ag.load_queue()}
    assert queued[old.isoformat()]["clock_drift_seconds"] == 0 and queued[old.isoformat()]["drift_unknown"] is True
    assert queued[recent.isoformat()]["clock_drift_seconds"] == 120


# ---------------------------------------------------------------- R3-C-08


def test_r3_c08_a_failed_deferred_recompute_is_retried_not_deleted(app, monkeypatch):
    import worker

    emp = _mk_employee(app, "R3C08-E", "R3C08 Person", badge="r3c08")
    work_d = date(2026, 12, 2)
    real = worker.recompute_attendance_day

    def boom(cur, employee_id, work_date, shift_tz=None):
        raise RuntimeError("lock timeout")

    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))
            cur.execute(
                "INSERT INTO attendance_recompute_queue (employee_id, work_date) VALUES (%s, %s)",
                (emp, work_d),
            )
    monkeypatch.setattr(worker, "recompute_attendance_day", boom)
    with app.app_context():
        assert worker.drain_attendance_recompute_queue() == 0
        row = query_one("SELECT attempts, last_error FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))
    assert row["attempts"] == 1 and "lock timeout" in row["last_error"]
    monkeypatch.setattr(worker, "recompute_attendance_day", real)
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE attendance_recompute_queue SET queued_at = NOW() WHERE employee_id = %s", (emp,))
        assert worker.drain_attendance_recompute_queue() >= 1
        left = query_one("SELECT COUNT(*) AS c FROM attendance_recompute_queue WHERE employee_id = %s", (emp,))["c"]
    assert left == 0


# ---------------------------------------------------------------- R3-C-09


def test_r3_c09_one_employee_failure_does_not_abort_the_day_or_skip_housekeeping(app, monkeypatch):
    import worker

    good = _mk_employee(app, "R3C09-G", "R3C09 Good", badge="r3c09g")
    bad = _mk_employee(app, "R3C09-B", "R3C09 Bad", badge="r3c09b")
    _mk_device(app, "R3C09 Dev")
    target = date(2026, 12, 1)
    real = worker.recompute_attendance_day

    def flaky(cur, employee_id, work_date, shift_tz=None):
        if employee_id == bad:
            raise RuntimeError("deadlock")
        return real(cur, employee_id, work_date, shift_tz)

    monkeypatch.setattr(worker, "recompute_attendance_day", flaky)
    monkeypatch.setattr(worker, "utc_now", lambda: datetime(2026, 12, 2, 18, 0, tzinfo=UTC))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM attendance_days WHERE employee_id IN (%s, %s) AND work_date = %s", (good, bad, target))
        done, _skipped = worker._materialize_day(target, 0)
    assert done >= 1
    assert _day(app, good, target.isoformat()) is not None
    assert _day(app, bad, target.isoformat()) is None

    called = {}
    monkeypatch.setattr(worker, "_materialize_day", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("batch failed")))
    monkeypatch.setattr(worker, "drain_attendance_recompute_queue", lambda *a, **k: called.setdefault("drain", True) or 0)
    monkeypatch.setattr(worker, "expire_stale_punch_corrections", lambda *a, **k: called.setdefault("expire", True) or 0)
    with pytest.raises(RuntimeError):
        with app.app_context():
            worker.run_daily_absent_materialization()
    assert called.get("drain") is True and called.get("expire") is True


# ---------------------------------------------------------------- R3-C-10


def test_r3_c10_legacy_badge_alone_does_not_mark_absent_when_no_device_uses_the_fallback(app, monkeypatch):
    import worker

    emp = _mk_employee(app, "R3C10-E", "R3C10 Person", badge="r3c10")
    target = date(2026, 8, 18)
    monkeypatch.setattr(worker, "utc_now", lambda: datetime(2026, 8, 19, 18, 0, tzinfo=UTC))
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id, legacy_badge_fallback FROM devices")
            saved = [(r["id"], r["legacy_badge_fallback"]) for r in cur.fetchall()]
            cur.execute("UPDATE devices SET legacy_badge_fallback = FALSE")
            cur.execute("DELETE FROM device_user_map WHERE employee_id = %s", (emp,))
            cur.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp, target))
        try:
            _done, skipped = worker._materialize_day(target, 0)
        finally:
            with db_cursor(commit=True) as cur:
                for dev_id, flag in saved:
                    cur.execute("UPDATE devices SET legacy_badge_fallback = %s WHERE id = %s", (flag, dev_id))
    assert _day(app, emp, target.isoformat()) is None
    assert skipped >= 1


# ---------------------------------------------------------------- R3-C-11


def test_r3_c11_punches_for_a_payroll_locked_day_are_counted_and_not_applied(app):
    from app.blueprints.payroll import _attendance_finalise_warnings

    dev_id, _ = _mk_device(app, "R3C11 Dev")
    emp = _mk_employee(app, "R3C11-E", "R3C11 Person", badge="r3c11")
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO attendance_days (employee_id, work_date, status, locked_by_payroll) VALUES (%s, '2026-12-03', 'absent', TRUE)",
                (emp,),
            )
            cur.execute("UPDATE devices SET status = 'offline', last_sync_at = NULL WHERE id = %s", (dev_id,))
            warns = _attendance_finalise_warnings(cur, date(2026, 12, 1), date(2026, 12, 31))
    assert any("offline" in w for w in warns)
    res = _ingest(app, dev_id, [_p("r3c11", "2026-12-03T10:00:00"), _p("r3c11", "2026-12-03T19:00:00")])
    assert res["inserted"] == 2 and res["locked_days_skipped"] >= 1
    row = _day(app, emp, "2026-12-03")
    assert row["status"] == "absent" and row["locked_by_payroll"] is True
    with app.app_context():
        note = query_one("SELECT 1 AS ok FROM notifications WHERE title LIKE %s", ("Attendance punches for a finalized payroll month: R3C11 Dev",))
    assert note is not None


# ---------------------------------------------------------------- R3-C-12 / R3-C-13


def test_r3_c12_one_unparsable_vevent_does_not_fail_the_feed():
    from app import calendar_sync as cs

    text = _ics(
        "UID:bad\r\nSUMMARY:Ancient\r\nDTSTART:00010101T000000Z\r\n",
        "UID:huge\r\nSUMMARY:Huge\r\nDTSTART:20260102T090000Z\r\nRRULE:FREQ=DAILY;INTERVAL=99999999999\r\n",
        "UID:good\r\nSUMMARY:Good\r\nDTSTART:20260102T100000Z\r\n",
    )
    events, stats = cs.parse_ics_events_ex(text, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC))
    assert any(e["title"] == "Good" for e in events)
    assert stats["dropped"] >= 1


def test_r3_c13_long_count_rules_reach_the_window_and_floating_until_uses_the_event_tz():
    from app import calendar_sync as cs

    long_rule = _ics("UID:long\r\nSUMMARY:Long\r\nDTSTART:20150101T090000Z\r\nRRULE:FREQ=DAILY;COUNT=5000\r\n")
    events, stats = cs.parse_ics_events_ex(long_rule, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert len(events) >= 30 and stats.get("truncated") is not True

    ny = _ics(
        "UID:ny\r\nSUMMARY:NY\r\nDTSTART;TZID=America/New_York:20260101T090000\r\nRRULE:FREQ=DAILY;UNTIL=20260107T090000\r\n"
    )
    parsed = cs.parse_ics_events(ny, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 10, tzinfo=UTC))
    days = {e["start_at"].astimezone(ZoneInfo("America/New_York")).date() for e in parsed}
    assert date(2026, 1, 7) in days


# ---------------------------------------------------------------- R3-C-14


def test_r3_c14_visibility_toggle_does_not_reenable_a_paused_feed(client, app):
    csrf = login_as(client, *OWNER)
    fid = _mk_feed(app, "R3C14 Feed", active=True)
    assert client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"is_active": False}).status_code == 200
    vis = client.post(f"/calendar/api/feeds/{fid}/toggle", headers=_hdr(csrf), json={"visibility": "restricted"})
    assert vis.status_code == 200
    body = vis.get_json()["feed"]
    assert body["is_active"] is False and body["visibility"] == "restricted"
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM calendar_external_feeds WHERE id = %s", (fid,))


# ---------------------------------------------------------------- R3-C-15


def test_r3_c15_extreme_years_are_400_not_500(client, app):
    csrf = login_as(client, *OWNER)
    listing = client.get("/calendar/api/events?start=0001-01-01T00:00:00&end=0001-01-02T00:00:00")
    assert listing.status_code == 400
    created = client.post(
        "/calendar/api/events",
        headers=_hdr(csrf),
        json={"title": "R3C15", "start_at": "9999-12-31T23:59:59-05:00", "end_at": "9999-12-31T23:59:59-05:00"},
    )
    assert created.status_code == 400
    emp = _mk_employee(app, "R3C15-E", "R3C15 Person")
    corr = client.post(
        "/attendance/api/corrections",
        headers=_hdr(csrf),
        json={
            "employee_id": emp,
            "work_date": "2026-12-01",
            "correction_type": "time_fix",
            "requested_in_utc": "0001-01-01T00:00:00",
            "reason": "ancient",
        },
    )
    assert corr.status_code == 400


# ---------------------------------------------------------------- R3-C-16


def test_r3_c16_provider_pulls_hold_an_empty_reconcile(app):
    from app.calendar_sync import _guarded_reconcile
    from app.utils import utc_now

    started = utc_now()
    with app.app_context():
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE provider = 'google_calendar' AND external_uid LIKE 'r3c16-%'")
            for i in range(6):
                cur.execute(
                    """
                    INSERT INTO external_calendar_events
                        (provider, external_uid, title, start_at, end_at, last_seen_at)
                    VALUES ('google_calendar', %s, 'R3C16', %s, %s, %s)
                    """,
                    (f"r3c16-{i}", started, started + timedelta(hours=1), started - timedelta(days=2)),
                )
        removed, hold = _guarded_reconcile("google_calendar", None, started, 0, True, 0, (started - timedelta(days=1), started + timedelta(days=1)))
        left = query_one("SELECT COUNT(*) AS c FROM external_calendar_events WHERE external_uid LIKE 'r3c16-%'")["c"]
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM external_calendar_events WHERE external_uid LIKE 'r3c16-%'")
    assert removed == 0 and hold and left == 6


# ---------------------------------------------------------------- R3-C-17


def test_r3_c17_recompute_includes_the_neighbouring_business_days(app):
    dev_id, _ = _mk_device(app, "R3C17 Dev")
    emp = _mk_employee(app, "R3C17-E", "R3C17 Person", badge="r3c17")
    stamp = _recent_local(60)
    day = datetime.fromisoformat(stamp).date()
    _ingest(app, dev_id, [_p("r3c17", stamp), _p("r3c17", (datetime.fromisoformat(stamp) + timedelta(hours=8)).isoformat())])
    for offset in (-1, 0, 1):
        assert _day(app, emp, (day + timedelta(days=offset)).isoformat()) is not None


# ---------------------------------------------------------------- R3-C-18


def test_r3_c18_raw_punches_have_a_punch_time_index(app):
    with app.app_context():
        row = query_one("SELECT indexname FROM pg_indexes WHERE indexname = 'idx_raw_punches_punch_time_utc'")
    assert row is not None


# ---------------------------------------------------------------- R3-C-19


def test_r3_c19_a_pre_mac_queue_is_imported_once(agent):
    ag = agent
    punches = [{"device_user_id": "9", "punch_time_local": "2026-12-01T10:00:00", "raw_status": 0}]
    ag.QUEUE_FILE.write_text(json.dumps(punches), encoding="utf-8")
    loaded = ag.load_queue()
    assert loaded == punches
    assert ag._key_file().exists()
    assert ag._mac_path(ag.QUEUE_FILE).exists()
    assert ag.load_queue() == punches
