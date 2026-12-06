"""Frappe-inspired No-Code Automation & Workflow Rules Engine."""
from __future__ import annotations

from datetime import timedelta
import json
from typing import Any
from urllib.parse import urlparse

from psycopg.types.json import Jsonb

from app.adapters import (
    NotificationAdapter,
    is_safe_outbound_url,
    record_integration_event,
    safe_http_request,
)
from app.audit import push_notification
from app.db import db_cursor, query_all, query_one
from app.utils import utc_now

SUPPORTED_TRIGGERS = (
    "deliverable.stage_changed",
    "invoice.overdue",
    "lead.created",
    "attendance.late",
)

SUPPORTED_ACTIONS = (
    "notify_slack",
    "notify_discord",
    "notify_telegram",
    "send_email",
    "create_activity",
    "webhook_post",
)


def _match_single(cond: dict[str, Any], payload: dict[str, Any]) -> bool:
    field = cond.get("field")
    if not field:
        return True
    op = cond.get("op", "eq")
    expected = cond.get("value")
    actual = payload.get(field)

    if op == "eq":
        return str(actual) == str(expected)
    if op == "neq":
        return str(actual) != str(expected)
    if op == "in" and isinstance(expected, list):
        return actual in expected or str(actual) in [str(x) for x in expected]
    if op == "contains":
        return str(expected or "").lower() in str(actual or "").lower()
    if op == "gte":
        try:
            return float(actual) >= float(expected)
        except (TypeError, ValueError):
            return False
    if op == "lte":
        try:
            return float(actual) <= float(expected)
        except (TypeError, ValueError):
            return False
    return False


def matches_condition(condition: dict[str, Any] | None, payload: dict[str, Any]) -> bool:
    if not condition:
        return True
    if "all" in condition and isinstance(condition["all"], list):
        return all(_match_single(c, payload) for c in condition["all"])
    if "any" in condition and isinstance(condition["any"], list):
        return any(_match_single(c, payload) for c in condition["any"])
    return _match_single(condition, payload)


def _render_template(tpl: str, payload: dict[str, Any]) -> str:
    msg = tpl or "StoryZenic ERP workflow trigger fired."
    for k, v in payload.items():
        msg = msg.replace(f"{{{{{k}}}}}", str(v))
    return msg


def _execute_rule_action(rule: dict[str, Any], payload: dict[str, Any], run_id: int, allow_live_http: bool = False) -> str:
    action = rule["action_type"]
    cfg = rule.get("action_config_json") or {}
    text = _render_template(cfg.get("message") or f"[{rule['name']}] Event {rule['trigger_event']}", payload)
    idem = f"auto:{rule['id']}:{run_id}"

    if action == "notify_slack":
        NotificationAdapter.send_slack(cfg.get("channel", ""), text, idempotency_key=idem)
    elif action == "notify_discord":
        NotificationAdapter.send_discord(cfg.get("channel", ""), text, idempotency_key=idem)
    elif action == "notify_telegram":
        NotificationAdapter.send_telegram(cfg.get("chat_id", ""), text, idempotency_key=idem)
    elif action == "send_email":
        to_email = (cfg.get("to_email") or "").strip()
        if not to_email:
            raise ValueError("send_email action requires action_config.to_email")
        NotificationAdapter.send_email(to_email, cfg.get("subject") or rule["name"], text, idempotency_key=idem)
    elif action == "create_activity":
        entity_type = cfg.get("entity_type") or payload.get("entity_type") or "lead"
        raw_entity_id = cfg.get("entity_id") or payload.get("entity_id") or payload.get("lead_id") or payload.get("deliverable_id") or payload.get("invoice_id")
        if not raw_entity_id:
            raise ValueError("create_activity requires an entity_id in the rule config or event payload")
        entity_id = int(raw_entity_id)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO scheduled_activities (entity_type, entity_id, activity_type, summary, note, assigned_to)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    entity_type,
                    entity_id,
                    cfg.get("activity_type", "follow_up"),
                    cfg.get("summary") or text[:140],
                    f"Auto-created by rule '{rule['name']}'",
                    cfg.get("assigned_to") or payload.get("owner_id") or None,
                ),
            )
    elif action == "webhook_post":
        url = (cfg.get("url") or "").strip()
        if cfg.get("force_fail"):
            raise RuntimeError("Simulated webhook failure (force_fail)")
        if cfg.get("live_http"):
            if not is_safe_outbound_url(url):
                raise ValueError("Blocked unsafe or non-public outbound webhook URL")
            if not allow_live_http:
                return "queued"
            status_code, _ = safe_http_request(
                url,
                method="POST",
                data=json.dumps({"rule": rule["name"], "event": rule["trigger_event"], "payload": payload}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout=5,
            )
            if status_code >= 400:
                raise RuntimeError(f"Webhook returned HTTP {status_code}")
        else:
            if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
                raise ValueError("webhook_post requires an http(s) URL")
            record_integration_event("automation_webhook", rule["trigger_event"], {"url": url, "payload": payload}, idempotency_key=idem, status="queued")
            return "recorded"

    return "succeeded"


def execute_automation_run(run_id: int, allow_live_http: bool = False) -> dict[str, Any]:
    run = query_one("SELECT * FROM automation_runs WHERE id = %s", (run_id,))
    if not run:
        return {"ok": False, "error": "Run not found"}
    rule = query_one("SELECT * FROM automation_rules WHERE id = %s", (run["rule_id"],))
    if not rule:
        return {"ok": False, "error": "Rule missing"}

    now = utc_now()
    try:
        outcome = _execute_rule_action(rule, run["payload_json"] or {}, run_id, allow_live_http=allow_live_http)
        if outcome == "queued":
            return {"ok": True, "status": "queued", "run_id": run_id}
        note = RECORDED_ONLY_NOTE if outcome == "recorded" else ""
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE automation_runs SET status = 'succeeded', executed_at = %s, last_error = %s WHERE id = %s",
                (now, note, run_id),
            )
        return {"ok": True, "status": "succeeded", "run_id": run_id}
    except Exception as exc:
        retries = int(run["retry_count"] or 0) + 1
        new_status = "dead_letter" if retries >= 3 else "retrying"
        next_retry = None if new_status == "dead_letter" else (now + timedelta(minutes=5 * retries))
        if new_status == "dead_letter":
            push_notification(
                title=f"Workflow Failed: {rule['name']}",
                body=str(exc)[:200],
                link="/admin#automations",
                severity="danger",
                role_code="owner",
            )
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE automation_runs
                SET status = %s, retry_count = %s, last_error = %s, next_retry_at = %s
                WHERE id = %s
                """,
                (new_status, retries, str(exc)[:400], next_retry, run_id),
            )
        return {"ok": False, "status": new_status, "error": str(exc)}


RECORDED_ONLY_NOTE = "Webhook event recorded only (not delivered): set action_config.live_http=true to send it"
INLINE_RUN_LEASE_MINUTES = 5
RUN_CLAIM_LEASE_MINUTES = 10


def trigger_automations(
    trigger_event: str,
    payload: dict[str, Any],
    idempotency_key_base: str | None = None,
    execute_inline: bool = True,
) -> list[int]:
    if trigger_event not in SUPPORTED_TRIGGERS:
        return []
    rules = query_all(
        "SELECT * FROM automation_rules WHERE trigger_event = %s AND is_enabled = TRUE ORDER BY id",
        (trigger_event,),
    )
    run_ids: list[int] = []
    for rule in rules:
        if not matches_condition(rule.get("condition_json"), payload):
            continue
        idem = f"{idempotency_key_base}:rule:{rule['id']}" if idempotency_key_base else None
        if idem and query_one(
            "SELECT 1 AS seen FROM automation_runs WHERE idempotency_key = %s UNION ALL SELECT 1 FROM automation_run_tombstones WHERE idempotency_key = %s LIMIT 1",
            (idem, idem),
        ):
            continue
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO automation_runs (rule_id, trigger_event, idempotency_key, payload_json, status, next_retry_at)
                VALUES (%s, %s, %s, %s, 'queued', %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                (
                    rule["id"],
                    trigger_event,
                    idem,
                    Jsonb(payload),
                    (utc_now() + timedelta(minutes=INLINE_RUN_LEASE_MINUTES)) if execute_inline else None,
                ),
            )
            inserted = cur.fetchone()
        if inserted:
            run_ids.append(inserted["id"])
            if execute_inline:
                execute_automation_run(inserted["id"])
    return run_ids


def process_pending_automation_runs() -> dict[str, int]:
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE automation_runs
            SET next_retry_at = %s
            WHERE id IN (
                SELECT id FROM automation_runs
                WHERE status IN ('queued', 'retrying')
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY id ASC
                LIMIT 50
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id
            """,
            (now + timedelta(minutes=RUN_CLAIM_LEASE_MINUTES), now),
        )
        rows = sorted(cur.fetchall(), key=lambda r: r["id"])
    succeeded = 0
    dead_lettered = 0
    for r in rows:
        res = execute_automation_run(r["id"], allow_live_http=True)
        if res.get("status") == "succeeded":
            succeeded += 1
        elif res.get("status") == "dead_letter":
            dead_lettered += 1
    return {"processed": len(rows), "succeeded": succeeded, "dead_letter": dead_lettered}
