"""Mock ZKTeco K40 punch generator for local development and automated tests."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def generate_mock_punches(target_date: date | None = None) -> list[dict]:
    """Generate realistic local (Asia/Dhaka) K40 punches including duplicates and unmapped user."""
    d = target_date or datetime.now(ZoneInfo("Asia/Dhaka")).date()
    return [
        # Editor 101: on time + duplicate punch 75s later + checkout 19:30
        {"device_user_id": "101", "punch_time_local": datetime.combine(d, time(10, 5, 0)).isoformat(), "raw_status": 0, "source": "mock"},
        {"device_user_id": "101", "punch_time_local": datetime.combine(d, time(10, 6, 15)).isoformat(), "raw_status": 0, "source": "mock"},
        {"device_user_id": "101", "punch_time_local": datetime.combine(d, time(19, 30, 0)).isoformat(), "raw_status": 1, "source": "mock"},
        # PM 103: late arrival at 10:25 (past 15m grace)
        {"device_user_id": "103", "punch_time_local": datetime.combine(d, time(10, 25, 0)).isoformat(), "raw_status": 0, "source": "mock"},
        {"device_user_id": "103", "punch_time_local": datetime.combine(d, time(19, 10, 0)).isoformat(), "raw_status": 1, "source": "mock"},
        # Unmapped device ID 999 -> goes to review queue
        {"device_user_id": "999", "punch_time_local": datetime.combine(d, time(10, 12, 0)).isoformat(), "raw_status": 0, "source": "mock"},
    ]


def generate_night_shift_punches(shift_start_date: date) -> list[dict]:
    """Generate midnight-crossing night shift punches (22:02 on Day D -> 06:12 on Day D+1)."""
    next_day = shift_start_date + timedelta(days=1)
    return [
        {"device_user_id": "101", "punch_time_local": datetime.combine(shift_start_date, time(22, 2, 0)).isoformat(), "raw_status": 0, "source": "mock"},
        {"device_user_id": "101", "punch_time_local": datetime.combine(next_day, time(6, 12, 0)).isoformat(), "raw_status": 1, "source": "mock"},
    ]
