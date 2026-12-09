"""Executive & Operational Deep Analytics BI blueprint (/bi, /bi/api/summary, /bi/export.csv)."""
from __future__ import annotations

import csv
from decimal import Decimal
import io

from flask import Blueprint, Response, jsonify, render_template, request

from app.analytics_service import compute_bi_analytics
from app.rbac import require_module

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


@bi_bp.route("/overview")
@require_module("overview", "view")
def executive_overview():
    """Executive Overview Cockpit (Section 5.6.1). People figures show counts only."""
    from flask import g
    from app.db import query_all, query_one
    from app.permissions import decide
    from app.utils import today_dhaka

    user = g.current_user
    _, currency = _bi_params()
    show_finance = decide(user, "accounting", "view").allowed or decide(user, "bi", "view").allowed
    show_crm = decide(user, "crm", "view").allowed
    show_prod = decide(user, "production", "view").allowed
    show_goals = decide(user, "goals", "view").allowed
    show_att = decide(user, "attendance", "view").allowed

    revenue_mtd_bdt = 0.0
    ar_overdue_bdt = 0.0
    ar_overdue_count = 0
    if show_finance:
        rev_row = query_one(
            """
            SELECT COALESCE(SUM(total_bdt_invoice_date), 0) AS amt
            FROM invoices
            WHERE status <> 'voided'
              AND date_trunc('month', issue_date) = date_trunc('month', (NOW() AT TIME ZONE 'Asia/Dhaka')::date)
            """
        )
        revenue_mtd_bdt = float(rev_row["amt"] or 0) if rev_row else 0.0
        ar_row = query_one(
            """
            SELECT COUNT(*) AS c,
                   COALESCE(SUM(GREATEST(
                       total_bdt_invoice_date
                       - COALESCE((SELECT SUM(p.amount_received_fx * invoices.fx_rate_to_bdt) FROM payments p WHERE p.invoice_id = invoices.id AND p.status = 'posted'), 0)
                       - COALESCE((SELECT SUM(cn.amount_bdt) FROM credit_notes cn WHERE cn.invoice_id = invoices.id AND cn.refund_channel = 'ar_credit'), 0),
                       0
                   )), 0) AS amt
            FROM invoices
            WHERE status IN ('sent', 'partial') AND due_date < (NOW() AT TIME ZONE 'Asia/Dhaka')::date
            """
        )
        ar_overdue_count = int(ar_row["c"] or 0) if ar_row else 0
        ar_overdue_bdt = float(ar_row["amt"] or 0) if ar_row else 0.0

    on_time_pct = 100.0
    at_risk_items = []
    if show_prod:
        sla_row = query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE sla_status = 'on_track') AS on_track
            FROM deliverables
            WHERE stage <> 'final_delivery'
            """
        )
        tot = int(sla_row["total"] or 0) if sla_row else 0
        ot = int(sla_row["on_track"] or 0) if sla_row else 0
        on_time_pct = round((ot / tot * 100.0) if tot > 0 else 100.0, 1)
        at_risk_items = query_all(
            """
            SELECT d.id, d.title, d.stage, d.sla_status, d.due_at, d.revision_count, d.included_revisions_snapshot AS included_revisions
            FROM deliverables d
            WHERE d.sla_status IN ('at_risk', 'overdue') AND d.stage <> 'final_delivery'
            ORDER BY d.due_at ASC NULLS LAST LIMIT 8
            """
        )

    pipeline_weighted = 0.0
    pipeline_open_count = 0
    if show_crm:
        pipe_row = query_one(
            """
            SELECT COUNT(*) AS c,
                   COALESCE(SUM(COALESCE(estimated_budget, 0) * (
                       CASE stage
                           WHEN 'new' THEN 0.10
                           WHEN 'discovery' THEN 0.25
                           WHEN 'proposal' THEN 0.50
                           WHEN 'negotiation' THEN 0.75
                           WHEN 'deposit_paid' THEN 0.90
                           ELSE 0.25
                       END
                   )), 0) AS weighted
            FROM leads
            WHERE stage NOT IN ('won', 'lost')
            """
        )
        pipeline_open_count = int(pipe_row["c"] or 0) if pipe_row else 0
        pipeline_weighted = round(float(pipe_row["weighted"] or 0), 2) if pipe_row else 0.0

    team_present = 0
    team_total = 0
    open_red_flags = 0
    if show_att:
        t_row = query_one("SELECT COUNT(*) AS c FROM employees WHERE status = 'active'")
        team_total = int(t_row["c"] or 0) if t_row else 0
        p_row = query_one(
            "SELECT COUNT(*) AS c FROM attendance_days WHERE work_date = %s AND status IN ('present', 'late', 'remote_approved', 'remote_pending')",
            (today_dhaka(),),
        )
        team_present = int(p_row["c"] or 0) if p_row else 0
        rf_row = query_one("SELECT COUNT(*) AS c FROM employee_red_flags WHERE status IN ('open', 'held_outage')")
        open_red_flags = int(rf_row["c"] or 0) if rf_row else 0

    goals_summary = []
    if show_goals:
        from app.goal_metrics import build_goal_tree
        gp = query_one("SELECT id FROM goal_periods WHERE status = 'active' ORDER BY starts_on DESC LIMIT 1")
        if gp:
            g_rows = query_all("SELECT * FROM goals WHERE period_id = %s AND visibility = 'company' ORDER BY id", (gp["id"],))
            gids = [int(x["id"]) for x in g_rows]
            krs = query_all("SELECT * FROM goal_key_results WHERE goal_id = ANY(%s) ORDER BY id", (gids,)) if gids else []
            tree = build_goal_tree(g_rows, krs)
            for node in tree[:6]:
                goals_summary.append({
                    "id": node["id"],
                    "title": node["title"],
                    "status": node["status"],
                    "avg_progress": round(float(node.get("progress_pct") or 0), 1),
                })

    approvals_waiting = query_all(
        """
        SELECT id, entity_type, entity_id, reason AS summary, action_type, created_at
        FROM approvals
        WHERE status = 'pending'
        ORDER BY created_at DESC LIMIT 8
        """
    )

    from app.gamification import get_leaderboard, is_gamification_active

    points_widget = None
    if is_gamification_active():
        lb = get_leaderboard(today_dhaka().strftime("%Y-%m"), user)
        points_widget = {"month_key": lb["month_key"], "rows": lb["rows"][:5]}

    return render_template(
        "overview.html",
        currency=currency,
        show_finance=show_finance,
        show_crm=show_crm,
        show_prod=show_prod,
        show_goals=show_goals,
        show_att=show_att,
        revenue_mtd_bdt=revenue_mtd_bdt,
        ar_overdue_bdt=ar_overdue_bdt,
        ar_overdue_count=ar_overdue_count,
        on_time_pct=on_time_pct,
        pipeline_weighted=pipeline_weighted,
        pipeline_open_count=pipeline_open_count,
        team_present=team_present,
        team_total=team_total,
        open_red_flags=open_red_flags,
        goals_summary=goals_summary,
        at_risk_items=at_risk_items,
        approvals_waiting=approvals_waiting,
        points_widget=points_widget,
    )
