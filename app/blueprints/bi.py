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
