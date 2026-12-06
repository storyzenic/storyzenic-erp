"""Row-level access for entities reachable through generic APIs (chatter, activities, custom fields, search).

Module permissions say *what kind* of record a user may touch; this adds *which rows*: BD users see only their own and
unassigned leads (and proposals on them), editors only deliverables/projects assigned to them.
"""
from __future__ import annotations

from typing import Any

from app.db import query_one
from app.rbac import editor_scope_employee_id

_LEAD_SCOPE_SQL = {
    "lead": "SELECT owner_id FROM leads WHERE id = %s",
    "proposal": "SELECT l.owner_id FROM proposals p JOIN leads l ON l.id = p.lead_id WHERE p.id = %s",
}
_EDITOR_SCOPE_SQL = {
    "deliverable": "SELECT 1 AS ok FROM deliverables WHERE id = %s AND assigned_editor_id = %s",
    "project": "SELECT 1 AS ok FROM projects p WHERE p.id = %s AND EXISTS (SELECT 1 FROM deliverables d WHERE d.project_id = p.id AND d.assigned_editor_id = %s)",
}
_PIPELINE_ADMIN_ROLES = ("owner", "accounts")


def can_access_entity(user: dict[str, Any] | None, entity_type: str, entity_id: int) -> bool:
    """True when `user` may reach this specific row (module-level permission is checked separately)."""
    if not user:
        return False
    role = user.get("designation_code")
    lead_sql = _LEAD_SCOPE_SQL.get(entity_type)
    if lead_sql is not None and role not in _PIPELINE_ADMIN_ROLES:
        row = query_one(lead_sql, (entity_id,))
        if row is None:
            return False
        return row["owner_id"] in (None, user["id"])
    editor_sql = _EDITOR_SCOPE_SQL.get(entity_type)
    if editor_sql is not None:
        scope = editor_scope_employee_id(user)
        if scope is not None:
            return query_one(editor_sql, (entity_id, scope)) is not None
    return True
