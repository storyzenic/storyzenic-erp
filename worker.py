"""Background worker loop for StoryZenic Digital ERP.

Handles:
1. Deliverable turnaround SLA checks (80% at_risk, 100% overdue)
2. Subscription 14-day renewal alerts
3. Device stale status (>30 min without sync -> amber/stale)
4. Monthly retainer draft invoice generation (idempotent per contract + month)
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import logging
import os
import sys
import threading
import time
from typing import Any

from dotenv import load_dotenv
import psycopg

from app.adapters import process_queued_integration_events, refresh_expiring_oauth_tokens
from app.approvals import expire_stale_approvals
from app.audit import push_notification
from app.automation_engine import process_pending_automation_runs, run_automation_time_triggers, trigger_automations
from app.blueprints.attendance import DeviceBusyError, _business_tz, _get_employee_shift, _shift_local_bounds, business_today, recompute_attendance_day
from app.clickup_import import run_clickup_drift_report
from app.clickup_sync import run_clickup_reconcile
from app.crm_service import run_lead_scoring, run_youtube_metrics_refresh, scan_crm_dedupe_candidates
from app.db import db_cursor, get_pool, query_all, query_one
from app.gamification import run_gamification_auto_confirm
from app.goal_metrics import run_goal_rollups
from app.lead_intake import run_website_lead_intake
from app.logging_config import configure_logging
from app.outreach_engine import run_mailbox_sync, run_outreach_dns_checks, run_outreach_sender
from app.settings_engine import get_setting
from app.utils import UTC_TZ, d2, today_dhaka, utc_now
from app.work_service import run_running_timer_nudges, run_time_entry_guard
from app.ai_center import run_ai_jobs

load_dotenv()
configure_logging()
logger = logging.getLogger("storyzenic.worker")


def run_sla_check() -> dict[str, int]:
    """Flag deliverables using dynamic module_settings SLA warning/overdue thresholds."""
    now = utc_now()
    warn_ratio = float(get_setting("production", "sla_warning_percent", 80)) / 100.0
    over_ratio = float(get_setting("production", "sla_overdue_percent", 100)) / 100.0
    at_risk_count = 0
    overdue_count = 0

    rows = query_all(
        """
        SELECT d.id, d.title, d.stage, d.status, d.sla_status, d.footage_received_at, d.due_at, d.sla_hours,
               d.sla_paused_at, COALESCE(d.sla_paused_seconds, 0) AS sla_paused_seconds, p.pm_id
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        WHERE d.stage <> 'final_delivery'
          AND d.status NOT IN ('completed', 'rejected', 'awaiting_assets')
        """
    )

    with db_cursor(commit=True) as cur:
        for r in rows:
            # RecReview Dual-Deadline SLA Pause: never penalize studio SLA while blocked on client/hold
            paused_sec = float(r["sla_paused_seconds"] or 0)
            active_wait_sec = 0.0
            is_paused = bool(r["sla_paused_at"] and (r["stage"] == "client_review" or r.get("status") in ("delivered", "on_hold")))
            if is_paused:
                active_wait_sec = max(0.0, (now - r["sla_paused_at"]).total_seconds())
            effective_due = r["due_at"] + timedelta(seconds=active_wait_sec)
            total_sec = max(1.0, (effective_due - r["footage_received_at"]).total_seconds() - paused_sec - active_wait_sec)
            elapsed_sec = max(0.0, (now - r["footage_received_at"]).total_seconds() - paused_sec - active_wait_sec)
            ratio = elapsed_sec / total_sec
            new_status = r["sla_status"]

            if is_paused:
                new_status = "on_track" if ratio < warn_ratio else r["sla_status"]
            elif ratio >= over_ratio:
                new_status = "overdue"
            elif ratio >= warn_ratio:
                new_status = "at_risk"
            else:
                new_status = "on_track"

            if new_status != r["sla_status"]:
                cur.execute(
                    "UPDATE deliverables SET sla_status = %s, updated_at = NOW() WHERE id = %s",
                    (new_status, r["id"]),
                )
                if new_status in ("at_risk", "overdue"):
                    if new_status == "at_risk":
                        at_risk_count += 1
                    else:
                        overdue_count += 1
                    push_notification(
                        title=f"SLA {new_status.upper()}: {r['title']}",
                        body=f"Deliverable #{r['id']} reached {int(ratio * 100)}% of turnaround SLA.",
                        link=f"/production?highlight={r['id']}",
                        severity="danger" if new_status == "overdue" else "warn",
                        user_id=r["pm_id"],
                        role_code="pm" if not r["pm_id"] else None,
                        commit=False,
                    )
    return {"at_risk": at_risk_count, "overdue": overdue_count}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        logger.warning("Invalid integer for %s; using %s", name, default)
        return default


def _poll_direct_k40_devices() -> int:
    """Poll LAN K40 devices incrementally with a per-device minimum interval and a per-tick time budget."""
    from app.blueprints.attendance import record_device_failure, sync_live_k40_device

    min_interval = _env_int("ZK_WORKER_MIN_INTERVAL_SECONDS", 300)
    budget = _env_int("ZK_WORKER_TICK_BUDGET_SECONDS", 45)
    skip_ips = {x.strip() for x in os.environ.get("ZK_WORKER_SKIP_IPS", "").split(",") if x.strip()}
    deadline = time.monotonic() + budget
    polled = 0
    devs = query_all("SELECT * FROM devices ORDER BY COALESCE(last_pull_at, to_timestamp(0)) ASC, id")
    for dev in devs:
        if time.monotonic() > deadline:
            logger.warning("Direct K40 poll budget (%ss) exhausted; remaining devices deferred to next tick", budget)
            break
        ip = (dev.get("ip_address") or "").strip()
        name = dev.get("name") or ""
        if not ip or ip in skip_ips or name.endswith("(Simulated)"):
            continue
        last_pull = dev.get("last_pull_at")
        if last_pull and (utc_now() - last_pull).total_seconds() < min_interval:
            continue
        try:
            sync_live_k40_device(dev, include_users=False)
            polled += 1
        except DeviceBusyError:
            logger.info("Direct K40 poll skipped for device %s: another session holds it", dev.get("id"))
        except Exception as exc:
            logger.warning("Direct K40 poll failed for device %s: %s", dev.get("id"), exc)
            record_device_failure(dev["id"], exc)
    return polled


def run_device_health_check() -> int:
    """Optionally poll live LAN K40 devices when ENABLE_DIRECT_K40_WORKER_SYNC=1, and mark stale devices."""
    if os.environ.get("ENABLE_DIRECT_K40_WORKER_SYNC", "0").strip() == "1":
        _poll_direct_k40_devices()

    threshold = utc_now() - timedelta(minutes=30)
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE devices
            SET status = 'stale'
            WHERE status IN ('online', 'warning') AND last_sync_at IS NOT NULL AND last_sync_at < %s
            """,
            (threshold,),
        )
        return cur.rowcount


def run_subscription_alerts() -> int:
    """Emit renewal notifications (once per vendor+date) for subscriptions renewing within auto_alert_days."""
    rows = query_all(
        """
        SELECT id, vendor_name, renewal_date, cost, currency, auto_alert_days
        FROM subscriptions
        WHERE status = 'active'
          AND renewal_date <= (((NOW() AT TIME ZONE 'Asia/Dhaka')::date) + (auto_alert_days || ' days')::interval)
        """
    )
    created = 0
    for s in rows:
        title = f"Subscription Renewal Due: {s['vendor_name']}"
        body = f"Renews {s['renewal_date']} ({s['currency']} {s['cost']})"
        existing = query_one(
            "SELECT id FROM notifications WHERE title = %s AND body = %s LIMIT 1",
            (title, body),
        )
        if not existing:
            push_notification(
                title=title,
                body=body,
                link="/accounting/subscriptions",
                severity="warn",
                role_code="accounts",
            )
            created += 1
    return created


def run_monthly_retainer_drafts(target_date: date | None = None) -> int:
    """Generate draft monthly retainer invoices awaiting Accounts review/send (idempotent per contract+month)."""
    from app.blueprints.accounting import MissingFXRateError, allocate_invoice_number, resolve_fx_rate

    d = target_date or today_dhaka()
    month_tag = d.strftime("%Y%m")
    contracts = query_all(
        """
        SELECT c.id AS contract_id, c.client_id, c.contract_code, c.title,
               cv.monthly_fee, cv.currency
        FROM contracts c
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        WHERE c.status = 'active'
          AND cv.billing_type = 'retainer'
          AND cv.monthly_fee > 0
          AND (cv.start_date IS NULL OR cv.start_date <= %s)
          AND (cv.end_date IS NULL OR cv.end_date >= %s)
        """,
        (d, d.replace(day=1)),
    )
    created = 0
    for c in contracts:
        if query_one(
            "SELECT id FROM invoices WHERE contract_id = %s AND milestone_type = 'retainer' AND to_char(issue_date, 'YYYYMM') = %s",
            (c["contract_id"], month_tag),
        ):
            continue
        try:
            fx = resolve_fx_rate(c["currency"], as_of=d)
        except MissingFXRateError as exc:
            logger.error("Skipping retainer draft for contract %s (%s): %s", c["contract_code"], month_tag, exc)
            push_notification(
                title=f"Missing FX Rate for Retainer {c['contract_code']}",
                body=str(exc),
                link="/accounting#fx",
                severity="danger",
                role_code="accounts",
            )
            continue
        amt = d2(c["monthly_fee"])
        amt_bdt = d2(amt * fx)
        with db_cursor(commit=True) as cur:
            inv_num = allocate_invoice_number(cur, d)
            cur.execute(
                """
                INSERT INTO invoices
                    (invoice_number, client_id, contract_id, milestone_type, currency,
                     subtotal, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status)
                VALUES (%s, %s, %s, 'retainer', %s, %s, %s, %s, %s, %s, %s, 'draft')
                RETURNING id
                """,
                (inv_num, c["client_id"], c["contract_id"], c["currency"], amt, amt, fx, amt_bdt, d, d + timedelta(days=7)),
            )
            inv_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, 1, %s, %s)",
                (inv_id, f"Monthly Retainer ({month_tag}) — {c['title']}", amt, amt),
            )
        push_notification(
            title=f"Draft Retainer Invoice Ready: {inv_num}",
            body=f"{c['title']} ({c['currency']} {amt}) awaits Accounts review.",
            link="/accounting",
            severity="info",
            role_code="accounts",
        )
        created += 1
    return created


def run_overdue_invoice_automations() -> int:
    rows = query_all(
        """
        SELECT i.id, i.invoice_number, i.client_id, i.total_amount, i.currency, i.due_date, c.company_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id
        WHERE i.status IN ('sent', 'partial') AND i.due_date < (NOW() AT TIME ZONE 'Asia/Dhaka')::date
        """
    )
    fired = 0
    for inv in rows:
        runs = trigger_automations(
            "invoice.overdue",
            {
                "entity_type": "invoice",
                "entity_id": inv["id"],
                "invoice_id": inv["id"],
                "invoice_number": inv["invoice_number"],
                "client_name": inv["company_name"],
                "total_amount": str(inv["total_amount"]),
                "currency": inv["currency"],
                "due_date": str(inv["due_date"]),
            },
            idempotency_key_base=f"inv.overdue:{inv['id']}:{inv['due_date']}",
        )
        fired += len(runs)
    return fired


ABSENT_BACKFILL_DAYS = 7


def _materialize_day(work_date: date, grace_min: int) -> tuple[int, int]:
    """Recompute one day for device-tracked employees whose shift (plus grace) has ended; returns (materialized, unmapped)."""
    employees = query_all(
        """
        SELECT e.id, e.start_date,
               (
                   EXISTS (SELECT 1 FROM device_user_map m WHERE m.employee_id = e.id)
                   OR (
                       COALESCE(e.device_user_id, '') <> ''
                       AND EXISTS (SELECT 1 FROM devices d WHERE d.legacy_badge_fallback)
                   )
               ) AS has_badge
        FROM employees e
        LEFT JOIN attendance_days ad
          ON ad.employee_id = e.id AND ad.work_date = %s
        WHERE e.status = 'active'
          AND e.attendance_mode = 'device'
          AND (e.start_date IS NULL OR e.start_date <= %s)
          AND (
              ad.id IS NULL
              OR (ad.locked_by_payroll = FALSE AND ad.first_in_utc IS NOT NULL AND ad.last_out_utc = ad.first_in_utc AND ad.status IN ('present', 'late'))
          )
        ORDER BY e.id
        """,
        (work_date, work_date),
    )
    if not employees:
        return 0, 0
    biz_tz = _business_tz()
    now = utc_now()
    materialized = 0
    unmapped = 0
    with db_cursor(commit=True) as cur:
        for emp in employees:
            if not emp["has_badge"]:
                unmapped += 1
                continue
            shift = _get_employee_shift(cur, emp["id"], work_date)
            _, local_end = _shift_local_bounds(shift, work_date, biz_tz)
            if now < local_end.astimezone(UTC_TZ) + timedelta(minutes=grace_min):
                continue
            cur.execute("SAVEPOINT sz_materialize_emp")
            try:
                recompute_attendance_day(cur, emp["id"], work_date)
                materialized += 1
            except Exception:
                logger.exception("Absent materialization failed for employee %s on %s", emp["id"], work_date)
                cur.execute("ROLLBACK TO SAVEPOINT sz_materialize_emp")
            cur.execute("RELEASE SAVEPOINT sz_materialize_emp")
    return materialized, unmapped


def run_daily_absent_materialization(target_date: date | None = None) -> int:
    """Materialize attendance_days for recent days for badge-mapped device employees once shift end + grace has passed.

    Employees without any badge mapping are skipped (and logged) instead of being recorded as absent.
    When no target date is given, the last ABSENT_BACKFILL_DAYS days are backfilled, deferred ingest recomputes are
    drained and stale pending punch corrections are expired.
    """
    try:
        grace_min = int(get_setting("attendance", "absent_materialize_grace_minutes", 120))
    except (TypeError, ValueError):
        grace_min = 120
    days = [target_date] if target_date else [business_today() - timedelta(days=n) for n in range(1, ABSENT_BACKFILL_DAYS + 1)]
    total = 0
    skipped_unmapped = 0
    try:
        for d in days:
            done, unmapped = _materialize_day(d, grace_min)
            total += done
            skipped_unmapped = max(skipped_unmapped, unmapped)
        if skipped_unmapped:
            logger.warning("Absent materialization skipped %s device-tracked employees without a badge mapping", skipped_unmapped)
    finally:
        if target_date is None:
            for label, job in (("deferred recomputes", drain_attendance_recompute_queue), ("stale punch corrections", expire_stale_punch_corrections)):
                try:
                    job()
                except Exception:
                    logger.exception("Attendance housekeeping (%s) failed", label)
            try:
                _notify_unmapped_device_punches()
            except Exception:
                logger.exception("Unmapped-punch notification failed")
    return total


def _notify_unmapped_device_punches() -> None:
    """Tell a pm when recent punches cannot be attributed, so those employees are not silently left off the register."""
    row = query_one(
        """
        SELECT COUNT(*) AS c
        FROM raw_punches rp
        JOIN devices d ON d.id = rp.device_id
        WHERE rp.punch_time_utc > NOW() - INTERVAL '2 days'
          AND NOT EXISTS (
                SELECT 1 FROM device_user_map m
                WHERE m.device_id = rp.device_id AND m.device_user_id = rp.device_user_id)
          AND NOT (
                d.legacy_badge_fallback
                AND EXISTS (SELECT 1 FROM employees e WHERE e.device_user_id = rp.device_user_id))
        """
    )
    pending = int((row or {}).get("c") or 0)
    if not pending:
        return
    title = "Unmapped attendance punches"
    if query_one(
        "SELECT 1 AS ok FROM notifications WHERE title = %s AND created_at > NOW() - INTERVAL '20 hours' LIMIT 1",
        (title,),
    ):
        return
    push_notification(
        title=title,
        body=f"{pending} recent punches are not mapped to an employee and were not counted as attendance.",
        link="/attendance",
        severity="warn",
        role_code="pm",
    )


RETENTION_INTERVAL_SECONDS = 3600
_last_retention_run = 0.0
_last_provider_sync = 0.0


PURGE_BATCH_ROWS = 2000
PURGE_MAX_BATCHES = 25
PURGEABLE_TABLES = frozenset({
    "integration_events", "notifications", "raw_punches", "oauth_states", "rate_limit_events", "webhook_idempotency_events",
    "webhook_receipts", "plugin_executions", "email_deliveries", "lead_touchpoints", "website_submissions", "api_idempotency_keys",
    "ai_jobs", "outreach_drafts",
})


def _purge(table: str, where_sql: str, params: tuple = ()) -> int:
    """Delete matching rows in short committed batches (stays under statement_timeout); `table`/`where_sql` are code literals."""
    if table not in PURGEABLE_TABLES:
        raise ValueError(f"Table {table} is not purgeable")
    total = 0
    for _ in range(PURGE_MAX_BATCHES):
        with db_cursor(commit=True) as cur:
            cur.execute(
                f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} WHERE {where_sql} LIMIT %s)",  # nosec B608  # noqa: S608 - table is allow-listed, where_sql is a code literal
                (*params, PURGE_BATCH_ROWS),
            )
            n = cur.rowcount or 0
        total += n
        if n < PURGE_BATCH_ROWS:
            break
    return total


def _integration_events_days() -> int:
    """Single retention window for integration_events (RETENTION_INTEGRATION_EVENTS_DAYS, legacy INTEGRATION_EVENT_RETENTION_DAYS, default 90)."""
    for name in ("RETENTION_INTEGRATION_EVENTS_DAYS", "INTEGRATION_EVENT_RETENTION_DAYS"):
        if os.environ.get(name):
            return _retention_days(name, 90)
    return 90


def _webhook_events_days() -> int:
    for name in ("RETENTION_WEBHOOK_EVENTS_DAYS", "RETENTION_WEBHOOK_DAYS"):
        if os.environ.get(name):
            return _retention_days(name, 30)
    return 30


def run_retention_cleanup() -> dict[str, int]:
    """Prune high-volume operational tables (integration events, read notifications); raw punches only if explicitly configured.

    Also runs the hourly data-hygiene pass that encrypts any legacy plaintext comm keys / feed URLs.
    """
    global _last_retention_run
    if time.monotonic() - _last_retention_run < RETENTION_INTERVAL_SECONDS and _last_retention_run:
        return {}
    _last_retention_run = time.monotonic()
    notif_days = _env_int("NOTIFICATION_RETENTION_DAYS", 180)
    punch_days = _env_int("RAW_PUNCH_RETENTION_DAYS", 0, minimum=0)
    out: dict[str, int] = {}
    jobs: list[tuple[str, str, str, tuple]] = [
        ("integration_events", "integration_events", "created_at < NOW() - make_interval(days => %s) AND status NOT IN ('queued', 'dead_letter')", (_integration_events_days(),)),
        ("notifications", "notifications", "is_read = TRUE AND created_at < NOW() - make_interval(days => %s)", (notif_days,)),
        (
            "notifications_unread_info",
            "notifications",
            "is_read = FALSE AND severity IN ('info', 'warn') AND created_at < NOW() - make_interval(days => %s)",
            (notif_days,),
        ),
    ]
    if punch_days:
        jobs.append(("raw_punches", "raw_punches", "punch_time_utc < NOW() - make_interval(days => %s)", (punch_days,)))
    for name, table, where_sql, params in jobs:
        try:
            out[name] = _purge(table, where_sql, params)
        except Exception:
            logger.exception("Retention cleanup for %s failed", name)
            out[name] = -1
    try:
        out["legacy_secrets"] = sum(migrate_legacy_secrets().values())
    except Exception:
        logger.exception("Legacy secret migration failed")
        out["legacy_secrets"] = -1
    return out


def run_calendar_sync() -> dict[str, int]:
    """Pull due ICS feeds (per-feed backoff) and, periodically, live provider calendars."""
    global _last_provider_sync
    from app.calendar_sync import sync_due_feeds, sync_enabled_providers

    out = {"feeds_ok": sync_due_feeds()}
    interval = _env_int("CALENDAR_PROVIDER_SYNC_MINUTES", 30) * 60
    if not _last_provider_sync or time.monotonic() - _last_provider_sync >= interval:
        _last_provider_sync = time.monotonic()
        out["providers"] = len(sync_enabled_providers())
    return out


ATTENDANCE_RECOMPUTE_BATCH = 300
RECOMPUTE_MAX_ATTEMPTS = 8


def drain_attendance_recompute_queue(limit: int = ATTENDANCE_RECOMPUTE_BATCH) -> int:
    """Recompute deferred (employee, day) pairs. A failure is retried with backoff and dropped only after RECOMPUTE_MAX_ATTEMPTS."""
    done = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT employee_id, work_date, attempts
            FROM attendance_recompute_queue
            WHERE queued_at <= NOW()
            ORDER BY employee_id, work_date
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (limit,),
        )
        rows = cur.fetchall()
        for r in rows:
            cur.execute("SAVEPOINT sz_queue_recompute")
            try:
                recompute_attendance_day(cur, r["employee_id"], r["work_date"])
            except Exception as exc:
                logger.exception("Deferred recompute failed for employee %s on %s", r["employee_id"], r["work_date"])
                cur.execute("ROLLBACK TO SAVEPOINT sz_queue_recompute")
                attempts = int(r["attempts"] or 0) + 1
                if attempts >= RECOMPUTE_MAX_ATTEMPTS:
                    cur.execute(
                        "DELETE FROM attendance_recompute_queue WHERE employee_id = %s AND work_date = %s",
                        (r["employee_id"], r["work_date"]),
                    )
                    try:
                        push_notification(
                            title="Attendance recompute gave up",
                            body=f"Employee {r['employee_id']} on {r['work_date']} failed {attempts} times and was dropped from the retry queue.",
                            link="/attendance",
                            severity="warn",
                            role_code="pm",
                            commit=False,
                        )
                    except Exception:
                        logger.exception("Could not notify that a deferred recompute was dropped")
                else:
                    delay = min(3600, 30 * (2 ** min(attempts - 1, 6)))
                    cur.execute(
                        """
                        UPDATE attendance_recompute_queue
                        SET attempts = %s, last_error = %s, queued_at = NOW() + make_interval(secs => %s)
                        WHERE employee_id = %s AND work_date = %s
                        """,
                        (attempts, str(exc)[:200], delay, r["employee_id"], r["work_date"]),
                    )
            else:
                cur.execute(
                    "DELETE FROM attendance_recompute_queue WHERE employee_id = %s AND work_date = %s",
                    (r["employee_id"], r["work_date"]),
                )
                done += 1
            cur.execute("RELEASE SAVEPOINT sz_queue_recompute")
    return done


def expire_stale_punch_corrections() -> int:
    """Reject pending punch corrections whose approval expired or never got created so the employee/day is not blocked forever."""
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE approvals SET status = 'rejected', decision_note = 'Expired without a decision', decided_at = NOW()
            WHERE entity_type = 'punch_correction' AND status = 'pending' AND expires_at IS NOT NULL AND expires_at < NOW()
            RETURNING entity_id
            """
        )
        expired_ids = [r["entity_id"] for r in cur.fetchall() if r["entity_id"] is not None]
        cur.execute(
            """
            UPDATE punch_corrections pc SET status = 'rejected', decided_at = NOW()
            WHERE pc.status = 'pending'
              AND (
                  pc.id = ANY(%s)
                  OR (
                      pc.created_at < NOW() - INTERVAL '1 hour'
                      AND NOT EXISTS (
                          SELECT 1 FROM approvals a
                          WHERE a.entity_type = 'punch_correction' AND a.entity_id = pc.id AND a.status = 'pending'
                      )
                  )
              )
            """,
            (expired_ids,),
        )
        return cur.rowcount or 0


def migrate_legacy_secrets() -> dict[str, int]:
    """Encrypt-and-zero plaintext K40 comm keys and ICS feed URLs stored before encryption was introduced."""
    from app.blueprints.attendance import _encrypt_comm_key
    from app.calendar_sync import migrate_legacy_feed_urls

    out = {"comm_keys": 0, "feed_urls": 0}
    for dev in query_all("SELECT id, comm_key, comm_key_encrypted FROM devices WHERE comm_key <> 0"):
        enc = dev["comm_key_encrypted"] or _encrypt_comm_key(int(dev["comm_key"]))
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE devices SET comm_key_encrypted = %s, comm_key = 0 WHERE id = %s AND comm_key = %s",
                (enc, dev["id"], dev["comm_key"]),
            )
            out["comm_keys"] += cur.rowcount or 0
    out["feed_urls"] = migrate_legacy_feed_urls()
    return out


def cleanup_stale_login_attempts() -> int:
    """Prune stale login throttling rows in worker instead of per-POST DELETE lock contention (M12)."""
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM login_attempts WHERE attempted_at < NOW() - INTERVAL '1 day'")
        return cur.rowcount or 0


def run_attendance_channel_health() -> dict[str, Any]:
    from app.attendance_engine import run_attendance_channel_health as _run

    return _run()


def run_unnotified_absence_scan() -> dict[str, Any]:
    from app.red_flags import run_unnotified_absence_scan as _run

    return _run()


def run_red_flag_reminders() -> dict[str, int]:
    from app.red_flags import run_red_flag_reminders as _run

    return _run()


def run_payroll_autodraft() -> dict[str, Any]:
    from app.payroll_engine import run_payroll_autodraft as _run

    return _run()


def run_payout_hold_escalation() -> dict[str, Any]:
    from app.payroll_engine import run_payout_hold_escalation as _run

    return _run()


def run_calendar_watch_renewal() -> dict[str, Any]:
    from app.calendar_sync import renew_expiring_watch_channels

    return renew_expiring_watch_channels(hours_ahead=48)


def run_chain_b_nudges() -> dict[str, int]:
    from app.crm_service import is_crm_v3
    from app.playbooks_v3 import run_chain_b_nudges as _run

    if not is_crm_v3():
        return {"skipped": 1}
    return _run()


def run_chain_c_dunning() -> dict[str, int]:
    from app.crm_service import is_crm_v3
    from app.playbooks_v3 import run_chain_c_dunning as _run

    if not is_crm_v3():
        return {"skipped": 1}
    return _run()


def run_chain_d_weekly_prospects() -> dict[str, int]:
    from app.crm_service import is_crm_v3
    from app.playbooks_v3 import run_chain_d_weekly_prospects as _run

    if not is_crm_v3():
        return {"skipped": 1}
    return _run()


def run_weekly_ceo_report_job() -> dict[str, Any]:
    from app.crm_service import is_crm_v3
    from app.playbooks_v3 import run_weekly_ceo_report_job as _run

    if not is_crm_v3():
        return {"skipped": 1}
    return _run()


STEP_STATUS: dict[str, dict[str, Any]] = {}
CORE_STEPS = (
    "sla_check",
    "attendance_channel_health",
    "unnotified_absence_scan",
    "payroll_autodraft",
    "payout_hold_escalation",
    "automation_outbox",
    "integration_outbox",
)
LEADER_LOCK_KEY = 8421001
_lock_skip_streak = 0
STEP_WARN_SECONDS = 30.0


def _retention_days(env_name: str, default: int, floor: int = 1) -> int:
    try:
        return max(floor, int(os.environ.get(env_name, default)))
    except ValueError:
        return max(floor, default)


def cleanup_retention() -> dict[str, int]:
    """Prune event/log/PII tables on configurable retention windows (RETENTION_*_DAYS env vars)."""
    ws_days = _retention_days("RETENTION_WEBSITE_SUBMISSIONS_DAYS", 365)
    jobs: dict[str, tuple[str, str, tuple]] = {
        "oauth_states": ("oauth_states", "expires_at < NOW()", ()),
        "rate_limit_events": ("rate_limit_events", "created_at < NOW() - INTERVAL '1 day'", ()),
        "webhook_idempotency_events": ("webhook_idempotency_events", "created_at < NOW() - make_interval(days => %s)", (_webhook_events_days(),)),
        "integration_events": (
            "integration_events",
            "status NOT IN ('queued', 'dead_letter') AND created_at < NOW() - make_interval(days => %s)",
            (_integration_events_days(),),
        ),
        "plugin_executions": ("plugin_executions", "created_at < NOW() - make_interval(days => %s)", (_retention_days("RETENTION_PLUGIN_RUNS_DAYS", 90),)),
        "email_deliveries": ("email_deliveries", "created_at < NOW() - make_interval(days => %s)", (_retention_days("RETENTION_EMAIL_DELIVERIES_DAYS", 400, floor=30),)),
        "lead_touchpoints": ("lead_touchpoints", "created_at < NOW() - make_interval(days => %s)", (_retention_days("RETENTION_LEAD_TOUCHPOINTS_DAYS", 730),)),
        "website_submissions": (
            "website_submissions",
            "created_at < NOW() - make_interval(days => %s) AND (status <> 'new' OR created_at < NOW() - make_interval(days => %s))",
            (ws_days, ws_days * 2),
        ),
    }
    purged: dict[str, int] = {}
    for name, (table, where_sql, params) in jobs.items():
        try:
            purged[name] = _purge(table, where_sql, params)
        except Exception:
            logger.exception("Retention cleanup for %s failed", name)
            purged[name] = -1
    return purged


def purge_expired_operational_rows() -> dict[str, int]:
    """Retention for idempotency, webhook, OAuth-state and automation tables that otherwise grow without bound.

    Complements cleanup_retention(), which prunes the event/log/PII tables; each table has exactly one window.
    Purged automation runs leave an idempotency tombstone so a still-overdue invoice (or late punch) never fires again.
    """
    idem_days = _retention_days("RETENTION_IDEMPOTENCY_DAYS", 30)
    outbox_days = _retention_days("RETENTION_OUTBOX_DAYS", 90)
    purged: dict[str, int] = {}
    statements = (
        ("api_idempotency_keys", "api_idempotency_keys", "created_at < NOW() - make_interval(days => %s)", (idem_days,)),
        ("webhook_idempotency_events", "webhook_idempotency_events", "created_at < NOW() - make_interval(days => %s)", (_webhook_events_days(),)),
        ("webhook_receipts", "webhook_receipts", "received_at < NOW() - INTERVAL '90 days'", ()),
        ("oauth_states", "oauth_states", "expires_at < NOW() - INTERVAL '1 hour'", ()),
        ("ai_jobs", "ai_jobs", "status IN ('rejected', 'failed', 'cancelled') AND finished_at IS NOT NULL AND finished_at < NOW() - INTERVAL '180 days'", ()),
        ("outreach_drafts", "outreach_drafts", "status IN ('rejected', 'cancelled') AND created_at < NOW() - INTERVAL '180 days'", ()),
    )
    for name, table, where_sql, params in statements:
        try:
            purged[name] = _purge(table, where_sql, params)
        except Exception:
            logger.exception("Operational retention for %s failed", name)
            purged[name] = -1
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE email_messages SET body_text = '' WHERE sent_at < NOW() - INTERVAL '365 days' AND body_text <> ''")
            purged["email_messages_body_blanked"] = cur.rowcount or 0
    except Exception:
        logger.exception("Operational retention for email_messages body blanking failed")
        purged["email_messages_body_blanked"] = -1
    try:
        purged["automation_runs"] = _purge_automation_runs(outbox_days)
    except Exception:
        logger.exception("Operational retention for automation_runs failed")
        purged["automation_runs"] = -1
    try:
        with db_cursor(commit=True) as cur:
            purged["approvals_expired"] = expire_stale_approvals(cur)
    except Exception:
        logger.exception("Operational retention for approvals failed")
        purged["approvals_expired"] = -1
    return purged


def _purge_automation_runs(days: int) -> int:
    total = 0
    for _ in range(PURGE_MAX_BATCHES):
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                WITH doomed AS (
                    SELECT id, idempotency_key FROM automation_runs
                    WHERE status = 'succeeded' AND created_at < NOW() - make_interval(days => %s)
                    ORDER BY id LIMIT %s
                ), tomb AS (
                    INSERT INTO automation_run_tombstones (idempotency_key)
                    SELECT idempotency_key FROM doomed WHERE idempotency_key IS NOT NULL
                    ON CONFLICT DO NOTHING
                )
                DELETE FROM automation_runs WHERE id IN (SELECT id FROM doomed)
                """,
                (days, PURGE_BATCH_ROWS),
            )
            n = cur.rowcount or 0
        total += n
        if n < PURGE_BATCH_ROWS:
            break
    return total


class TickResult(dict):
    """Per-tick step counts ({'ok': n, 'failed': m}); truthy only when every core step succeeded."""

    def __init__(self, ok: int, failed: int, healthy: bool) -> None:
        super().__init__(ok=ok, failed=failed)
        self.healthy = healthy

    def __bool__(self) -> bool:
        return self.healthy


STEP_HARD_TIMEOUT_DEFAULT_SECONDS = 900
_current_step: dict[str, Any] = {"name": None, "started": 0.0}


def stuck_step(now: float | None = None, limit: float | None = None) -> str | None:
    """Name of the step that has been running longer than the hard timeout (None when nothing is stuck)."""
    name = _current_step["name"]
    if not name:
        return None
    limit = limit if limit is not None else float(_env_int("WORKER_STEP_HARD_TIMEOUT_SECONDS", STEP_HARD_TIMEOUT_DEFAULT_SECONDS, minimum=30))
    return name if (now if now is not None else time.monotonic()) - _current_step["started"] > limit else None


def _watchdog_loop() -> None:
    while True:
        time.sleep(5)
        name = stuck_step()
        if name:
            logger.critical("Worker step '%s' exceeded its hard timeout; exiting so the container restarts and the leader lock is released", name)
            logging.shutdown()
            os._exit(70)


def start_watchdog() -> threading.Thread:
    thread = threading.Thread(target=_watchdog_loop, name="worker-step-watchdog", daemon=True)
    thread.start()
    return thread


def _run_step(name: str, fn, stats: dict[str, int] | None = None) -> Any:
    started = time.monotonic()
    _current_step["name"], _current_step["started"] = name, started
    STEP_STATUS.setdefault(name, {}).setdefault("first_seen", time.time())
    try:
        result = fn()
    except Exception:
        logger.exception("Worker step '%s' failed; isolating failure so remaining steps execute", name)
        STEP_STATUS.setdefault(name, {})["ok"] = False
        STEP_STATUS[name]["last_failure"] = time.time()
        if stats is not None:
            stats["failed"] += 1
        return None
    finally:
        _current_step["name"] = None
    elapsed = time.monotonic() - started
    if elapsed > STEP_WARN_SECONDS:
        logger.warning("Worker step '%s' took %.1fs (budget %.0fs)", name, elapsed, STEP_WARN_SECONDS)
    STEP_STATUS.setdefault(name, {})["ok"] = True
    STEP_STATUS[name]["last_success"] = time.time()
    if stats is not None:
        stats["ok"] += 1
    return result if result is not None else 0


def _acquire_leader_lock() -> "psycopg.Connection | None":
    """Hold the leader advisory lock on a dedicated connection so unlock always runs on the same session."""
    conn = psycopg.connect(get_pool().conninfo, autocommit=True, connect_timeout=10)
    try:
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK_KEY,)).fetchone()
    except Exception:
        conn.close()
        raise
    if row and row[0]:
        return conn
    conn.close()
    return None


def run_once() -> "TickResult | bool":
    """Run one worker tick.

    Returns False when another worker holds the leader lock, otherwise a TickResult whose truthiness means all core
    steps succeeded (only then is the heartbeat refreshed).
    """
    global _lock_skip_streak
    stats = {"ok": 0, "failed": 0}

    def step(name: str, fn) -> Any:
        return _run_step(name, fn, stats)

    lock_conn = _acquire_leader_lock()
    if lock_conn is None:
        _lock_skip_streak += 1
        level = logging.ERROR if _lock_skip_streak >= 5 else logging.INFO
        logger.log(level, "Worker tick skipped: another worker holds leader advisory lock %s (%s consecutive)", LEADER_LOCK_KEY, _lock_skip_streak)
        return False
    _lock_skip_streak = 0
    try:
        sla = step("sla_check", run_sla_check)
        stale = step("device_health", run_device_health_check)
        chan_health = step("attendance_channel_health", run_attendance_channel_health)
        absent_mat = step("absent_materialization", run_daily_absent_materialization)
        rf_scan = step("unnotified_absence_scan", run_unnotified_absence_scan)
        rf_rem = step("red_flag_reminders", run_red_flag_reminders)
        pay_auto = step("payroll_autodraft", run_payroll_autodraft)
        pay_hold = step("payout_hold_escalation", run_payout_hold_escalation)
        t_guard = step("time_entry_guard", run_time_entry_guard)
        t_nudges = step("running_timer_nudges", run_running_timer_nudges)
        gam_conf = step("gamification_auto_confirm", run_gamification_auto_confirm)
        cb_nudges = step("chain_b_nudges", run_chain_b_nudges)
        auto_time = step("automation_time_triggers", run_automation_time_triggers)
        subs = step("subscription_alerts", run_subscription_alerts)
        rets = step("monthly_retainer_drafts", run_monthly_retainer_drafts)
        inv_auto = step("overdue_invoice_automations", run_overdue_invoice_automations)
        cc_dun = step("chain_c_dunning", run_chain_c_dunning)
        auto_q = step("automation_outbox", process_pending_automation_runs)
        int_outbox = step("integration_outbox", process_queued_integration_events)
        cu_rec = step("clickup_reconcile", run_clickup_reconcile)
        cu_drift = step("clickup_drift_report", run_clickup_drift_report)
        g_roll = step("goal_rollups", run_goal_rollups)
        l_score = step("lead_scoring", run_lead_scoring)
        crm_dedupe = step("crm_dedupe_scan", scan_crm_dedupe_candidates)
        step("website_lead_intake", run_website_lead_intake)
        yt_sync = step("youtube_metrics_refresh", run_youtube_metrics_refresh)
        cd_prosp = step("chain_d_prospecting", run_chain_d_weekly_prospects)
        ceo_rep = step("weekly_ceo_report", run_weekly_ceo_report_job)
        mb_sync = step("mailbox_sync", run_mailbox_sync)
        out_send = step("outreach_sender", run_outreach_sender)
        out_dns = step("outreach_dns_checks", run_outreach_dns_checks)
        ai_q = step("ai_jobs", run_ai_jobs)
        oauth_ref = step("oauth_refresh", refresh_expiring_oauth_tokens)
        from app.crm_journey import process_due_email_sequences, resume_pending_campaigns
        cal_sync = step("calendar_sync", run_calendar_sync)
        cal_watch = step("calendar_watch_renewal", run_calendar_watch_renewal)
        seq_runs = step("crm_email_sequences", process_due_email_sequences)
        camp_resumed = step("crm_campaign_resume", resume_pending_campaigns)
        retention_events = step("retention_cleanup_events", cleanup_retention)
        purged_logins = step("login_attempts_cleanup", cleanup_stale_login_attempts)
        retention = step("retention_cleanup", run_retention_cleanup)
        step("operational_retention", purge_expired_operational_rows)
        logger.info(
            "Worker tick complete: sla=%s, stale_devices=%s, chan_health=%s, absent_mat=%s, rf_scan=%s, rf_rem=%s, pay_auto=%s, pay_hold=%s, t_guard=%s, t_nudges=%s, gam_conf=%s, cb_nudges=%s, auto_time=%s, cu_rec=%s, cu_drift=%s, g_roll=%s, l_score=%s, crm_dedupe=%s, yt_sync=%s, cd_prosp=%s, ceo_rep=%s, mb_sync=%s, out_send=%s, out_dns=%s, ai_q=%s, sub_alerts=%s, retainer_drafts=%s, overdue_auto=%s, cc_dun=%s, auto_q=%s, int_outbox=%s, oauth_ref=%s, cal_sync=%s, cal_watch=%s, seq_runs=%s, campaigns_resumed=%s, purged_logins=%s, retention=%s, retention_events=%s",
            sla, stale, chan_health, absent_mat, rf_scan, rf_rem, pay_auto, pay_hold, t_guard, t_nudges, gam_conf, cb_nudges, auto_time, cu_rec, cu_drift, g_roll, l_score, crm_dedupe, yt_sync, cd_prosp, ceo_rep, mb_sync, out_send, out_dns, ai_q, subs, rets, inv_auto, cc_dun, auto_q, int_outbox, oauth_ref, cal_sync, cal_watch, seq_runs, camp_resumed, purged_logins, retention, retention_events,
        )
        return TickResult(stats["ok"], stats["failed"], all(STEP_STATUS.get(step, {}).get("ok") for step in CORE_STEPS))
    finally:
        try:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (LEADER_LOCK_KEY,))
        except Exception:
            logger.exception("Failed to release leader advisory lock; closing the lock session")
        finally:
            lock_conn.close()


HEARTBEAT_FILE = os.environ.get("WORKER_HEARTBEAT_FILE", "/tmp/worker_healthy")  # nosec B108  # noqa: S108 - tmpfs inside the container


def write_heartbeat(stats: dict[str, int] | None = None, standby: bool = False) -> None:
    """Refresh the liveness file after each healthy tick (scripts/worker_healthcheck.py checks its mtime and per-step status)."""
    stats = stats or {"ok": 0, "failed": 0}
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(HEARTBEAT_FILE, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{json.dumps({'ts': time.time(), 'standby': standby, 'steps': STEP_STATUS})} ok={stats['ok']} failed={stats['failed']}")
    except OSError as exc:  # pragma: no cover - fs failure only
        logger.warning("Could not write worker heartbeat: %s", exc)


def run_identity_backfill() -> dict[str, int]:
    """Idempotently encrypt legacy employee NID/emergency contacts and backfill payout last4."""
    from app.people_service import migrate_legacy_identity, migrate_payout_last4

    has_tbl = query_one("SELECT to_regclass('public.employee_identity_docs') AS tbl")
    if not has_tbl or not has_tbl.get("tbl"):
        return {"employees_processed": 0, "nids_migrated": 0, "emergency_contacts_migrated": 0, "payout_methods_updated": 0}
    res = migrate_legacy_identity()
    res.update(migrate_payout_last4())
    return res


def main() -> None:
    from app import create_app

    app = create_app()
    if "--migrate-identity" in sys.argv[1:]:
        with app.app_context():
            res = run_identity_backfill()
        logger.info("Identity backfill completed: %s", res)
        return
    try:
        with app.app_context():
            res = run_identity_backfill()
            if res.get("employees_processed") or res.get("payout_methods_updated"):
                logger.info("Startup identity backfill completed: %s", res)
    except Exception:
        logger.exception("Startup identity backfill failed")
    poll_sec = _env_int("WORKER_POLL_SECONDS", 60, minimum=5)
    logger.info("Starting StoryZenic Digital background worker (interval=%ss)", poll_sec)
    start_watchdog()
    while True:
        try:
            with app.app_context():
                result = run_once()
            if result:
                write_heartbeat(result)
            elif result is False:
                write_heartbeat(standby=True)
                logger.info("Worker is a standby replica this tick (leader lock held elsewhere)")
            else:
                logger.warning("Worker tick was not healthy (a core step failed); heartbeat not refreshed")
        except Exception:
            logger.exception("Worker tick failed")
        time.sleep(poll_sec)


if __name__ == "__main__":
    main()
