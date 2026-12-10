"""Automation & Workflow Rules Engine v1 + v2 (Backwards-Compatible v1 + Multi-Step v2, Time Triggers & Guards)."""
from __future__ import annotations

from datetime import timedelta
import html
import json
import logging
import re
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
from app.permissions import decide
from app.settings_engine import get_setting
from app.utils import today_dhaka, utc_now

logger = logging.getLogger("storyzenic.automations")

SUPPORTED_TRIGGERS_V1 = (
    "deliverable.stage_changed",
    "invoice.overdue",
    "lead.created",
    "attendance.late",
)

SUPPORTED_TRIGGERS = (
    "deliverable.stage_changed",
    "deliverable.status_changed",
    "deliverable.created",
    "deliverable.sla_at_risk",
    "deliverable.overdue",
    "deliverable.stale_in_stage",
    "deliverable.revision_overage",
    "invoice.overdue",
    "invoice.paid",
    "payment.received",
    "lead.created",
    "lead.stage_changed",
    "lead.stale",
    "lead.score_changed",
    "deal.won",
    "deal.lost",
    "proposal.signed",
    "meeting.booked",
    "meeting.canceled",
    "meeting.no_show",
    "meeting.ended",
    "task.stale",
    "client.feedback_overdue",
    "timer.forgotten",
    "points.tier_reached",
    "month.attendance_closed",
    "attendance.late",
    "attendance.red_flag_opened",
    "overtime.pending",
    "payroll.draft_ready",
    "outreach.reply_received",
    "webhook.received",
    "clickup.task_updated",
    "schedule.daily",
)

SUPPORTED_ACTIONS_V1 = (
    "notify_slack",
    "notify_discord",
    "notify_telegram",
    "send_email",
    "create_activity",
    "webhook_post",
)

SUPPORTED_ACTIONS_V2 = (
    "notify_user",
    "create_internal_task",
    "assign_deliverable",
    "set_deliverable_priority",
    "apply_checklist_template",
    "post_chatter_note",
    "update_lead_stage",
    "enroll_in_sequence",
    "queue_ai_job",
    "clickup_push",
    "wait",
    "project.create_from_template",
    "task.suggest_assignee",
    "task.assign",
    "meeting.create_prep_task",
    "email.draft",
    "invoice.draft_line",
    "payroll.prepare_run",
    "report.weekly_ceo",
)

SUPPORTED_ACTIONS = SUPPORTED_ACTIONS_V1 + SUPPORTED_ACTIONS_V2

FORBIDDEN_AUTOMATION_ACTIONS = frozenset({
    "post_journal",
    "change_payroll",
    "approve_payroll",
    "verify_payroll",
    "approve_approval",
    "approve_invoice",
    "pay_invoice",
    "void_invoice",
    "void_journal",
    "edit_pay_profile",
    "edit_bank_details",
    "send_money",
    "unblock_red_flag",
    "change_role",
    "change_setting",
    "send_outreach_unapproved",
})

# Security deny-list substrings banned from any automation payload allow-list
PAYLOAD_DENY_PATTERNS = ("_bdt", "salary", "encrypted", "nid", "red_flag_reason", "bank_account", "wallet_")

_DELIV_COMMON = frozenset({
    "entity_type", "entity_id", "deliverable_id", "title", "stage", "from_stage", "to_stage", "owner_id",
    "deliverable.id", "deliverable.title", "deliverable.priority", "deliverable.stage", "deliverable.revision_count",
    "deliverable.sla_status", "deliverable.type", "project.id", "project.title", "project.pm_id",
    "client.id", "client.company_name", "contract.billing_type",
})

TRIGGER_FIELD_ALLOWLIST: dict[str, frozenset[str]] = {
    "deliverable.stage_changed": _DELIV_COMMON,
    "deliverable.status_changed": _DELIV_COMMON | frozenset({"status", "from_status", "to_status"}),
    "deliverable.created": _DELIV_COMMON,
    "deliverable.sla_at_risk": _DELIV_COMMON | frozenset({"hours_left"}),
    "deliverable.overdue": _DELIV_COMMON | frozenset({"hours_overdue"}),
    "deliverable.stale_in_stage": _DELIV_COMMON | frozenset({"seconds_in_stage"}),
    "deliverable.revision_overage": _DELIV_COMMON | frozenset({"revision_count", "included"}),
    "invoice.overdue": frozenset({"entity_type", "entity_id", "invoice_id", "invoice_number", "currency", "days_overdue", "client.id", "client.company_name"}),
    "invoice.paid": frozenset({"entity_type", "entity_id", "invoice_id", "invoice_number", "amount", "currency", "client.id"}),
    "payment.received": frozenset({"entity_type", "entity_id", "payment_id", "invoice_id", "invoice_number", "client_id", "currency", "invoice_status", "milestone_type"}),
    "lead.created": frozenset({"entity_type", "entity_id", "lead_id", "lead_name", "source", "stage", "estimated_budget", "currency", "owner_id", "lead.id", "lead.stage", "lead.estimated_budget", "lead.source"}),
    "lead.stage_changed": frozenset({"entity_type", "entity_id", "lead_id", "from", "to", "stage", "weighted_value", "owner_id", "lead.id", "lead.stage", "lead.weighted_value"}),
    "lead.stale": frozenset({"entity_type", "entity_id", "lead_id", "stage", "days_in_stage", "owner_id", "lead.id", "lead.stage"}),
    "lead.score_changed": frozenset({"entity_type", "entity_id", "lead_id", "old", "new", "lead.id", "lead.score"}),
    "deal.won": frozenset({"entity_type", "entity_id", "lead_id", "lead_name", "organization_id", "proposal_id", "stage", "owner_id", "trigger_mode", "lead.id", "lead.stage", "lead.organization_id"}),
    "deal.lost": frozenset({"entity_type", "entity_id", "lead_id", "lead_name", "organization_id", "stage", "owner_id", "outcome", "lead.id", "lead.stage"}),
    "proposal.signed": frozenset({"entity_type", "entity_id", "proposal_id", "lead_id", "esign_id", "billing_type", "currency", "lead.id", "proposal.id", "proposal.title"}),
    "meeting.booked": frozenset({"entity_type", "entity_id", "meeting_id", "lead_id", "person_id", "organization_id", "host_user_id", "event_type_name", "starts_at"}),
    "meeting.canceled": frozenset({"entity_type", "entity_id", "meeting_id", "lead_id", "person_id", "host_user_id", "rescheduled"}),
    "meeting.no_show": frozenset({"entity_type", "entity_id", "meeting_id", "lead_id", "person_id", "host_user_id", "no_show_count"}),
    "meeting.ended": frozenset({"entity_type", "entity_id", "meeting_id", "lead_id", "person_id", "host_user_id", "outcome_status"}),
    "task.stale": _DELIV_COMMON | frozenset({"status", "hours_stale", "nudge_target", "assigned_editor_id"}),
    "client.feedback_overdue": _DELIV_COMMON | frozenset({"status", "hours_waiting", "days_waiting", "stage_window"}),
    "timer.forgotten": frozenset({"entity_type", "entity_id", "time_entry_id", "employee_id", "deliverable_id", "hours_running", "slot"}),
    "points.tier_reached": frozenset({"entity_type", "entity_id", "employee_id", "month_key", "tier_number", "tier_label", "total_points"}),
    "month.attendance_closed": frozenset({"entity_type", "entity_id", "month_key", "closed_on"}),
    "attendance.late": frozenset({"entity_type", "entity_id", "employee_id", "employee.name", "employee.department", "late_minutes", "work_date"}),
    "attendance.red_flag_opened": frozenset({"entity_type", "entity_id", "employee.name", "employee.department", "work_date"}),
    "overtime.pending": frozenset({"entity_type", "entity_id", "employee.name", "employee.department", "minutes", "work_date"}),
    "payroll.draft_ready": frozenset({"entity_type", "entity_id", "month", "blocking_count", "warning_count"}),
    "outreach.reply_received": frozenset({"entity_type", "entity_id", "thread_id", "category", "lead.id", "lead.stage"}),
    "webhook.received": frozenset({"endpoint_slug", "body.event", "body.id", "body.status", "body.title", "body.ref", "body.priority"}),
    "clickup.task_updated": frozenset({"entity_type", "entity_id", "binding_id", "external_id", "stage", "title"}),
    "schedule.daily": frozenset({"date"}),
}

ACTION_REQUIRED_PERMS: dict[str, tuple[str, str]] = {
    "notify_slack": ("admin", "view"),
    "notify_discord": ("admin", "view"),
    "notify_telegram": ("admin", "view"),
    "send_email": ("admin", "view"),
    "create_activity": ("crm", "edit"),
    "webhook_post": ("admin", "edit"),
    "notify_user": ("inbox", "view"),
    "create_internal_task": ("production", "create"),
    "assign_deliverable": ("production", "edit"),
    "set_deliverable_priority": ("production", "edit"),
    "apply_checklist_template": ("production", "edit"),
    "post_chatter_note": ("production", "edit"),
    "update_lead_stage": ("crm", "edit"),
    "enroll_in_sequence": ("outreach", "edit"),
    "queue_ai_job": ("ai", "create"),
    "clickup_push": ("production", "edit"),
    "wait": ("admin", "view"),
    "project.create_from_template": ("production", "create"),
    "task.suggest_assignee": ("production", "edit"),
    "task.assign": ("production", "edit"),
    "meeting.create_prep_task": ("crm", "edit"),
    "email.draft": ("ai", "create"),
    "invoice.draft_line": ("accounting", "create"),
    "payroll.prepare_run": ("payroll", "create"),
    "report.weekly_ceo": ("bi", "view"),
}

_TPL_TAG_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")
_VALID_OPS = frozenset({"eq", "neq", "in", "nin", "contains", "gte", "lte", "gt", "lt", "exists", "changed_to", "changed_from"})

RECORDED_ONLY_NOTE = "Webhook event recorded only (not delivered): set action_config.live_http=true to send it"
INLINE_RUN_LEASE_MINUTES = 5
RUN_CLAIM_LEASE_MINUTES = 10


class PermissionRevokedError(PermissionError):
    """Raised when the rule owner lost the action permission since saving."""


def _get_path(obj: dict[str, Any] | None, path: str) -> Any:
    if not isinstance(obj, dict) or not path:
        return None
    if path in obj:
        return obj[path]
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _match_single(cond: dict[str, Any], payload: dict[str, Any], previous: dict[str, Any] | None = None) -> bool:
    field = cond.get("field")
    if not field:
        return True
    op = cond.get("op", "eq")
    expected = cond.get("value")
    actual = _get_path(payload, field)

    if op == "exists":
        want = True if expected is None else bool(expected)
        return (actual is not None and actual != "") is want
    if op == "changed_to":
        prev_val = _get_path(previous, field) if previous is not None else None
        return str(actual) == str(expected) and str(prev_val) != str(expected)
    if op == "changed_from":
        prev_val = _get_path(previous, field) if previous is not None else None
        return str(prev_val) == str(expected) and str(actual) != str(expected)
    if op == "eq":
        return str(actual) == str(expected)
    if op == "neq":
        return str(actual) != str(expected)
    if op == "in" and isinstance(expected, list):
        return actual in expected or str(actual) in [str(x) for x in expected]
    if op == "nin" and isinstance(expected, list):
        return actual not in expected and str(actual) not in [str(x) for x in expected]
    if op == "contains":
        return str(expected or "").lower() in str(actual or "").lower()
    if op in ("gte", "lte", "gt", "lt"):
        try:
            a, b = float(actual), float(expected)
        except (TypeError, ValueError):
            return False
        if op == "gte":
            return a >= b
        if op == "lte":
            return a <= b
        if op == "gt":
            return a > b
        return a < b
    return False


def matches_condition(
    condition: dict[str, Any] | None,
    payload: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    _depth: int = 0,
) -> bool:
    if not condition:
        return True
    if _depth > 4:
        return False
    if "all" in condition and isinstance(condition["all"], list):
        return all(matches_condition(c, payload, previous, _depth=_depth + 1) for c in condition["all"])
    if "any" in condition and isinstance(condition["any"], list):
        return any(matches_condition(c, payload, previous, _depth=_depth + 1) for c in condition["any"])
    return _match_single(condition, payload, previous)


def _walk_condition_paths(node: Any, depth: int = 1) -> tuple[int, list[str]]:
    if not node:
        return 0, []
    if not isinstance(node, dict):
        raise ValueError("Condition node must be an object")
    if depth > 3:
        raise ValueError("Condition tree depth cannot exceed 3")
    if "all" in node or "any" in node:
        children = node.get("all") if "all" in node else node.get("any")
        if not isinstance(children, list):
            raise ValueError("all/any must be a list")
        leaves = 0
        paths: list[str] = []
        for ch in children:
            c_leaves, c_paths = _walk_condition_paths(ch, depth + 1)
            leaves += c_leaves
            paths.extend(c_paths)
        return leaves, paths
    op = node.get("op", "eq")
    if op not in _VALID_OPS:
        raise ValueError(f"Unsupported condition operator '{op}'")
    fld = str(node.get("field") or "").strip()
    return (1, [fld] if fld else [])


def validate_v2_rule_document(rule_doc: dict[str, Any]) -> None:
    """Validate trigger, condition tree depth/leaves/paths, template placeholders, and action steps."""
    trig = (rule_doc.get("trigger_event") or "").strip()
    if trig not in SUPPORTED_TRIGGERS:
        raise ValueError(f"Unsupported trigger_event '{trig}'")
    allow_paths = TRIGGER_FIELD_ALLOWLIST.get(trig, frozenset())

    cond = rule_doc.get("condition_json") or rule_doc.get("condition") or {}
    if cond:
        leaves, paths = _walk_condition_paths(cond)
        if leaves > 20:
            raise ValueError("Condition tree cannot exceed 20 leaf comparisons")
        for p in paths:
            if p not in allow_paths and not (trig == "webhook.received" and p.startswith("body.")):
                raise ValueError(f"Field path '{p}' is not in the allow-list for '{trig}'")

    actions = rule_doc.get("actions_json") or rule_doc.get("actions") or []
    if not isinstance(actions, list) or not (1 <= len(actions) <= 6):
        raise ValueError("v2 rule requires 1 to 6 chained actions")
    for idx, step in enumerate(actions, start=1):
        if not isinstance(step, dict):
            raise ValueError(f"Action step {idx} must be an object")
        atype = (step.get("type") or "").strip()
        if atype in FORBIDDEN_AUTOMATION_ACTIONS or atype not in SUPPORTED_ACTIONS:
            raise ValueError(f"Action '{atype}' at step {idx} is unsupported or forbidden")
        on_err = step.get("on_error", "stop")
        if on_err not in ("stop", "continue"):
            raise ValueError("on_error must be 'stop' or 'continue'")
        cfg = step.get("config") or {}
        if not isinstance(cfg, dict):
            raise ValueError(f"Action config at step {idx} must be an object")
        for v in cfg.values():
            if isinstance(v, str):
                for ph in _TPL_TAG_RE.findall(v):
                    if ph not in allow_paths and not (trig == "webhook.received" and ph.startswith("body.")):
                        raise ValueError(f"Template placeholder '{{{{{ph}}}}}' is not in allow-list for '{trig}'")


def _render_template(tpl: str, payload: dict[str, Any], escape_mode: str = "plain") -> str:
    base = tpl or "StoryZenic ERP workflow trigger fired."

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        val = _get_path(payload, key)
        raw = "" if val is None else str(val)
        if escape_mode == "html":
            return html.escape(raw, quote=True)
        if escape_mode == "slack":
            return raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return raw

    return _TPL_TAG_RE.sub(_sub, base)


def _check_rule_actor_permission(rule: dict[str, Any], action_type: str) -> int | None:
    actor_uid = rule.get("updated_by") or rule.get("created_by")
    if not actor_uid:
        return None
    req = ACTION_REQUIRED_PERMS.get(action_type)
    if not req:
        raise PermissionRevokedError("permission_revoked")
    u = query_one(
        """
        SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa, r.archived_at AS role_archived_at
        FROM users u LEFT JOIN roles r ON r.id = u.role_id
        WHERE u.id = %s
        """,
        (actor_uid,),
    )
    if not u or u.get("status") != "active":
        raise PermissionRevokedError("permission_revoked")
    if not decide(u, req[0], req[1]).allowed:
        raise PermissionRevokedError("permission_revoked")
    return int(actor_uid)


def _execute_single_action(
    rule: dict[str, Any],
    action: str,
    cfg: dict[str, Any],
    payload: dict[str, Any],
    run_id: int,
    idem: str,
    *,
    allow_live_http: bool = False,
    chain_depth: int = 0,
) -> tuple[str, dict[str, Any]]:
    if action in FORBIDDEN_AUTOMATION_ACTIONS or action not in SUPPORTED_ACTIONS:
        raise ValueError(f"Forbidden or unknown automation action: {action}")
    actor_uid = _check_rule_actor_permission(rule, action)

    if action == "notify_slack":
        text = _render_template(cfg.get("message") or f"[{rule['name']}] Event {rule['trigger_event']}", payload, escape_mode="slack")
        NotificationAdapter.send_slack(cfg.get("channel", ""), text, idempotency_key=idem)
        return "succeeded", {"channel": cfg.get("channel", "")}

    if action == "notify_discord":
        text = _render_template(cfg.get("message") or f"[{rule['name']}] Event {rule['trigger_event']}", payload)
        NotificationAdapter.send_discord(cfg.get("channel", ""), text, idempotency_key=idem)
        return "succeeded", {}

    if action == "notify_telegram":
        text = _render_template(cfg.get("message") or f"[{rule['name']}] Event {rule['trigger_event']}", payload)
        NotificationAdapter.send_telegram(cfg.get("chat_id", ""), text, idempotency_key=idem)
        return "succeeded", {}

    if action == "send_email":
        to_email = (cfg.get("to_email") or "").strip()
        if not to_email:
            raise ValueError("send_email action requires action_config.to_email")
        subj = _render_template(cfg.get("subject") or rule["name"], payload, escape_mode="plain")
        body = _render_template(cfg.get("message") or rule["name"], payload, escape_mode="html")
        NotificationAdapter.send_email(to_email, subj, body, idempotency_key=idem)
        return "succeeded", {"to": to_email}

    if action == "create_activity":
        entity_type = cfg.get("entity_type") or payload.get("entity_type") or "lead"
        raw_entity_id = cfg.get("entity_id") or payload.get("entity_id") or payload.get("lead_id") or payload.get("deliverable_id") or payload.get("invoice_id")
        if not raw_entity_id:
            raise ValueError("create_activity requires an entity_id in the rule config or event payload")
        entity_id = int(raw_entity_id)
        text = _render_template(cfg.get("message") or f"[{rule['name']}] Event {rule['trigger_event']}", payload)
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO scheduled_activities (entity_type, entity_id, activity_type, summary, note, assigned_to)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (entity_type, entity_id, cfg.get("activity_type", "follow_up"), (cfg.get("summary") or text)[:140], f"Auto-created by rule '{rule['name']}'", cfg.get("assigned_to") or payload.get("owner_id") or None),
            )
        return "succeeded", {"entity_id": entity_id}

    if action == "webhook_post":
        url = (cfg.get("url") or "").strip()
        if cfg.get("force_fail"):
            raise RuntimeError("Simulated webhook failure (force_fail)")
        if cfg.get("live_http"):
            if not is_safe_outbound_url(url):
                raise ValueError("Blocked unsafe or non-public outbound webhook URL")
            if not allow_live_http:
                return "queued", {}
            status_code, _ = safe_http_request(
                url,
                method="POST",
                data=json.dumps({"rule": rule["name"], "event": rule["trigger_event"], "payload": payload}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout=5,
            )
            if status_code >= 400:
                raise RuntimeError(f"Webhook returned HTTP {status_code}")
            return "succeeded", {"status_code": status_code}
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
            raise ValueError("webhook_post requires an http(s) URL")
        record_integration_event("automation_webhook", rule["trigger_event"], {"url": url, "payload": payload}, idempotency_key=idem, status="queued")
        return "recorded", {"url": url}

    if action == "notify_user":
        msg = _render_template(cfg.get("message") or rule["name"], payload)
        target_uid = cfg.get("user_id")
        role_code = cfg.get("role_code")
        if cfg.get("recipient") == "project.pm":
            target_uid = _get_path(payload, "project.pm_id") or payload.get("owner_id")
        push_notification(title=rule["name"][:120], body=msg[:400], link=cfg.get("link") or "/inbox", severity=cfg.get("severity") or "info", user_id=int(target_uid) if target_uid else None, role_code=role_code if not target_uid else None)
        return "succeeded", {"user_id": target_uid, "role_code": role_code}

    if action == "create_internal_task":
        from app.work_service import add_working_days, load_holiday_dates

        title = _render_template(cfg.get("title") or "Follow-up Task", payload)[:300]
        due_days = int(cfg.get("due_in_working_days") or 0)
        proj_id = _get_path(payload, "project.id")
        assignee_uid = _get_path(payload, "project.pm_id") if cfg.get("assignee") == "project.pm" else cfg.get("assignee_user_id")
        with db_cursor(commit=True) as cur:
            holidays = load_holiday_dates(cur)
            due_d = add_working_days(today_dhaka(), due_days, holidays)
            emp_id = None
            if assignee_uid:
                cur.execute("SELECT id FROM employees WHERE user_id = %s", (int(assignee_uid),))
                er = cur.fetchone()
                emp_id = er["id"] if er else None
            cur.execute(
                "INSERT INTO internal_tasks (project_id, title, assignee_employee_id, due_on, created_by) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (proj_id, title, emp_id, due_d, actor_uid),
            )
            tid = cur.fetchone()["id"]
        return "succeeded", {"internal_task_id": tid}

    if action == "set_deliverable_priority":
        did = int(cfg.get("deliverable_id") or _get_path(payload, "deliverable.id") or payload.get("deliverable_id") or 0)
        pri = max(1, min(4, int(cfg.get("priority") or 2)))
        if did <= 0:
            raise ValueError("deliverable_id required")
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE deliverables SET priority = %s, updated_at = NOW() WHERE id = %s", (pri, did))
        return "succeeded", {"deliverable_id": did, "priority": pri}

    if action == "assign_deliverable":
        did = int(cfg.get("deliverable_id") or _get_path(payload, "deliverable.id") or payload.get("deliverable_id") or 0)
        emp_id = int(cfg.get("employee_id") or 0)
        if did <= 0 or emp_id <= 0:
            raise ValueError("deliverable_id and employee_id required")
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT weekly_capacity_hours FROM employees WHERE id = %s AND status = 'active'", (emp_id,))
            er = cur.fetchone()
            if not er:
                raise ValueError("Target employee inactive or missing")
            cur.execute("UPDATE deliverables SET assigned_editor_id = %s, updated_at = NOW() WHERE id = %s", (emp_id, did))
        return "succeeded", {"deliverable_id": did, "employee_id": emp_id}

    if action == "apply_checklist_template":
        from app.work_service import ensure_deliverable_checklist_for_round

        did = int(cfg.get("deliverable_id") or _get_path(payload, "deliverable.id") or payload.get("deliverable_id") or 0)
        tid = int(cfg.get("template_id") or 0)
        if did <= 0 or tid <= 0:
            raise ValueError("deliverable_id and template_id required")
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT revision_count FROM deliverables WHERE id = %s", (did,))
            dr = cur.fetchone()
            if dr:
                ensure_deliverable_checklist_for_round(cur, did, int(dr.get("revision_count") or 0), tid)
        return "succeeded", {"deliverable_id": did, "template_id": tid}

    if action == "post_chatter_note":
        etype = cfg.get("entity_type") or payload.get("entity_type") or "deliverable"
        eid = int(cfg.get("entity_id") or payload.get("entity_id") or payload.get("deliverable_id") or payload.get("lead_id") or 0)
        msg = _render_template(cfg.get("message") or rule["name"], payload)[:2000]
        if eid <= 0:
            raise ValueError("entity_id required for post_chatter_note")
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO chatter_messages (entity_type, entity_id, author_id, body, is_internal) VALUES (%s, %s, %s, %s, TRUE)",
                (etype, eid, actor_uid, msg),
            )
        return "succeeded", {"entity_id": eid}

    if action == "update_lead_stage":
        from app.crm_service import move_lead

        lead_id = int(cfg.get("lead_id") or _get_path(payload, "lead.id") or payload.get("lead_id") or 0)
        to_stage = (cfg.get("to_stage") or "").strip()
        if not to_stage:
            raise ValueError("to_stage required")
        if lead_id <= 0 and payload.get("thread_id"):
            tid = int(payload["thread_id"])
            with db_cursor(commit=True) as cur:
                cur.execute("SELECT id, lead_id, person_id FROM email_threads WHERE id = %s FOR UPDATE", (tid,))
                th = cur.fetchone()
                if th and not th.get("lead_id"):
                    cur.execute("SELECT from_email FROM email_messages WHERE thread_id = %s AND direction = 'inbound' ORDER BY id DESC LIMIT 1", (tid,))
                    msg = cur.fetchone()
                    sender = (msg or {}).get("from_email") or ""
                    cur.execute(
                        "INSERT INTO leads (lead_name, contact_email, source, stage, primary_person_id, next_action) VALUES (%s, %s, 'Outreach Reply', %s, %s, %s) RETURNING id",
                        (sender.split("@")[0] or "Interested Prospect", sender, to_stage, th.get("person_id"), cfg.get("next_action") or "Send booking link"),
                    )
                    lead_id = int(cur.fetchone()["id"])
                    cur.execute("UPDATE email_threads SET lead_id = %s WHERE id = %s", (lead_id, tid))
                    payload["lead_id"] = lead_id
                    return "succeeded", {"lead_id": lead_id, "to_stage": to_stage, "created": True}
        if lead_id <= 0:
            raise ValueError("lead_id and to_stage required")
        cur_lead = query_one("SELECT stage, next_action FROM leads WHERE id = %s", (lead_id,))
        only_from = cfg.get("only_from_stages")
        if cur_lead and isinstance(only_from, (list, tuple)) and cur_lead["stage"] not in only_from:
            return "skipped", {"lead_id": lead_id, "reason": f"stage_is_{cur_lead['stage']}"}
        eff_next = (cur_lead or {}).get("next_action") or cfg.get("next_action")
        move_lead(
            lead_id,
            to_stage,
            actor_uid or 1,
            next_action=eff_next,
            next_action_due=cfg.get("next_action_due"),
            field_updates=cfg.get("fields") if isinstance(cfg.get("fields"), dict) else None,
        )
        return "succeeded", {"lead_id": lead_id, "to_stage": to_stage}

    if action == "enroll_in_sequence":
        seq_id = int(cfg.get("sequence_id") or 0)
        lead_id = int(cfg.get("lead_id") or _get_path(payload, "lead.id") or payload.get("lead_id") or 0)
        if seq_id <= 0 or lead_id <= 0:
            raise ValueError("sequence_id and lead_id required")
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO email_sequence_enrollments (sequence_id, lead_id, status, next_run_at)
                VALUES (%s, %s, 'active', NOW() + INTERVAL '1 hour')
                ON CONFLICT (sequence_id, lead_id) DO NOTHING
                """,
                (seq_id, lead_id),
            )
        return "succeeded", {"sequence_id": seq_id, "lead_id": lead_id}

    if action == "queue_ai_job":
        from app.ai_center import queue_ai_job

        jtype = str(cfg.get("job_type") or "outreach_draft").strip()
        ekind = str(cfg.get("entity_kind") or "lead").strip()
        eid = int(cfg.get("entity_id") or _get_path(payload, "lead.id") or payload.get("lead_id") or payload.get("entity_id") or 0)
        if eid <= 0:
            raise ValueError("entity_id required for queue_ai_job")
        job = queue_ai_job(actor_uid or 1, jtype, ekind, eid, provider=str(cfg.get("provider") or ""))
        return "succeeded", {"queued": True, "ai_job_id": job["id"]}

    if action == "clickup_push":
        did = int(cfg.get("deliverable_id") or _get_path(payload, "deliverable.id") or payload.get("deliverable_id") or 0)
        if did > 0:
            from app.clickup_sync import enqueue_clickup_push
            enqueue_clickup_push("deliverable", did)
        return "succeeded", {"deliverable_id": did}

    if action == "wait":
        return "wait", {"minutes": min(4320, max(1, int(cfg.get("minutes") or 5)))}

    if action == "project.create_from_template":
        from app.playbooks_v3 import action_project_create_from_template

        return "succeeded", action_project_create_from_template(cfg, payload, actor_uid=actor_uid)

    if action in ("task.suggest_assignee", "task.assign"):
        from app.playbooks_v3 import action_task_suggest_or_assign

        return "succeeded", action_task_suggest_or_assign(
            cfg,
            payload,
            force_assign=(action == "task.assign"),
            actor_uid=actor_uid,
        )

    if action == "meeting.create_prep_task":
        from app.playbooks_v3 import action_meeting_create_prep_task

        return "succeeded", action_meeting_create_prep_task(cfg, payload)

    if action == "email.draft":
        from app.playbooks_v3 import action_email_draft

        return "succeeded", action_email_draft(cfg, payload, actor_uid=actor_uid)

    if action == "invoice.draft_line":
        from app.playbooks_v3 import action_invoice_draft_line

        return "succeeded", action_invoice_draft_line(cfg, payload, actor_uid=actor_uid)

    if action == "payroll.prepare_run":
        from app.playbooks_v3 import action_payroll_prepare_run

        return "succeeded", action_payroll_prepare_run(cfg, payload)

    if action == "report.weekly_ceo":
        from app.playbooks_v3 import generate_weekly_ceo_report

        return "succeeded", generate_weekly_ceo_report(actor_id=actor_uid)

    return "succeeded", {}


def _execute_rule_action(rule: dict[str, Any], payload: dict[str, Any], run_id: int, allow_live_http: bool = False) -> str:
    status, _ = _execute_single_action(
        rule,
        rule["action_type"],
        rule.get("action_config_json") or {},
        payload,
        run_id,
        f"auto:{rule['id']}:{run_id}",
        allow_live_http=allow_live_http,
    )
    return status


def execute_automation_run(run_id: int, allow_live_http: bool = False) -> dict[str, Any]:
    run = query_one("SELECT * FROM automation_runs WHERE id = %s", (run_id,))
    if not run:
        return {"ok": False, "error": "Run not found"}
    if run["status"] == "skipped":
        return {"ok": True, "status": "skipped", "run_id": run_id}
    rule = query_one("SELECT * FROM automation_rules WHERE id = %s", (run["rule_id"],))
    if not rule:
        return {"ok": False, "error": "Rule missing"}

    now = utc_now()
    if int(rule.get("engine_version") or 1) == 2:
        actions = rule.get("actions_json") or []
        with db_cursor(commit=True) as cur:
            for idx, st in enumerate(actions, start=1):
                cur.execute(
                    """
                    INSERT INTO automation_run_steps (run_id, step_no, action_type, status, idempotency_key)
                    VALUES (%s, %s, %s, 'pending', %s)
                    ON CONFLICT (run_id, step_no) DO NOTHING
                    """,
                    (run_id, idx, st.get("type") or "", f"{run_id}:{idx}"),
                )
            cur.execute("SELECT * FROM automation_run_steps WHERE run_id = %s ORDER BY step_no", (run_id,))
            step_rows = cur.fetchall()

        start_step = int(run.get("current_step") or 0)
        for srow in step_rows:
            sno = int(srow["step_no"])
            if sno <= start_step or srow["status"] in ("succeeded", "skipped"):
                continue
            step_def = actions[sno - 1]
            on_error = step_def.get("on_error", "stop")
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE automation_run_steps SET attempt = attempt + 1, started_at = NOW() WHERE id = %s", (srow["id"],))
            try:
                outcome, out_data = _execute_single_action(
                    rule,
                    srow["action_type"],
                    step_def.get("config") or {},
                    run["payload_json"] or {},
                    run_id,
                    srow["idempotency_key"],
                    allow_live_http=allow_live_http,
                    chain_depth=int(run.get("chain_depth") or 0),
                )
                if outcome == "wait":
                    wait_mins = int(out_data.get("minutes") or 5)
                    with db_cursor(commit=True) as cur:
                        cur.execute("UPDATE automation_run_steps SET status = 'succeeded', output_json = %s, finished_at = NOW() WHERE id = %s", (Jsonb(out_data), srow["id"]))
                        cur.execute("UPDATE automation_runs SET current_step = %s, status = 'retrying', next_retry_at = %s WHERE id = %s", (sno, now + timedelta(minutes=wait_mins), run_id))
                    return {"ok": True, "status": "retrying", "waiting_minutes": wait_mins, "run_id": run_id}
                with db_cursor(commit=True) as cur:
                    cur.execute("UPDATE automation_run_steps SET status = 'succeeded', output_json = %s, finished_at = NOW() WHERE id = %s", (Jsonb(out_data), srow["id"]))
                    cur.execute("UPDATE automation_runs SET current_step = %s WHERE id = %s", (sno, run_id))
            except Exception as exc:
                err_msg = str(exc)[:400]
                if on_error == "continue" and not isinstance(exc, PermissionRevokedError):
                    with db_cursor(commit=True) as cur:
                        cur.execute("UPDATE automation_run_steps SET status = 'skipped', last_error = %s, finished_at = NOW() WHERE id = %s", (err_msg, srow["id"]))
                        cur.execute("UPDATE automation_runs SET current_step = %s WHERE id = %s", (sno, run_id))
                    continue
                retries = int(run["retry_count"] or 0) + 1
                max_ret = int(get_setting("automations", "max_retries", 3))
                new_status = "dead_letter" if (retries >= max_ret or isinstance(exc, PermissionRevokedError)) else "retrying"
                step_st = "dead_letter" if new_status == "dead_letter" else "failed"
                next_retry = None if new_status == "dead_letter" else (now + timedelta(minutes=5 * retries))
                with db_cursor(commit=True) as cur:
                    cur.execute("UPDATE automation_run_steps SET status = %s, last_error = %s, finished_at = NOW() WHERE id = %s", (step_st, err_msg, srow["id"]))
                    cur.execute(
                        "UPDATE automation_runs SET status = %s, retry_count = %s, last_error = %s, next_retry_at = %s WHERE id = %s",
                        (new_status, retries, err_msg, next_retry, run_id),
                    )
                return {"ok": False, "status": new_status, "error": err_msg, "run_id": run_id}

        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE automation_runs SET status = 'succeeded', executed_at = %s, last_error = '' WHERE id = %s", (now, run_id))
        return {"ok": True, "status": "succeeded", "run_id": run_id}

    # Legacy v1 rule execution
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
        new_status = "dead_letter" if (retries >= 3 or isinstance(exc, PermissionRevokedError)) else "retrying"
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


def trigger_automations(
    trigger_event: str,
    payload: dict[str, Any],
    idempotency_key_base: str | None = None,
    execute_inline: bool = True,
    *,
    previous: dict[str, Any] | None = None,
    chain_depth: int = 0,
    cur: Any = None,
) -> list[int]:
    if trigger_event not in SUPPORTED_TRIGGERS:
        return []
    max_depth = min(3, max(0, int(get_setting("automations", "max_chain_depth", 3))))
    if chain_depth > max_depth:
        return []
    v2_enabled = bool(get_setting("automations", "v2_enabled", True))
    from app.crm_service import is_crm_v3

    if is_crm_v3():
        from app.playbooks_v3 import ensure_playbook_rules

        ensure_playbook_rules()
    playbooks_cfg = get_setting("automations", "playbooks_enabled", None) or {}
    rules = query_all(
        "SELECT * FROM automation_rules WHERE trigger_event = %s AND is_enabled = TRUE ORDER BY id",
        (trigger_event,),
    )
    run_ids: list[int] = []
    for rule in rules:
        if int(rule.get("engine_version") or 1) == 2 and not v2_enabled:
            continue
        pb_chain = (rule.get("trigger_config_json") or {}).get("playbook_chain")
        if pb_chain and not (isinstance(playbooks_cfg, dict) and playbooks_cfg.get(pb_chain) is True):
            continue
        if not matches_condition(rule.get("condition_json"), payload, previous=previous):
            continue
        idem = f"{idempotency_key_base}:rule:{rule['id']}" if idempotency_key_base else None
        if idem and query_one(
            "SELECT 1 AS seen FROM automation_runs WHERE idempotency_key = %s UNION ALL SELECT 1 FROM automation_run_tombstones WHERE idempotency_key = %s LIMIT 1",
            (idem, idem),
        ):
            continue

        cap = int(rule.get("max_runs_per_hour") or 120)
        recent_cnt_row = query_one(
            "SELECT COUNT(*) AS c FROM automation_runs WHERE rule_id = %s AND created_at > NOW() - INTERVAL '1 hour' AND status <> 'skipped'",
            (rule["id"],),
        )
        if recent_cnt_row and int(recent_cnt_row["c"] or 0) >= cap:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    INSERT INTO automation_runs (rule_id, trigger_event, idempotency_key, payload_json, status, last_error, chain_depth)
                    VALUES (%s, %s, %s, %s, 'skipped', 'rate_limited', %s)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING id
                    """,
                    (rule["id"], trigger_event, idem, Jsonb(payload), chain_depth),
                )
            continue

        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO automation_runs (rule_id, trigger_event, idempotency_key, payload_json, status, next_retry_at, chain_depth)
                VALUES (%s, %s, %s, %s, 'queued', %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                (
                    rule["id"],
                    trigger_event,
                    idem,
                    Jsonb(payload),
                    (utc_now() + timedelta(minutes=INLINE_RUN_LEASE_MINUTES)) if execute_inline else None,
                    chain_depth,
                ),
            )
            inserted = cur.fetchone()
            if inserted:
                cur.execute("UPDATE automation_rules SET last_fired_at = NOW() WHERE id = %s", (rule["id"],))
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


def run_automation_time_triggers() -> dict[str, int]:
    """Evaluate time-based automation triggers safely using idempotency windows."""
    fired = 0
    today_str = today_dhaka().isoformat()
    # 1. deliverable.overdue
    overdue_rows = query_all(
        """
        SELECT d.id, d.title, d.stage, d.priority, d.project_id, p.title AS project_title, p.pm_id, c.id AS client_id, c.company_name,
               EXTRACT(EPOCH FROM (NOW() - d.due_at)) / 3600.0 AS hours_overdue
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        WHERE d.stage <> 'final_delivery' AND d.due_at < NOW()
        LIMIT 200
        """
    )
    for d in overdue_rows:
        ids = trigger_automations(
            "deliverable.overdue",
            {
                "entity_type": "deliverable",
                "entity_id": d["id"],
                "deliverable_id": d["id"],
                "title": d["title"],
                "stage": d["stage"],
                "hours_overdue": round(float(d["hours_overdue"] or 0), 1),
                "deliverable": {"id": d["id"], "title": d["title"], "priority": int(d.get("priority") or 3), "stage": d["stage"]},
                "project": {"id": d["project_id"], "title": d["project_title"], "pm_id": d.get("pm_id")},
                "client": {"id": d["client_id"], "company_name": d["company_name"]},
            },
            idempotency_key_base=f"time:deliv_overdue:{d['id']}:{today_str}",
        )
        fired += len(ids)

    # 2. schedule.daily
    ids_daily = trigger_automations(
        "schedule.daily",
        {"date": today_str},
        idempotency_key_base=f"time:daily:{today_str}",
    )
    fired += len(ids_daily)
    return {"fired": fired}
