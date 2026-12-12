"""Row-level access for entities reachable through generic APIs (chatter, activities, custom fields, search)."""
from __future__ import annotations

from typing import Any

from app.db import query_one
from app.permissions import decide
from app.rbac import is_pipeline_admin_user

_RECORD_FETCH_SQL: dict[str, tuple[str, str]] = {
    "lead": ("crm", "SELECT id, owner_id FROM leads WHERE id = %s"),
    "proposal": ("crm", "SELECT p.id, l.owner_id FROM proposals p JOIN leads l ON l.id = p.lead_id WHERE p.id = %s"),
    "deliverable": ("production", "SELECT id, project_id, assigned_editor_id FROM deliverables WHERE id = %s"),
    "project": ("production", "SELECT p.id, p.pm_id, (SELECT d.assigned_editor_id FROM deliverables d WHERE d.project_id = p.id LIMIT 1) AS assigned_editor_id FROM projects p WHERE p.id = %s"),
    "employee": ("people", "SELECT id, user_id FROM employees WHERE id = %s"),
}

# These rows carry no owner or assignee, so reaching one needs exactly the module's `view` permission.
_MODULE_WIDE_ENTITIES = {
    "contract": "clients",
    "invoice": "accounting",
    "vendor": "vendors",
    "support_ticket": "helpdesk",
    "ticket": "helpdesk",
    "asset": "assets",
    "email_thread": "outreach",
}


def can_access_entity(user: dict[str, Any] | None, entity_type: str, entity_id: int) -> bool:
    """True when `user` may reach this specific row (module-level permission + v2 data_scope).

    Every entity type needs an explicit rule here: a type without one is refused.
    """
    if not user:
        return False

    if entity_type in ("lead", "proposal"):
        if is_pipeline_admin_user(user):
            return True
        _, sql = _RECORD_FETCH_SQL[entity_type]
        row = query_one(sql, (entity_id,))
        if row is None:
            return False
        dec = decide(user, "crm", "view", record=row)
        return dec.allowed

    if entity_type == "deliverable":
        row = query_one("SELECT id, project_id, assigned_editor_id FROM deliverables WHERE id = %s", (entity_id,))
        if row is None:
            return False
        return decide(user, "production", "view", record=row).allowed

    if entity_type == "project":
        dec = decide(user, "production", "view")
        if not dec.allowed:
            return False
        if dec.scope == "all":
            return True
        if dec.scope == "own":
            from app.rbac import editor_scope_employee_id

            scope = editor_scope_employee_id(user)
            if scope is None:
                return True
            return query_one(
                "SELECT 1 AS ok FROM projects p WHERE p.id = %s AND EXISTS (SELECT 1 FROM deliverables d WHERE d.project_id = p.id AND d.assigned_editor_id = %s)",
                (entity_id, scope),
            ) is not None
        # team scope
        prow = query_one("SELECT id, pm_id FROM projects WHERE id = %s", (entity_id,))
        if not prow:
            return False
        if prow["pm_id"] == user["id"]:
            return True
        from app.permissions import _team_employee_ids

        team_eids = _team_employee_ids(user) or [-1]
        return query_one(
            "SELECT 1 AS ok FROM deliverables WHERE project_id = %s AND assigned_editor_id = ANY(%s) LIMIT 1",
            (entity_id, team_eids),
        ) is not None

    if entity_type == "employee":
        row = query_one("SELECT id, user_id FROM employees WHERE id = %s", (entity_id,))
        if row is None:
            return False
        return decide(user, "people", "view", record=row).allowed

    if entity_type == "organization":
        row = query_one("SELECT id, owner_user_id AS owner_id FROM organizations WHERE id = %s", (entity_id,))
        if row is None:
            return False
        if is_pipeline_admin_user(user):
            return True
        return decide(user, "crm", "view", record=row).allowed

    if entity_type == "person":
        row = query_one("SELECT id FROM crm_people WHERE id = %s", (entity_id,))
        if row is None:
            return False
        return decide(user, "crm", "view").allowed

    if entity_type == "internal_task":
        row = query_one("SELECT id, project_id, assignee_employee_id AS assigned_editor_id FROM internal_tasks WHERE id = %s", (entity_id,))
        if row is None:
            return False
        return decide(user, "production", "view", record=row).allowed

    if entity_type == "client":
        # Clients carry no owner column, so their scope is module-wide (callers already gate on clients.view).
        if query_one("SELECT id FROM clients WHERE id = %s", (entity_id,)) is None:
            return False
        return decide(user, "clients", "view").allowed

    if entity_type in ("goal", "key_result"):
        if entity_type == "goal":
            goal = query_one("SELECT * FROM goals WHERE id = %s", (entity_id,))
        else:
            goal = query_one("SELECT g.* FROM goal_key_results kr JOIN goals g ON g.id = kr.goal_id WHERE kr.id = %s", (entity_id,))
        if goal is None:
            return False
        if not decide(user, "goals", "view").allowed:
            return False
        from app.blueprints.goals import goal_visible_to

        return goal_visible_to(user, goal)

    if entity_type in _MODULE_WIDE_ENTITIES:
        return decide(user, _MODULE_WIDE_ENTITIES[entity_type], "view").allowed

    # Subjects of a dual-control request (pay_item, system_setting, ...): whoever may decide it or view its module.
    from app.approvals import APPROVAL_ENTITY_MODULE

    module = APPROVAL_ENTITY_MODULE.get(entity_type)
    if module is not None:
        return decide(user, module, "approve").allowed or decide(user, module, "view").allowed

    return False
