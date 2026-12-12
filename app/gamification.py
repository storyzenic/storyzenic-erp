"""ERP v3 Phase 2 Gamification Engine: Points Ledger, Revision Cause, Tiers, Disputes & Leaderboard."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import os
from typing import Any

from psycopg.types.json import Jsonb

from app.audit import log_audit, push_notification
from app.db import db_cursor, query_one
from app.settings_engine import get_setting
from app.utils import DHAKA_TZ, UTC_TZ, today_dhaka, utc_now

logger = logging.getLogger("storyzenic.gamification")

_VALID_MODES = ("off", "shadow", "on")
REVISION_CAUSES = frozenset({"editor_error", "client_change", "scope_change", "technical", "other"})


def gamification_mode() -> str:
    """Return 'off' (default), 'shadow', or 'on' from GAMIFICATION_ENGINE env var."""
    mode = os.environ.get("GAMIFICATION_ENGINE", "off").strip().lower()
    return mode if mode in _VALID_MODES else "off"


def is_gamification_active() -> bool:
    """True when GAMIFICATION_ENGINE is 'shadow' or 'on' (compute & display points)."""
    return gamification_mode() in ("shadow", "on")


def is_gamification_payroll_enabled() -> bool:
    """True only when GAMIFICATION_ENGINE is 'on' (write payroll incentive lines)."""
    return gamification_mode() == "on"


def payable_points_only() -> bool:
    """True when only awards created AND confirmed in 'on' mode count (shadow awards are dry-run, ADR-051)."""
    return gamification_mode() == "on"


def format_points(val: Decimal | int | float | str | None) -> str:
    """Format points cleanly: '62' for whole numbers, '62.5' / '62.25' when fractional."""
    try:
        dec = Decimal(str(val if val is not None else "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return "0"
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


def month_utc_bounds(month_key: str) -> tuple[date, date, datetime, datetime]:
    """Return (month_start, month_end, start_utc, end_exclusive_utc) in Asia/Dhaka."""
    year_s, month_s = month_key.split("-", 1)
    y, m = int(year_s), int(month_s)
    m_start = date(y, m, 1)
    m_end = date(y, m, monthrange(y, m)[1])
    start_utc = datetime.combine(m_start, time(0, 0), tzinfo=DHAKA_TZ).astimezone(UTC_TZ)
    end_utc = datetime.combine(m_end + timedelta(days=1), time(0, 0), tzinfo=DHAKA_TZ).astimezone(UTC_TZ)
    return m_start, m_end, start_utc, end_utc


def _q2(val: Any) -> Decimal:
    return Decimal(str(val if val is not None else "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def resolve_employee_scheme(cur: Any, employee_id: int, as_of: date) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return (scheme_row, tiers_asc) for employee_id as of date, using custom scheme if present else default."""
    cur.execute(
        """
        SELECT * FROM incentive_schemes
        WHERE employee_id = %s AND is_active = TRUE AND effective_from <= %s
        ORDER BY effective_from DESC, id DESC
        LIMIT 1
        """,
        (employee_id, as_of),
    )
    scheme = cur.fetchone()
    if scheme is None:
        cur.execute(
            """
            SELECT * FROM incentive_schemes
            WHERE employee_id IS NULL AND is_active = TRUE AND effective_from <= %s
            ORDER BY effective_from DESC, id DESC
            LIMIT 1
            """,
            (as_of,),
        )
        scheme = cur.fetchone()
    if scheme is None:
        return None, []
    cur.execute(
        """
        SELECT id, scheme_id, tier_number, label, min_points, amount_bdt
        FROM incentive_tiers
        WHERE scheme_id = %s
        ORDER BY min_points ASC, tier_number ASC
        """,
        (scheme["id"],),
    )
    return scheme, cur.fetchall()


def compute_tier_for_points(tiers: list[dict[str, Any]], total_points: Decimal) -> tuple[dict[str, Any] | None, dict[str, Any] | None, Decimal | None]:
    """Return (reached_tier, next_tier, points_to_next) for a sorted ascending list of tiers."""
    pts = _q2(total_points)
    reached: dict[str, Any] | None = None
    next_tier: dict[str, Any] | None = None
    for t_row in tiers:
        min_p = _q2(t_row["min_points"])
        if pts >= min_p:
            reached = t_row
        elif next_tier is None:
            next_tier = t_row
    points_to_next = (_q2(next_tier["min_points"]) - pts) if next_tier is not None else None
    return reached, next_tier, points_to_next


def _insert_award_event(
    cur: Any,
    award_id: int,
    event_type: str,
    from_state: str | None,
    to_state: str,
    *,
    actor_user_id: int | None = None,
    revision_id: int | None = None,
    revision_cause: str | None = None,
    reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> None:
    cur.execute(
        """
        INSERT INTO point_award_events (
            point_award_id, event_type, from_state, to_state,
            actor_user_id, revision_id, revision_cause, reason, metadata_json
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            award_id,
            event_type,
            from_state,
            to_state,
            actor_user_id,
            revision_id,
            revision_cause,
            reason[:500],
            Jsonb(metadata or {}),
        ),
    )


def _create_provisional_award(
    cur: Any,
    *,
    employee_id: int,
    source_kind: str,
    source_id: int,
    deliverable_id: int | None,
    work_type_key: str | None,
    points: Decimal,
    delivered_at: datetime,
    actor_user_id: int | None,
    reason: str,
) -> dict[str, Any] | None:
    """Insert a provisional award once per (source_kind, source_id) (R1, R2, R3, R4)."""
    pts = _q2(points)
    if pts <= Decimal("0.00"):
        return None
    # R2: Never award a second time for the same deliverable or subtask (even if reassigned).
    cur.execute(
        "SELECT id FROM point_awards WHERE source_kind = %s AND source_id = %s LIMIT 1",
        (source_kind, source_id),
    )
    if cur.fetchone():
        return None
    cur.execute(
        """
        INSERT INTO point_awards (
            employee_id, source_kind, source_id, deliverable_id, work_type_key,
            points, state, delivered_at, created_engine_mode
        )
        VALUES (%s, %s, %s, %s, %s, %s, 'provisional', %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING *
        """,
        (employee_id, source_kind, source_id, deliverable_id, work_type_key, pts, delivered_at, gamification_mode()),
    )
    aw = cur.fetchone()
    if not aw:
        return None
    _insert_award_event(
        cur,
        int(aw["id"]),
        "awarded_provisional",
        None,
        "provisional",
        actor_user_id=actor_user_id,
        reason=reason,
        metadata={"source_kind": source_kind, "source_id": source_id, "work_type_key": work_type_key},
    )
    return aw


def _add_payable_copy(cur: Any, dry_run_award_id: int, confirmed_at: datetime, actor_user_id: int | None) -> int | None:
    """Pay work once when it was delivered in shadow and confirmed after go-live (ADR-052).

    The dry-run award stays as it is and can never pay, so a confirmed copy tagged 'on' is added for the same work.
    Does nothing outside 'on', for awards already created in 'on', and when the work has a payable award.
    """
    if not payable_points_only():
        return None
    cur.execute(
        """
        INSERT INTO point_awards (
            employee_id, source_kind, source_id, deliverable_id, work_type_key, points, state,
            delivered_at, confirmed_at, created_engine_mode, confirmed_engine_mode
        )
        SELECT pa.employee_id, pa.source_kind, pa.source_id, pa.deliverable_id, pa.work_type_key, pa.points, 'confirmed',
               pa.delivered_at, %s, 'on', 'on'
        FROM point_awards pa
        WHERE pa.id = %s AND pa.source_kind <> 'adjustment' AND pa.created_engine_mode IS DISTINCT FROM 'on'
          AND NOT EXISTS (
              SELECT 1 FROM point_awards live
              WHERE live.source_kind = pa.source_kind AND live.source_id = pa.source_id AND live.created_engine_mode = 'on'
          )
        ON CONFLICT DO NOTHING
        RETURNING id
        """,
        (confirmed_at, dry_run_award_id),
    )
    row = cur.fetchone()
    if not row:
        return None
    _insert_award_event(
        cur,
        int(row["id"]),
        "confirmed",
        None,
        "confirmed",
        actor_user_id=actor_user_id,
        reason="Delivered during the dry run and completed after go-live",
        metadata={"dry_run_award_id": dry_run_award_id},
    )
    return int(row["id"])


def on_deliverable_delivered(
    cur: Any,
    deliv: dict[str, Any],
    actor_user_id: int | None,
    *,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Award provisional points on first move into delivered (R1, R2, R3, R4)."""
    if not is_gamification_active():
        return []
    ts = now_utc or utc_now()
    deliv_id = int(deliv["id"])
    created: list[dict[str, Any]] = []

    emp_id = deliv.get("assigned_editor_id")
    wt_key = (deliv.get("work_type_key") or "long_form").strip().lower()
    if emp_id:
        cur.execute("SELECT key, points FROM work_types WHERE key = %s", (wt_key,))
        wt = cur.fetchone()
        pts = _q2(wt["points"]) if wt else Decimal("0.00")
        aw = _create_provisional_award(
            cur,
            employee_id=int(emp_id),
            source_kind="deliverable",
            source_id=deliv_id,
            deliverable_id=deliv_id,
            work_type_key=wt_key,
            points=pts,
            delivered_at=ts,
            actor_user_id=actor_user_id,
            reason=f"Delivered deliverable #{deliv_id} ({wt_key})",
        )
        if aw:
            created.append(aw)

    # R4: Typed subtasks that are already 'done' at delivery earn their points provisionally.
    cur.execute(
        """
        SELECT ds.id, ds.assignee_employee_id, ds.subtask_type_key, ds.points_override, st.points AS type_points
        FROM deliverable_subtasks ds
        JOIN subtask_types st ON st.key = ds.subtask_type_key
        WHERE ds.deliverable_id = %s
          AND ds.status = 'done'
          AND ds.subtask_type_key IS NOT NULL
          AND ds.assignee_employee_id IS NOT NULL
        ORDER BY ds.id
        """,
        (deliv_id,),
    )
    for sub in cur.fetchall():
        sub_pts = _q2(sub["points_override"] if sub.get("points_override") is not None else sub["type_points"])
        aw = _create_provisional_award(
            cur,
            employee_id=int(sub["assignee_employee_id"]),
            source_kind="subtask",
            source_id=int(sub["id"]),
            deliverable_id=deliv_id,
            work_type_key=sub["subtask_type_key"],
            points=sub_pts,
            delivered_at=ts,
            actor_user_id=actor_user_id,
            reason=f"Subtask #{sub['id']} ({sub['subtask_type_key']}) done on delivery",
        )
        if aw:
            created.append(aw)

    return created


def on_subtask_done(cur: Any, subtask: dict[str, Any], actor_user_id: int | None) -> dict[str, Any] | None:
    """If a typed subtask is marked done while parent deliverable is already delivered, award provisionally (R4)."""
    if not is_gamification_active():
        return None
    if subtask.get("status") != "done" or not subtask.get("deliverable_id"):
        return None
    if not subtask.get("subtask_type_key") or not subtask.get("assignee_employee_id"):
        return None
    cur.execute("SELECT id, status FROM deliverables WHERE id = %s", (subtask["deliverable_id"],))
    deliv = cur.fetchone()
    if not deliv or deliv["status"] != "delivered":
        return None
    cur.execute("SELECT points FROM subtask_types WHERE key = %s", (subtask["subtask_type_key"],))
    st = cur.fetchone()
    sub_pts = _q2(subtask["points_override"] if subtask.get("points_override") is not None else (st["points"] if st else 0))
    return _create_provisional_award(
        cur,
        employee_id=int(subtask["assignee_employee_id"]),
        source_kind="subtask",
        source_id=int(subtask["id"]),
        deliverable_id=int(deliv["id"]),
        work_type_key=subtask["subtask_type_key"],
        points=sub_pts,
        delivered_at=utc_now(),
        actor_user_id=actor_user_id,
        reason=f"Subtask #{subtask['id']} ({subtask['subtask_type_key']}) done while delivered",
    )


def normalize_fault_scope(
    cur: Any,
    deliv_id: int,
    cause: str,
    raw_fault_scope: Any,
) -> dict[str, Any]:
    """Normalize fault_scope JSONB (`{"main": bool, "subtask_ids": [int, ...]}`) for R5."""
    if cause != "editor_error":
        return {"main": False, "subtask_ids": []}
    if not isinstance(raw_fault_scope, dict):
        return {"main": True, "subtask_ids": []}
    main_flag = bool(raw_fault_scope.get("main", True))
    raw_ids = raw_fault_scope.get("subtask_ids") or []
    sub_ids: list[int] = []
    if isinstance(raw_ids, list) and raw_ids:
        parsed: list[int] = []
        for x in raw_ids:
            try:
                parsed.append(int(x))
            except (TypeError, ValueError):
                continue
        if parsed:
            cur.execute(
                "SELECT id FROM deliverable_subtasks WHERE deliverable_id = %s AND id = ANY(%s) ORDER BY id",
                (deliv_id, parsed),
            )
            sub_ids = [int(r["id"]) for r in cur.fetchall()]
    if not main_flag and not sub_ids:
        main_flag = True
    return {"main": main_flag, "subtask_ids": sub_ids}


def validate_revision_cause_actor(
    cur: Any,
    deliv: dict[str, Any],
    actor_user_id: int | None,
) -> tuple[dict[str, Any], int] | None:
    """Enforce R11: cause_set_by cannot be an employee whose points on this task are affected."""
    if actor_user_id is None:
        return None
    deliv_id = int(deliv["id"])
    emp_ids: set[int] = set()
    if deliv.get("assigned_editor_id"):
        emp_ids.add(int(deliv["assigned_editor_id"]))
    cur.execute(
        "SELECT DISTINCT employee_id FROM point_awards WHERE deliverable_id = %s AND state = 'provisional'",
        (deliv_id,),
    )
    for r in cur.fetchall():
        emp_ids.add(int(r["employee_id"]))
    cur.execute(
        "SELECT DISTINCT assignee_employee_id FROM deliverable_subtasks WHERE deliverable_id = %s AND assignee_employee_id IS NOT NULL",
        (deliv_id,),
    )
    for r in cur.fetchall():
        emp_ids.add(int(r["assignee_employee_id"]))
    if not emp_ids:
        return None
    cur.execute(
        "SELECT id FROM employees WHERE id = ANY(%s) AND user_id = %s LIMIT 1",
        (sorted(emp_ids), actor_user_id),
    )
    if cur.fetchone():
        return {
            "error": "Dual-control violation (R11): you cannot set a revision cause when your own points on this deliverable are affected; another production.approve user must set it.",
            "code": "self_cause_forbidden",
        }, 403
    return None


def on_deliverable_revision(
    cur: Any,
    deliv_id: int,
    revision_id: int,
    cause: str,
    fault_scope: dict[str, Any],
    note: str,
    actor_user_id: int | None,
) -> list[int]:
    """Handle R5 & R6: forfeit selected fault_scope provisional awards on editor_error; keep on other causes."""
    if not is_gamification_active():
        return []
    if cause != "editor_error":
        return []
    cur.execute(
        """
        SELECT * FROM point_awards
        WHERE deliverable_id = %s AND state = 'provisional'
        ORDER BY id
        FOR UPDATE
        """,
        (deliv_id,),
    )
    awards = cur.fetchall()
    main_fault = bool(fault_scope.get("main", True))
    sub_fault_ids = {int(x) for x in (fault_scope.get("subtask_ids") or [])}
    forfeited_ids: list[int] = []
    for aw in awards:
        should_forfeit = (
            (aw["source_kind"] == "deliverable" and main_fault)
            or (aw["source_kind"] == "subtask" and int(aw["source_id"]) in sub_fault_ids)
        )
        if not should_forfeit:
            continue
        cur.execute(
            "UPDATE point_awards SET state = 'forfeited', updated_at = NOW() WHERE id = %s AND state = 'provisional'",
            (aw["id"],),
        )
        _insert_award_event(
            cur,
            int(aw["id"]),
            "forfeited",
            "provisional",
            "forfeited",
            actor_user_id=actor_user_id,
            revision_id=revision_id,
            revision_cause=cause,
            reason=note or "Forfeited due to editor_error revision",
        )
        forfeited_ids.append(int(aw["id"]))
    return forfeited_ids


def on_deliverable_rejected(
    cur: Any,
    deliv_id: int,
    reason: str,
    actor_user_id: int | None,
) -> list[int]:
    """Handle R7: moving to rejected forfeits all provisional awards on the task."""
    if not is_gamification_active():
        return []
    cur.execute(
        "SELECT id FROM point_awards WHERE deliverable_id = %s AND state = 'provisional' ORDER BY id FOR UPDATE",
        (deliv_id,),
    )
    forfeited_ids: list[int] = []
    for row in cur.fetchall():
        aid = int(row["id"])
        cur.execute("UPDATE point_awards SET state = 'forfeited', updated_at = NOW() WHERE id = %s AND state = 'provisional'", (aid,))
        _insert_award_event(
            cur,
            aid,
            "forfeited",
            "provisional",
            "forfeited",
            actor_user_id=actor_user_id,
            reason=f"Deliverable rejected: {reason}" if reason else "Deliverable rejected",
        )
        forfeited_ids.append(aid)
    return forfeited_ids


def on_deliverable_completed(
    cur: Any,
    deliv: dict[str, Any],
    actor_user_id: int | None,
    *,
    now_utc: datetime | None = None,
) -> list[int]:
    """Handle R8 & R9: confirm provisional awards on completion (creating provisional first if fast-tracked)."""
    if not is_gamification_active():
        return []
    ts = now_utc or utc_now()
    deliv_id = int(deliv["id"])
    on_deliverable_delivered(cur, deliv, actor_user_id, now_utc=ts)
    cur.execute(
        "SELECT id FROM point_awards WHERE deliverable_id = %s AND state = 'provisional' ORDER BY id FOR UPDATE",
        (deliv_id,),
    )
    confirmed_ids: list[int] = []
    for row in cur.fetchall():
        aid = int(row["id"])
        cur.execute(
            """
            UPDATE point_awards
            SET state = 'confirmed', confirmed_at = COALESCE(confirmed_at, %s), confirmed_engine_mode = %s,
                updated_at = NOW()
            WHERE id = %s AND state = 'provisional'
            """,
            (ts, gamification_mode(), aid),
        )
        _insert_award_event(
            cur,
            aid,
            "confirmed",
            "provisional",
            "confirmed",
            actor_user_id=actor_user_id,
            reason="Confirmed on deliverable completion",
        )
        confirmed_ids.append(aid)
    # An award auto-confirmed in shadow counts too, but only when this is the first completion (delivered_at was set by
    # this very transaction): reopening work that was finished during the dry run must not make it payable.
    cur.execute(
        """
        SELECT pa.id FROM point_awards pa
        JOIN deliverables d ON d.id = pa.deliverable_id
        WHERE pa.deliverable_id = %s AND pa.state = 'confirmed'
          AND (pa.id = ANY(%s::bigint[]) OR d.delivered_at = NOW())
        ORDER BY pa.id
        """,
        (deliv_id, confirmed_ids),
    )
    for row in cur.fetchall():
        _add_payable_copy(cur, int(row["id"]), ts, actor_user_id)
    return confirmed_ids


def run_gamification_auto_confirm() -> dict[str, int]:
    """Worker step (R8): auto-confirm provisional awards sitting in 'delivered' past auto_confirm_days."""
    if not is_gamification_active():
        return {"confirmed": 0}
    days = int(get_setting("gamification", "auto_confirm_days", 7) or 7)
    days = max(0, days)
    confirmed = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT pa.id, pa.deliverable_id, pa.employee_id, pa.points
            FROM point_awards pa
            JOIN deliverables d ON d.id = pa.deliverable_id
            WHERE pa.state = 'provisional'
              AND pa.delivered_at IS NOT NULL
              AND pa.delivered_at <= NOW() - make_interval(days => %s)
              AND d.status = 'delivered'
            ORDER BY pa.id
            FOR UPDATE OF pa
            """,
            (days,),
        )
        rows = cur.fetchall()
        for r in rows:
            aid = int(r["id"])
            cur.execute(
                """
                UPDATE point_awards
                SET state = 'confirmed', confirmed_at = COALESCE(confirmed_at, NOW()), confirmed_engine_mode = %s,
                    updated_at = NOW()
                WHERE id = %s AND state = 'provisional'
                """,
                (gamification_mode(), aid),
            )
            _insert_award_event(
                cur,
                aid,
                "confirmed",
                "provisional",
                "confirmed",
                actor_user_id=None,
                reason=f"Auto-confirmed after {days} day(s) in delivered without feedback",
            )
            _add_payable_copy(cur, aid, utc_now(), None)
            log_audit(
                "point_award_auto_confirmed",
                "point_award",
                aid,
                new_data={"deliverable_id": r["deliverable_id"], "employee_id": r["employee_id"], "points": str(r["points"]), "days": days},
                cur=cur,
            )
            confirmed += 1
    return {"confirmed": confirmed}


def apply_approved_points_adjustment(cur: Any, approval: dict[str, Any], approver_id: int) -> int:
    """Create a confirmed adjustment point_award from an approved dual-control request (R10)."""
    from app.approvals import DualControlViolation, employee_user_id, forbid_beneficiary_approval

    payload = approval.get("payload_json") or {}
    emp_id = int(payload.get("employee_id") or approval.get("entity_id") or 0)
    if emp_id <= 0:
        raise ValueError("Missing employee_id in points_adjustment payload")
    forbid_beneficiary_approval(cur, emp_id, approver_id, "a points adjustment")
    creator_id = approval.get("creator_id")
    if creator_id is not None and employee_user_id(cur, emp_id) == int(creator_id):
        raise DualControlViolation("Dual-control violation: a points adjustment cannot be requested for your own employee record")

    pts = _q2(payload.get("points"))
    if pts == Decimal("0.00"):
        raise ValueError("Adjustment points must be non-zero")
    reason = str(approval.get("reason") or payload.get("reason") or "Approved manual points adjustment")
    conf_raw = payload.get("confirmed_at")
    conf_at = datetime.fromisoformat(str(conf_raw)) if conf_raw else utc_now()

    cur.execute(
        """
        INSERT INTO point_awards (
            employee_id, source_kind, source_id, deliverable_id, work_type_key,
            points, state, delivered_at, confirmed_at, created_engine_mode, confirmed_engine_mode
        )
        VALUES (%s, 'adjustment', %s, NULL, 'adjustment', %s, 'confirmed', %s, %s, %s, %s)
        RETURNING id
        """,
        (emp_id, int(approval["id"]), pts, conf_at, conf_at, gamification_mode(), gamification_mode()),
    )
    aw_id = int(cur.fetchone()["id"])
    _insert_award_event(
        cur,
        aw_id,
        "adjustment_created",
        None,
        "confirmed",
        actor_user_id=approver_id,
        reason=reason,
        metadata={"approval_id": int(approval["id"]), "creator_id": approval.get("creator_id")},
    )
    log_audit(
        "points_adjustment_applied",
        "point_award",
        aw_id,
        new_data={"employee_id": emp_id, "points": str(pts), "approval_id": approval["id"], "reason": reason},
        actor_id=approver_id,
        cur=cur,
    )
    return aw_id


def apply_approved_incentive_scheme_change(cur: Any, approval: dict[str, Any], approver_id: int) -> int:
    """Create or update an effective-dated incentive_scheme and its tiers (Owner-in-pair required)."""
    from app.approvals import forbid_beneficiary_approval

    payload = approval.get("payload_json") or {}
    emp_id = int(payload["employee_id"]) if payload.get("employee_id") else None
    if emp_id is not None:
        forbid_beneficiary_approval(cur, emp_id, approver_id, "an incentive scheme change")

    name = str(payload.get("name") or ("Employee Custom Scheme" if emp_id else "Default Incentive Scheme")).strip()[:120]
    eff = date.fromisoformat(str(payload.get("effective_from") or today_dhaka().isoformat()))
    tiers = payload.get("tiers") or []
    if not isinstance(tiers, list) or not tiers:
        raise ValueError("Incentive scheme change must contain at least one tier")

    # Pay history is never edited (ADR-051, M5): a re-approval for the same scope and date supersedes the live
    # scheme and inserts a new one with its own tiers. Tiers are immutable and neither table allows DELETE.
    cur.execute(
        """
        SELECT id FROM incentive_schemes
        WHERE COALESCE(employee_id, 0) = COALESCE(%s, 0) AND effective_from = %s AND superseded_at IS NULL
        LIMIT 1
        FOR UPDATE
        """,
        (emp_id, eff),
    )
    existing = cur.fetchone()
    if existing:
        cur.execute(
            "UPDATE incentive_schemes SET is_active = FALSE, superseded_at = NOW(), updated_at = NOW() WHERE id = %s",
            (int(existing["id"]),),
        )
    cur.execute(
        """
        INSERT INTO incentive_schemes (name, employee_id, effective_from, is_active, created_by)
        VALUES (%s, %s, %s, TRUE, %s)
        RETURNING id
        """,
        (name, emp_id, eff, approval.get("creator_id")),
    )
    scheme_id = int(cur.fetchone()["id"])
    if existing:
        # One-time successor link; the guard allows only this change on a superseded row.
        cur.execute(
            "UPDATE incentive_schemes SET superseded_by_id = %s WHERE id = %s AND superseded_by_id IS NULL",
            (scheme_id, int(existing["id"])),
        )

    for t_row in tiers:
        cur.execute(
            """
            INSERT INTO incentive_tiers (scheme_id, tier_number, label, min_points, amount_bdt)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                scheme_id,
                int(t_row["tier_number"]),
                str(t_row["label"]).strip()[:80],
                _q2(t_row["min_points"]),
                _q2(t_row["amount_bdt"]),
            ),
        )
    log_audit(
        "incentive_scheme_updated",
        "incentive_scheme",
        scheme_id,
        new_data={"name": name, "employee_id": emp_id, "effective_from": eff.isoformat(), "tiers": tiers},
        actor_id=approver_id,
        cur=cur,
    )
    return scheme_id


def contest_deliverable_cause(deliverable_id: int, actor_user_id: int, note: str) -> dict[str, Any]:
    """Affected employee contests a forfeited editor_error cause once per task (§4.6)."""
    clean_note = (note or "").strip()
    if len(clean_note) < 5 or len(clean_note) > 2000:
        raise ValueError("Dispute note must be between 5 and 2000 characters")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, full_name FROM employees WHERE user_id = %s AND status = 'active'", (actor_user_id,))
        emp = cur.fetchone()
        if not emp:
            raise PermissionError("Only an active employee can contest their own points")
        emp_id = int(emp["id"])

        cur.execute("SELECT id, title FROM deliverables WHERE id = %s", (deliverable_id,))
        deliv = cur.fetchone()
        if not deliv:
            raise LookupError("Deliverable not found")

        cur.execute(
            """
            SELECT * FROM point_awards
            WHERE deliverable_id = %s AND employee_id = %s AND state = 'forfeited'
            ORDER BY id
            FOR UPDATE
            """,
            (deliverable_id, emp_id),
        )
        forfeited = cur.fetchall()
        if not forfeited:
            cur.execute(
                "SELECT 1 FROM point_awards WHERE deliverable_id = %s AND employee_id = %s LIMIT 1",
                (deliverable_id, emp_id),
            )
            has_any_award = bool(cur.fetchone())
            cur.execute(
                "SELECT 1 FROM deliverables WHERE id = %s AND assigned_editor_id = %s",
                (deliverable_id, emp_id),
            )
            is_assignee = bool(cur.fetchone())
            if not has_any_award and not is_assignee:
                raise PermissionError("You can only contest forfeited points on your own deliverables")
            raise ValueError("No forfeited points found for you on this deliverable")

        cur.execute(
            "SELECT id FROM point_disputes WHERE deliverable_id = %s AND employee_id = %s",
            (deliverable_id, emp_id),
        )
        if cur.fetchone():
            raise ValueError("You have already contested the cause for this deliverable")

        cur.execute(
            """
            SELECT id, cause, cause_set_by
            FROM revisions
            WHERE deliverable_id = %s AND cause = 'editor_error'
            ORDER BY id DESC
            LIMIT 1
            """,
            (deliverable_id,),
        )
        rev = cur.fetchone()
        rev_id = int(rev["id"]) if rev else None

        cur.execute(
            """
            INSERT INTO point_disputes (deliverable_id, revision_id, employee_id, contested_by, note, status)
            VALUES (%s, %s, %s, %s, %s, 'open')
            RETURNING *
            """,
            (deliverable_id, rev_id, emp_id, actor_user_id, clean_note),
        )
        dispute = cur.fetchone()

        for aw in forfeited:
            _insert_award_event(
                cur,
                int(aw["id"]),
                "dispute_contested",
                "forfeited",
                "forfeited",
                actor_user_id=actor_user_id,
                revision_id=rev_id,
                revision_cause=rev["cause"] if rev else None,
                reason=clean_note,
                metadata={"dispute_id": int(dispute["id"])},
            )

        log_audit(
            "point_dispute_contested",
            "deliverable",
            deliverable_id,
            new_data={"dispute_id": int(dispute["id"]), "employee_id": emp_id, "revision_id": rev_id, "note": clean_note},
            actor_id=actor_user_id,
            cur=cur,
        )
        cur.execute(
            """
            INSERT INTO chatter_messages (entity_type, entity_id, author_id, body)
            VALUES ('deliverable', %s, %s, %s)
            """,
            (deliverable_id, actor_user_id, f"Points dispute #{dispute['id']} contested by {emp['full_name']}: {clean_note}"),
        )
        push_notification(
            title=f"Points Dispute Opened: {deliv['title']}",
            body=f"{emp['full_name']} contested revision cause: {clean_note[:160]}",
            link=f"/people/{emp_id}?tab=points",
            severity="warn",
            role_code="owner",
            commit=False,
        )
    return dispute


def decide_points_dispute(dispute_id: int, decision: str, actor_user_id: int, note: str = "") -> dict[str, Any]:
    """Decide a points dispute by a people.approve user who is NOT the PM who set the cause (§4.6)."""
    norm = (decision or "").strip().lower()
    if norm in ("reinstate", "reinstated", "reverse", "reversed", "approve", "approved"):
        final_status = "reinstated"
    elif norm in ("uphold", "upheld", "reject", "rejected"):
        final_status = "upheld"
    else:
        raise ValueError("decision must be 'reinstate' or 'uphold'")

    clean_note = (note or "").strip()
    if final_status == "upheld" and len(clean_note) < 5:
        raise ValueError("A note (5+ characters) is required when upholding the cause")

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM point_disputes WHERE id = %s FOR UPDATE", (dispute_id,))
        dispute = cur.fetchone()
        if not dispute:
            raise LookupError("Points dispute not found")
        if dispute["status"] != "open":
            raise ValueError(f"Dispute already decided ({dispute['status']})")
        if int(dispute["contested_by"]) == actor_user_id:
            raise PermissionError("Cannot decide your own points dispute")

        cur.execute("SELECT user_id, full_name FROM employees WHERE id = %s", (dispute["employee_id"],))
        emp = cur.fetchone()
        if emp and emp.get("user_id") == actor_user_id:
            raise PermissionError("Cannot decide your own points dispute")

        if dispute.get("revision_id"):
            cur.execute("SELECT cause_set_by FROM revisions WHERE id = %s", (dispute["revision_id"],))
            rev = cur.fetchone()
            if rev and rev.get("cause_set_by") == actor_user_id:
                raise PermissionError("Dual-control violation: the PM who set the revision cause cannot decide this dispute")

        deliv_id = int(dispute["deliverable_id"])
        cur.execute("SELECT id, status, title FROM deliverables WHERE id = %s", (deliv_id,))
        deliv = cur.fetchone()
        is_completed = bool(deliv and deliv["status"] == "completed")

        cur.execute(
            """
            SELECT * FROM point_awards
            WHERE deliverable_id = %s AND employee_id = %s AND state = 'forfeited'
            ORDER BY id
            FOR UPDATE
            """,
            (deliv_id, dispute["employee_id"]),
        )
        forfeited = cur.fetchall()

        reinstated_ids: list[int] = []
        if final_status == "reinstated":
            target_state = "confirmed" if is_completed else "provisional"
            # Work completed during the dry run stays unpaid; the first payable award marks the go-live.
            cur.execute(
                """
                SELECT d.delivered_at >= (SELECT MIN(created_at) FROM point_awards WHERE created_engine_mode = 'on') AS after_go_live
                FROM deliverables d WHERE d.id = %s
                """,
                (deliv_id,),
            )
            pays = is_completed and bool((cur.fetchone() or {}).get("after_go_live"))
            cur.execute("SET LOCAL sz.point_dispute_reinstate = '1'")
            for aw in forfeited:
                aid = int(aw["id"])
                cur.execute(
                    """
                    UPDATE point_awards
                    SET state = %s,
                        confirmed_at = CASE WHEN %s = 'confirmed' THEN COALESCE(confirmed_at, NOW()) ELSE confirmed_at END,
                        confirmed_engine_mode = CASE WHEN %s = 'confirmed' THEN %s ELSE confirmed_engine_mode END,
                        updated_at = NOW()
                    WHERE id = %s AND state = 'forfeited'
                    """,
                    (target_state, target_state, target_state, gamification_mode(), aid),
                )
                _insert_award_event(
                    cur,
                    aid,
                    "dispute_reinstated",
                    "forfeited",
                    target_state,
                    actor_user_id=actor_user_id,
                    revision_id=dispute.get("revision_id"),
                    reason=clean_note or "Dispute reversed: points reinstated",
                    metadata={"dispute_id": dispute_id},
                )
                if pays:
                    _add_payable_copy(cur, aid, utc_now(), actor_user_id)
                reinstated_ids.append(aid)
        else:
            for aw in forfeited:
                _insert_award_event(
                    cur,
                    int(aw["id"]),
                    "dispute_upheld",
                    "forfeited",
                    "forfeited",
                    actor_user_id=actor_user_id,
                    revision_id=dispute.get("revision_id"),
                    reason=clean_note,
                    metadata={"dispute_id": dispute_id},
                )

        cur.execute(
            """
            UPDATE point_disputes
            SET status = %s, decided_by = %s, decided_at = NOW(), decision_note = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (final_status, actor_user_id, clean_note, dispute_id),
        )
        updated = cur.fetchone()

        log_audit(
            "point_dispute_decided",
            "deliverable",
            deliv_id,
            old_data={"status": "open"},
            new_data={"dispute_id": dispute_id, "status": final_status, "reinstated_award_ids": reinstated_ids, "note": clean_note},
            actor_id=actor_user_id,
            cur=cur,
        )
        cur.execute(
            """
            INSERT INTO chatter_messages (entity_type, entity_id, author_id, body)
            VALUES ('deliverable', %s, %s, %s)
            """,
            (
                deliv_id,
                actor_user_id,
                f"Points dispute #{dispute_id} {final_status}" + (f": {clean_note}" if clean_note else ""),
            ),
        )
    return {"dispute": updated, "reinstated_award_ids": reinstated_ids}


def get_employee_month_points_for_payroll(
    cur: Any,
    employee_id: int,
    month_key: str,
) -> dict[str, Any] | None:
    """Payable confirmed, uncounted points for exactly one payroll month (D5, ADR-051).

    Only awards confirmed inside `month_key` (Asia/Dhaka) count, and only awards created AND confirmed while
    GAMIFICATION_ENGINE was 'on' (shadow awards are dry-run and never pay). Every considered award is returned in
    `award_ids` even when the total is below the first tier, so payroll stamps it and it can never roll over.
    `incentive` is the payable tier block, or None when no tier with a positive amount is reached.
    """
    m_start, m_end, start_utc, end_utc = month_utc_bounds(month_key)
    cur.execute(
        """
        SELECT id, points, confirmed_at
        FROM point_awards
        WHERE employee_id = %s
          AND state = 'confirmed'
          AND counted_in_run_id IS NULL
          AND created_engine_mode = 'on'
          AND confirmed_engine_mode = 'on'
          AND confirmed_at >= %s
          AND confirmed_at < %s
        ORDER BY id
        """,
        (employee_id, start_utc, end_utc),
    )
    awards = cur.fetchall()
    if not awards:
        return None
    total_pts = _q2(sum((_q2(a["points"]) for a in awards), Decimal("0.00")))
    out: dict[str, Any] = {
        "employee_id": employee_id,
        "month_key": month_key,
        "total_points": total_pts,
        "award_ids": [int(a["id"]) for a in awards],
        "incentive": None,
    }
    if total_pts <= Decimal("0.00"):
        return out

    scheme, tiers = resolve_employee_scheme(cur, employee_id, m_end)
    reached, _, _ = compute_tier_for_points(tiers, total_pts)
    if not reached:
        return out
    amt_bdt = _q2(reached["amount_bdt"])
    if amt_bdt <= Decimal("0.00"):
        return out

    pts_s = format_points(total_pts)
    tier_min_s = format_points(reached["min_points"])
    out["incentive"] = {
        "employee_id": employee_id,
        "scheme_id": int(scheme["id"]) if scheme else None,
        "scheme_name": scheme["name"] if scheme else "Default",
        "tier_number": int(reached["tier_number"]),
        "tier_label": reached["label"],
        "tier_min_points": _q2(reached["min_points"]),
        "total_points": total_pts,
        "amount_bdt": amt_bdt,
        "award_ids": out["award_ids"],
        "pay_item_desc": f"Performance incentive: {pts_s} points, tier {tier_min_s}",
        "payslip_desc": f"Performance incentive ({pts_s} pts)",
    }
    return out


def mark_awards_counted_in_run(
    cur: Any,
    award_ids: list[int],
    run_id: int,
    month_key: str,
    actor_user_id: int | None,
) -> int:
    """Stamp counted_in_run_id on finalized payroll run and append payroll_counted events."""
    if not award_ids:
        return 0
    cur.execute(
        """
        UPDATE point_awards
        SET counted_in_run_id = %s, updated_at = NOW()
        WHERE id = ANY(%s) AND state = 'confirmed' AND counted_in_run_id IS NULL
        RETURNING id
        """,
        (run_id, award_ids),
    )
    stamped = [int(r["id"]) for r in cur.fetchall()]
    for aid in stamped:
        _insert_award_event(
            cur,
            aid,
            "payroll_counted",
            "confirmed",
            "confirmed",
            actor_user_id=actor_user_id,
            reason=f"Counted in payroll run #{run_id} ({month_key})",
            metadata={"payroll_run_id": run_id, "month_key": month_key},
        )
    return len(stamped)


def release_awards_on_payroll_void(
    cur: Any,
    run_id: int,
    actor_user_id: int | None,
    reason: str,
) -> list[int]:
    """Release point awards when a payroll run is voided, so a replacement run for the same month counts them (§4.4, D5)."""
    cur.execute("SET LOCAL sz.payroll_void = '1'")
    cur.execute(
        """
        UPDATE pay_items
        SET status = 'voided'
        WHERE payroll_run_id = %s
          AND bonus_or_deduction_kind = 'points_incentive'
          AND status IN ('pending', 'approved', 'accrued', 'paid')
        """,
        (run_id,),
    )
    cur.execute(
        "SELECT id, state FROM point_awards WHERE counted_in_run_id = %s ORDER BY id FOR UPDATE",
        (run_id,),
    )
    rows = cur.fetchall()
    released_ids: list[int] = []
    if rows:
        cur.execute(
            "UPDATE point_awards SET counted_in_run_id = NULL, updated_at = NOW() WHERE counted_in_run_id = %s",
            (run_id,),
        )
        for r in rows:
            aid = int(r["id"])
            _insert_award_event(
                cur,
                aid,
                "payroll_released",
                r["state"],
                r["state"],
                actor_user_id=actor_user_id,
                reason=f"Released by payroll run #{run_id} void: {reason}",
                metadata={"payroll_run_id": run_id},
            )
            released_ids.append(aid)
    return released_ids


def _can_view_all_amounts(user: dict[str, Any] | None) -> bool:
    from app.permissions import decide
    from app.rbac import is_superadmin_user

    if not user:
        return False
    if is_superadmin_user(user):
        return True
    dec = decide(user, "payroll", "view")
    return bool(dec.allowed and dec.scope == "all")


def _can_view_fault_counts(user: dict[str, Any] | None) -> bool:
    from app.rbac import has_permission, is_superadmin_user

    if not user:
        return False
    return bool(
        is_superadmin_user(user)
        or _can_view_all_amounts(user)
        or has_permission(user, "people", "approve")
        or has_permission(user, "production", "approve")
    )


def get_leaderboard(month_key: str, viewer: dict[str, Any] | None) -> dict[str, Any]:
    """Compute monthly leaderboard with server-side stripping of BDT amounts & editor-fault counts (§4.5)."""
    m_start, m_end, start_utc, end_utc = month_utc_bounds(month_key)
    view_all_amt = _can_view_all_amounts(viewer)
    view_faults = _can_view_fault_counts(viewer)

    my_emp_id: int | None = None
    if viewer:
        me = query_one("SELECT id FROM employees WHERE user_id = %s", (viewer["id"],))
        if me:
            my_emp_id = int(me["id"])

    with db_cursor(commit=False) as cur:
        cur.execute(
            """
            SELECT e.id, e.full_name, e.display_name, e.employee_code, e.department,
                   av.sha256 AS avatar_sha256
            FROM employees e
            LEFT JOIN employee_avatars av ON av.id = e.avatar_id AND av.status = 'active'
            WHERE e.status = 'active'
            ORDER BY LOWER(e.full_name), e.id
            """
        )
        emps = cur.fetchall()

        cur.execute(
            """
            SELECT employee_id,
                   COALESCE(SUM(points) FILTER (
                       WHERE state = 'confirmed' AND confirmed_at >= %s AND confirmed_at < %s
                         AND (%s OR (created_engine_mode = 'on' AND confirmed_engine_mode = 'on'))
                   ), 0) AS confirmed_pts,
                   COALESCE(SUM(points) FILTER (
                       WHERE state = 'provisional' AND delivered_at >= %s AND delivered_at < %s
                   ), 0) AS provisional_pts,
                   COUNT(*) FILTER (
                       WHERE source_kind = 'deliverable'
                         AND (state = 'provisional'
                              OR (state = 'confirmed' AND (%s OR (created_engine_mode = 'on' AND confirmed_engine_mode = 'on'))))
                         AND COALESCE(confirmed_at, delivered_at) >= %s
                         AND COALESCE(confirmed_at, delivered_at) < %s
                   ) AS deliveries_count
            FROM v_point_awards_visible
            GROUP BY employee_id
            """,
            (start_utc, end_utc, not payable_points_only(), start_utc, end_utc, not payable_points_only(), start_utc, end_utc),
        )
        agg_map = {int(r["employee_id"]): r for r in cur.fetchall()}

        fault_map: dict[int, int] = {}
        if view_faults:
            cur.execute(
                """
                SELECT pa.employee_id, COUNT(*) AS fault_cnt
                FROM point_awards pa
                WHERE pa.state = 'forfeited'
                  AND EXISTS (
                      SELECT 1 FROM point_award_events pae
                      WHERE pae.point_award_id = pa.id
                        AND pae.event_type = 'forfeited'
                        AND pae.revision_cause = 'editor_error'
                        AND pae.created_at >= %s AND pae.created_at < %s
                  )
                GROUP BY pa.employee_id
                """,
                (start_utc, end_utc),
            )
            fault_map = {int(r["employee_id"]): int(r["fault_cnt"] or 0) for r in cur.fetchall()}

        rows_out: list[dict[str, Any]] = []
        for emp in emps:
            eid = int(emp["id"])
            agg = agg_map.get(eid) or {}
            conf_pts = _q2(agg.get("confirmed_pts") or 0)
            prov_pts = _q2(agg.get("provisional_pts") or 0)
            deliv_cnt = int(agg.get("deliveries_count") or 0)

            scheme, tiers = resolve_employee_scheme(cur, eid, m_end)
            reached, next_tier, pts_to_next = compute_tier_for_points(tiers, conf_pts)
            next_text = (
                f"{format_points(pts_to_next)} points to {next_tier['label']}"
                if next_tier is not None and pts_to_next is not None
                else ("Top tier reached" if reached is not None else "No tiers configured")
            )

            is_self = my_emp_id is not None and eid == my_emp_id
            can_see_money = view_all_amt or is_self

            row: dict[str, Any] = {
                "employee_id": eid,
                "name": emp.get("display_name") or emp["full_name"],
                "full_name": emp["full_name"],
                "employee_code": emp["employee_code"],
                "department": emp.get("department") or "",
                "avatar_sha256": emp.get("avatar_sha256"),
                "is_self": is_self,
                "confirmed_points": float(conf_pts),
                "provisional_points": float(prov_pts),
                "total_projected_points": float(conf_pts + prov_pts),
                "deliveries_count": deliv_cnt,
                "current_tier_label": reached["label"] if reached else "None",
                "current_tier_number": int(reached["tier_number"]) if reached else None,
                "next_tier_label": next_tier["label"] if next_tier else None,
                "points_to_next_tier": float(pts_to_next) if pts_to_next is not None else None,
                "distance_text": next_text,
            }
            if can_see_money:
                # A custom scheme is personal pay terms: only the employee and payroll.view:all see it (ADR-051).
                row["scheme_name"] = scheme["name"] if scheme else "Default"
                row["is_custom_scheme"] = bool(scheme and scheme.get("employee_id") is not None)
                row["amount_bdt"] = float(_q2(reached["amount_bdt"])) if reached else 0.0
                row["next_tier_amount_bdt"] = float(_q2(next_tier["amount_bdt"])) if next_tier else None
            if view_faults:
                row["editor_fault_count"] = fault_map.get(eid, 0)
            rows_out.append(row)

    rows_out.sort(
        key=lambda r: (
            -r["confirmed_points"],
            -r["provisional_points"],
            -r["deliveries_count"],
            r["full_name"].lower(),
        )
    )
    for idx, r in enumerate(rows_out, start=1):
        r["rank"] = idx

    return {
        "month_key": month_key,
        "month_start": m_start.isoformat(),
        "month_end": m_end.isoformat(),
        "can_view_all_amounts": view_all_amt,
        "can_view_fault_counts": view_faults,
        "my_employee_id": my_emp_id,
        "rows": rows_out,
    }


def get_employee_points_profile(employee_id: int, viewer: dict[str, Any] | None, *, month_key: str | None = None) -> dict[str, Any]:
    """Return Points tab data for people_profile.html (§4.5)."""
    cur_month = month_key or today_dhaka().strftime("%Y-%m")
    m_start, m_end, start_utc, end_utc = month_utc_bounds(cur_month)

    view_all_amt = _can_view_all_amounts(viewer)
    is_self = False
    if viewer:
        emp_u = query_one("SELECT user_id FROM employees WHERE id = %s", (employee_id,))
        is_self = bool(emp_u and emp_u.get("user_id") == viewer["id"])
    can_see_money = view_all_amt or is_self

    with db_cursor(commit=False) as cur:
        scheme, tiers = resolve_employee_scheme(cur, employee_id, m_end)
        cur.execute(
            """
            SELECT COALESCE(SUM(points) FILTER (
                       WHERE state = 'confirmed' AND confirmed_at >= %s AND confirmed_at < %s
                         AND (%s OR (created_engine_mode = 'on' AND confirmed_engine_mode = 'on'))
                   ), 0) AS conf,
                   COALESCE(SUM(points) FILTER (WHERE state = 'provisional' AND delivered_at >= %s AND delivered_at < %s), 0) AS prov
            FROM v_point_awards_visible
            WHERE employee_id = %s
            """,
            (start_utc, end_utc, not payable_points_only(), start_utc, end_utc, employee_id),
        )
        cur_agg = cur.fetchone() or {}
        conf_pts = _q2(cur_agg.get("conf") or 0)
        prov_pts = _q2(cur_agg.get("prov") or 0)
        reached, next_tier, pts_to_next = compute_tier_for_points(tiers, conf_pts)

        # Tier bar steps (omit BDT amounts for non-self non-payroll.view:all)
        tier_steps: list[dict[str, Any]] = []
        max_pts = float(tiers[-1]["min_points"]) if tiers else 100.0
        for tr in tiers:
            step: dict[str, Any] = {
                "tier_number": int(tr["tier_number"]),
                "label": tr["label"],
                "min_points": float(_q2(tr["min_points"])),
                "reached": conf_pts >= _q2(tr["min_points"]),
            }
            if can_see_money:
                step["amount_bdt"] = float(_q2(tr["amount_bdt"]))
            tier_steps.append(step)

        # Monthly history (last 6 months ending at cur_month)
        history: list[dict[str, Any]] = []
        y_cur, m_cur = int(cur_month[:4]), int(cur_month[5:7])
        for offset in range(6):
            mm = m_cur - offset
            yy = y_cur
            while mm <= 0:
                mm += 12
                yy -= 1
            mk = f"{yy:04d}-{mm:02d}"
            _, h_end, h_s_utc, h_e_utc = month_utc_bounds(mk)
            cur.execute(
                """
                SELECT COALESCE(SUM(points), 0) AS pts
                FROM v_point_awards_visible
                WHERE employee_id = %s AND state = 'confirmed'
                  AND confirmed_at >= %s AND confirmed_at < %s
                  AND (%s OR (created_engine_mode = 'on' AND confirmed_engine_mode = 'on'))
                """,
                (employee_id, h_s_utc, h_e_utc, not payable_points_only()),
            )
            h_pts = _q2((cur.fetchone() or {}).get("pts") or 0)
            _, h_tiers = resolve_employee_scheme(cur, employee_id, h_end)
            h_reached, _, _ = compute_tier_for_points(h_tiers, h_pts)
            h_row: dict[str, Any] = {
                "month_key": mk,
                "confirmed_points": float(h_pts),
                "tier_label": h_reached["label"] if h_reached else "None",
            }
            if can_see_money:
                h_row["amount_bdt"] = float(_q2(h_reached["amount_bdt"])) if h_reached else 0.0
            history.append(h_row)

        # Award list (latest 100)
        cur.execute(
            """
            SELECT pa.*,
                   d.title AS deliverable_title,
                   d.seq AS deliverable_seq,
                   c.task_prefix,
                   COALESCE(wt.label, st.label, pa.work_type_key, pa.source_kind) AS work_type_label,
                   (
                       SELECT pae.revision_cause
                       FROM point_award_events pae
                       WHERE pae.point_award_id = pa.id AND pae.event_type = 'forfeited'
                       ORDER BY pae.id DESC LIMIT 1
                   ) AS forfeit_cause,
                   (
                       SELECT pae.reason
                       FROM point_award_events pae
                       WHERE pae.point_award_id = pa.id AND pae.event_type = 'forfeited'
                       ORDER BY pae.id DESC LIMIT 1
                   ) AS forfeit_reason,
                   pd.id AS dispute_id,
                   pd.status AS dispute_status
            FROM v_point_awards_visible pa
            LEFT JOIN deliverables d ON d.id = pa.deliverable_id
            LEFT JOIN clients c ON c.id = d.client_id
            LEFT JOIN work_types wt ON wt.key = pa.work_type_key AND pa.source_kind = 'deliverable'
            LEFT JOIN subtask_types st ON st.key = pa.work_type_key AND pa.source_kind = 'subtask'
            LEFT JOIN point_disputes pd ON pd.deliverable_id = pa.deliverable_id AND pd.employee_id = pa.employee_id
            WHERE pa.employee_id = %s
            ORDER BY pa.created_at DESC, pa.id DESC
            LIMIT 100
            """,
            (employee_id,),
        )
        awards = []
        for a in cur.fetchall():
            prefix = (a.get("task_prefix") or "TASK").strip()
            seq = a.get("deliverable_seq")
            task_code = f"{prefix} #{seq}" if (a.get("deliverable_id") and seq) else (f"#{a['deliverable_id']}" if a.get("deliverable_id") else "ADJ")
            can_contest = bool(
                is_self
                and a["state"] == "forfeited"
                and a.get("deliverable_id") is not None
                and a.get("dispute_id") is None
                and a.get("forfeit_cause") == "editor_error"
            )
            awards.append({
                "id": int(a["id"]),
                "deliverable_id": a.get("deliverable_id"),
                "task_code": task_code,
                "deliverable_title": a.get("deliverable_title") or ("Manual Adjustment" if a["source_kind"] == "adjustment" else f"Task #{a['source_id']}"),
                "source_kind": a["source_kind"],
                "work_type_label": a["work_type_label"],
                "points": float(_q2(a["points"])),
                "state": a["state"],
                "forfeit_cause": a.get("forfeit_cause"),
                "forfeit_reason": a.get("forfeit_reason"),
                "dispute_id": a.get("dispute_id"),
                "dispute_status": a.get("dispute_status"),
                "can_contest": can_contest,
                "created_at": a["created_at"],
            })

    pct = min(100, round(float(conf_pts) / max(1.0, max_pts) * 100.0, 1)) if max_pts > 0 else 0.0
    summary: dict[str, Any] = {
        "month_key": cur_month,
        "confirmed_points": float(conf_pts),
        "provisional_points": float(prov_pts),
        "current_tier_label": reached["label"] if reached else "None",
        "next_tier_label": next_tier["label"] if next_tier else None,
        "points_to_next_tier": float(pts_to_next) if pts_to_next is not None else None,
        "progress_pct": pct,
        "max_tier_points": max_pts,
        "scheme_name": scheme["name"] if scheme else "Default",
        "can_see_money": can_see_money,
        "tiers": tier_steps,
    }
    if can_see_money:
        summary["amount_bdt"] = float(_q2(reached["amount_bdt"])) if reached else 0.0
    return {
        "summary": summary,
        "history": history,
        "awards": awards,
    }
