"""Phase 2 Exit Test: Attendance v2 reconciler (Outcome Table 3.1.3, K40 parity, shadow mode, web check-in)."""
from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
import pytest

from app.blueprints.attendance import recompute_attendance_day
from tests.conftest import login_as

DHAKA = ZoneInfo("Asia/Dhaka")


def _utc(work_date: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(work_date, time(h, m), tzinfo=DHAKA).astimezone(timezone.utc)


def _ensure_emp(conn, code: str = "SZ-T02", attendance_mode: str = "device") -> tuple[int, int]:
    row = conn.execute("SELECT id, user_id FROM employees WHERE employee_code = %s", (code,)).fetchone()
    if row:
        conn.execute("UPDATE employees SET attendance_mode = %s WHERE id = %s", (attendance_mode, row[0]))
        return row[0], row[1]
    u = conn.execute("SELECT id FROM users WHERE status = 'active' ORDER BY id LIMIT 1").fetchone()[0]
    eid = conn.execute(
        "INSERT INTO employees (user_id, employee_code, full_name, work_email, status, start_date, attendance_mode) VALUES (NULL, %s, %s, %s, 'active', DATE '2025-01-01', %s) RETURNING id",
        (code, f"Test {code}", f"{code.lower()}@example.test", attendance_mode),
    ).fetchone()[0]
    return eid, u


def _enable_slack_and_link(conn, emp_id: int, subject: str, *, team_id: str = "T_TEST", created_after: bool = False) -> int:
    cid = conn.execute(
        """
        UPDATE attendance_channels
        SET is_enabled = TRUE, role = 'primary', config_json = jsonb_set(config_json, '{team_id}', to_jsonb(%s::text))
        WHERE channel_key = 'slack'
        RETURNING id
        """,
        (team_id,),
    ).fetchone()[0]
    conn.execute("UPDATE attendance_channel_identities SET is_active = FALSE WHERE channel_id = %s AND employee_id = %s", (cid, emp_id))
    created_at = "NOW() + INTERVAL '10 days'" if created_after else "DATE '2025-01-01'"
    conn.execute(
        f"""
        INSERT INTO attendance_channel_identities (channel_id, employee_id, external_subject, external_tenant, valid_from, is_active, created_at)
        VALUES (%s, %s, %s, %s, DATE '2025-01-01', TRUE, {created_at})
        ON CONFLICT DO NOTHING
        """,
        (cid, emp_id, subject, team_id),
    )
    return cid


def _add_raw_event(conn, chan_id: int, subject: str, kind: str, ts: datetime, team_id: str = "T_TEST") -> None:
    ext = f"ev:{uuid.uuid4().hex}"
    sha = hashlib.sha256(f"{ext}:{ts.isoformat()}".encode()).hexdigest()
    conn.execute(
        """
        INSERT INTO attendance_raw_events (channel_id, external_event_id, external_subject, external_tenant, event_kind, occurred_at_utc, received_at_utc, clock_source, raw_text, payload_sha256)
        VALUES (%s, %s, %s, %s, %s, %s, %s + INTERVAL '10 seconds', 'provider', %s, %s)
        """,
        (chan_id, ext, subject, team_id, kind, ts, ts, kind, sha),
    )


def _add_k40_punch(conn, emp_id: int, ts: datetime) -> None:
    dev = conn.execute("SELECT id FROM devices ORDER BY id LIMIT 1").fetchone()
    if not dev:
        dev_id = conn.execute("INSERT INTO devices (name, ip_address, port, legacy_badge_fallback, status) VALUES ('K40-Test', '127.0.0.10', 4370, TRUE, 'online') RETURNING id").fetchone()[0]
    else:
        dev_id = dev[0]
    badge = f"BADGE_{emp_id}"
    conn.execute("INSERT INTO device_user_map (device_id, device_user_id, employee_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (dev_id, badge, emp_id))
    conn.execute(
        "INSERT INTO raw_punches (device_id, device_user_id, punch_time_utc, punch_time_local, source) VALUES (%s, %s, %s, %s, 'zk_k40')",
        (dev_id, badge, ts, ts.astimezone(DHAKA).replace(tzinfo=None)),
    )


def _clear_day(conn, emp_id: int, wd: date, subject: str) -> None:
    conn.execute("DELETE FROM overtime_candidates WHERE employee_id = %s AND work_date = %s", (emp_id, wd)) if False else None
    conn.execute("UPDATE overtime_candidates SET status = 'superseded' WHERE employee_id = %s AND work_date = %s AND status IN ('below_threshold', 'pending', 'approved')", (emp_id, wd))
    conn.execute("UPDATE off_day_work_awards SET status = 'voided' WHERE employee_id = %s AND work_date = %s AND status = 'accrued'", (emp_id, wd))
    conn.execute("DELETE FROM punch_corrections WHERE employee_id = %s AND work_date = %s", (emp_id, wd))
    conn.execute("DELETE FROM raw_punches WHERE device_user_id = %s AND (punch_time_utc AT TIME ZONE 'Asia/Dhaka')::DATE = %s", (f"BADGE_{emp_id}", wd))
    conn.execute("DELETE FROM attendance_channel_outages")
    conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp_id, wd))


@pytest.mark.parametrize(
    "case_no,wd,att_mode,slack_times,k40_times,outage,corr_policy,exp_status,exp_late_min,exp_state,exp_flags_in,exp_flags_out",
    [
        (1, date(2026, 11, 8), "device", [("check_in", "09:58"), ("check_out", "19:05")], ["09:55", "19:07"], False, False, "present", 0, "verified", [], ["door_after_checkin"]),
        (2, date(2026, 11, 8), "device", [("check_in", "10:12")], ["10:10"], False, False, "present", 0, "verified", [], ["door_after_checkin"]),
        (3, date(2026, 11, 8), "device", [("check_in", "10:25")], ["10:27"], False, False, "late", 25, "verified", [], ["door_after_checkin"]),
        (4, date(2026, 11, 8), "device", [], ["10:05"], False, False, "present", 0, "verified", ["missing_primary"], []),
        (5, date(2026, 11, 8), "device", [("check_in", "09:59")], ["10:45"], False, False, "late", 45, "conflict", ["door_after_checkin"], []),
        (6, date(2026, 11, 8), "device", [("check_in", "10:00")], [], False, False, "present", 0, "verified", [], ["uncorroborated"]),
        ("6b", date(2026, 11, 8), "device", [("check_in", "10:00")], [], False, True, "present", 0, "uncorroborated", ["uncorroborated"], []),
        (7, date(2026, 11, 8), "remote", [("check_in", "10:00")], [], False, True, "present", 0, "verified", [], ["uncorroborated"]),
        (8, date(2026, 11, 8), "device", [], [], True, False, "absent", 0, "pending_review", ["channel_outage"], []),
        (9, date(2026, 11, 8), "device", [("check_in", "10:00"), ("check_out", "22:00")], ["10:00", "19:10"], False, False, "present", 0, "verified", [], ["checkout_before_last_door"]),
        (10, date(2026, 11, 6), "device", [("check_in", "09:50")], ["09:52", "17:30"], False, False, "weekend", 0, "verified", [], []),
    ],
)
def test_outcome_table_3_1_3_scenarios(
    app,
    test_db_url,
    monkeypatch,
    case_no,
    wd,
    att_mode,
    slack_times,
    k40_times,
    outage,
    corr_policy,
    exp_status,
    exp_late_min,
    exp_state,
    exp_flags_in,
    exp_flags_out,
):
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = test_db_url
    subj = f"U_OUT_{case_no}"
    eff_from: date | None = None
    with psycopg.connect(dsn) as conn:
        if corr_policy:
            max_mk = conn.execute("SELECT COALESCE(MAX(month_key), '2026-01') FROM payroll_runs WHERE status IN ('finalized', 'paid')").fetchone()[0]
            eff_year = max(2026, int(max_mk[:4]) + 1)
            eff_from = date(eff_year, 11, 1)
            # Pick a Sunday in that same unlocked year-11 month so effective_from <= wd and wd is not a Friday
            first_nov = date(eff_year, 11, 1)
            wd = first_nov + timedelta(days=(6 - first_nov.weekday()) % 7)
            conn.execute(
                """
                INSERT INTO hr_policy_versions (effective_from, policy_json, policy_sha256)
                SELECT %s, jsonb_set(policy_json, '{reconcile,require_corroboration_on_office_days}', 'true'::jsonb), repeat('b', 64)
                FROM hr_policy_versions WHERE effective_from = DATE '2000-01-01'
                ON CONFLICT DO NOTHING
                """,
                (eff_from,),
            )
        # Pin current clock mid-shift on the test date for in-progress arrival scenarios (1-8)
        monkeypatch.setattr("app.attendance_engine.utc_now", lambda: _utc(wd, "22:30") if case_no in (9, 10) else _utc(wd, "14:00"))
        emp_id, _ = _ensure_emp(conn, f"SZ-O{case_no}", attendance_mode=att_mode)
        _clear_day(conn, emp_id, wd, subj)
        slack_cid = _enable_slack_and_link(conn, emp_id, subj)
        for kind, hhmm in slack_times:
            _add_raw_event(conn, slack_cid, subj, kind, _utc(wd, hhmm))
        for hhmm in k40_times:
            _add_k40_punch(conn, emp_id, _utc(wd, hhmm))
        if outage:
            conn.execute(
                "INSERT INTO attendance_channel_outages (channel_id, started_at, ended_at, detected_by, note) VALUES (%s, %s, %s, 'hr_declared', 'Test outage')",
                (slack_cid, _utc(wd, "09:30"), _utc(wd, "11:00")),
            )
        conn.commit()

    try:
        with app.app_context():
            from app.db import db_cursor

            with db_cursor(commit=True) as cur:
                row = recompute_attendance_day(cur, emp_id, wd)
            assert row["status"] == exp_status
            assert row["late_minutes"] == exp_late_min
            assert row["verification_state"] == exp_state
            for fl in exp_flags_in:
                assert fl in (row["conflict_flags"] or [])
            for fl in exp_flags_out:
                assert fl not in (row["conflict_flags"] or [])
            if case_no == 9:
                # Overtime basis must use door_last 19:10 -> post_shift_minutes = 10, while last_out_utc = 22:00
                assert row["last_out_utc"] == _utc(wd, "22:00")
                assert row["post_shift_minutes"] == 10
            if case_no == 10:
                assert row["off_day_kind"] == "friday"
                assert row["worked_minutes"] == 460
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("UPDATE attendance_channels SET is_enabled = FALSE WHERE channel_key = 'slack'")
            conn.execute("DELETE FROM attendance_channel_outages")
            if corr_policy and eff_from is not None:
                conn.execute("DELETE FROM attendance_days WHERE employee_id = %s AND work_date = %s", (emp_id, wd))
                conn.execute("ALTER TABLE hr_policy_versions DISABLE TRIGGER trg_hr_policy_versions_no_delete")
                conn.execute("DELETE FROM hr_policy_versions WHERE effective_from = %s", (eff_from,))
                conn.execute("ALTER TABLE hr_policy_versions ENABLE TRIGGER trg_hr_policy_versions_no_delete")


def test_k40_golden_parity_and_shadow_mode_and_idempotency(app, monkeypatch):
    dsn = app.config["DATABASE_URL"]
    wd = date(2026, 11, 9)
    with psycopg.connect(dsn) as conn:
        emp_id, _ = _ensure_emp(conn, "SZ-GK40", attendance_mode="device")
        _clear_day(conn, emp_id, wd, "")
        conn.execute("UPDATE attendance_channels SET is_enabled = FALSE WHERE channel_key = 'slack'")
        _add_k40_punch(conn, emp_id, _utc(wd, "10:18"))
        _add_k40_punch(conn, emp_id, _utc(wd, "19:35"))
        conn.commit()

    with app.app_context():
        from app.db import db_cursor

        monkeypatch.setenv("ATTENDANCE_ENGINE", "legacy")
        with db_cursor(commit=True) as cur:
            leg = recompute_attendance_day(cur, emp_id, wd)

        monkeypatch.setenv("ATTENDANCE_ENGINE", "shadow")
        with db_cursor(commit=True) as cur:
            sh = recompute_attendance_day(cur, emp_id, wd)
            assert sh["verification_state"] == "legacy"

        monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
        with db_cursor(commit=True) as cur:
            v2 = recompute_attendance_day(cur, emp_id, wd)
            # Second call is hash-identical no-op
            v2_again = recompute_attendance_day(cur, emp_id, wd)

        for col in ("first_in_utc", "last_out_utc", "worked_minutes", "ot_minutes", "late_minutes", "status", "source"):
            assert v2[col] == leg[col], f"K40 parity drift on {col}: v2={v2[col]} legacy={leg[col]}"
        assert v2["inputs_sha256"] == v2_again["inputs_sha256"]


def test_web_checkin_disabled_404_cidr_403_and_allowed(app, client, monkeypatch):
    monkeypatch.setenv("ATTENDANCE_ENGINE", "v2")
    dsn = app.config["DATABASE_URL"]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE attendance_channels SET is_enabled = FALSE, role = 'fallback' WHERE channel_key = 'web'")

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    h = {"X-CSRF-Token": csrf}
    # 1. Disabled web channel returns 404
    r404 = client.post("/attendance/api/check", headers=h, json={"kind": "check_in"})
    assert r404.status_code == 404

    # 2. Restrict allowed_cidrs -> 403 from 127.0.0.1
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE attendance_channels SET is_enabled = TRUE, config_json = '{\"allowed_cidrs\": [\"10.99.0.0/24\"]}'::jsonb WHERE channel_key = 'web'"
        )
    r403 = client.post("/attendance/api/check", headers=h, json={"kind": "check_in"})
    assert r403.status_code == 403

    # 3. Allow loopback -> 201 + uncorroborated state
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE attendance_channels SET is_enabled = TRUE, config_json = '{\"allowed_cidrs\": [\"127.0.0.1/32\"]}'::jsonb WHERE channel_key = 'web'"
        )
    r201 = client.post("/attendance/api/check", headers=h, json={"kind": "check_in"})
    assert r201.status_code == 201
    assert r201.get_json()["day"]["verification_state"] == "uncorroborated"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE attendance_channels SET is_enabled = FALSE, config_json = '{\"allowed_cidrs\": []}'::jsonb WHERE channel_key = 'web'")
