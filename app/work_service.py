"""Work Management Service (Phase 4): Working Calendar, Dependencies/Cascade, QC Gate, Rank, Templates, Timers, Time-in-Status."""
from __future__ import annotations

from collections import deque
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import logging
import math
from typing import Any
from zoneinfo import ZoneInfo

from psycopg import errors as pg_errors

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.permissions import decide, scope_sql
from app.utils import utc_now

logger = logging.getLogger("storyzenic.work")
DHAKA = ZoneInfo("Asia/Dhaka")


class TimerConflictError(ValueError):
    """Raised when starting a timer while one is already running."""


class CascadeConfirmationRequired(ValueError):
    """Raised when cascade moves a deliverable past its existing deadline and confirm=False."""

    def __init__(self, preview: dict[str, Any]):
        super().__init__("Cascade moves one or more items past their client deadline; pass confirm=true to apply")
        self.preview = preview


def load_holiday_dates(cur: Any | None = None) -> set[date]:
    if cur is not None:
        cur.execute("SELECT holiday_date FROM holidays")
        return {r["holiday_date"] for r in cur.fetchall()}
    rows = query_all("SELECT holiday_date FROM holidays")
    return {r["holiday_date"] for r in rows}


def is_working_day(d: date, holidays: set[date]) -> bool:
    """Friday (weekday==4) and public holidays are non-working days in Bangladesh."""
    return d.weekday() != 4 and d not in holidays


def add_working_days(start: date, offset: int, holidays: set[date]) -> date:
    """Advance (or rewind) by `offset` working days skipping Fridays and holidays."""
    cur_d = start
    if offset == 0:
        while not is_working_day(cur_d, holidays):
            cur_d += timedelta(days=1)
        return cur_d
    step = 1 if offset > 0 else -1
    rem = abs(offset)
    while rem > 0:
        cur_d += timedelta(days=step)
        if is_working_day(cur_d, holidays):
            rem -= 1
    return cur_d


def count_working_days_between(start: date, end: date, holidays: set[date]) -> int:
    if end <= start:
        return 0
    cnt = 0
    d = start
    while d < end:
        d += timedelta(days=1)
        if is_working_day(d, holidays):
            cnt += 1
    return cnt


def _fetch_work_node(cur: Any, kind: str, ref_id: int) -> dict[str, Any] | None:
    if kind == "deliverable":
        cur.execute(
            """
            SELECT d.id, d.title, d.stage, d.start_on, d.due_at
            FROM deliverables d
            WHERE d.id = %s
            """,
            (ref_id,),
        )
        r = cur.fetchone()
        if not r:
            return None
        due_d = r["due_at"].astimezone(DHAKA).date() if isinstance(r.get("due_at"), datetime) else None
        start_d = r.get("start_on") or due_d
        return {
            "kind": "deliverable",
            "id": int(r["id"]),
            "title": r["title"],
            "stage": r["stage"],
            "start_on": start_d,
            "due_on": due_d,
            "raw_due_at": r.get("due_at"),
            "final_delivery": r["stage"] == "final_delivery",
        }
    if kind == "internal_task":
        cur.execute("SELECT id, title, status, start_on, due_on FROM internal_tasks WHERE id = %s", (ref_id,))
        r = cur.fetchone()
        if not r:
            return None
        due_d = r.get("due_on")
        start_d = r.get("start_on") or due_d
        return {
            "kind": "internal_task",
            "id": int(r["id"]),
            "title": r["title"],
            "stage": r["status"],
            "start_on": start_d,
            "due_on": due_d,
            "raw_due_at": None,
            "final_delivery": False,
        }
    if kind == "milestone":
        cur.execute("SELECT id, title, status, due_on FROM milestones WHERE id = %s", (ref_id,))
        r = cur.fetchone()
        if not r:
            return None
        return {
            "kind": "milestone",
            "id": int(r["id"]),
            "title": r["title"],
            "stage": r["status"],
            "start_on": r.get("due_on"),
            "due_on": r.get("due_on"),
            "raw_due_at": None,
            "final_delivery": False,
        }
    return None


def preview_cascade(
    cur: Any,
    root_kind: str,
    root_id: int,
    *,
    delta_working_days: int | None = None,
    new_due_on: date | None = None,
) -> dict[str, Any]:
    """Compute Friday/holiday-aware topological date cascade without mutating DB."""
    if root_kind not in ("deliverable", "internal_task", "milestone"):
        raise ValueError("Invalid work item kind")
    root = _fetch_work_node(cur, root_kind, root_id)
    if not root:
        raise LookupError(f"{root_kind} #{root_id} not found")
    holidays = load_holiday_dates(cur)

    if root["final_delivery"]:
        return {
            "root": {"kind": root_kind, "id": root_id, "title": root["title"]},
            "changes": [],
            "skipped_final_delivery": [{"kind": root_kind, "id": root_id, "title": root["title"], "reason": "final_delivery items never move"}],
            "needs_confirmation": False,
        }

    orig_root_due = root["due_on"] or date.today()
    orig_root_start = root["start_on"] or orig_root_due
    root_dur = count_working_days_between(orig_root_start, orig_root_due, holidays)
    if new_due_on is not None:
        resolved_root_due = new_due_on
        while not is_working_day(resolved_root_due, holidays):
            resolved_root_due += timedelta(days=1)
        resolved_root_start = orig_root_start if resolved_root_due >= orig_root_start else resolved_root_due
    else:
        shift = int(delta_working_days or 0)
        resolved_root_due = add_working_days(orig_root_due, shift, holidays)
        resolved_root_start = add_working_days(orig_root_start, shift, holidays)
        if resolved_root_due < resolved_root_start:
            resolved_root_due = add_working_days(resolved_root_start, root_dur, holidays)

    # Load entire dependency graph for topological walk
    cur.execute("SELECT * FROM task_dependencies ORDER BY id")
    edges = cur.fetchall()
    adj: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for e in edges:
        adj.setdefault((e["blocker_kind"], int(e["blocker_id"])), []).append(e)

    # BFS reachability from root to build induced subgraph in topological order
    root_key = (root_kind, int(root_id))
    reachable: set[tuple[str, int]] = {root_key}
    q: deque[tuple[str, int]] = deque([root_key])
    while q:
        u = q.popleft()
        for e in adj.get(u, []):
            v = (e["blocked_kind"], int(e["blocked_id"]))
            if v not in reachable:
                reachable.add(v)
                q.append(v)

    indeg: dict[tuple[str, int], int] = {n: 0 for n in reachable}
    pred_edges: dict[tuple[str, int], list[dict[str, Any]]] = {n: [] for n in reachable}
    for u in reachable:
        for e in adj.get(u, []):
            v = (e["blocked_kind"], int(e["blocked_id"]))
            if v in reachable:
                indeg[v] += 1
                pred_edges[v].append(e)

    topo: list[tuple[str, int]] = []
    zero_q: deque[tuple[str, int]] = deque([n for n, d in indeg.items() if d == 0])
    while zero_q:
        u = zero_q.popleft()
        topo.append(u)
        for e in adj.get(u, []):
            v = (e["blocked_kind"], int(e["blocked_id"]))
            if v in indeg:
                indeg[v] -= 1
                if indeg[v] == 0:
                    zero_q.append(v)

    node_cache: dict[tuple[str, int], dict[str, Any]] = {root_key: root}
    resolved_due_map: dict[tuple[str, int], date] = {root_key: resolved_root_due}
    resolved_start_map: dict[tuple[str, int], date] = {root_key: resolved_root_start}
    changes: list[dict[str, Any]] = []
    skipped_final: list[dict[str, Any]] = []
    needs_confirmation = False

    if resolved_root_due != root["due_on"] or resolved_root_start != root["start_on"]:
        exceeds = bool(root["due_on"] and resolved_root_due > root["due_on"] and root["kind"] == "deliverable")
        if exceeds:
            needs_confirmation = True
        changes.append({
            "kind": root_kind,
            "id": int(root_id),
            "title": root["title"],
            "old_start_on": root["start_on"].isoformat() if root["start_on"] else None,
            "old_due_on": root["due_on"].isoformat() if root["due_on"] else None,
            "new_start_on": resolved_root_start.isoformat(),
            "new_due_on": resolved_root_due.isoformat(),
            "exceeds_client_due": exceeds,
        })

    for nk in topo:
        if nk == root_key:
            continue
        nd = node_cache.get(nk) or _fetch_work_node(cur, nk[0], nk[1])
        if not nd:
            continue
        node_cache[nk] = nd
        orig_due = nd["due_on"] or orig_root_due
        orig_start = nd["start_on"] or orig_due
        if nd["final_delivery"]:
            skipped_final.append({"kind": nk[0], "id": nk[1], "title": nd["title"], "reason": "final_delivery items never move"})
            resolved_due_map[nk] = orig_due
            resolved_start_map[nk] = orig_start
            continue

        dur = count_working_days_between(orig_start, orig_due, holidays)
        required_start = orig_start
        for pe in pred_edges.get(nk, []):
            blk_key = (pe["blocker_kind"], int(pe["blocker_id"]))
            blk_due = resolved_due_map.get(blk_key)
            if blk_due is not None:
                cand_start = add_working_days(blk_due, int(pe["lag_working_days"] or 0) + 1, holidays)
                if cand_start > required_start:
                    required_start = cand_start

        if nk[0] == "milestone":
            new_s = required_start
            new_d = required_start
        else:
            new_s = required_start
            new_d = add_working_days(new_s, dur, holidays)
            if new_d < orig_due and resolved_root_due > orig_root_due:
                new_d = orig_due

        resolved_start_map[nk] = new_s
        resolved_due_map[nk] = new_d
        if new_d != nd["due_on"] or new_s != nd["start_on"]:
            exceeds = bool(nd["due_on"] and new_d > nd["due_on"] and nk[0] == "deliverable")
            if exceeds:
                needs_confirmation = True
            changes.append({
                "kind": nk[0],
                "id": nk[1],
                "title": nd["title"],
                "old_start_on": nd["start_on"].isoformat() if nd["start_on"] else None,
                "old_due_on": nd["due_on"].isoformat() if nd["due_on"] else None,
                "new_start_on": new_s.isoformat(),
                "new_due_on": new_d.isoformat(),
                "exceeds_client_due": exceeds,
            })

    return {
        "root": {"kind": root_kind, "id": int(root_id), "title": root["title"]},
        "changes": changes,
        "skipped_final_delivery": skipped_final,
        "needs_confirmation": needs_confirmation,
    }


def apply_cascade(cur: Any, preview: dict[str, Any], actor_id: int, confirm: bool = False) -> list[dict[str, Any]]:
    """Apply a previewed cascade to deliverables, internal_tasks, and milestones inside caller TX."""
    if preview.get("needs_confirmation") and not confirm:
        raise CascadeConfirmationRequired(preview)
    applied: list[dict[str, Any]] = []
    for ch in preview.get("changes") or []:
        kind = ch["kind"]
        ref_id = int(ch["id"])
        ns = date.fromisoformat(ch["new_start_on"])
        nd = date.fromisoformat(ch["new_due_on"])
        if kind == "deliverable":
            cur.execute("SELECT id, stage, due_at FROM deliverables WHERE id = %s FOR UPDATE", (ref_id,))
            drow = cur.fetchone()
            if not drow or drow["stage"] == "final_delivery":
                continue
            old_dt = drow.get("due_at")
            tod = old_dt.astimezone(DHAKA).time() if isinstance(old_dt, datetime) else time(18, 0)
            new_dt = datetime.combine(nd, tod, tzinfo=DHAKA)
            cur.execute(
                "UPDATE deliverables SET start_on = %s, due_at = %s, updated_at = NOW() WHERE id = %s",
                (ns, new_dt, ref_id),
            )
        elif kind == "internal_task":
            cur.execute(
                "UPDATE internal_tasks SET start_on = %s, due_on = %s, updated_at = NOW() WHERE id = %s",
                (ns, nd, ref_id),
            )
        elif kind == "milestone":
            cur.execute("UPDATE milestones SET due_on = %s WHERE id = %s", (nd, ref_id))
        else:
            continue
        log_audit("work_cascade_rescheduled", kind, ref_id, old_data={"due_on": ch["old_due_on"]}, new_data={"start_on": ch["new_start_on"], "due_on": ch["new_due_on"]}, actor_id=actor_id, cur=cur)
        applied.append(ch)
    return applied


def ensure_deliverable_checklist_for_round(cur: Any, deliverable_id: int, rev_round: int, template_id: int | None = None) -> list[dict[str, Any]]:
    """Materialize template items for `revision_round` if not already populated."""
    if template_id is None:
        cur.execute("SELECT checklist_template_id, deliverable_type FROM deliverables WHERE id = %s", (deliverable_id,))
        drow = cur.fetchone()
        if not drow:
            return []
        template_id = drow.get("checklist_template_id")
        if template_id is None:
            cur.execute("SELECT work_type_key FROM deliverables WHERE id = %s", (deliverable_id,))
            wt_row = cur.fetchone()
            if wt_row and wt_row.get("work_type_key"):
                cur.execute("SELECT checklist_template_id FROM work_types WHERE key = %s", (wt_row["work_type_key"],))
                wt = cur.fetchone()
                template_id = wt["checklist_template_id"] if wt else None
        if template_id is None and drow.get("deliverable_type"):
            cur.execute(
                "SELECT id FROM checklist_templates WHERE is_active = TRUE AND deliverable_type = %s ORDER BY id LIMIT 1",
                (drow["deliverable_type"],),
            )
            tpl = cur.fetchone()
            template_id = tpl["id"] if tpl else None
    if template_id:
        cur.execute("UPDATE deliverables SET checklist_template_id = COALESCE(checklist_template_id, %s) WHERE id = %s", (template_id, deliverable_id))
        cur.execute(
            """
            INSERT INTO deliverable_checklist_items
                (deliverable_id, template_item_id, pass_no, label, is_required, revision_round, sort_order)
            SELECT %s, cti.id, cti.pass_no, cti.label, cti.is_required, %s, cti.sort_order
            FROM checklist_template_items cti
            WHERE cti.template_id = %s
            ON CONFLICT (deliverable_id, template_item_id, revision_round) WHERE template_item_id IS NOT NULL DO NOTHING
            """,
            (deliverable_id, rev_round, template_id),
        )
    cur.execute(
        "SELECT * FROM deliverable_checklist_items WHERE deliverable_id = %s AND revision_round = %s ORDER BY pass_no, sort_order, id",
        (deliverable_id, rev_round),
    )
    return cur.fetchall()


def check_or_override_qc_gate(
    cur: Any,
    deliv: dict[str, Any],
    actor: dict[str, Any] | None,
    actor_id: int | None,
    from_stage: str,
    to_stage: str,
    override_reason: str = "",
) -> tuple[dict[str, Any], int] | None:
    """Enforce 3-pass QC checklist gate on internal_qc -> client_review with audited override."""
    if not (from_stage == "internal_qc" and to_stage == "client_review"):
        return None
    rev_round = int(deliv.get("revision_count") or 0)
    cur.execute(
        """
        SELECT id, label, pass_no FROM deliverable_checklist_items
        WHERE deliverable_id = %s AND revision_round = %s AND is_required = TRUE AND checked_at IS NULL
        ORDER BY pass_no, sort_order, id
        """,
        (deliv["id"], rev_round),
    )
    unchecked = cur.fetchall()
    if not unchecked:
        return None

    clean_reason = (override_reason or "").strip()
    if not clean_reason:
        return {
            "error": f"QC Gate blocked: {len(unchecked)} required checklist item(s) remain unchecked for revision round {rev_round}",
            "qc_blocked": True,
            "unchecked_items": unchecked,
        }, 422

    if not actor or not actor_id or not decide(actor, "production", "approve").allowed:
        return {"error": "QC Gate override requires production.approve permission"}, 403
    if len(clean_reason) < 15:
        return {"error": "QC override reason must be at least 15 characters"}, 400

    unchecked_ids = [int(u["id"]) for u in unchecked]
    cur.execute(
        """
        INSERT INTO deliverable_qc_overrides (deliverable_id, revision_round, unchecked_item_ids, reason, overridden_by)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (deliv["id"], rev_round, unchecked_ids, clean_reason, actor_id),
    )
    ov_id = cur.fetchone()["id"]
    log_audit(
        "deliverable_qc_overridden",
        "deliverable",
        deliv["id"],
        new_data={"override_id": ov_id, "revision_round": rev_round, "unchecked_item_ids": unchecked_ids, "reason": clean_reason},
        actor_id=actor_id,
        cur=cur,
    )
    return None


def update_board_rank(
    cur: Any,
    kind: str,
    item_id: int,
    before_id: int | None,
    after_id: int | None,
) -> Decimal:
    """Midpoint board ranking with automatic rebalance when adjacent gap < 1e-6."""
    tbl = "deliverables" if kind == "deliverable" else "internal_tasks"
    if kind not in ("deliverable", "internal_task"):
        raise ValueError("Invalid kind")

    def _fetch_rank(rid: int | None) -> Decimal | None:
        if rid is None:
            return None
        if tbl == "deliverables":
            cur.execute("SELECT board_rank FROM deliverables WHERE id = %s", (rid,))
        else:
            cur.execute("SELECT board_rank FROM internal_tasks WHERE id = %s", (rid,))
        row = cur.fetchone()
        return Decimal(str(row["board_rank"])) if (row and row.get("board_rank") is not None) else None

    def _rebalance_column() -> None:
        if tbl == "deliverables":
            cur.execute("SELECT id FROM deliverables ORDER BY board_rank NULLS LAST, id")
        else:
            cur.execute("SELECT id FROM internal_tasks ORDER BY board_rank NULLS LAST, id")
        all_ids = [int(r["id"]) for r in cur.fetchall()]
        for idx, oid in enumerate(all_ids, start=1):
            rk = Decimal(idx * 1000)
            if tbl == "deliverables":
                cur.execute("UPDATE deliverables SET board_rank = %s WHERE id = %s", (rk, oid))
            else:
                cur.execute("UPDATE internal_tasks SET board_rank = %s WHERE id = %s", (rk, oid))

    r_before = _fetch_rank(before_id)
    r_after = _fetch_rank(after_id)
    if (before_id is not None and r_before is None) or (after_id is not None and r_after is None):
        _rebalance_column()
        r_before = _fetch_rank(before_id)
        r_after = _fetch_rank(after_id)

    if r_before is not None and r_after is not None:
        if abs(r_after - r_before) < Decimal("0.000001"):
            _rebalance_column()
            r_before = _fetch_rank(before_id)
            r_after = _fetch_rank(after_id)
        new_rank = (r_before + r_after) / Decimal("2")
    elif r_before is not None:
        new_rank = r_before + Decimal("1000")
    elif r_after is not None:
        new_rank = r_after - Decimal("1000")
    else:
        new_rank = Decimal("1000")

    if tbl == "deliverables":
        cur.execute("UPDATE deliverables SET board_rank = %s, updated_at = NOW() WHERE id = %s", (new_rank, item_id))
    else:
        cur.execute("UPDATE internal_tasks SET board_rank = %s, updated_at = NOW() WHERE id = %s", (new_rank, item_id))
    return new_rank


def query_work_items(user: dict[str, Any], filters: dict[str, Any]) -> dict[str, Any]:
    """Single scoped query layer backing Board, List, Table, Gantt, and Calendar views (no SQL interpolation)."""
    pred_d, params_d = scope_sql(user, "production", "view", alias="d")
    delivs = query_all(
        f"""
        SELECT d.*, p.title AS project_title, p.pm_id, c.company_name AS client_name,
               e.full_name AS editor_name
        FROM deliverables d
        JOIN projects p ON p.id = d.project_id
        JOIN clients c ON c.id = d.client_id
        LEFT JOIN employees e ON e.id = d.assigned_editor_id
        WHERE {pred_d}
        ORDER BY d.board_rank NULLS LAST, d.due_at ASC NULLS LAST, d.id DESC
        LIMIT 500
        """,  # nosec B608  # pred_d comes from literal scope_sql allow-list; values bound
        params_d,
    )

    stage_f = (filters.get("stage") or "").strip()
    assignee_f = filters.get("assignee")
    client_f = filters.get("client")
    project_f = filters.get("project")
    priority_f = filters.get("priority")
    type_f = (filters.get("type") or "").strip().lower()
    due_from = (filters.get("due_from") or "").strip()
    due_to = (filters.get("due_to") or "").strip()
    q_txt = (filters.get("q") or "").strip().lower()
    sort_key = (filters.get("sort") or "rank").strip()
    group_by = (filters.get("group") or "stage").strip()

    items: list[dict[str, Any]] = []
    for d in delivs:
        due_d = d["due_at"].astimezone(DHAKA).date().isoformat() if isinstance(d.get("due_at"), datetime) else None
        start_d = d["start_on"].isoformat() if d.get("start_on") else due_d
        items.append({
            "kind": "deliverable",
            "id": int(d["id"]),
            "title": d["title"],
            "stage": d["stage"],
            "status": d["stage"],
            "priority": int(d.get("priority") or 3),
            "assignee_employee_id": d.get("assigned_editor_id"),
            "assignee_name": d.get("editor_name") or "Unassigned",
            "client_id": d.get("client_id"),
            "client_name": d.get("client_name") or "",
            "project_id": d.get("project_id"),
            "project_title": d.get("project_title") or "",
            "deliverable_type": d.get("deliverable_type") or "",
            "start_on": start_d,
            "due_on": due_d,
            "due_at": d["due_at"].isoformat() if d.get("due_at") else None,
            "sla_status": d.get("sla_status") or "on_track",
            "revision_count": int(d.get("revision_count") or 0),
            "included_revisions": int(d.get("included_revisions_snapshot") or 0),
            "estimated_hours": str(d.get("estimated_hours") or "0"),
            "logged_hours": str(d.get("logged_hours") or "0"),
            "board_rank": float(d["board_rank"]) if d.get("board_rank") is not None else float(d["id"] * 1000),
            "final_delivery": d["stage"] == "final_delivery",
        })

    if filters.get("include_tasks", True):
        dec = decide(user, "production", "view")
        if dec.allowed:
            emp_row = query_one("SELECT id FROM employees WHERE user_id = %s", (user["id"],))
            my_emp_id = emp_row["id"] if emp_row else -1
            if dec.scope == "all":
                tasks = query_all(
                    """
                    SELECT it.*, p.title AS project_title, c.id AS client_id, c.company_name AS client_name, e.full_name AS assignee_name
                    FROM internal_tasks it
                    LEFT JOIN projects p ON p.id = it.project_id
                    LEFT JOIN clients c ON c.id = p.client_id
                    LEFT JOIN employees e ON e.id = it.assignee_employee_id
                    ORDER BY it.board_rank NULLS LAST, it.due_on ASC NULLS LAST, it.id DESC
                    LIMIT 300
                    """
                )
            elif dec.scope == "own":
                tasks = query_all(
                    """
                    SELECT it.*, p.title AS project_title, c.id AS client_id, c.company_name AS client_name, e.full_name AS assignee_name
                    FROM internal_tasks it
                    LEFT JOIN projects p ON p.id = it.project_id
                    LEFT JOIN clients c ON c.id = p.client_id
                    LEFT JOIN employees e ON e.id = it.assignee_employee_id
                    WHERE it.assignee_employee_id = %s OR it.created_by = %s
                    ORDER BY it.board_rank NULLS LAST, it.due_on ASC NULLS LAST, it.id DESC
                    LIMIT 300
                    """,
                    (my_emp_id, user["id"]),
                )
            else:
                tasks = query_all(
                    """
                    SELECT it.*, p.title AS project_title, c.id AS client_id, c.company_name AS client_name, e.full_name AS assignee_name
                    FROM internal_tasks it
                    LEFT JOIN projects p ON p.id = it.project_id
                    LEFT JOIN clients c ON c.id = p.client_id
                    LEFT JOIN employees e ON e.id = it.assignee_employee_id
                    WHERE it.assignee_employee_id = %s OR p.pm_id = %s OR it.created_by = %s
                    ORDER BY it.board_rank NULLS LAST, it.due_on ASC NULLS LAST, it.id DESC
                    LIMIT 300
                    """,
                    (my_emp_id, user["id"], user["id"]),
                )
            for t_row in tasks:
                due_d = t_row["due_on"].isoformat() if t_row.get("due_on") else None
                start_d = t_row["start_on"].isoformat() if t_row.get("start_on") else due_d
                items.append({
                    "kind": "internal_task",
                    "id": int(t_row["id"]),
                    "title": t_row["title"],
                    "stage": t_row["status"],
                    "status": t_row["status"],
                    "priority": int(t_row.get("priority") or 3),
                    "assignee_employee_id": t_row.get("assignee_employee_id"),
                    "assignee_name": t_row.get("assignee_name") or "Unassigned",
                    "client_id": t_row.get("client_id"),
                    "client_name": t_row.get("client_name") or "",
                    "project_id": t_row.get("project_id"),
                    "project_title": t_row.get("project_title") or "",
                    "deliverable_type": "internal_task",
                    "start_on": start_d,
                    "due_on": due_d,
                    "due_at": due_d,
                    "sla_status": "on_track",
                    "revision_count": 0,
                    "included_revisions": 0,
                    "estimated_hours": str(round(float(t_row.get("estimate_minutes") or 0) / 60.0, 2)),
                    "logged_hours": "0",
                    "board_rank": float(t_row["board_rank"]) if t_row.get("board_rank") is not None else float(t_row["id"] * 1000),
                    "final_delivery": False,
                })

    filtered: list[dict[str, Any]] = []
    for it in items:
        if stage_f and it["stage"] != stage_f:
            continue
        if assignee_f and str(it.get("assignee_employee_id") or "") != str(assignee_f):
            continue
        if client_f and str(it.get("client_id") or "") != str(client_f):
            continue
        if project_f and str(it.get("project_id") or "") != str(project_f):
            continue
        if priority_f and str(it.get("priority") or "") != str(priority_f):
            continue
        if type_f and type_f not in (it.get("deliverable_type") or "").lower():
            continue
        if due_from and (not it.get("due_on") or it["due_on"] < due_from):
            continue
        if due_to and (not it.get("due_on") or it["due_on"] > due_to):
            continue
        if q_txt and q_txt not in (it["title"] + " " + it["client_name"] + " " + it["project_title"]).lower():
            continue
        filtered.append(it)

    sort_allow = {
        "rank": lambda x: (x["board_rank"], x["id"]),
        "due": lambda x: (x["due_on"] or "9999-12-31", x["id"]),
        "priority": lambda x: (x["priority"], x["due_on"] or "9999-12-31"),
        "title": lambda x: (x["title"].lower(), x["id"]),
    }
    filtered.sort(key=sort_allow.get(sort_key, sort_allow["rank"]))

    # Group helper for List view
    groups: dict[str, list[dict[str, Any]]] = {}
    for it in filtered:
        if group_by == "assignee":
            gk = it["assignee_name"]
        elif group_by == "client":
            gk = it["client_name"] or "Internal"
        elif group_by == "due_week":
            if it["due_on"]:
                dd = date.fromisoformat(it["due_on"])
                gk = f"{dd.isocalendar().year}-W{dd.isocalendar().week:02d}"
            else:
                gk = "No Due Date"
        else:
            gk = it["stage"]
        groups.setdefault(gk, []).append(it)

    deps = query_all("SELECT * FROM task_dependencies ORDER BY id LIMIT 1000")
    return {"items": filtered, "groups": groups, "dependencies": deps}


def start_timer(
    employee_id: int,
    actor_id: int,
    *,
    deliverable_id: int | None = None,
    internal_task_id: int | None = None,
    subtask_id: int | None = None,
    is_billable: bool = True,
    note: str = "",
) -> dict[str, Any]:
    """Start a single running timer per employee (uq_time_entries_one_running enforces uniqueness under concurrency)."""
    if deliverable_id is not None and internal_task_id is not None:
        raise ValueError("Specify either deliverable_id or internal_task_id, not both")
    try:
        with db_cursor(commit=True) as cur:
            if subtask_id is not None:
                cur.execute("SELECT deliverable_id, internal_task_id FROM deliverable_subtasks WHERE id = %s", (subtask_id,))
                srow = cur.fetchone()
                if not srow:
                    raise ValueError("Subtask not found")
                if deliverable_id is None and srow.get("deliverable_id") is not None:
                    deliverable_id = int(srow["deliverable_id"])
                if internal_task_id is None and srow.get("internal_task_id") is not None:
                    internal_task_id = int(srow["internal_task_id"])
                if deliverable_id is None:
                    raise ValueError("Subtask timer requires a parent deliverable")
            cur.execute(
                """
                INSERT INTO time_entries
                    (employee_id, deliverable_id, internal_task_id, subtask_id, started_at, ended_at, source, is_billable, note, status, created_by)
                VALUES (%s, %s, %s, %s, NOW(), NULL, 'timer', %s, %s, 'active', %s)
                RETURNING *
                """,
                (employee_id, deliverable_id, internal_task_id, subtask_id, bool(is_billable), (note or "")[:500], actor_id),
            )
            row = cur.fetchone()
            log_audit(
                "timer_started",
                "time_entry",
                row["id"],
                new_data={"employee_id": employee_id, "deliverable_id": deliverable_id, "internal_task_id": internal_task_id, "subtask_id": subtask_id},
                actor_id=actor_id,
                cur=cur,
            )
            return row
    except pg_errors.UniqueViolation as exc:
        raise TimerConflictError("An active timer is already running for this employee") from exc


def auto_stop_employee_timer(
    cur: Any,
    employee_id: int,
    actor_id: int | None,
    *,
    end_at: datetime | None = None,
    deliverable_id: int | None = None,
    auto_stopped: bool = True,
    reason: str = "auto_stopped",
) -> dict[str, Any] | None:
    """Stop active running timer for employee inside caller TX; returns stopped row or None."""
    if deliverable_id is not None:
        cur.execute(
            "SELECT * FROM time_entries WHERE employee_id = %s AND deliverable_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
            (employee_id, deliverable_id),
        )
    else:
        cur.execute(
            "SELECT * FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
            (employee_id,),
        )
    row = cur.fetchone()
    if not row:
        return None
    target_end = end_at or utc_now()
    max_end = row["started_at"] + timedelta(hours=16)
    end_ts = min(target_end, max_end)
    if end_ts <= row["started_at"]:
        end_ts = row["started_at"] + timedelta(seconds=1)
    cur.execute(
        "UPDATE time_entries SET ended_at = %s, auto_stopped = %s WHERE id = %s RETURNING *",
        (end_ts, bool(auto_stopped), row["id"]),
    )
    stopped = cur.fetchone()
    if stopped.get("deliverable_id") and stopped.get("duration_seconds"):
        hrs = (Decimal(int(stopped["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
        cur.execute("UPDATE deliverables SET logged_hours = logged_hours + %s WHERE id = %s", (hrs, stopped["deliverable_id"]))
    log_audit(
        "timer_auto_stopped" if auto_stopped else "timer_stopped",
        "time_entry",
        stopped["id"],
        new_data={"reason": reason, "auto_stopped": bool(auto_stopped), "duration_seconds": stopped.get("duration_seconds")},
        actor_id=actor_id,
        cur=cur,
    )
    return stopped


def stop_deliverable_running_timers(cur: Any, deliverable_id: int, actor_id: int | None, *, reason: str = "status_changed") -> list[dict[str, Any]]:
    """Stop any running timers attached to `deliverable_id` inside caller TX."""
    cur.execute(
        "SELECT id, employee_id, started_at FROM time_entries WHERE deliverable_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
        (deliverable_id,),
    )
    rows = cur.fetchall()
    stopped_list: list[dict[str, Any]] = []
    now_utc = utc_now()
    for r in rows:
        max_end = r["started_at"] + timedelta(hours=16)
        end_ts = min(now_utc, max_end)
        if end_ts <= r["started_at"]:
            end_ts = r["started_at"] + timedelta(seconds=1)
        cur.execute(
            "UPDATE time_entries SET ended_at = %s, auto_stopped = TRUE WHERE id = %s RETURNING *",
            (end_ts, r["id"]),
        )
        stopped = cur.fetchone()
        if stopped.get("duration_seconds"):
            hrs = (Decimal(int(stopped["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
            cur.execute("UPDATE deliverables SET logged_hours = logged_hours + %s WHERE id = %s", (hrs, deliverable_id))
        log_audit(
            "timer_auto_stopped",
            "time_entry",
            stopped["id"],
            new_data={"reason": reason, "auto_stopped": True, "duration_seconds": stopped.get("duration_seconds")},
            actor_id=actor_id,
            cur=cur,
        )
        stopped_list.append(stopped)
    return stopped_list


def auto_start_deliverable_timer(cur: Any, deliverable_id: int, employee_id: int, actor_id: int) -> dict[str, Any]:
    """Auto-start timer on `deliverable_id` for `employee_id`, stopping any previous running timer on another task."""
    cur.execute(
        "SELECT * FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
        (employee_id,),
    )
    existing = cur.fetchone()
    if existing:
        if existing.get("deliverable_id") == deliverable_id:
            return existing
        auto_stop_employee_timer(cur, employee_id, actor_id, auto_stopped=True, reason="switched_deliverable")
    cur.execute(
        """
        INSERT INTO time_entries (employee_id, deliverable_id, started_at, ended_at, source, is_billable, note, status, created_by)
        VALUES (%s, %s, NOW(), NULL, 'auto', TRUE, 'Auto-started on active status', 'active', %s)
        RETURNING *
        """,
        (employee_id, deliverable_id, actor_id),
    )
    row = cur.fetchone()
    log_audit(
        "timer_auto_started",
        "time_entry",
        row["id"],
        new_data={"employee_id": employee_id, "deliverable_id": deliverable_id},
        actor_id=actor_id,
        cur=cur,
    )
    return row


def execute_time_entry_replace(
    cur: Any,
    old_entry: dict[str, Any],
    *,
    started_at: datetime,
    ended_at: datetime,
    deliverable_id: int | None,
    internal_task_id: int | None,
    subtask_id: int | None,
    is_billable: bool,
    note: str,
    reason: str,
    actor_id: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically void `old_entry` and insert replacement row linked by `replaces_entry_id`."""
    if ended_at <= started_at:
        raise ValueError("ended_at must be after started_at")
    if (ended_at - started_at) > timedelta(hours=16):
        raise ValueError("Time entry cannot exceed 16 hours")
    if ended_at > utc_now() + timedelta(minutes=2):
        raise ValueError("Time entry cannot end in the future")
    if deliverable_id is not None and internal_task_id is not None:
        raise ValueError("Specify either deliverable_id or internal_task_id, not both")
    if subtask_id is not None and deliverable_id is None:
        raise ValueError("subtask_id requires deliverable_id")

    cur.execute(
        "UPDATE time_entries SET status = 'voided', voided_reason = %s WHERE id = %s AND status = 'active' RETURNING *",
        (reason[:500], old_entry["id"]),
    )
    voided = cur.fetchone()
    if not voided:
        raise ValueError("Time entry is already voided")

    if voided.get("deliverable_id") and voided.get("duration_seconds"):
        old_hrs = (Decimal(int(voided["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
        cur.execute("UPDATE deliverables SET logged_hours = GREATEST(0, logged_hours - %s) WHERE id = %s", (old_hrs, voided["deliverable_id"]))

    src = old_entry.get("source") if old_entry.get("source") in ("timer", "manual", "auto") else "manual"
    cur.execute(
        """
        INSERT INTO time_entries
            (employee_id, deliverable_id, internal_task_id, subtask_id, started_at, ended_at,
             source, is_billable, note, status, replaces_entry_id, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
        RETURNING *
        """,
        (
            old_entry["employee_id"],
            deliverable_id,
            internal_task_id,
            subtask_id,
            started_at,
            ended_at,
            src,
            bool(is_billable),
            (note or "")[:500],
            old_entry["id"],
            actor_id,
        ),
    )
    replaced = cur.fetchone()
    if deliverable_id and replaced.get("duration_seconds"):
        new_hrs = (Decimal(int(replaced["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
        cur.execute("UPDATE deliverables SET logged_hours = logged_hours + %s WHERE id = %s", (new_hrs, deliverable_id))

    log_audit(
        "time_entry_edited",
        "time_entry",
        replaced["id"],
        old_data={
            "id": old_entry["id"],
            "started_at": old_entry["started_at"].isoformat(),
            "ended_at": old_entry["ended_at"].isoformat() if old_entry.get("ended_at") else None,
            "is_billable": old_entry.get("is_billable"),
            "note": old_entry.get("note"),
        },
        new_data={
            "id": replaced["id"],
            "replaces_entry_id": old_entry["id"],
            "started_at": started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "is_billable": bool(is_billable),
            "reason": reason,
        },
        actor_id=actor_id,
        cur=cur,
    )
    return voided, replaced


def stop_timer(employee_id: int, actor_id: int, *, entry_id: int | None = None, note: str | None = None) -> dict[str, Any]:
    """Stop active running timer for employee and sync deliverable logged_hours if targeted."""
    with db_cursor(commit=True) as cur:
        if entry_id is not None:
            cur.execute(
                "SELECT * FROM time_entries WHERE id = %s AND employee_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
                (entry_id, employee_id),
            )
        else:
            cur.execute(
                "SELECT * FROM time_entries WHERE employee_id = %s AND ended_at IS NULL AND status = 'active' FOR UPDATE",
                (employee_id,),
            )
        row = cur.fetchone()
        if not row:
            raise LookupError("No running timer found")
        now_utc = utc_now()
        max_end = row["started_at"] + timedelta(hours=16)
        end_ts = min(now_utc, max_end)
        if end_ts <= row["started_at"]:
            end_ts = row["started_at"] + timedelta(seconds=1)
        new_note = row["note"] if note is None else (note or "")[:500]
        cur.execute(
            "UPDATE time_entries SET ended_at = %s, note = %s WHERE id = %s RETURNING *",
            (end_ts, new_note, row["id"]),
        )
        stopped = cur.fetchone()
        if stopped.get("deliverable_id") and stopped.get("duration_seconds"):
            hrs = (Decimal(int(stopped["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
            cur.execute("UPDATE deliverables SET logged_hours = logged_hours + %s WHERE id = %s", (hrs, stopped["deliverable_id"]))
        log_audit("timer_stopped", "time_entry", stopped["id"], new_data={"duration_seconds": stopped.get("duration_seconds")}, actor_id=actor_id, cur=cur)
        return stopped


def create_manual_time_entry(
    employee_id: int,
    actor_id: int,
    started_at: datetime,
    ended_at: datetime,
    *,
    deliverable_id: int | None = None,
    internal_task_id: int | None = None,
    subtask_id: int | None = None,
    is_billable: bool = True,
    note: str = "",
) -> dict[str, Any]:
    if ended_at <= started_at:
        raise ValueError("ended_at must be after started_at")
    if (ended_at - started_at) > timedelta(hours=16):
        raise ValueError("Time entry cannot exceed 16 hours")
    if ended_at > utc_now() + timedelta(minutes=2):
        raise ValueError("Time entry cannot end in the future")
    with db_cursor(commit=True) as cur:
        if subtask_id is not None:
            cur.execute("SELECT deliverable_id, internal_task_id FROM deliverable_subtasks WHERE id = %s", (subtask_id,))
            srow = cur.fetchone()
            if not srow:
                raise ValueError("Subtask not found")
            if deliverable_id is None and srow.get("deliverable_id") is not None:
                deliverable_id = int(srow["deliverable_id"])
            if internal_task_id is None and srow.get("internal_task_id") is not None:
                internal_task_id = int(srow["internal_task_id"])
            if deliverable_id is None:
                raise ValueError("Subtask time entry requires a parent deliverable")
        cur.execute(
            """
            INSERT INTO time_entries
                (employee_id, deliverable_id, internal_task_id, subtask_id, started_at, ended_at, source, is_billable, note, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, 'manual', %s, %s, 'active', %s)
            RETURNING *
            """,
            (employee_id, deliverable_id, internal_task_id, subtask_id, started_at, ended_at, bool(is_billable), (note or "")[:500], actor_id),
        )
        row = cur.fetchone()
        if deliverable_id and row.get("duration_seconds"):
            hrs = (Decimal(int(row["duration_seconds"])) / Decimal("3600")).quantize(Decimal("0.01"))
            cur.execute("UPDATE deliverables SET logged_hours = logged_hours + %s WHERE id = %s", (hrs, deliverable_id))
        log_audit("time_entry_manual", "time_entry", row["id"], new_data={"duration_seconds": row.get("duration_seconds"), "subtask_id": subtask_id}, actor_id=actor_id, cur=cur)
        return row


def compute_time_in_status(deliverable_id: int | None = None) -> dict[str, Any]:
    """Compute per-stage p50 and p90 duration seconds from v_deliverable_time_in_status."""
    if deliverable_id is not None:
        rows = query_all(
            "SELECT * FROM v_deliverable_time_in_status WHERE deliverable_id = %s ORDER BY entered_at",
            (deliverable_id,),
        )
    else:
        rows = query_all("SELECT * FROM v_deliverable_time_in_status ORDER BY stage, seconds_in_stage")

    by_stage: dict[str, list[int]] = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(max(0, int(r["seconds_in_stage"] or 0)))

    def _pct(vals: list[int], q: float) -> int:
        if not vals:
            return 0
        s = sorted(vals)
        idx = min(len(s) - 1, max(0, int(math.ceil(q * len(s))) - 1))
        return s[idx]

    summary = [
        {"stage": st, "count": len(vals), "p50_seconds": _pct(vals, 0.50), "p90_seconds": _pct(vals, 0.90)}
        for st, vals in by_stage.items()
    ]
    return {"stages": summary, "rows": rows if deliverable_id is not None else []}


def instantiate_work_template(cur: Any, template_id: int, project_id: int, start_date: date, actor_id: int) -> dict[str, Any]:
    """Instantiate a work_template into milestones, deliverables, internal_tasks, subtasks, checklists & dependencies atomically."""
    cur.execute("SELECT * FROM work_templates WHERE id = %s AND is_active = TRUE", (template_id,))
    tpl = cur.fetchone()
    if not tpl:
        raise LookupError("Work template not found or inactive")
    cur.execute("SELECT id, client_id FROM projects WHERE id = %s", (project_id,))
    proj = cur.fetchone()
    if not proj:
        raise LookupError("Project not found")
    holidays = load_holiday_dates(cur)
    cur.execute("SELECT * FROM work_template_items WHERE template_id = %s ORDER BY sort_order, id", (template_id,))
    tpl_items = cur.fetchall()

    created_refs: dict[str, tuple[str, int]] = {}
    counts = {"milestone": 0, "deliverable": 0, "internal_task": 0, "subtask": 0}
    for it in tpl_items:
        kind = it["item_kind"]
        if kind == "subtask":
            continue
        item_start = add_working_days(start_date, int(it["offset_working_days"] or 0), holidays)
        item_due = add_working_days(item_start, max(0, int(it["duration_working_days"] or 1) - 1), holidays)
        if kind == "milestone":
            cur.execute(
                "INSERT INTO milestones (project_id, title, due_on, created_by) VALUES (%s, %s, %s, %s) RETURNING id",
                (project_id, it["title"], item_due, actor_id),
            )
            new_id = cur.fetchone()["id"]
        elif kind == "deliverable":
            due_dt = datetime.combine(item_due, time(18, 0), tzinfo=DHAKA)
            cur.execute(
                """
                INSERT INTO deliverables
                    (project_id, client_id, title, deliverable_type, estimated_hours, start_on, due_at, checklist_template_id, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                RETURNING id
                """,
                (project_id, proj["client_id"], it["title"], it.get("deliverable_type") or "YouTube Video", it["estimated_hours"], item_start, due_dt, it.get("checklist_template_id")),
            )
            new_id = cur.fetchone()["id"]
            if it.get("checklist_template_id"):
                ensure_deliverable_checklist_for_round(cur, new_id, 0, it["checklist_template_id"])
        else:
            cur.execute(
                """
                INSERT INTO internal_tasks (project_id, title, start_on, due_on, estimate_minutes, created_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (project_id, it["title"], item_start, item_due, int(float(it["estimated_hours"] or 0) * 60), actor_id),
            )
            new_id = cur.fetchone()["id"]
        created_refs[it["item_key"]] = (kind, int(new_id))
        counts[kind] += 1

    # Subtasks
    for it in tpl_items:
        if it["item_kind"] != "subtask":
            continue
        parent = created_refs.get(it.get("parent_item_key") or "")
        if not parent:
            continue
        p_kind, p_id = parent
        if p_kind == "deliverable":
            cur.execute("INSERT INTO deliverable_subtasks (deliverable_id, title, sort_order, created_by) VALUES (%s, %s, %s, %s)", (p_id, it["title"], it["sort_order"], actor_id))
            counts["subtask"] += 1
        elif p_kind == "internal_task":
            cur.execute("INSERT INTO deliverable_subtasks (internal_task_id, title, sort_order, created_by) VALUES (%s, %s, %s, %s)", (p_id, it["title"], it["sort_order"], actor_id))
            counts["subtask"] += 1

    # Dependencies
    for it in tpl_items:
        blocked = created_refs.get(it["item_key"])
        if not blocked:
            continue
        for dep_key in (it.get("depends_on_item_keys") or []):
            blocker = created_refs.get(dep_key)
            if blocker and blocker != blocked:
                cur.execute(
                    """
                    INSERT INTO task_dependencies (blocker_kind, blocker_id, blocked_kind, blocked_id, lag_working_days, created_by)
                    VALUES (%s, %s, %s, %s, 0, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (blocker[0], blocker[1], blocked[0], blocked[1], actor_id),
                )

    log_audit("work_template_instantiated", "project", project_id, new_data={"template_id": template_id, "counts": counts, "refs": list(created_refs.keys())}, actor_id=actor_id, cur=cur)
    return {"counts": counts, "refs": {k: {"kind": v[0], "id": v[1]} for k, v in created_refs.items()}}


def run_time_entry_guard() -> dict[str, Any]:
    """Worker job: auto-stop any active timer running >= 12 hours and notify owner & employee."""
    stopped_cnt = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT te.*, e.full_name, e.user_id
            FROM time_entries te
            JOIN employees e ON e.id = te.employee_id
            WHERE te.ended_at IS NULL AND te.status = 'active'
              AND te.started_at <= NOW() - INTERVAL '12 hours'
            FOR UPDATE OF te
            """
        )
        rows = cur.fetchall()
        for r in rows:
            end_ts = r["started_at"] + timedelta(hours=12)
            cur.execute("UPDATE time_entries SET ended_at = %s, auto_stopped = TRUE WHERE id = %s", (end_ts, r["id"]))
            if r.get("deliverable_id"):
                cur.execute("UPDATE deliverables SET logged_hours = logged_hours + 12.00 WHERE id = %s", (r["deliverable_id"],))
            stopped_cnt += 1
            cur.execute(
                "INSERT INTO notifications (role_code, title, body, link, severity) VALUES ('owner', %s, %s, '/time', 'warn')",
                ("Timer Auto-Stopped at 12h Cap", f"Timer #{r['id']} for {r['full_name']} reached 12 hours and was stopped automatically."),
            )
            if r.get("user_id"):
                cur.execute(
                    "INSERT INTO notifications (user_id, title, body, link, severity) VALUES (%s, %s, %s, '/time', 'warn')",
                    (r["user_id"], "Your Timer Was Auto-Stopped", "Running timer exceeded 12 hours and was automatically stopped."),
                )
    return {"stopped": stopped_cnt}


def run_running_timer_nudges(now_utc: datetime | None = None) -> int:
    """Worker job: at 19:00 and 21:00 Asia/Dhaka, nudge employees with a still-running timer (idempotent per slot)."""
    now = now_utc or utc_now()
    local_dt = now.astimezone(DHAKA)
    if local_dt.hour >= 21:
        slot = "21:00"
    elif local_dt.hour >= 19:
        slot = "19:00"
    else:
        return 0

    day_iso = local_dt.date().isoformat()
    sent = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT te.id, te.started_at, e.user_id, e.full_name
            FROM time_entries te
            JOIN employees e ON e.id = te.employee_id
            WHERE te.ended_at IS NULL AND te.status = 'active'
              AND e.user_id IS NOT NULL AND te.started_at <= %s
            """,
            (now,),
        )
        rows = cur.fetchall()
        for r in rows:
            nudge_link = f"/time?timer={r['id']}&nudge={day_iso}-{slot}"
            cur.execute(
                "SELECT 1 FROM notifications WHERE user_id = %s AND link = %s LIMIT 1",
                (r["user_id"], nudge_link),
            )
            if cur.fetchone():
                continue
            cur.execute(
                """
                INSERT INTO notifications (user_id, title, body, link, severity)
                VALUES (%s, %s, %s, %s, 'warn')
                """,
                (
                    r["user_id"],
                    f"Timer still running ({slot})",
                    "Still working? This counts toward overtime.",
                    nudge_link,
                ),
            )
            sent += 1
    return sent
