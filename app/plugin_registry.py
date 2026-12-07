"""Allowlisted Custom Micro-Plugin Registry (no arbitrary eval/exec or shell execution)."""
from __future__ import annotations

from typing import Any, Callable

from psycopg.types.json import Jsonb

from app.adapters import record_integration_event
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one


def _handler_sla_digest(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    rows = query_all(
        "SELECT id, title, stage, sla_status FROM deliverables WHERE sla_status IN ('at_risk', 'overdue') AND stage <> 'final_delivery' ORDER BY id DESC LIMIT 500"
    )
    record_integration_event("plugin:sla_digest_webhook", "digest", {"at_risk_count": len(rows)}, status="sent")
    return {"at_risk_count": len(rows), "deliverables": [{"id": r["id"], "title": r["title"], "sla_status": r["sla_status"]} for r in rows[:20]]}


def _handler_lead_tagger(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    threshold = float(config.get("vip_budget_threshold", 3000))
    rows = query_all("SELECT id, lead_name, estimated_budget FROM leads WHERE stage NOT IN ('won', 'lost') ORDER BY id DESC LIMIT 5000")
    vip_ids = [r["id"] for r in rows if float(r["estimated_budget"] or 0) >= threshold]
    return {"checked": len(rows), "vip_lead_ids": vip_ids, "threshold": threshold}


def _handler_retainer_summary(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    rows = query_all(
        """
        SELECT c.contract_code, cl.company_name, cv.retainer_credits_remaining
        FROM contracts c
        JOIN clients cl ON cl.id = c.client_id
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        WHERE c.status = 'active'
        ORDER BY c.id DESC
        LIMIT 500
        """
    )
    return {"active_contracts": len(rows), "summary": [dict(r) for r in rows]}


ALLOWLISTED_HANDLERS: dict[str, dict[str, Any]] = {
    "sla_digest_webhook": {
        "label": "SLA Risk Digest Summary",
        "required_permissions": ["read:production"],
        "fn": _handler_sla_digest,
    },
    "lead_enrichment_tagger": {
        "label": "High-Value Lead Tagger",
        "required_permissions": ["read:leads"],
        "fn": _handler_lead_tagger,
    },
    "sync_retainer_summary": {
        "label": "Active Retainer Credits Snapshot",
        "required_permissions": ["read:clients"],
        "fn": _handler_retainer_summary,
    },
}


MAX_PLUGIN_INPUT_BYTES = 16 * 1024


def _bounded_plugin_input(payload: Any) -> dict[str, Any]:
    """Keep stored plugin input small: oversized or non-object payloads are replaced by a marker."""
    import json

    if not isinstance(payload, dict):
        return {}
    try:
        if len(json.dumps(payload, default=str)) > MAX_PLUGIN_INPUT_BYTES:
            return {"_truncated": True, "keys": sorted(str(k) for k in payload)[:50]}
    except (TypeError, ValueError):
        return {"_unserialisable": True}
    return payload


def execute_plugin(plugin_id: int, actor_id: int | None, input_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    input_payload = _bounded_plugin_input(input_payload)
    plugin = query_one("SELECT * FROM custom_plugins WHERE id = %s", (plugin_id,))
    if not plugin:
        raise ValueError("Plugin not found")
    if not plugin["is_enabled"]:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO plugin_executions (plugin_id, triggered_by, status, input_json, output_json) VALUES (%s, %s, 'blocked', %s, %s)",
                (plugin_id, actor_id, Jsonb(input_payload or {}), Jsonb({"error": "Plugin is disabled"})),
            )
        return {"ok": False, "status": "blocked", "error": "Plugin is disabled"}

    spec = ALLOWLISTED_HANDLERS.get(plugin["handler_name"])
    if not spec:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO plugin_executions (plugin_id, triggered_by, status, input_json, output_json) VALUES (%s, %s, 'blocked', %s, %s)",
                (plugin_id, actor_id, Jsonb(input_payload or {}), Jsonb({"error": "Handler not on security allowlist"})),
            )
        return {"ok": False, "status": "blocked", "error": "Handler not on security allowlist"}

    _PERM_TO_MODULE = {
        "read:production": ("production", "view"),
        "read:leads": ("crm", "view"),
        "read:clients": ("clients", "view"),
    }
    if actor_id is not None:
        from app.rbac import has_permission
        actor = query_one(
            """
            SELECT u.*, r.code AS role_code, r.is_superadmin, r.requires_mfa AS role_requires_mfa,
                   r.archived_at AS role_archived_at
            FROM users u
            LEFT JOIN roles r ON r.id = u.role_id
            WHERE u.id = %s AND u.status = 'active'
            """,
            (actor_id,),
        )
        for perm in spec.get("required_permissions") or []:
            mod, act = _PERM_TO_MODULE.get(perm, ("admin", "approve"))
            if not has_permission(actor, mod, act):
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "INSERT INTO plugin_executions (plugin_id, triggered_by, status, input_json, output_json) VALUES (%s, %s, 'blocked', %s, %s)",
                        (plugin_id, actor_id, Jsonb(input_payload or {}), Jsonb({"error": f"Missing required permission: {perm}"})),
                    )
                return {"ok": False, "status": "blocked", "error": f"Forbidden: missing required permission {perm}"}

    fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] = spec["fn"]
    try:
        output = fn(plugin.get("config_json") or {}, input_payload or {})
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO plugin_executions (plugin_id, triggered_by, status, input_json, output_json) VALUES (%s, %s, 'ok', %s, %s)",
                (plugin_id, actor_id, Jsonb(input_payload or {}), Jsonb(output)),
            )
        log_audit("plugin_executed", "custom_plugin", plugin_id, new_data={"handler": plugin["handler_name"], "status": "ok"}, actor_id=actor_id)
        return {"ok": True, "status": "ok", "output": output}
    except Exception as exc:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO plugin_executions (plugin_id, triggered_by, status, input_json, output_json) VALUES (%s, %s, 'error', %s, %s)",
                (plugin_id, actor_id, Jsonb(input_payload or {}), Jsonb({"error": str(exc)})),
            )
        return {"ok": False, "status": "error", "error": str(exc)}
