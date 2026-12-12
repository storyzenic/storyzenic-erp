"""Executive & Operational Deep Analytics BI blueprint (/bi, /bi/api/summary, /bi/export.csv)."""
from __future__ import annotations

import csv
from decimal import Decimal
import io

from flask import Blueprint, Response, g, jsonify, render_template, request

from app.analytics_service import compute_bi_analytics
from app.edit_framework import jsonable
from app.rbac import is_superadmin_user, require_module

bi_bp = Blueprint("bi", __name__)


VALID_RANGES = ("7d", "30d", "90d", "ytd", "all")
VALID_CURRENCIES = ("BDT", "USD")


def _bi_params() -> tuple[str, str]:
    date_range = (request.args.get("range") or "90d").lower().strip()
    if date_range not in VALID_RANGES:
        date_range = "90d"
    currency = (request.args.get("currency") or "BDT").upper().strip()
    if currency not in VALID_CURRENCIES:
        currency = "BDT"
    return date_range, currency


@bi_bp.route("/bi")
@require_module("bi", "view")
def bi_dashboard():
    date_range, currency = _bi_params()

    data = compute_bi_analytics(date_range=date_range, currency=currency)
    # Keep legacy rev_by_client shape available for backward compatibility
    rev_by_client = [{"company_name": c["company_name"], "rev_bdt": c["rev_bdt"]} for c in data["client_profitability"]]
    return render_template(
        "bi.html",
        analytics=data,
        kpis=data["kpis"],
        rev_by_client=rev_by_client,
        aging=data["aging"],
        date_range=date_range,
        currency=currency,
    )


@bi_bp.route("/bi/api/summary")
@require_module("bi", "view")
def bi_api_summary():
    date_range, currency = _bi_params()
    return jsonify(compute_bi_analytics(date_range=date_range, currency=currency))


def _csv_safe(val):
    """Neutralise spreadsheet formulas in text cells; real numbers are written unchanged so negatives stay numeric."""
    if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
        return val
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@bi_bp.route("/bi/export.csv")
@require_module("bi", "view")
def bi_export_csv():
    date_range, currency = _bi_params()
    data = compute_bi_analytics(date_range=date_range, currency=currency)
    curr = data["currency"]

    buf = io.StringIO()
    w = csv.writer(buf)

    def _row(cols):
        w.writerow([_csv_safe(c) for c in cols])

    _row(["SECTION", "ENTITY", f"REVENUE ({curr})", f"DIRECT_COST ({curr})", f"MARGIN ({curr})", "MARGIN_PCT", "SOLD_HRS", "CONSUMED_HRS", "BURN_PCT", "EFF_HOURLY_RATE", "DELIVERABLES_OR_NOTES"])
    for cp in data["client_profitability"]:
        _row([
            "CLIENT_PROFITABILITY", cp["company_name"], cp["revenue"], cp["cost"], cp["margin"],
            cp["margin_pct"], cp["sold_hours"], cp["consumed_hours"], cp["burn_pct"],
            cp["effective_hourly_rate"], cp["deliverables"],
        ])
    for ed in data["editor_leaderboard"]:
        _row([
            "EDITOR_EFFICIENCY", ed["name"], "", "", "", f"FirstPass={ed['first_pass_pct']}%",
            "", f"Util={ed['utilization_pct']}%", "", f"InternalTAT={ed['avg_internal_tat']}h",
            f"Delivered={ed['delivered']} AvgRev={ed['avg_revisions']}",
        ])
    for st in data["stage_bottlenecks"]:
        _row(["STAGE_BOTTLENECK", st["stage"], "", "", "", "", "", "", "", f"AvgDwell={st['avg_dwell_hours']}h", f"Active={st['count']}"])

    csv_bytes = buf.getvalue()
    return Response(
        csv_bytes,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=storyzenic-bi-{date_range}-{curr.lower()}.csv"},
    )


def compute_overview_summary(user: dict, currency: str = "BDT") -> dict:
    """Role-scoped Executive Overview v3 summary: clickable KPI tiles, at-risk, goals, Needs you & CEO report."""
    from datetime import timedelta
    from app.analytics_service import cash_collected_bdt, open_ar_bdt_sql
    from app.approvals import APPROVAL_ENTITY_MODULE
    from app.crm_journey import lead_visibility_clause
    from app.db import query_all, query_one
    from app.entity_access import can_access_entity
    from app.gamification import get_leaderboard, is_gamification_active
    from app.permissions import decide
    from app.playbooks_v3 import get_latest_weekly_ceo_report
    from app.rbac import editor_scope_employee_id
    from app.utils import today_dhaka

    today_d = today_dhaka()
    month_start = today_d.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)

    show_money = decide(user, "accounting", "view").allowed
    show_crm = decide(user, "crm", "view").allowed
    show_prod = decide(user, "production", "view").allowed
    show_goals = decide(user, "goals", "view").allowed
    show_att = decide(user, "attendance", "view").allowed
    show_bi = decide(user, "bi", "view").allowed or is_superadmin_user(user)

    tiles: list[dict] = []
    money_summary: dict = {}

    if show_money:
        fx_row = query_one("SELECT rate_to_bdt FROM fx_rates WHERE currency = 'USD' ORDER BY effective_date DESC LIMIT 1")
        usd_rate = float(fx_row["rate_to_bdt"]) if fx_row else 120.0
        cash_row = query_one(
            """
            SELECT COALESCE(SUM(jl.debit_bdt - jl.credit_bdt), 0) AS bal
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.journal_entry_id
            JOIN accounts a ON a.id = jl.account_id
            WHERE je.status = 'posted' AND a.code IN ('1000', '1010')
            """
        )
        cash_bdt = float(cash_row["bal"] or 0) if cash_row else 0.0
        if cash_bdt == 0.0:
            cash_bdt = float(cash_collected_bdt())

        mrr_row = query_one(
            """
            SELECT COALESCE(SUM(cv.monthly_fee * COALESCE((SELECT rate_to_bdt FROM fx_rates f WHERE f.currency = cv.currency ORDER BY effective_date DESC LIMIT 1), 1)), 0) AS mrr_bdt
            FROM contracts c
            JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.status = 'active' AND cv.billing_type = 'retainer'
            """
        )
        mrr_bdt = float(mrr_row["mrr_bdt"] or 0) if mrr_row else 0.0
        mrr_usd = round(mrr_bdt / max(1.0, usd_rate), 2)

        ar_row = query_one(
            f"""
            SELECT COUNT(*) AS c, COALESCE(SUM({open_ar_bdt_sql('i')}), 0) AS amt
            FROM invoices i
            WHERE i.status IN ('sent', 'partial') AND i.due_date < %s
            """,  # nosec B608  # open_ar_bdt_sql uses literal alias 'i'
            (today_d,),
        )
        ar_overdue_count = int(ar_row["c"] or 0) if ar_row else 0
        ar_overdue_bdt = float(ar_row["amt"] or 0) if ar_row else 0.0

        rev_row = query_one(
            """
            SELECT COALESCE(SUM(total_bdt_invoice_date), 0) AS amt
            FROM invoices
            WHERE status <> 'voided' AND issue_date >= %s
            """,
            (month_start,),
        )
        revenue_mtd_bdt = float(rev_row["amt"] or 0) if rev_row else 0.0
        rev_goal = query_one(
            """
            SELECT COALESCE(MAX(kr.target_value), 0) AS target
            FROM goal_key_results kr
            JOIN goals g ON g.id = kr.goal_id
            JOIN goal_periods gp ON gp.id = g.period_id
            WHERE gp.status = 'active' AND g.archived_at IS NULL
              AND (lower(kr.title) LIKE '%%revenue%%' OR lower(kr.unit) IN ('bdt', 'usd'))
            """
        )
        rev_goal_target = float((rev_goal or {}).get("target") or 0)
        money_summary = {
            "cash_in_bank_bdt": round(cash_bdt, 2),
            "ar_overdue_bdt": round(ar_overdue_bdt, 2),
            "ar_overdue_count": ar_overdue_count,
            "mrr_bdt": round(mrr_bdt, 2),
            "mrr_usd": mrr_usd,
            "revenue_mtd_bdt": round(revenue_mtd_bdt, 2),
            "revenue_goal_target": rev_goal_target,
        }
        tiles.extend([
            {"key": "cash_in_bank", "group": "money", "label": "Cash in bank", "value": round(cash_bdt, 2), "formatted": f"\u09f3 {cash_bdt:,.0f}", "sub": "Posted cash & bank", "href": "/accounting", "alert": cash_bdt < 0},
            {"key": "ar_overdue", "group": "money", "label": "Receivables overdue", "value": round(ar_overdue_bdt, 2), "formatted": f"\u09f3 {ar_overdue_bdt:,.0f}", "sub": f"{ar_overdue_count} overdue", "href": "/accounting?filter=overdue", "alert": ar_overdue_count > 0},
            {"key": "retainer_mrr", "group": "money", "label": "Retainer MRR", "value": round(mrr_bdt, 2), "formatted": f"\u09f3 {mrr_bdt:,.0f}", "sub": f"~${mrr_usd:,.0f}/mo active", "href": "/clients", "alert": False},
            {"key": "revenue_mtd", "group": "money", "label": "Revenue MTD", "value": round(revenue_mtd_bdt, 2), "formatted": f"\u09f3 {revenue_mtd_bdt:,.0f}", "sub": (f"Goal {rev_goal_target:,.0f}" if rev_goal_target > 0 else "Month to date"), "href": "/bi", "alert": False},
        ])

    pipeline_weighted = 0.0
    pipeline_open_count = 0
    deals_won_month = 0
    meetings_today = 0
    if show_crm:
        vis_sql, vis_params = lead_visibility_clause(user, "l")
        pipe_row = query_one(
            f"""
            SELECT COUNT(*) FILTER (WHERE l.stage NOT IN ('won', 'lost')) AS open_cnt,
                   COALESCE(SUM(COALESCE(l.estimated_budget, 0) * COALESCE(s.probability_pct, 25) / 100.0)
                            FILTER (WHERE l.stage NOT IN ('won', 'lost')), 0) AS weighted,
                   COUNT(*) FILTER (WHERE l.stage = 'won' AND l.won_at >= %s) AS won_mtd
            FROM leads l
            LEFT JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
            WHERE {vis_sql}
            """,  # nosec B608  # vis_sql is a fixed literal from lead_visibility_clause
            (month_start, *vis_params),
        ) or {}
        pipeline_open_count = int(pipe_row.get("open_cnt") or 0)
        pipeline_weighted = round(float(pipe_row.get("weighted") or 0), 2)
        deals_won_month = int(pipe_row.get("won_mtd") or 0)

        mt_row = query_one(
            """
            SELECT COUNT(*) AS c FROM meetings
            WHERE status = 'scheduled' AND (starts_at AT TIME ZONE 'Asia/Dhaka')::date = %s
            """,
            (today_d,),
        ) or {}
        meetings_today = int(mt_row.get("c") or 0)
        tiles.extend([
            {"key": "weighted_pipeline", "group": "sales", "label": "Weighted pipeline", "value": pipeline_weighted, "formatted": f"${pipeline_weighted:,.0f}", "sub": f"{pipeline_open_count} open deals", "href": "/crm/pipeline", "alert": False},
            {"key": "deals_won_month", "group": "sales", "label": "Deals won (MTD)", "value": deals_won_month, "formatted": str(deals_won_month), "sub": "This month", "href": "/crm/pipeline?stage=won", "alert": False},
            {"key": "meetings_today", "group": "sales", "label": "Meetings today", "value": meetings_today, "formatted": str(meetings_today), "sub": "Scheduled calls", "href": "/crm/meetings", "alert": False},
        ])

    on_time_pct = 100.0
    at_risk_items: list[dict] = []
    deliveries_mtd = 0
    deliveries_prev = 0
    editor_fault_rate = 0.0
    utilization_pct = 0.0
    if show_prod:
        ed_scope = editor_scope_employee_id(user)
        scope_pred = "assigned_editor_id = %s" if ed_scope is not None else "TRUE"
        scope_arg: tuple = (ed_scope,) if ed_scope is not None else ()
        sla_row = query_one(
            f"""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE sla_status = 'on_track') AS on_track
            FROM deliverables
            WHERE status NOT IN ('completed', 'rejected') AND stage <> 'final_delivery' AND {scope_pred}
            """,  # nosec B608  # scope_pred is a static literal predicate
            scope_arg,
        ) or {}
        tot = int(sla_row.get("total") or 0)
        on_time_pct = round((int(sla_row.get("on_track") or 0) / tot * 100.0) if tot > 0 else 100.0, 1)

        del_row = query_one(
            f"""
            SELECT COUNT(*) FILTER (WHERE (status = 'completed' OR (stage = 'final_delivery' AND status <> 'rejected')) AND COALESCE(delivered_at, updated_at) >= %s) AS mtd,
                   COUNT(*) FILTER (WHERE (status = 'completed' OR (stage = 'final_delivery' AND status <> 'rejected')) AND COALESCE(delivered_at, updated_at) >= %s AND COALESCE(delivered_at, updated_at) < %s) AS prev_m
            FROM deliverables WHERE {scope_pred}
            """,  # nosec B608  # scope_pred is a static literal predicate
            (month_start, prev_month_start, month_start, *scope_arg),
        ) or {}
        deliveries_mtd = int(del_row.get("mtd") or 0)
        deliveries_prev = int(del_row.get("prev_m") or 0)

        rev_fault = query_one(
            """
            SELECT COUNT(*) AS total_revs,
                   COUNT(*) FILTER (WHERE cause = 'editor_error') AS ed_faults
            FROM revisions
            WHERE created_at >= %s
            """,
            (month_start,),
        ) or {}
        tot_revs = int(rev_fault.get("total_revs") or 0)
        editor_fault_rate = round((int(rev_fault.get("ed_faults") or 0) / tot_revs * 100.0), 1) if tot_revs > 0 else 0.0

        week_start = today_d - timedelta(days=today_d.weekday())
        cap_row = query_one(
            """
            SELECT COALESCE((SELECT SUM(e.weekly_capacity_hours) FROM employees e WHERE e.status = 'active' AND e.department = 'Production'), 0) AS cap_hrs,
                   COALESCE((SELECT SUM(COALESCE(te.duration_seconds, 0)) / 3600.0 FROM time_entries te WHERE te.status = 'active' AND te.started_at >= %s), 0) AS tracked_hrs
            """,
            (week_start,),
        ) or {}
        cap_hrs = float(cap_row.get("cap_hrs") or 0)
        tracked_hrs = float(cap_row.get("tracked_hrs") or 0)
        utilization_pct = round(min(100.0, (tracked_hrs / cap_hrs * 100.0)) if cap_hrs > 0 else 0.0, 1)

        at_risk_items = query_all(
            f"""
            SELECT d.id, d.title, d.stage, d.status, d.sla_status, d.due_at, d.revision_count, d.included_revisions_snapshot AS included_revisions
            FROM deliverables d
            WHERE d.sla_status IN ('at_risk', 'overdue') AND d.status NOT IN ('completed', 'rejected') AND {scope_pred.replace('assigned_editor_id', 'd.assigned_editor_id')}
            ORDER BY d.due_at ASC NULLS LAST LIMIT 8
            """,  # nosec B608  # scope_pred is a static literal predicate
            scope_arg,
        )
        tiles.extend([
            {"key": "deliveries_month", "group": "production", "label": "Deliveries (MTD)", "value": deliveries_mtd, "formatted": str(deliveries_mtd), "sub": f"vs {deliveries_prev} last month", "href": "/production", "alert": False},
            {"key": "on_time_rate", "group": "production", "label": "On-time rate", "value": on_time_pct, "formatted": f"{on_time_pct:.1f}%", "sub": "Active SLA health", "href": "/production", "alert": on_time_pct < 80.0},
            {"key": "editor_fault_rate", "group": "production", "label": "Editor-fault revisions", "value": editor_fault_rate, "formatted": f"{editor_fault_rate:.1f}%", "sub": "This month", "href": "/production", "alert": editor_fault_rate > 30.0},
            {"key": "utilization_week", "group": "production", "label": "Team utilization", "value": utilization_pct, "formatted": f"{utilization_pct:.1f}%", "sub": "Tracked vs capacity", "href": "/capacity", "alert": False},
        ])

    team_present = 0
    team_total = 0
    open_red_flags = 0
    att_breakdown = {"present": 0, "late": 0, "absent": 0, "on_leave": 0}
    if show_att:
        t_row = query_one("SELECT COUNT(*) AS c FROM employees WHERE status = 'active'")
        team_total = int(t_row["c"] or 0) if t_row else 0
        for ar in query_all("SELECT status, COUNT(*) AS c FROM attendance_days WHERE work_date = %s GROUP BY status", (today_d,)):
            st = ar["status"]
            if st in ("present", "remote_approved", "remote_pending"):
                att_breakdown["present"] += int(ar["c"] or 0)
            elif st == "late":
                att_breakdown["late"] += int(ar["c"] or 0)
            elif st == "absent":
                att_breakdown["absent"] += int(ar["c"] or 0)
            elif st == "on_leave":
                att_breakdown["on_leave"] += int(ar["c"] or 0)
        team_present = att_breakdown["present"] + att_breakdown["late"]
        rf_row = query_one("SELECT COUNT(*) AS c FROM employee_red_flags WHERE status IN ('open', 'held_outage')")
        open_red_flags = int(rf_row["c"] or 0) if rf_row else 0
        tiles.append({
            "key": "attendance_today",
            "group": "team",
            "label": "Attendance today",
            "value": team_present,
            "formatted": f"{team_present} / {team_total}",
            "sub": f"{att_breakdown['late']} late · {att_breakdown['absent']} absent · {att_breakdown['on_leave']} leave",
            "href": "/attendance",
            "alert": open_red_flags > 0,
        })

    points_widget = None
    if is_gamification_active():
        lb = get_leaderboard(today_d.strftime("%Y-%m"), user)
        lb_rows = lb.get("rows") or []
        my_row = next((r for r in lb_rows if r.get("user_id") == user["id"]), None)
        points_widget = {"month_key": lb["month_key"], "rows": lb_rows[:3], "viewer": my_row}
        top_label = ", ".join(f"{r['full_name'].split()[0]} ({r['confirmed_points']})" for r in lb_rows[:3]) or "No points yet"
        my_pos = f"You: #{my_row['rank']} ({my_row['confirmed_points']} pts)" if my_row else "Points race"
        tiles.append({
            "key": "points_race",
            "group": "team",
            "label": "Points race (Top 3)",
            "value": my_row["confirmed_points"] if my_row else 0,
            "formatted": my_pos,
            "sub": top_label,
            "href": "/points",
            "alert": False,
        })

    # Viewer-scoped approvals waiting (exclude maker's own requests and check module.approve)
    uid = int(user["id"])
    raw_approvals = query_all(
        """
        SELECT id, entity_type, entity_id, reason AS summary, action_type, creator_id, created_at
        FROM approvals
        WHERE status = 'pending' AND creator_id <> %s
        ORDER BY created_at DESC LIMIT 40
        """,
        (uid,),
    )
    approvals_waiting: list[dict] = []
    for ap in raw_approvals:
        mod = APPROVAL_ENTITY_MODULE.get(ap["entity_type"])
        if not mod or not decide(user, mod, "approve").allowed:
            continue
        if ap.get("entity_id") and not can_access_entity(user, ap["entity_type"], int(ap["entity_id"])):
            continue
        approvals_waiting.append(ap)
    approvals_waiting = approvals_waiting[:8]
    tiles.append({
        "key": "approvals_waiting",
        "group": "actions",
        "label": "Approvals waiting",
        "value": len(approvals_waiting),
        "formatted": str(len(approvals_waiting)),
        "sub": "Awaiting your review",
        "href": "/inbox",
        "alert": len(approvals_waiting) > 0,
    })

    goals_summary = []
    if show_goals:
        from app.goal_metrics import build_goal_tree

        gp = query_one("SELECT id FROM goal_periods WHERE status = 'active' ORDER BY starts_on DESC LIMIT 1")
        if gp:
            g_rows = query_all("SELECT * FROM goals WHERE period_id = %s AND visibility = 'company' AND archived_at IS NULL ORDER BY id", (gp["id"],))
            gids = [int(x["id"]) for x in g_rows]
            krs = query_all("SELECT * FROM goal_key_results WHERE goal_id = ANY(%s) ORDER BY id", (gids,)) if gids else []
            for node in build_goal_tree(g_rows, krs)[:6]:
                goals_summary.append({
                    "id": node["id"],
                    "title": node["title"],
                    "status": node["status"],
                    "avg_progress": round(float(node.get("progress_pct") or 0), 1),
                })

    # "Needs you" short actionable list
    needs_you: list[dict] = []
    for ap in approvals_waiting[:4]:
        needs_you.append({"kind": "approval", "title": ap.get("summary") or f"{ap['entity_type']} #{ap['entity_id']}", "meta": "Pending approval", "href": "/admin", "severity": "warn"})
    if show_prod:
        for item in at_risk_items[:3]:
            needs_you.append({"kind": "deliverable", "title": item["title"], "meta": f"SLA {item['sla_status']}", "href": f"/production?highlight={item['id']}", "severity": "danger" if item["sla_status"] == "overdue" else "warn"})
    if show_crm:
        no_next = query_all(
            "SELECT id, lead_name, stage FROM leads WHERE owner_id = %s AND stage NOT IN ('won', 'lost') AND COALESCE(next_action, '') = '' ORDER BY updated_at DESC LIMIT 4",
            (uid,),
        )
        for dl in no_next:
            needs_you.append({"kind": "deal", "title": f"Set next step: {dl['lead_name']}", "meta": f"Stage: {dl['stage']}", "href": "/crm/pipeline", "severity": "warn"})

    weekly_ceo_report = redact_ceo_report_for(user, get_latest_weekly_ceo_report()) if show_bi else None

    return {
        "currency": currency,
        "show_finance": show_money,
        "show_money_tiles": show_money,
        "show_crm": show_crm,
        "show_prod": show_prod,
        "show_goals": show_goals,
        "show_att": show_att,
        "show_bi": show_bi,
        "tiles": tiles,
        "money": money_summary if show_money else None,
        "revenue_mtd_bdt": money_summary.get("revenue_mtd_bdt", 0.0) if show_money else 0.0,
        "ar_overdue_bdt": money_summary.get("ar_overdue_bdt", 0.0) if show_money else 0.0,
        "ar_overdue_count": money_summary.get("ar_overdue_count", 0) if show_money else 0,
        "on_time_pct": on_time_pct,
        "pipeline_weighted": pipeline_weighted,
        "pipeline_open_count": pipeline_open_count,
        "team_present": team_present,
        "team_total": team_total,
        "open_red_flags": open_red_flags,
        "goals_summary": goals_summary,
        "at_risk_items": at_risk_items,
        "approvals_waiting": approvals_waiting,
        "points_widget": points_widget,
        "needs_you": needs_you[:10],
        "weekly_ceo_report": weekly_ceo_report,
    }


@bi_bp.route("/overview/api/v3/summary")
@require_module("overview", "view")
def overview_api_v3_summary():
    _, currency = _bi_params()
    data = compute_overview_summary(g.current_user, currency=currency)
    return jsonify({"ok": True, **jsonable(data)})


def can_refresh_ceo_report(user: dict | None) -> bool:
    from app.permissions import decide

    return bool(user) and (is_superadmin_user(user) or decide(user, "bi", "edit").allowed)


def redact_ceo_report_for(user: dict | None, report: dict | None) -> dict | None:
    """Drop the finance block server-side unless the caller holds accounting.view (ADR-049, ADR-051)."""
    from app.permissions import decide

    if not report:
        return report
    if user and (is_superadmin_user(user) or decide(user, "accounting", "view").allowed):
        return report
    return {k: v for k, v in report.items() if k != "finance"}


@bi_bp.route("/overview/api/v3/ceo-report", methods=["GET", "POST"])
@require_module("overview", "view")
def overview_api_v3_ceo_report():
    from app.permissions import decide
    from app.playbooks_v3 import build_weekly_ceo_report, generate_weekly_ceo_report, get_latest_weekly_ceo_report

    if not (decide(g.current_user, "bi", "view").allowed or is_superadmin_user(g.current_user)):
        return jsonify({"error": "Forbidden: requires bi.view"}), 403
    if request.method == "POST":
        # Stores, pushes and emails the report: an explicit CSRF-protected action for bi.edit holders only.
        if not can_refresh_ceo_report(g.current_user):
            return jsonify({"error": "Forbidden: requires bi.edit"}), 403
        rep = generate_weekly_ceo_report(actor_id=g.current_user["id"])
        return jsonify({"ok": True, "report": redact_ceo_report_for(g.current_user, rep)})
    # GET never writes or sends: the latest stored report, else a read-only preview.
    rep = get_latest_weekly_ceo_report()
    preview = rep is None
    if preview:
        rep = build_weekly_ceo_report()
    return jsonify({"ok": True, "preview": preview, "report": redact_ceo_report_for(g.current_user, rep)})


@bi_bp.route("/overview")
@require_module("overview", "view")
def executive_overview():
    """Executive Overview Cockpit (Section 5.6.1 / v3 §5.5). Money tiles hide without accounting.view."""
    _, currency = _bi_params()
    summary = compute_overview_summary(g.current_user, currency=currency)
    return render_template("overview.html", can_refresh_ceo_report=can_refresh_ceo_report(g.current_user), **summary)
