"""Audit remediation round 4, commit 6 (M1): every entity type has an access rule, and unknown types are refused."""
from __future__ import annotations

import pytest

from app.approvals import APPROVAL_ENTITY_MODULE
from app.blueprints.enterprise import _CHATTER_ENTITY_MODULE, CHATTER_ENTITIES
from app.blueprints.settings_api import _ENTITY_MODULE_MAP
from app.db import db_cursor, query_one
from app.entity_access import _MODULE_WIDE_ENTITIES, _RECORD_FETCH_SQL, can_access_entity
from app.permissions import decide
from tests.conftest import login_as

ROW_RULES = {*_RECORD_FETCH_SQL, "organization", "person", "internal_task", "client", "goal", "key_result"}


def _user(code: str) -> dict:
    user = query_one(
        "SELECT u.*, r.code AS role_code FROM users u JOIN roles r ON r.id = u.role_id WHERE r.code = %s AND u.status = 'active' ORDER BY u.id LIMIT 1", (code,))
    assert user, code
    return user


def test_every_type_used_by_the_app_has_a_rule():
    used = {*CHATTER_ENTITIES, *_CHATTER_ENTITY_MODULE, *_ENTITY_MODULE_MAP}
    assert used <= ROW_RULES | set(_MODULE_WIDE_ENTITIES)
    for entity_type, module in _MODULE_WIDE_ENTITIES.items():
        assert _CHATTER_ENTITY_MODULE.get(entity_type, module) == module


def test_unknown_types_are_refused_even_for_the_owner(app):
    with app.test_request_context("/"):
        owner = _user("super_admin")
        for entity_type in ("", "bogus", "meeting", "payroll_month"):
            assert can_access_entity(owner, entity_type, 1) is False
        assert can_access_entity(None, "invoice", 1) is False


@pytest.mark.parametrize("role", ["editor", "project_manager", "business_development", "cfo_acc_hr"])
def test_module_wide_types_follow_the_module_permission(app, role):
    with app.test_request_context("/"):
        user = _user(role)
        for entity_type, module in _MODULE_WIDE_ENTITIES.items():
            assert can_access_entity(user, entity_type, 1) is decide(user, module, "view").allowed, (role, entity_type)


def test_approval_subjects_stay_visible_to_everyone_who_may_decide_them(app):
    with app.test_request_context("/"):
        for role in ("super_admin", "cfo_acc_hr", "project_manager"):
            user = _user(role)
            for entity_type, module in APPROVAL_ENTITY_MODULE.items():
                if entity_type not in ROW_RULES | set(_MODULE_WIDE_ENTITIES) and decide(user, module, "approve").allowed:
                    assert can_access_entity(user, entity_type, 1), (role, entity_type)
        editor = _user("editor")
        assert can_access_entity(editor, "invoice_void", 1) is False
        assert can_access_entity(editor, "system_setting", 1) is False


def test_pending_approval_reaches_the_inbox_of_the_second_person(app, client):
    with app.app_context(), db_cursor(commit=True) as cur:
        maker = query_one("SELECT id FROM users WHERE email = 'accounts@storyzenic.com'")["id"]
        cur.execute(
            "INSERT INTO approvals (entity_type, entity_id, action_type, payload_json, reason, creator_id) VALUES ('fx_rate_change', 987654, 'update', '{}'::jsonb, 'audit4 inbox probe', %s) RETURNING id",
            (maker,),
        )
        approval_id = cur.fetchone()["id"]
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    res = client.get("/inbox")
    with app.app_context(), db_cursor(commit=True) as cur:
        cur.execute("UPDATE approvals SET status = 'cancelled' WHERE id = %s", (approval_id,))
    assert res.status_code == 200 and "audit4 inbox probe" in res.get_data(as_text=True)
