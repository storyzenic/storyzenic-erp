"""Stage 3 Exit Gate Tests: Multi-currency FX Gain/Loss + Trial Balance==0, Payroll & Ceiling Guard, Mock K40 Midnight Shift."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.db import query_one
from app.utils import today_dhaka
from sync_agent.mock_k40 import generate_mock_punches, generate_night_shift_punches
from tests.conftest import login_as


def test_usd_invoice_fx_gain_loss_and_trial_balance_zero(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        c = query_one("SELECT id FROM clients ORDER BY id LIMIT 1")

    # Issue $1,000 USD invoice at 120.00 BDT/USD -> 120,000 BDT AR & Revenue
    r_inv = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={
            "client_id": c["id"],
            "currency": "USD",
            "total_amount": 1000,
            "fx_rate_to_bdt": 120.0,
            "milestone_type": "retainer",
            "description": "Stage 3 FX Gain Test",
        },
    )
    assert r_inv.status_code == 201
    inv_id = r_inv.get_json()["invoice"]["id"]

    # Settle via Wise: actual BDT received = 121,800, gateway fee = 1,200 -> gross = 123,000 -> FX Gain = +3,000.00 BDT
    r_pay = client.post(
        f"/accounting/api/invoices/{inv_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={
            "channel": "Wise",
            "amount_received_fx": 1000,
            "actual_bdt_received": 121800,
            "gateway_fee_bdt": 1200,
            "reference_code": "WISE-TEST-01",
        },
    )
    assert r_pay.status_code == 201
    assert r_pay.get_json()["fx_gain_loss_bdt"] == "3000.00"
    assert r_pay.get_json()["invoice_status"] == "paid"

    # Also test FX Loss on a second $500 invoice @ 120 -> 60,000 BDT, settled for 58,000 + 500 fee = 58,500 -> FX Loss = -1,500.00
    r_inv2 = client.post(
        "/accounting/api/invoices",
        headers={"X-CSRF-Token": csrf_acc},
        json={"client_id": c["id"], "currency": "USD", "total_amount": 500, "fx_rate_to_bdt": 120.0, "description": "Stage 3 FX Loss Test"},
    )
    assert r_inv2.status_code == 201
    inv2_id = r_inv2.get_json()["invoice"]["id"]
    r_pay2 = client.post(
        f"/accounting/api/invoices/{inv2_id}/pay",
        headers={"X-CSRF-Token": csrf_acc},
        json={"channel": "Payoneer", "amount_received_fx": 500, "actual_bdt_received": 58000, "gateway_fee_bdt": 500},
    )
    assert r_pay2.status_code == 201
    assert r_pay2.get_json()["fx_gain_loss_bdt"] == "-1500.00"

    # Verify Trial Balance difference == 0.00
    r_tb = client.get("/accounting/api/trial-balance")
    assert r_tb.status_code == 200
    tb = r_tb.get_json()
    assert tb["difference"] == "0.00"
    assert Decimal(tb["total_debit"]) == Decimal(tb["total_credit"]) and Decimal(tb["total_debit"]) > 0


def test_payroll_run_payslips_and_payout_ceiling_red_flag(app, client):
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    with app.app_context():
        ed = query_one("SELECT id FROM employees WHERE work_email = 'editor@storyzenic.com'")
        proj = query_one("SELECT id FROM projects ORDER BY id LIMIT 1")

    # Project budget is $3,200 * 120 = 384,000 BDT; ceiling 35% = 134,400 BDT.
    # Add a huge bonus of 150,000 BDT -> MUST trigger budget_flag_triggered == True
    r_item = client.post(
        "/payroll/api/items",
        headers={"X-CSRF-Token": csrf_acc},
        json={
            "employee_id": ed["id"],
            "source_type": "bonus",
            "kind": "rush_job",
            "project_id": proj["id"],
            "amount": 150000,
            "currency": "BDT",
            "description": "Ceiling stress test bonus",
        },
    )
    assert r_item.status_code == 201
    item_id = r_item.get_json()["pay_item"]["id"]
    assert r_item.get_json()["budget_flag_triggered"] is True

    # Self-approve by Accounts must fail Dual-Control
    r_self = client.post(f"/payroll/api/items/{item_id}/approve", headers={"X-CSRF-Token": csrf_acc}, json={})
    assert r_self.status_code == 403

    # Owner approves
    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    r_appr = client.post(f"/payroll/api/items/{item_id}/approve", headers={"X-CSRF-Token": csrf_owner}, json={})
    assert r_appr.status_code == 200

    # Accounts runs payroll for the latest closed month that has no active run (date-independent).
    # The open current month needs an Owner and locks attendance placeholders, which would block later punch tests.
    with app.app_context():
        month_row = query_one(
            """
            SELECT to_char(m, 'YYYY-MM') AS month_key
            FROM generate_series(%s::date, %s::date, interval '1 month') AS m
            WHERE NOT EXISTS (
                SELECT 1 FROM payroll_runs pr
                WHERE pr.month_key = to_char(m, 'YYYY-MM') AND pr.status <> 'voided'
            )
            ORDER BY m DESC
            LIMIT 1
            """,
            (date(2026, 2, 1), today_dhaka().replace(day=1) - timedelta(days=1)),
        )
    assert month_row is not None
    csrf_acc = login_as(client, "accounts@storyzenic.com", "Accounts!2026")
    r_run = client.post(
        "/payroll/api/runs",
        headers={"X-CSRF-Token": csrf_acc},
        json={"month_key": month_row["month_key"]},
    )
    assert r_run.status_code == 201
    run_data = r_run.get_json()["payroll_run"]
    assert Decimal(run_data["total_bdt"]) >= Decimal("185000.00")
    assert run_data["journal_entry_id"] is not None

    # Trial balance remains 0.00
    assert client.get("/accounting/api/trial-balance").get_json()["difference"] == "0.00"


def test_k40_push_dedup_and_midnight_crossing_shift(app, client):
    # 1. Push mock punches using per-device token (no CSRF needed)
    punches = generate_mock_punches(date(2026, 12, 1))
    r_push = client.post(
        "/api/v1/attendance/push",
        headers={"X-Device-Token": "dev-k40-token-2026"},
        json={"punches": punches, "clock_drift_seconds": 15, "record_count": len(punches)},
    )
    assert r_push.status_code == 200
    d1 = r_push.get_json()
    assert d1["inserted"] == 6
    assert "999" in d1["unmapped_user_ids"]

    # Re-push same punches -> deduplicated!
    r_dup = client.post(
        "/api/v1/attendance/push",
        headers={"X-Device-Token": "dev-k40-token-2026"},
        json={"punches": punches, "clock_drift_seconds": 15},
    )
    assert r_dup.status_code == 200
    assert r_dup.get_json()["inserted"] == 0
    assert r_dup.get_json()["duplicates"] == 6

    # 2. Test midnight-crossing night shift (22:02 Dec 2 -> 06:12 Dec 3 = 8h10m = 490m)
    with app.app_context():
        ed = query_one("SELECT id FROM employees WHERE device_user_id = '101'")
        night_shift = query_one("SELECT id FROM shifts WHERE crosses_midnight = TRUE LIMIT 1")
        from app.db import db_cursor
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO shift_assignments (employee_id, shift_id, effective_from) VALUES (%s, %s, '2026-12-02')",
                (ed["id"], night_shift["id"]),
            )

    night_punches = generate_night_shift_punches(date(2026, 12, 2))
    r_night = client.post(
        "/api/v1/attendance/push",
        headers={"X-Device-Token": "dev-k40-token-2026"},
        json={"punches": night_punches, "clock_drift_seconds": 0},
    )
    assert r_night.status_code == 200

    with app.app_context():
        att = query_one(
            "SELECT * FROM attendance_days WHERE employee_id = %s AND work_date = '2026-12-02'",
            (ed["id"],),
        )
        assert att is not None
        assert att["worked_minutes"] == 490
        assert att["status"] == "present"
        assert att["ot_minutes"] == 10  # 490 - 480 (8h threshold)
