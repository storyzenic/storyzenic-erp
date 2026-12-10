"""Phase 4 Exit Test: Chain depth cap, rate cap, runtime permission re-check & payload deny-list."""
from __future__ import annotations

import pytest

from app.automation_engine import (
    FORBIDDEN_AUTOMATION_ACTIONS,
    TRIGGER_FIELD_ALLOWLIST,
    execute_automation_run,
    trigger_automations,
    validate_v2_rule_document,
)
from tests.conftest import login_as


def test_automation_v2_chain_rate_perm_and_denylist(app, client):
    # 1. Payload deny-list check across ALL triggers
    deny_tokens = ("_bdt", "salary", "encrypted", "nid", "reason")
    for trig, paths in TRIGGER_FIELD_ALLOWLIST.items():
        for path in paths:
            low = path.lower()
            for tok in deny_tokens:
                assert tok not in low, f"Sensitive token '{tok}' leaked into {trig} allow-list path '{path}'"

    # 2. Forbidden actions cannot pass validation
    for forbidden in FORBIDDEN_AUTOMATION_ACTIONS:
        with pytest.raises(ValueError):
            validate_v2_rule_document(
                {
                    "trigger_event": "deliverable.created",
                    "condition_json": {},
                    "actions_json": [{"type": forbidden, "config": {}}],
                }
            )

    csrf = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # 3. Create v2 rule with max_runs_per_hour = 1 via API
    r = client.post(
        "/api/automations/rules",
        json={
            "engine_version": 2,
            "name": "Rate Limited v2 Rule",
            "trigger_event": "deliverable.created",
            "condition_json": {"field": "deliverable.priority", "op": "lte", "value": 2},
            "actions_json": [
                {"type": "notify_user", "config": {"user_id": 1, "title": "Priority cut {{deliverable.title}}"}}
            ],
            "max_runs_per_hour": 1,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 201, r.get_json()
    rule_id = int(r.get_json()["rule"]["id"])

    with app.app_context():
        from app.db import db_cursor, query_one

        # First fire queues normally
        ids1 = trigger_automations(
            "deliverable.created",
            {"deliverable": {"title": "Cut A", "priority": 1}, "entity_type": "deliverable", "entity_id": 9001},
            idempotency_key_base="rate-test-1",
            chain_depth=0,
        )
        assert len(ids1) >= 1
        r1 = query_one("SELECT status FROM automation_runs WHERE id = %s", (ids1[0],))
        assert r1["status"] in ("queued", "succeeded")

        # Second fire within same hour for max_runs_per_hour=1 writes skipped/rate_limited
        trigger_automations(
            "deliverable.created",
            {"deliverable": {"title": "Cut B", "priority": 1}, "entity_type": "deliverable", "entity_id": 9002},
            idempotency_key_base="rate-test-2",
            chain_depth=0,
        )
        rate_row = query_one(
            "SELECT status, last_error FROM automation_runs WHERE rule_id = %s AND idempotency_key LIKE 'rate-test-2%%'",
            (rule_id,),
        )
        assert rate_row is not None
        assert rate_row["status"] == "skipped"
        assert rate_row["last_error"] == "rate_limited"

        # 4. Chain depth cap >= 3 fires nothing
        ids_deep = trigger_automations(
            "deliverable.created",
            {"deliverable": {"title": "Cut Deep", "priority": 1}},
            idempotency_key_base="depth-test",
            chain_depth=3,
        )
        assert ids_deep == []

        # 5. Runtime permission re-check: editor lacks create_internal_task ('production.create') or assign
        ed_uid = query_one("SELECT id FROM users WHERE email = 'editor@storyzenic.com'")["id"]
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO automation_rules (name, trigger_event, condition_json, actions_json, engine_version, max_runs_per_hour, is_enabled, created_by, updated_by)
                VALUES ('Perm Re-check Rule', 'deliverable.stage_changed', '{}'::jsonb,
                        '[{"type":"create_internal_task","config":{"title":"Blocked task"}}]'::jsonb, 2, 120, TRUE, %s, %s)
                RETURNING id
                """,
                (ed_uid, ed_uid),
            )
            perm_rule_id = int(cur.fetchone()["id"])
            cur.execute(
                """
                INSERT INTO automation_runs (rule_id, trigger_event, payload_json, status, chain_depth, idempotency_key)
                VALUES (%s, 'deliverable.stage_changed', '{}'::jsonb, 'queued', 0, 'perm-check-run')
                RETURNING id
                """,
                (perm_rule_id,),
            )
            perm_run_id = int(cur.fetchone()["id"])

        exec_res = execute_automation_run(perm_run_id)
        assert exec_res["ok"] is False
        assert exec_res["status"] == "dead_letter"
        assert "permission_revoked" in exec_res["error"]
