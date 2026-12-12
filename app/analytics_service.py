"""Deep Agency & Post-Production Analytics Service (Shared by /bi, /, /clients, and MCP)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.db import query_all, query_one
from app.safe_input import sql_identifier
from app.settings_engine import get_setting


def _period_start(date_range: str) -> datetime | None:
    now = datetime.now(timezone.utc)
    r = (date_range or "90d").lower().strip()
    if r == "7d":
        return now - timedelta(days=7)
    if r == "30d":
        return now - timedelta(days=30)
    if r == "90d":
        return now - timedelta(days=90)
    if r == "ytd":
        return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


def cash_collected_bdt(since_date=None):
    """Settled collections net of posted cash refunds. The figure is collections, not operating cash."""
    pay_filter = "AND payment_date >= %s" if since_date else ""
    cn_filter = "AND je.entry_date >= %s" if since_date else ""
    params: tuple = (since_date,) if since_date else ()
    pay = query_one(
        f"SELECT COALESCE(SUM(actual_bdt_received), 0) AS bdt FROM payments WHERE status <> 'voided' {pay_filter}",  # nosec B608
        params,
    )
    refund = query_one(
        f"""
        SELECT COALESCE(SUM(cn.refund_actual_bdt), 0) AS bdt
        FROM credit_notes cn
        JOIN journal_entries je ON je.id = cn.journal_entry_id
        WHERE cn.refund_channel <> 'ar_credit' AND je.status = 'posted' {cn_filter}
        """,  # nosec B608
        params,
    )
    return Decimal(str((pay or {}).get("bdt") or 0)) - Decimal(str((refund or {}).get("bdt") or 0))


def open_ar_bdt_sql(alias: str = "i") -> str:
    """Open AR per invoice in BDT = invoice-date BDT minus the AR actually relieved in the GL minus AR credit notes."""
    alias = sql_identifier(alias)
    return f"""GREATEST(
            0,
            {alias}.total_bdt_invoice_date
            - COALESCE((
                SELECT SUM(jl.credit_bdt)
                FROM payments p
                JOIN journal_lines jl ON jl.journal_entry_id = p.journal_entry_id
                JOIN accounts ar ON ar.id = jl.account_id AND ar.code = '1100'
                WHERE p.invoice_id = {alias}.id AND p.status = 'posted'
            ), 0)
            - COALESCE((
                SELECT SUM(cn.amount_bdt)
                FROM credit_notes cn WHERE cn.invoice_id = {alias}.id AND cn.refund_channel = 'ar_credit'
            ), 0)
        )"""  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md


DHAKA_TODAY_SQL = "(NOW() AT TIME ZONE 'Asia/Dhaka')::date"
PAY_COST_SOURCES_SQL = "pi.source_type IN ('project', 'bonus')"
PAY_COST_DATE_SQL = "COALESCE(pi.approved_at, pi.created_at)"


def _conv(amount_bdt: Any, currency: str, usd_rate: Any) -> float:
    """Convert a BDT amount for display with Decimal arithmetic; only the final rounded value becomes a float."""
    amount = Decimal(str(amount_bdt or 0))
    if (currency or "BDT").upper() == "USD":
        rate = Decimal(str(usd_rate or 0))
        if rate <= 0:
            return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        return float((amount / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def compute_retainer_health() -> dict[str, Any]:
    """Lightweight retainer burn-rate monitor (used by /clients without running the full BI computation)."""
    burn_threshold = float(get_setting("clients", "burn_over_servicing_percent", 85))
    retainer_rows = query_all(
        """
        SELECT c.id AS contract_id, c.contract_code, cl.company_name, cv.currency, cv.monthly_fee,
               cv.monthly_deliverables, cv.retainer_credits_remaining,
               COALESCE((SELECT SUM(p.sold_hours) FROM projects p WHERE p.contract_id = c.id), 40) AS sold_hours,
               COALESCE((SELECT SUM(GREATEST(d.logged_hours, d.estimated_hours * CASE WHEN d.stage='final_delivery' THEN 1.0 ELSE 0.5 END))
                         FROM deliverables d JOIN projects p2 ON p2.id = d.project_id WHERE p2.contract_id = c.id), 0) AS consumed_hours
        FROM contracts c
        JOIN clients cl ON cl.id = c.client_id
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        WHERE c.status = 'active'
        ORDER BY c.id
        """
    )
    retainer_health = []
    over_servicing_alerts = []
    for rt in retainer_rows:
        sold = float(rt["sold_hours"] or 40)
        consumed = float(rt["consumed_hours"] or 0)
        burn_pct = round((consumed / max(1.0, sold)) * 100, 1)
        alert = burn_pct >= burn_threshold
        item = {
            "contract_code": rt["contract_code"],
            "company_name": rt["company_name"],
            "monthly_fee": float(rt["monthly_fee"] or 0),
            "currency": rt["currency"],
            "credits_left": int(rt["retainer_credits_remaining"] or 0),
            "allowance": int(rt["monthly_deliverables"] or 0),
            "sold_hours": round(sold, 1),
            "consumed_hours": round(consumed, 1),
            "burn_pct": burn_pct,
            "over_servicing": alert,
        }
        retainer_health.append(item)
        if alert:
            over_servicing_alerts.append(item)
    return {"retainer_health": retainer_health, "over_servicing_alerts": over_servicing_alerts}


def compute_bi_analytics(date_range: str = "90d", currency: str = "BDT") -> dict[str, Any]:
    """Compute executive, financial, burn-rate, production, CRM, and people telemetry."""
    fx_row = query_one("SELECT rate_to_bdt FROM fx_rates WHERE currency = 'USD' AND effective_date <= (NOW() AT TIME ZONE 'Asia/Dhaka')::date ORDER BY effective_date DESC LIMIT 1")
    usd_rate = Decimal(str(fx_row["rate_to_bdt"])) if fx_row and fx_row["rate_to_bdt"] else None
    fx_warnings: list[str] = []
    curr = "USD" if (currency or "BDT").upper() == "USD" else "BDT"
    if curr == "USD" and not usd_rate:
        curr = "BDT"
        fx_warnings.append("No USD FX rate configured; figures are shown in BDT.")
    usd_rate = usd_rate or Decimal("1")
    since_dt = _period_start(date_range)
    since_date = since_dt.date() if since_dt else None
    burn_threshold = float(get_setting("clients", "burn_over_servicing_percent", 85))

    inv_date_filter = "AND i.issue_date >= %s" if since_date else ""
    inv_params: tuple = (since_date,) if since_date else ()
    pi_date_filter = f"AND {PAY_COST_DATE_SQL} >= %s" if since_dt else ""
    pi_params: tuple = (since_dt,) if since_dt else ()
    deliv_filter = "AND d.created_at >= %s" if since_dt else ""
    deliv_params: tuple = (since_dt,) if since_dt else ()

    fx_lateral = """
        CROSS JOIN LATERAL (
            SELECT CASE WHEN {ccy} = 'BDT' THEN 1::numeric ELSE (
                SELECT f.rate_to_bdt FROM fx_rates f
                WHERE f.currency = {ccy} AND f.effective_date <= (NOW() AT TIME ZONE 'Asia/Dhaka')::date ORDER BY f.effective_date DESC LIMIT 1
            ) END AS rate
        ) fxr
    """
    mrr_row = query_one(
        f"""
        SELECT COALESCE(SUM(cv.monthly_fee * fxr.rate) FILTER (WHERE fxr.rate IS NOT NULL), 0) AS mrr_bdt,
               COUNT(*) FILTER (WHERE fxr.rate IS NULL) AS missing_fx
        FROM contracts c
        JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        {fx_lateral.format(ccy="cv.currency")}
        WHERE c.status = 'active' AND cv.billing_type = 'retainer'
        """  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
    )
    mrr_bdt = float(mrr_row["mrr_bdt"] or 0) if mrr_row else 0.0
    if mrr_row and int(mrr_row["missing_fx"] or 0):
        fx_warnings.append(f"{int(mrr_row['missing_fx'])} active retainer contract(s) excluded from MRR: missing FX rate.")

    rev_row = query_one(
        f"SELECT COALESCE(SUM(i.total_bdt_invoice_date - i.vat_bdt), 0) AS total_rev_bdt FROM invoices i WHERE i.status IN ('sent', 'partial', 'paid') {inv_date_filter}",  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        inv_params,
    )
    cn_row = query_one(
        f"""
        SELECT COALESCE(SUM(cn.amount_bdt - cn.vat_bdt), 0) AS total_cn_bdt
        FROM credit_notes cn JOIN invoices i ON i.id = cn.invoice_id
        WHERE i.status <> 'voided' {inv_date_filter}
        """,  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        inv_params,
    )
    rev_bdt = float(Decimal(str((rev_row or {}).get("total_rev_bdt") or 0)) - Decimal(str((cn_row or {}).get("total_cn_bdt") or 0)))

    cash_bdt = float(cash_collected_bdt(since_date))

    bookings_row = query_one(
        f"""
        SELECT COALESCE(SUM(pr.total_amount * fxr.rate) FILTER (WHERE fxr.rate IS NOT NULL), 0) AS booked_bdt,
               COUNT(*) FILTER (WHERE fxr.rate IS NULL) AS missing_fx
        FROM proposals pr
        {fx_lateral.format(ccy="pr.currency")}
        WHERE pr.status IN ('accepted', 'converted')
        """  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
    )
    booked_bdt = float(bookings_row["booked_bdt"] or 0) if bookings_row else 0.0
    if bookings_row and int(bookings_row["missing_fx"] or 0):
        fx_warnings.append(f"{int(bookings_row['missing_fx'])} accepted proposal(s) excluded from bookings: missing FX rate.")

    ar_row = query_one(
        f"""
        SELECT COALESCE(SUM({open_ar_bdt_sql("i")}), 0) AS open_ar_bdt
        FROM invoices i
        WHERE i.status IN ('sent', 'partial')
        """  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
    )
    open_ar_bdt = float(ar_row["open_ar_bdt"] or 0) if ar_row else 0.0

    pay_row = query_one(
        f"SELECT COALESCE(SUM(pi.amount_bdt), 0) AS total_pay_bdt FROM pay_items pi WHERE pi.status IN ('approved', 'accrued', 'paid') AND {PAY_COST_SOURCES_SQL} {pi_date_filter}",  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        pi_params,
    )
    pay_bdt = float(pay_row["total_pay_bdt"] or 0) if pay_row else 0.0
    pay_pct_of_rev = round((pay_bdt / rev_bdt) * 100, 1) if rev_bdt > 0 else 0.0

    prod_stats = query_one(
        f"""
        SELECT
            COUNT(*) AS total_deliv,
            COUNT(*) FILTER (WHERE d.stage = 'final_delivery' AND d.status <> 'rejected') AS delivered,
            COUNT(*) FILTER (WHERE d.stage = 'final_delivery' AND d.status <> 'rejected' AND (d.delivered_at IS NULL OR d.delivered_at <= d.due_at)) AS on_time,
            COALESCE(AVG(d.revision_count), 0) AS avg_revisions,
            COALESCE(AVG(GREATEST(0, (EXTRACT(EPOCH FROM (d.delivered_at - d.footage_received_at)) - COALESCE(d.sla_paused_seconds, 0)) / 3600.0)) FILTER (WHERE d.delivered_at IS NOT NULL), 0) AS avg_internal_tat,
            COALESCE(AVG(COALESCE(d.sla_paused_seconds, 0) / 3600.0), 0) AS avg_wait_hours
        FROM deliverables d
        WHERE 1=1 {deliv_filter}
        """,  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        deliv_params,
    )
    on_time_rate = round((prod_stats["on_time"] / prod_stats["delivered"]) * 100, 1) if prod_stats and prod_stats["delivered"] else 100.0

    att_filter = "WHERE work_date >= %s" if since_date else ""
    att_params: tuple = (since_date,) if since_date else ()
    att_stats = query_one(
        f"""
        SELECT
            COUNT(*) AS total_days,
            COUNT(*) FILTER (WHERE status IN ('present', 'late', 'half_day')) AS attended_days,
            COUNT(*) FILTER (WHERE status = 'present') AS on_time_days,
            COALESCE(SUM(ot_minutes), 0) / 60.0 AS total_ot
        FROM attendance_days
        {att_filter}
        """,  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        att_params,
    )
    att_rate = round((att_stats["attended_days"] / att_stats["total_days"]) * 100, 1) if att_stats and att_stats["total_days"] else 100.0
    punctuality_rate = round((att_stats["on_time_days"] / att_stats["attended_days"]) * 100, 1) if att_stats and att_stats["attended_days"] else 100.0

    # 1. Client Profitability Matrix + Burn Rate (respects date_range across sub-tables)
    d3_filter = "AND d3.created_at >= %s" if since_dt else ""
    d4_filter = "AND d4.created_at >= %s" if since_dt else ""
    profit_params = inv_params + inv_params + pi_params + deliv_params + deliv_params
    profit_rows = query_all(
        f"""
        SELECT c.id, c.company_name, c.billing_currency,
               COALESCE((SELECT SUM(i.total_bdt_invoice_date - i.vat_bdt) FROM invoices i WHERE i.client_id = c.id AND i.status IN ('sent', 'partial', 'paid') {inv_date_filter}), 0)
               - COALESCE((SELECT SUM(cn.amount_bdt - cn.vat_bdt) FROM credit_notes cn JOIN invoices ci ON ci.id = cn.invoice_id
                           WHERE ci.client_id = c.id AND ci.status <> 'voided' {inv_date_filter.replace("i.", "ci.")}), 0) AS rev_bdt,
               COALESCE((SELECT SUM(pi.amount_bdt) FROM pay_items pi JOIN projects p2 ON p2.id = pi.project_id WHERE p2.client_id = c.id AND pi.status IN ('approved', 'accrued', 'paid') AND {PAY_COST_SOURCES_SQL} {pi_date_filter}), 0) AS cost_bdt,
               COALESCE((SELECT SUM(p3.sold_hours) FROM projects p3 WHERE p3.client_id = c.id AND p3.status = 'active'), 0) AS sold_hours,
               COALESCE((SELECT SUM(GREATEST(d3.logged_hours, d3.estimated_hours * CASE WHEN d3.stage='final_delivery' THEN 1.0 ELSE 0.5 END)) FROM deliverables d3 WHERE d3.client_id = c.id {d3_filter}), 0) AS consumed_hours,
               COALESCE((SELECT COUNT(*) FROM deliverables d4 WHERE d4.client_id = c.id {d4_filter}), 0) AS deliv_count
        FROM clients c
        ORDER BY rev_bdt DESC
        """,  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
        profit_params,
    )
    client_profitability = []
    for r in profit_rows:
        r_bdt = float(r["rev_bdt"] or 0)
        c_bdt = float(r["cost_bdt"] or 0)
        margin_bdt = r_bdt - c_bdt
        margin_pct = round((margin_bdt / r_bdt) * 100, 1) if r_bdt > 0 else (100.0 if margin_bdt > 0 else 0.0)
        sold = float(r["sold_hours"] or 0)
        consumed = float(r["consumed_hours"] or 0)
        burn_pct = round((consumed / sold) * 100, 1) if sold > 0 else 0.0
        eff_rate = round(_conv(r_bdt, curr, usd_rate) / max(1.0, consumed), 2) if consumed > 0 else 0.0
        client_profitability.append({
            "client_id": r["id"],
            "company_name": r["company_name"],
            "revenue": _conv(r_bdt, curr, usd_rate),
            "rev_bdt": round(r_bdt, 2),
            "cost": _conv(c_bdt, curr, usd_rate),
            "margin": _conv(margin_bdt, curr, usd_rate),
            "margin_pct": margin_pct,
            "sold_hours": round(sold, 1),
            "consumed_hours": round(consumed, 1),
            "burn_pct": burn_pct,
            "over_servicing": burn_pct >= burn_threshold,
            "effective_hourly_rate": eff_rate,
            "deliverables": r["deliv_count"],
        })

    # 2. Retainer Health & Burn-Rate Monitor
    _retainer = compute_retainer_health()
    retainer_health = _retainer["retainer_health"]
    over_servicing_alerts = _retainer["over_servicing_alerts"]

    # 3. Bookings vs Earned vs Cash Collected (+90-Day Forward Forecast)
    earned_map = {
        r["ym"]: float(r["earned_bdt"] or 0)
        for r in query_all(
            """
            SELECT to_char(issue_date, 'YYYY-MM') AS ym,
                   COALESCE(SUM(total_bdt_invoice_date - vat_bdt), 0) AS earned_bdt
            FROM invoices WHERE status IN ('sent', 'partial', 'paid')
            GROUP BY ym
            """
        )
    }
    for r in query_all(
        """
        SELECT to_char(je.entry_date, 'YYYY-MM') AS ym,
               COALESCE(SUM(cn.amount_bdt - cn.vat_bdt), 0) AS cn_bdt
        FROM credit_notes cn
        JOIN invoices i ON i.id = cn.invoice_id
        JOIN journal_entries je ON je.id = cn.journal_entry_id
        WHERE i.status <> 'voided' AND je.status = 'posted'
        GROUP BY ym
        """
    ):
        earned_map[r["ym"]] = earned_map.get(r["ym"], 0.0) - float(r["cn_bdt"] or 0)
    rev_cash_months = [{"ym": ym, "earned_bdt": earned_map[ym]} for ym in sorted(earned_map)]
    cash_months = {
        r["ym"]: float(r["cash_bdt"] or 0)
        for r in query_all(
            "SELECT to_char(payment_date, 'YYYY-MM') AS ym, COALESCE(SUM(actual_bdt_received), 0) AS cash_bdt FROM payments WHERE status <> 'voided' GROUP BY ym"
        )
    }
    for r in query_all(
        """
        SELECT to_char(je.entry_date, 'YYYY-MM') AS ym,
               COALESCE(SUM(cn.refund_actual_bdt), 0) AS refund_bdt
        FROM credit_notes cn
        JOIN journal_entries je ON je.id = cn.journal_entry_id
        WHERE cn.refund_channel <> 'ar_credit' AND je.status = 'posted'
        GROUP BY ym
        """
    ):
        cash_months[r["ym"]] = cash_months.get(r["ym"], 0.0) - float(r["refund_bdt"] or 0)
    bookings_vs_earned = []
    for rm in rev_cash_months[-6:]:
        ym = rm["ym"]
        e_bdt = float(rm["earned_bdt"] or 0)
        c_bdt = cash_months.get(ym, 0.0)
        bookings_vs_earned.append({
            "period": ym,
            "earned": _conv(e_bdt, curr, usd_rate),
            "cash_collected": _conv(c_bdt, curr, usd_rate),
            "bookings": _conv(max(e_bdt, mrr_bdt), curr, usd_rate),
            "kind": "actual",
        })
    hist_earned = sum(float(r["earned_bdt"] or 0) for r in rev_cash_months[-6:])
    hist_cash = sum(cash_months.get(r["ym"], 0.0) for r in rev_cash_months[-6:])
    collection_ratio = min(1.0, max(0.0, hist_cash / hist_earned)) if hist_earned > 0 else 1.0
    now_dt = datetime.now(timezone.utc)
    for m_off in (1, 2, 3):
        f_dt = now_dt + timedelta(days=30 * m_off)
        bookings_vs_earned.append({
            "period": f_dt.strftime("%Y-%m (Proj)"),
            "earned": _conv(mrr_bdt, curr, usd_rate),
            "cash_collected": _conv(mrr_bdt * collection_ratio, curr, usd_rate),
            "bookings": _conv(mrr_bdt, curr, usd_rate),
            "kind": "forecast",
        })

    # 4. AR Aging (Detailed Buckets)
    aging_rows = query_all(
        f"""
        SELECT
            CASE
                WHEN {DHAKA_TODAY_SQL} <= due_date THEN 'Current'
                WHEN {DHAKA_TODAY_SQL} - due_date <= 30 THEN '1-30 Days'
                WHEN {DHAKA_TODAY_SQL} - due_date <= 60 THEN '31-60 Days'
                ELSE '60+ Days'
            END AS bucket,
            COALESCE(SUM({open_ar_bdt_sql("invoices")}), 0) AS amount_bdt
        FROM invoices
        WHERE status IN ('sent', 'partial')
        GROUP BY bucket
        """  # nosec B608  # fragments are module literals or an identifier-validated alias; values bound, see docs/security/SQL_REVIEW.md
    )
    aging = [{"bucket": a["bucket"], "amount": _conv(float(a["amount_bdt"] or 0), curr, usd_rate), "amount_bdt": float(a["amount_bdt"] or 0)} for a in aging_rows]

    # 5. FX Gain / Loss Trend (settlements and cash refunds; positive is a gain, matching payments.fx_gain_loss_bdt)
    fx_map: dict[str, float] = {}
    for r in query_all(
        """
        SELECT to_char(payment_date, 'YYYY-MM') AS ym,
               COALESCE(SUM(fx_gain_loss_bdt), 0) AS net_fx_bdt
        FROM payments
        WHERE status <> 'voided'
        GROUP BY ym
        """
    ):
        fx_map[r["ym"]] = float(r["net_fx_bdt"] or 0)
    for r in query_all(
        """
        SELECT to_char(je.entry_date, 'YYYY-MM') AS ym,
               COALESCE(SUM(cn.refund_fx_diff_bdt), 0) AS refund_fx_bdt
        FROM credit_notes cn
        JOIN journal_entries je ON je.id = cn.journal_entry_id
        WHERE cn.refund_channel <> 'ar_credit' AND je.status = 'posted'
        GROUP BY ym
        """
    ):
        fx_map[r["ym"]] = fx_map.get(r["ym"], 0.0) + float(r["refund_fx_bdt"] or 0)
    fx_trend = [{"period": ym, "net_fx_bdt": round(fx_map[ym], 2)} for ym in sorted(fx_map)]

    # 6. Editor Efficiency Leaderboard (Internal TAT excludes Client-Wait Pause)
    editor_rows = query_all(
        """
        SELECT e.id, e.full_name, e.weekly_capacity_hours,
               COUNT(d.id) AS total_assigned,
               COUNT(d.id) FILTER (WHERE d.stage = 'final_delivery' AND d.status <> 'rejected') AS delivered_count,
               COUNT(d.id) FILTER (WHERE d.stage = 'final_delivery' AND d.status <> 'rejected' AND d.revision_count <= d.included_revisions_snapshot) AS clean_pass_count,
               COALESCE(AVG(GREATEST(0, (EXTRACT(EPOCH FROM (d.delivered_at - d.footage_received_at)) - COALESCE(d.sla_paused_seconds, 0)) / 3600.0)) FILTER (WHERE d.delivered_at IS NOT NULL), 0) AS avg_internal_tat,
               COALESCE(AVG(d.revision_count), 0) AS avg_rev,
               COALESCE(SUM(d.estimated_hours) FILTER (WHERE d.stage <> 'final_delivery'), 0) AS active_alloc_hrs
        FROM employees e
        LEFT JOIN deliverables d ON d.assigned_editor_id = e.id
        WHERE e.status = 'active' AND e.department = 'Production'
        GROUP BY e.id, e.full_name, e.weekly_capacity_hours
        ORDER BY delivered_count DESC, avg_internal_tat ASC
        """
    )
    editor_leaderboard = []
    for er in editor_rows:
        deliv_cnt = int(er["delivered_count"] or 0)
        cap = float(er["weekly_capacity_hours"] or 40)
        alloc = float(er["active_alloc_hrs"] or 0)
        editor_leaderboard.append({
            "name": er["full_name"],
            "assigned": int(er["total_assigned"] or 0),
            "delivered": deliv_cnt,
            "first_pass_pct": round((int(er["clean_pass_count"] or 0) / deliv_cnt) * 100, 1) if deliv_cnt else 100.0,
            "avg_internal_tat": round(float(er["avg_internal_tat"] or 0), 1),
            "avg_revisions": round(float(er["avg_rev"] or 0), 2),
            "utilization_pct": round(min(100.0, (alloc / max(1.0, cap)) * 100), 1),
        })

    # 7. Stage Bottleneck Dwell Hours
    stage_rows = query_all(
        """
        SELECT stage, COUNT(*) AS count,
               COALESCE(AVG(GREATEST(0, EXTRACT(EPOCH FROM ((NOW() AT TIME ZONE 'UTC') - updated_at)) / 3600.0)), 0) AS avg_dwell_hours
        FROM deliverables
        WHERE stage <> 'final_delivery'
        GROUP BY stage
        ORDER BY avg_dwell_hours DESC
        """
    )
    stage_bottlenecks = [{"stage": r["stage"], "count": int(r["count"]), "avg_dwell_hours": round(float(r["avg_dwell_hours"] or 0), 1)} for r in stage_rows]

    # 8. CRM Funnel & ROI
    crm_stages = query_all("SELECT stage, COUNT(*) AS cnt, COALESCE(SUM(estimated_budget), 0) AS val FROM leads GROUP BY stage ORDER BY cnt DESC")
    crm_sources = query_all(
        """
        SELECT source, COUNT(*) AS leads,
               COUNT(*) FILTER (WHERE stage = 'won') AS won,
               COALESCE(SUM(estimated_budget), 0) AS pipeline_val
        FROM leads GROUP BY source ORDER BY leads DESC
        """
    )

    return {
        "currency": curr,
        "date_range": date_range,
        "usd_rate": float(usd_rate),
        "fx_warnings": fx_warnings,
        "burn_threshold": burn_threshold,
        "kpis": {
            "mrr_bdt": round(mrr_bdt, 2),
            "mrr_display": _conv(mrr_bdt, curr, usd_rate),
            "rev_bdt": round(rev_bdt, 2),
            "rev_display": _conv(rev_bdt, curr, usd_rate),
            "cash_display": _conv(cash_bdt, curr, usd_rate),
            "bookings_display": _conv(booked_bdt, curr, usd_rate),
            "open_ar_bdt": round(open_ar_bdt, 2),
            "open_ar_display": _conv(open_ar_bdt, curr, usd_rate),
            "pay_pct_of_rev": pay_pct_of_rev,
            "on_time_rate": on_time_rate,
            "avg_tat_hours": round(float(prod_stats["avg_internal_tat"] or 0), 1) if prod_stats else 0.0,
            "avg_client_wait_hours": round(float(prod_stats["avg_wait_hours"] or 0), 1) if prod_stats else 0.0,
            "avg_revisions": round(float(prod_stats["avg_revisions"] or 0), 2) if prod_stats else 0.0,
            "att_rate": att_rate,
            "punctuality_rate": punctuality_rate,
            "total_ot_hours": round(float(att_stats["total_ot"] or 0), 1) if att_stats else 0.0,
            "over_servicing_count": len(over_servicing_alerts),
        },
        "client_profitability": client_profitability,
        "retainer_health": retainer_health,
        "over_servicing_alerts": over_servicing_alerts,
        "bookings_vs_earned": bookings_vs_earned,
        "aging": aging,
        "fx_trend": fx_trend,
        "editor_leaderboard": editor_leaderboard,
        "stage_bottlenecks": stage_bottlenecks,
        "crm_stages": [{"stage": r["stage"], "cnt": int(r["cnt"]), "val": float(r["val"] or 0)} for r in crm_stages],
        "crm_sources": [{"source": r["source"], "leads": int(r["leads"]), "won": int(r["won"]), "val": float(r["pipeline_val"] or 0)} for r in crm_sources],
    }
