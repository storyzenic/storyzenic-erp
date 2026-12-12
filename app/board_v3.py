"""ERP v3 Phase 1 Board Status Model flag (BOARD_STATUS_MODEL=legacy|v3, default legacy) and shared v3 helpers."""
from __future__ import annotations

import os
from typing import Any

from app.db import query_all, query_one
from app.permissions import decide

_VALID_MODELS = ("legacy", "v3")

LEGACY_STAGE_TO_V3_STATUS: dict[str, str] = {
    "footage_received": "to_do",
    "rough_cut": "in_progress",
    "sound_color": "in_progress",
    "internal_qc": "in_review",
    "client_review": "delivered",
    "revisions": "in_revision",
    "final_delivery": "completed",
}

V3_STATUS_TO_LEGACY_STAGE: dict[str, str] = {
    "to_do": "footage_received",
    "awaiting_assets": "footage_received",
    "in_progress": "rough_cut",
    "in_review": "internal_qc",
    "in_revision": "revisions",
    "delivered": "client_review",
    "client_feedback": "client_review",
    "completed": "final_delivery",
    "rejected": "final_delivery",
}

ACTIVE_TIMER_STATUSES = frozenset({"in_progress", "in_revision"})
STOP_TIMER_STATUSES = frozenset({"in_review", "delivered", "on_hold", "completed", "rejected"})
CLOSED_STATUSES = frozenset({"completed", "rejected"})
REVISION_CAUSES = frozenset({"editor_error", "client_change", "scope_change", "technical", "other"})


def board_status_model() -> str:
    """Return 'legacy' (default) or 'v3' from BOARD_STATUS_MODEL env var."""
    mode = os.environ.get("BOARD_STATUS_MODEL", "legacy").strip().lower()
    return mode if mode in _VALID_MODELS else "legacy"


def is_board_v3() -> bool:
    return board_status_model() == "v3"


def legacy_stage_for_status(to_status: str, current_stage: str = "footage_received") -> str:
    """Map a v3 work status to a deliverables.stage value that is stored next to it in both board models."""
    if to_status == "on_hold":
        return current_stage if current_stage in LEGACY_STAGE_TO_V3_STATUS else "footage_received"
    if to_status == "in_progress" and current_stage == "sound_color":
        return "sound_color"
    return V3_STATUS_TO_LEGACY_STAGE.get(to_status, "footage_received")


def v3_status_for_stage(stage: str) -> str:
    return LEGACY_STAGE_TO_V3_STATUS.get(stage, "to_do")


def load_board_reference_data(*, active_only: bool = True) -> dict[str, list[dict[str, Any]]]:
    """Return work_statuses, work_types, subtask_types, and tags for templates and Board v3 APIs."""
    statuses = query_all(
        """
        SELECT key, label, color_dark, color_light, category, sla_mode, sort_order, is_active
        FROM work_statuses
        WHERE (%s = FALSE OR is_active = TRUE)
        ORDER BY sort_order, key
        """,
        (active_only,),
    )
    work_types = query_all(
        """
        SELECT wt.key, wt.label, wt.points, wt.default_estimate_minutes, wt.default_sla_hours,
               wt.checklist_template_id, wt.sort_order, wt.is_active, ct.name AS checklist_template_name
        FROM work_types wt
        LEFT JOIN checklist_templates ct ON ct.id = wt.checklist_template_id
        WHERE (%s = FALSE OR wt.is_active = TRUE)
        ORDER BY wt.sort_order, wt.key
        """,
        (active_only,),
    )
    subtask_types = query_all(
        """
        SELECT key, label, points, sort_order, is_active
        FROM subtask_types
        WHERE (%s = FALSE OR is_active = TRUE)
        ORDER BY sort_order, key
        """,
        (active_only,),
    )
    tags = query_all("SELECT id, name, slug, color FROM tags ORDER BY LOWER(name), id")
    return {
        "work_statuses": statuses,
        "work_types": work_types,
        "subtask_types": subtask_types,
        "tags": tags,
    }


def resolve_user_role_code(user: dict[str, Any] | None) -> str | None:
    if not user:
        return None
    rc = (user.get("role_code") or "").strip().lower()
    if rc:
        return rc
    role_id = user.get("role_id")
    if role_id:
        row = query_one("SELECT code FROM roles WHERE id = %s", (int(role_id),))
        if row:
            return row["code"]
    desig_id = user.get("designation_id")
    if desig_id:
        row = query_one("SELECT code FROM roles WHERE legacy_designation_id = %s", (int(desig_id),))
        if row:
            return row["code"]
    return None


def user_transition_rules(user: dict[str, Any] | None) -> dict[str, list[str]]:
    """Return {from_status: [allowed to_status, ...]} for the user's role."""
    if not user:
        return {}
    statuses = [r["key"] for r in query_all("SELECT key FROM work_statuses WHERE is_active = TRUE ORDER BY sort_order, key")]
    if decide(user, "production", "approve").allowed:
        return {f: [t for t in statuses if t != f] for f in statuses}
    role_code = resolve_user_role_code(user)
    if not role_code:
        return {}
    rows = query_all(
        """
        SELECT from_status, to_status
        FROM status_transition_rules
        WHERE role_code = %s
        ORDER BY from_status, to_status
        """,
        (role_code,),
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["from_status"], []).append(r["to_status"])
    return out
