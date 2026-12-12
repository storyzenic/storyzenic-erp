"""ClickUp Two-Way Sync Engine (Section 4.3.6): HMAC-400, History Dedupe, Echo Suppression, Conflict Policies & Rate-Limited Outbox."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from typing import Any

from app.adapters import record_integration_event, safe_http_request
from app.automation_engine import trigger_automations
from app.crypto_vault import decrypt_sensitive_field
from app.db import db_cursor, query_one
from app.rate_limit import hit as rate_hit, is_limited
from app.settings_engine import get_setting
from app.webhook_receipts import BUSY, DUPLICATE, RETRY, webhook_receipt

logger = logging.getLogger("storyzenic.clickup")
CLICKUP_CLIENT_RPM = 60


def compute_sync_sha256(fields: dict[str, Any]) -> str:
    canonical = {
        "title": str(fields.get("title") or "").strip(),
        "stage": str(fields.get("stage") or "").strip(),
        "priority": int(fields.get("priority") or 3),
        "due_on": str(fields.get("due_on") or ""),
        "assignee_email": str(fields.get("assignee_email") or "").strip().lower(),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_remote_fields(binding: dict[str, Any], task_payload: dict[str, Any]) -> dict[str, Any]:
    status_map = binding.get("status_map_json") or {}
    field_map = binding.get("field_map_json") or {}
    raw_status = ""
    st = task_payload.get("status")
    if isinstance(st, dict):
        raw_status = str(st.get("status") or st.get("label") or "").strip().lower()
    elif isinstance(st, str):
        raw_status = st.strip().lower()
    mapped_stage = status_map.get(raw_status) or status_map.get(raw_status.lower()) or ""

    pri_raw = task_payload.get("priority")
    pri_val = 3
    if isinstance(pri_raw, dict) and pri_raw.get("id") is not None:
        try:
            pri_val = max(1, min(4, int(pri_raw["id"])))
        except (TypeError, ValueError):
            pri_val = 3
    elif isinstance(pri_raw, int):
        pri_val = max(1, min(4, pri_raw))

    due_on = ""
    if task_payload.get("due_date"):
        try:
            ms = int(task_payload["due_date"])
            due_on = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).date().isoformat()
        except (TypeError, ValueError):
            due_on = str(task_payload["due_date"])[:10]

    assignee_email = ""
    assignees = task_payload.get("assignees") or []
    if isinstance(assignees, list) and assignees and isinstance(assignees[0], dict):
        assignee_email = str(assignees[0].get("email") or "").strip().lower()

    title_key = field_map.get("title_field") or "name"
    return {
        "title": str(task_payload.get(title_key) or task_payload.get("name") or "").strip(),
        "stage": mapped_stage,
        "priority": pri_val,
        "due_on": due_on,
        "assignee_email": assignee_email,
    }


def _compute_local_fields_from_deliverable(cur: Any, deliv_id: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    cur.execute(
        """
        SELECT d.*, e.work_email AS assignee_email
        FROM deliverables d
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE d.id = %s
        """,
        (deliv_id,),
    )
    d = cur.fetchone()
    if not d:
        return None, {}
    due_d = d["due_at"].date().isoformat() if isinstance(d.get("due_at"), datetime) else ""
    fields = {
        "title": d["title"],
        "stage": d["stage"],
        "priority": int(d.get("priority") or 3),
        "due_on": due_d,
        "assignee_email": (d.get("assignee_email") or "").strip().lower(),
    }
    return d, fields


def handle_clickup_webhook(
    binding_id: int,
    raw_body: bytes,
    signature_header: str | None,
    *,
    source_ip: str = "unknown",
) -> tuple[dict[str, Any], int]:
    """Process inbound ClickUp webhook strictly per Section 4.3.6."""
    if not bool(get_setting("production", "clickup_sync_enabled", True)):
        return {"error": "ClickUp sync disabled"}, 404
    binding = query_one("SELECT * FROM clickup_list_bindings WHERE id = %s AND is_enabled = TRUE", (binding_id,))
    if not binding:
        return {"error": "ClickUp binding not found or disabled"}, 404

    secret = decrypt_sensitive_field(binding.get("webhook_secret_encrypted") or "", strict=False)
    if not secret:
        return {"error": "Binding webhook secret not configured"}, 400

    provided_sig = (signature_header or "").strip().lower()
    expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    if not provided_sig or not hmac.compare_digest(expected_sig, provided_sig):
        # ClickUp expects 400 on signature verification failure
        if rate_hit(f"clickup_bad_sig:{binding_id}:{source_ip}", 5, 60):
            logger.warning("ClickUp signature mismatch on binding=%s ip=%s", binding_id, source_ip)
        return {"error": "Invalid X-Signature"}, 400

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return {"error": "Invalid JSON body"}, 400
    if not isinstance(body, dict):
        return {"error": "Body must be JSON object"}, 400

    webhook_id = str(body.get("webhook_id") or binding.get("webhook_id") or binding_id)
    history_items = body.get("history_items") or []
    hist_id = str(history_items[0].get("id")) if (isinstance(history_items, list) and history_items and isinstance(history_items[0], dict) and history_items[0].get("id") is not None) else hashlib.sha256(raw_body).hexdigest()[:24]
    idem_key = f"{webhook_id}:{hist_id}"
    event_name = str(body.get("event") or "taskUpdated")

    with webhook_receipt("clickup", idem_key, event_name, {"body_sha256": hashlib.sha256(raw_body).hexdigest()}) as state:
        if state == DUPLICATE:
            return {"ok": True, "duplicate": True}, 200
        if state == BUSY:
            return {"error": "Event is already being processed; retry later"}, 503
        return _apply_clickup_event(binding, body, history_items, event_name, idem_key, is_retry=state == RETRY)


def _apply_clickup_event(
    binding: dict[str, Any], body: dict[str, Any], history_items: Any, event_name: str, idem_key: str, *, is_retry: bool
) -> tuple[dict[str, Any], int]:
    """Apply one verified, deduplicated ClickUp event. Every step is safe to repeat after a failed attempt."""
    if binding["direction"] in ("push_only", "erp_to_clickup"):
        return {"ok": True, "ignored": binding["direction"]}, 200

    task_id = str(body.get("task_id") or (body.get("task") or {}).get("id") or "").strip()
    if not task_id:
        return {"error": "task_id missing"}, 400

    # A binding's webhook may only touch links of its own list: the task itself, or a child of one of its tasks.
    link = query_one(
        """
        SELECT l.* FROM external_object_links l
        WHERE l.provider = 'clickup' AND l.external_id = %s
          AND (l.external_container_id IN ('', %s)
               OR EXISTS (SELECT 1 FROM external_object_links parent
                          WHERE parent.provider = 'clickup' AND parent.external_id = l.external_container_id
                            AND parent.external_container_id = %s))
        """,
        (task_id, binding["clickup_list_id"], binding["clickup_list_id"]),
    )

    if event_name == "taskDeleted":
        if link:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE external_object_links SET sync_state = 'unlinked', last_direction = 'pull', last_synced_at = NOW() WHERE id = %s",
                    (link["id"],),
                )
        return {"ok": True, "unlinked": bool(link)}, 200

    task_payload = body.get("task") if isinstance(body.get("task"), dict) else {}
    if not task_payload and history_items:
        # Build minimal payload from history item when task snapshot omitted
        hi = history_items[0]
        if hi.get("field") == "status" and isinstance(hi.get("after"), dict):
            task_payload = {"status": hi["after"]}
        elif hi.get("field") == "name":
            task_payload = {"name": hi.get("after")}

    remote_fields = _extract_remote_fields(binding, task_payload)
    # Preserve existing ERP values for fields omitted in partial webhook payloads when linked
    if link and link["entity_kind"] == "deliverable":
        with db_cursor() as cur:
            drow, local_fields = _compute_local_fields_from_deliverable(cur, link["entity_id"])
    else:
        drow, local_fields = None, {}

    if drow:
        merged_remote = {
            "title": remote_fields["title"] or local_fields["title"],
            "stage": remote_fields["stage"] or local_fields["stage"],
            "priority": remote_fields["priority"] if "priority" in task_payload else local_fields["priority"],
            "due_on": remote_fields["due_on"] or local_fields["due_on"],
            "assignee_email": remote_fields["assignee_email"] or local_fields["assignee_email"],
        }
    else:
        merged_remote = remote_fields

    remote_sha = compute_sync_sha256(merged_remote)

    # Echo suppression (Step 4). A retry may look like an echo of its own half-finished first attempt, so it runs through.
    if link and not is_retry and link.get("local_synced_sha256") == remote_sha:
        return {"ok": True, "echo_suppressed": True}, 200

    # Conflict check (Step 5)
    if link and drow:
        local_sha = compute_sync_sha256(local_fields)
        local_changed = local_sha != (link.get("local_synced_sha256") or local_sha) and link.get("last_synced_at") and drow.get("updated_at") and drow["updated_at"] > link["last_synced_at"]
        remote_changed = remote_sha != (link.get("remote_synced_sha256") or "")
        if local_changed and remote_changed:
            pol = binding["conflict_policy"]
            if pol == "manual":
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "UPDATE external_object_links SET sync_state = 'conflict', last_error = %s WHERE id = %s",
                        ("Conflict: both ERP and ClickUp modified since last sync", link["id"]),
                    )
                return {"ok": True, "conflict": True, "policy": "manual"}, 200
            if pol == "erp_wins":
                return {"ok": True, "conflict_resolved": "erp_wins"}, 200

    # Apply stage change if any through execute_stage_transition (never bypass guards!)
    if link and drow and remote_fields["stage"] and remote_fields["stage"] != drow["stage"]:
        from app.blueprints.production import execute_stage_transition

        res_payload, res_code = execute_stage_transition(
            deliv_id=drow["id"],
            to_stage=remote_fields["stage"],
            actor_user_id=None,
            note="ClickUp webhook sync",
            integration_actor="clickup",
        )
        if res_code >= 400:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE external_object_links SET sync_state = 'conflict', last_error = %s WHERE id = %s",
                    (str(res_payload.get("error") or f"Transition failed HTTP {res_code}")[:400], link["id"]),
                )
            return {"ok": True, "conflict": True, "reason": res_payload.get("error")}, 200

    # Apply non-stage mapped fields (title, assignee by work_email, due_on, priority)
    if link and drow:
        with db_cursor(commit=True) as cur:
            new_editor_id = drow["assigned_editor_id"]
            if remote_fields["assignee_email"]:
                cur.execute("SELECT id FROM employees WHERE lower(work_email) = %s AND status = 'active' LIMIT 1", (remote_fields["assignee_email"],))
                emp = cur.fetchone()
                if emp:
                    new_editor_id = emp["id"]
            cur.execute(
                "UPDATE deliverables SET title = %s, priority = %s, assigned_editor_id = %s, updated_at = NOW() WHERE id = %s",
                (merged_remote["title"][:300], merged_remote["priority"], new_editor_id, drow["id"]),
            )
            _, fresh_local = _compute_local_fields_from_deliverable(cur, drow["id"])
            fresh_sha = compute_sync_sha256(fresh_local)
            cur.execute(
                """
                UPDATE external_object_links
                SET remote_synced_sha256 = %s, local_synced_sha256 = %s, last_direction = 'pull',
                    last_synced_at = NOW(), sync_state = 'linked', last_error = ''
                WHERE id = %s
                """,
                (remote_sha, fresh_sha, link["id"]),
            )

        trigger_automations(
            "clickup.task_updated",
            {
                "entity_type": "deliverable",
                "entity_id": drow["id"],
                "binding_id": binding["id"],
                "external_id": task_id,
                "stage": merged_remote["stage"],
                "title": merged_remote["title"],
            },
            idempotency_key_base=f"clickup.in:{idem_key}",
        )

    return {"ok": True, "task_id": task_id, "linked": bool(link)}, 200


def enqueue_clickup_push(entity_kind: str, entity_id: int) -> bool:
    """Queue outbound ClickUp task.push event when linked on a push/two_way binding."""
    if not bool(get_setting("production", "clickup_sync_enabled", True)):
        return False
    link = query_one(
        "SELECT * FROM external_object_links WHERE provider = 'clickup' AND entity_kind = %s AND entity_id = %s AND sync_state = 'linked'",
        (entity_kind, entity_id),
    )
    if not link:
        return False
    with db_cursor() as cur:
        drow, fields = _compute_local_fields_from_deliverable(cur, entity_id) if entity_kind == "deliverable" else (None, {})
    if not drow:
        return False
    local_sha = compute_sync_sha256(fields)
    if local_sha == link.get("local_synced_sha256"):
        return False
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE external_object_links SET local_synced_sha256 = %s, last_direction = 'push' WHERE id = %s", (local_sha, link["id"]))
    record_integration_event(
        "clickup",
        "task.push",
        {"link_id": link["id"], "external_id": link["external_id"], "fields": fields, "sha256": local_sha},
        idempotency_key=f"clickup.push:{entity_kind}:{entity_id}:{local_sha[:16]}",
        status="queued",
    )
    return True


def run_clickup_reconcile() -> dict[str, Any]:
    """Worker job (15-min interval): pull updated tasks for one enabled ClickUp binding per tick respecting rate limits."""
    if not bool(get_setting("production", "clickup_sync_enabled", True)):
        return {"skipped": "disabled"}
    binding = query_one(
        """
        SELECT b.*, ic.credentials_encrypted, ic.is_enabled AS conn_enabled, ic.sandbox_mode
        FROM clickup_list_bindings b
        LEFT JOIN integration_connections ic ON ic.provider = 'clickup'
        WHERE b.is_enabled = TRUE
          AND b.direction IN ('pull_only', 'two_way')
          AND (b.last_full_sync_at IS NULL OR b.last_full_sync_at < NOW() - INTERVAL '15 minutes')
        ORDER BY b.last_full_sync_at NULLS FIRST, b.id
        LIMIT 1
        """
    )
    if not binding:
        return {"processed": 0}
    if is_limited("clickup_api_rpm", CLICKUP_CLIENT_RPM, 60):
        return {"processed": 0, "rate_limited": True}

    token = ""
    if binding.get("credentials_encrypted"):
        from app.crypto_vault import decrypt_credentials
        creds = decrypt_credentials(binding["credentials_encrypted"])
        token = creds.get("api_token") or creds.get("access_token") or ""
    if not token or not binding.get("conn_enabled") or binding.get("sandbox_mode"):
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE clickup_list_bindings SET last_full_sync_at = NOW() WHERE id = %s", (binding["id"],))
        return {"processed": 1, "sandbox_or_unconfigured": True}

    rate_hit("clickup_api_rpm", 60)
    since_ms = int(binding["last_full_sync_at"].timestamp() * 1000) if binding.get("last_full_sync_at") else 0
    url = f"https://api.clickup.com/api/v2/list/{binding['clickup_list_id']}/task?date_updated_gt={since_ms}&include_closed=true"
    try:
        status_code, raw = safe_http_request(url, headers={"Authorization": token}, timeout=10)
        if status_code == 200:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE clickup_list_bindings SET last_full_sync_at = NOW() WHERE id = %s", (binding["id"],))
            data = json.loads(raw.decode("utf-8"))
            return {"processed": 1, "tasks_fetched": len(data.get("tasks") or [])}
    except Exception as exc:
        logger.warning("ClickUp reconcile pull failed binding=%s: %s", binding["id"], exc)
    return {"processed": 0}
