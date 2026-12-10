"""Multi-Currency Double-Entry Accounting, Invoicing, FX Gain/Loss, Subscriptions & Project Profitability."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Blueprint, g, jsonify, render_template, request
from psycopg import errors as pg_errors
from psycopg import sql as pg_sql
from psycopg.types.json import Jsonb

from app.approvals import create_approval_request, request_fingerprint
from app.analytics_service import cash_collected_bdt, open_ar_bdt_sql
from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.rbac import require_module
from app.settings_engine import APPROVAL_THRESHOLD_HARD_CAP_BDT, get_setting
from app.utils import d2, d4, is_valid_external_link, today_dhaka, utc_now

accounting_bp = Blueprint("accounting", __name__)
logger = logging.getLogger("storyzenic.accounting")

SUPPORTED_CURRENCIES = ("USD", "EUR", "GBP", "BDT")
FOREIGN_CURRENCIES = ("USD", "EUR", "GBP")
JOURNAL_FX_TOLERANCE_BDT = Decimal("0.50")
JOURNAL_TXN_CCY_TOLERANCE = Decimal("0.02")
# High 32 bits of an advisory lock. Distinct from migrate.MIGRATION_LOCK_KEY (a single bigint whose high half is 0).
# SELECT … FOR UPDATE on fx_rates requires UPDATE, which the runtime role does not have.
_FX_RATE_LOCK_CLASS = 740_021
MAX_INVOICE_LINES = 200
MAX_INVOICE_DATE_SKEW_DAYS = 400
MAX_PAYMENT_BACKDATE_DAYS = 90
MAX_QTY = Decimal("99999999.9999")


class MissingFXRateError(ValueError):
    """Raised when a non-BDT transaction lacks a configured FX rate."""


class JournalPostingError(ValueError):
    """Raised when a journal entry is unbalanced, inconsistent or targets a closed fiscal period."""


@accounting_bp.app_errorhandler(JournalPostingError)
def _handle_journal_posting_error(exc: JournalPostingError):
    return jsonify({"error": str(exc)}), 409


@accounting_bp.app_errorhandler(pg_errors.RaiseException)
def _handle_ledger_trigger_error(exc: pg_errors.RaiseException):
    conn = getattr(g, "db_conn", None)
    if conn is not None:
        try:
            conn.rollback()
        except Exception as rb_exc:
            logger.warning("Rollback after ledger trigger error failed: %s", rb_exc)
    msg = (getattr(getattr(exc, "diag", None), "message_primary", None) or "Ledger rule violation").strip()
    return jsonify({"error": f"Ledger rule violation: {msg}"}), 409


@accounting_bp.app_errorhandler(pg_errors.LockNotAvailable)
def _handle_lock_timeout(exc: pg_errors.LockNotAvailable):
    conn = getattr(g, "db_conn", None)
    if conn is not None:
        try:
            conn.rollback()
        except Exception as rb_exc:
            logger.warning("Rollback after lock timeout failed: %s", rb_exc)
    logger.warning("Lock timeout (55P03) on %s %s", request.method, request.path)
    resp = jsonify({"error": "The ledger is busy with another posting; please retry in a moment"})
    resp.headers["Retry-After"] = "2"
    return resp, 503


def clamped_setting(key: str, default, lo, hi, module: str = "accounting") -> Decimal:
    """Read a numeric control setting, falling back to `default` and clamping into [lo, hi] (defence against bad stored values)."""
    try:
        raw = get_setting(module, key, default)
        val = Decimal(str(default if raw is None else raw))
    except (InvalidOperation, ValueError, TypeError):
        val = Decimal(str(default))
    if not val.is_finite():
        val = Decimal(str(default))
    return min(max(val, Decimal(str(lo))), Decimal(str(hi)))


def approval_threshold_bdt(key: str, default=50000) -> Decimal:
    return d2(clamped_setting(key, default, 0, APPROVAL_THRESHOLD_HARD_CAP_BDT))


def _fx_tolerance_pct() -> Decimal:
    return clamped_setting("fx_override_tolerance_percent", 5.0, 0, 20)


def resolve_fx_rate(
    currency: str | None,
    as_of: date | None = None,
    override_rate: Decimal | int | float | str | None = None,
    cur=None,
) -> Decimal:
    """Resolve FX rate to BDT strictly; never fall back to 1.0 for foreign currencies."""
    curr = (currency or "BDT").strip().upper()
    if curr not in SUPPORTED_CURRENCIES:
        raise ValueError(f"Unsupported currency '{curr}'")
    if curr == "BDT":
        if override_rate is not None and str(override_rate).strip() != "":
            try:
                ov = d4(override_rate)
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise ValueError("Invalid fx_rate_to_bdt") from exc
            if ov != Decimal("1.0000"):
                raise ValueError("BDT FX rate must equal 1.0000")
        return Decimal("1.0000")

    def _fetch_one(sql: str, params: tuple):
        if cur is not None:
            cur.execute(sql, params)
            return cur.fetchone()
        return query_one(sql, params)

    business_today = today_dhaka()
    cutoff = as_of if as_of is not None else business_today
    fx_row = _fetch_one(
        "SELECT rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date <= %s ORDER BY effective_date DESC LIMIT 1",
        (curr, cutoff),
    )

    max_age = int(clamped_setting("fx_rate_max_age_days", 14, 0, 365))
    if fx_row and max_age:
        fx_date = fx_row.get("effective_date")
        if fx_date is not None:
            # A document dated today, in the future, or inside the max-age window of today still has
            # to use a rate that is current as of today, so backdating by one day cannot revive a
            # rate that was refused. An older document may use a rate that was current within
            # max_age of that document date.
            doc_age = (cutoff - fx_date).days
            today_age = (business_today - fx_date).days
            days_before_today = (business_today - cutoff).days
            if days_before_today <= 0:
                stale = today_age > max_age
            elif days_before_today <= max_age:
                stale = doc_age > max_age or today_age > max_age
            else:
                stale = doc_age > max_age
            if stale:
                raise MissingFXRateError(
                    f"The latest FX rate for {curr} is dated {fx_date} (more than {max_age} days old "
                    "relative to the document date); record a current rate first."
                )

    if override_rate is not None and str(override_rate).strip() != "":
        try:
            ov = d4(override_rate)
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError("Invalid fx_rate_to_bdt") from exc
        if ov <= Decimal("0.0000"):
            raise ValueError("fx_rate_to_bdt must be positive")
        ref_row = fx_row or _fetch_one(
            "SELECT rate_to_bdt FROM fx_rates WHERE currency = %s AND effective_date <= %s ORDER BY effective_date DESC LIMIT 1",
            (curr, business_today),
        )
        if not ref_row:
            raise ValueError(f"Manual fx_rate_to_bdt rejected: no reference rate is configured for {curr}.")
        ref = d4(ref_row["rate_to_bdt"])
        tol = _fx_tolerance_pct() / Decimal("100")
        if ov < d4(ref * (Decimal("1") - tol)) or ov > d4(ref * (Decimal("1") + tol)):
            raise ValueError(
                f"Manual fx_rate_to_bdt ({ov}) for {curr} is outside the +-{_fx_tolerance_pct()}% window of reference rate ({ref}); "
                "update the controlled FX rate table instead."
            )
        return ov

    if not fx_row:
        raise MissingFXRateError(
            f"No FX rate configured for {curr} on or before {as_of or business_today}; configure FX rates first."
        )
    rate = d4(fx_row["rate_to_bdt"])
    if rate <= Decimal("0.0000"):
        raise MissingFXRateError(f"Configured FX rate for {curr} must be positive.")
    return rate


def fx_audit_meta(currency: str, override_rate, rate: Decimal, as_of: date | None = None, cur=None) -> dict:
    """Describe how an FX rate was chosen (auto vs manual override) for audit entries."""
    curr = (currency or "BDT").strip().upper()
    meta: dict = {"fx_currency": curr, "fx_rate": str(rate), "fx_source": "auto"}
    if curr == "BDT":
        return meta
    if override_rate is not None and str(override_rate).strip() != "":
        meta["fx_source"] = "override"
        sql = "SELECT rate_to_bdt FROM fx_rates WHERE currency = %s AND effective_date <= %s ORDER BY effective_date DESC LIMIT 1"
        params = (curr, as_of or today_dhaka())
        if cur is not None:
            cur.execute(sql, params)
            ref = cur.fetchone()
        else:
            ref = query_one(sql, params)
        meta["fx_reference_rate"] = str(d4(ref["rate_to_bdt"])) if ref else None
    return meta


CHANNEL_ACCOUNT_CODE = {
    "Wise": "1020",
    "Payoneer": "1030",
    "Stripe": "1020",
    "Bank": "1010",
    "bKash": "1010",
    "Cash": "1010",
}


def next_document_number(cur, counter_key: str) -> int:
    """Gapless, transactional counter (row lock held until commit; rolls back with the transaction).

    Goes through the SECURITY DEFINER function so the runtime role needs no UPDATE right on document_counters.
    """
    cur.execute("SELECT sz_next_document_number(%s) AS n", (counter_key,))
    return int(cur.fetchone()["n"])


def post_balanced_journal(
    cur,
    entry_date: date,
    reference_type: str,
    reference_id: int | None,
    description: str,
    lines: list[dict],
    created_by: int | None,
    reversed_entry_id: int | None = None,
) -> int:
    """Insert a balanced journal_entry + journal_lines; raises JournalPostingError (ValueError) when invalid.

    Enforces SUM(debit) == SUM(credit) in BDT, per-line amount_fx * fx_rate consistency, transaction-currency
    balance for single-currency entries, and the closed fiscal period lock (period rows are share-locked so a
    concurrent close cannot interleave).
    """
    if not lines:
        raise JournalPostingError("Journal entry requires at least one line")
    total_dr = sum((d2(l.get("debit_bdt", 0)) for l in lines), Decimal("0.00"))
    total_cr = sum((d2(l.get("credit_bdt", 0)) for l in lines), Decimal("0.00"))
    if total_dr <= Decimal("0.00") or total_dr != total_cr:
        raise JournalPostingError(f"Unbalanced journal entry: DR={total_dr} vs CR={total_cr}")

    if reversed_entry_id is None:
        currencies = set()
        fx_net = Decimal("0.00")
        for l in lines:
            dr = d2(l.get("debit_bdt", 0))
            cr = d2(l.get("credit_bdt", 0))
            if dr == Decimal("0.00") and cr == Decimal("0.00"):
                continue
            ccy = str(l.get("currency", "BDT") or "BDT").upper()
            fxr = d4(l.get("fx_rate", 1))
            amount_fx = d2(l.get("amount_fx", dr or cr))
            base = dr or cr
            if abs(d2(amount_fx * fxr) - base) > JOURNAL_FX_TOLERANCE_BDT:
                raise JournalPostingError(
                    f"Journal line amount_fx {amount_fx} x fx_rate {fxr} does not match base amount {base}"
                )
            currencies.add(ccy)
            fx_net += amount_fx if dr > Decimal("0.00") else -amount_fx
        if len(currencies) == 1 and abs(fx_net) > JOURNAL_TXN_CCY_TOLERANCE:
            raise JournalPostingError(f"Journal entry is unbalanced in transaction currency (net {fx_net})")

    cur.execute(
        "SELECT period_key, status FROM accounting_periods WHERE %s BETWEEN start_date AND end_date FOR SHARE",
        (entry_date,),
    )
    for per in cur.fetchall():
        if per["status"] == "closed":
            raise JournalPostingError(f"Fiscal period '{per['period_key']}' is closed; journal posting is locked.")

    je_num = f"JE-{today_dhaka().strftime('%Y%m%d')}-{next_document_number(cur, 'journal_entry'):07d}"
    cur.execute(
        """
        INSERT INTO journal_entries (entry_number, entry_date, reference_type, reference_id, description, created_by, reversed_entry_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (je_num, entry_date, reference_type, reference_id, description, created_by, reversed_entry_id),
    )
    je_id = cur.fetchone()["id"]
    for l in lines:
        dr = d2(l.get("debit_bdt", 0))
        cr = d2(l.get("credit_bdt", 0))
        if dr == Decimal("0.00") and cr == Decimal("0.00"):
            continue
        cur.execute(
            """
            INSERT INTO journal_lines (journal_entry_id, account_id, debit_bdt, credit_bdt, currency, amount_fx, fx_rate, memo)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                je_id,
                l["account_id"],
                dr,
                cr,
                l.get("currency", "BDT"),
                d2(l.get("amount_fx", dr or cr)),
                d4(l.get("fx_rate", 1)),
                l.get("memo", ""),
            ),
        )
    return je_id


def invoice_void_blocker(cur, invoice_id: int) -> str | None:
    """Return a human-readable reason when an invoice cannot be voided (posted payments or credit notes)."""
    cur.execute("SELECT COUNT(*) AS c FROM payments WHERE invoice_id = %s AND status = 'posted'", (invoice_id,))
    if int(cur.fetchone()["c"] or 0) > 0:
        return "Cannot void invoice with posted payments; issue a credit note or refund instead."
    cur.execute("SELECT COUNT(*) AS c FROM credit_notes WHERE invoice_id = %s", (invoice_id,))
    if int(cur.fetchone()["c"] or 0) > 0:
        return "Cannot void invoice with credit notes; AR and revenue were already relieved by the credit note."
    return None


def execute_invoice_void(cur, invoice_id: int, approver_id: int, reason: str) -> None:
    """Void an invoice (never delete) and post an equal-and-opposite reversing journal entry (drafts have none)."""
    cur.execute("SELECT * FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
    inv = cur.fetchone()
    if not inv:
        raise ValueError("Invoice not found")
    if inv["status"] == "voided":
        return
    blocker = invoice_void_blocker(cur, invoice_id)
    if blocker:
        raise ValueError(blocker)

    reversal_je_id = None
    if inv["journal_entry_id"]:
        cur.execute("SELECT * FROM journal_lines WHERE journal_entry_id = %s", (inv["journal_entry_id"],))
        orig_lines = cur.fetchall()
        if orig_lines:
            rev_lines = [
                {
                    "account_id": ol["account_id"],
                    "debit_bdt": ol["credit_bdt"],
                    "credit_bdt": ol["debit_bdt"],
                    "currency": ol["currency"],
                    "amount_fx": ol["amount_fx"],
                    "fx_rate": ol["fx_rate"],
                    "memo": f"Reversal of {inv['invoice_number']}: {reason}",
                }
                for ol in orig_lines
            ]
            reversal_je_id = post_balanced_journal(
                cur,
                today_dhaka(),
                "invoice_void",
                invoice_id,
                f"Void reversal for {inv['invoice_number']} ({reason})",
                rev_lines,
                approver_id,
                reversed_entry_id=inv["journal_entry_id"],
            )

    cur.execute(
        """
        UPDATE invoices
        SET status = 'voided', void_reason = %s, voided_by = %s, voided_at = (NOW() AT TIME ZONE 'UTC')
        WHERE id = %s
        """,
        (reason, approver_id, invoice_id),
    )
    cur.execute(
        "UPDATE commissions SET status = 'cancelled' WHERE invoice_id = %s AND status = 'pending'",
        (invoice_id,),
    )
    log_audit(
        "invoice_voided", "invoice", invoice_id,
        old_data={"status": inv["status"], "journal_entry_id": inv["journal_entry_id"]},
        new_data={"status": "voided", "reason": reason, "reversal_journal_entry_id": reversal_je_id, "approver_id": approver_id},
        actor_id=approver_id,
        cur=cur,
    )


def compute_trial_balance() -> dict:
    rows = query_all(
        """
        SELECT a.id, a.code, a.name, a.account_type,
               COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.debit_bdt ELSE 0 END), 0) AS total_debit,
               COALESCE(SUM(CASE WHEN je.id IS NOT NULL THEN jl.credit_bdt ELSE 0 END), 0) AS total_credit
        FROM accounts a
        LEFT JOIN journal_lines jl ON jl.account_id = a.id
        LEFT JOIN journal_entries je ON je.id = jl.journal_entry_id AND je.status = 'posted'
        GROUP BY a.id, a.code, a.name, a.account_type
        ORDER BY a.code
        """
    )
    total_dr = sum(d2(r["total_debit"]) for r in rows)
    total_cr = sum(d2(r["total_credit"]) for r in rows)
    return {
        "accounts": rows,
        "total_debit": str(total_dr),
        "total_credit": str(total_cr),
        "difference": str(d2(total_dr - total_cr)),
    }


def _page_arg(name: str, default: int = 1) -> int:
    try:
        return max(1, int(request.args.get(name, default)))
    except (TypeError, ValueError):
        return default


@accounting_bp.route("/accounting")
@require_module("accounting", "view")
def accounting_home():
    page = _page_arg("page")
    try:
        per_page = min(200, max(10, int(request.args.get("per_page", 100))))
    except (TypeError, ValueError):
        per_page = 100
    open_ar_i = open_ar_bdt_sql("i")

    inv_agg = query_one(
        f"""
        SELECT COUNT(*) AS total_count,
               COALESCE(SUM(CASE WHEN i.status IN ('sent', 'partial', 'paid') THEN i.total_bdt_invoice_date ELSE 0 END), 0) AS total_inv_bdt,
               COALESCE(SUM(CASE WHEN i.status IN ('sent', 'partial') THEN {open_ar_i} ELSE 0 END), 0) AS open_ar_bdt
        FROM invoices i
        """  # nosec B608  # fragment is a fixed literal or built from fixed clauses; values bound, see docs/security/SQL_REVIEW.md
    )
    pay_agg = query_one(
        """
        SELECT COUNT(*) AS total_count,
               COALESCE(SUM(CASE WHEN status <> 'voided' THEN actual_bdt_received ELSE 0 END), 0) AS total_cash_bdt
        FROM payments
        """
    )
    exp_count = int((query_one("SELECT COUNT(*) AS c FROM expenses") or {"c": 0})["c"] or 0)
    proj_count = int((query_one("SELECT COUNT(*) AS c FROM projects") or {"c": 0})["c"] or 0)
    je_count = int((query_one("SELECT COUNT(*) AS c FROM journal_entries") or {"c": 0})["c"] or 0)
    total_invoices = int(inv_agg["total_count"] or 0) if inv_agg else 0
    total_payments = int(pay_agg["total_count"] or 0) if pay_agg else 0
    total_inv_bdt = d2(inv_agg["total_inv_bdt"]) if inv_agg else Decimal("0.00")
    total_cash_bdt = d2(cash_collected_bdt())
    open_ar_bdt = d2(inv_agg["open_ar_bdt"]) if inv_agg else Decimal("0.00")

    def _pages(total: int) -> int:
        return max(1, (total + per_page - 1) // per_page)

    total_pages = _pages(total_invoices)
    je_per_page = min(per_page, 100)
    pay_pages, exp_pages, proj_pages = _pages(total_payments), _pages(exp_count), _pages(proj_count)
    je_pages = max(1, (je_count + je_per_page - 1) // je_per_page)
    page = min(page, total_pages)
    pay_page = min(_page_arg("pay_page"), pay_pages)
    exp_page = min(_page_arg("exp_page"), exp_pages)
    proj_page = min(_page_arg("proj_page"), proj_pages)
    je_page = min(_page_arg("je_page"), je_pages)

    invoices = query_all(
        f"""
        SELECT i.*, c.company_name AS client_name,
               COALESCE((SELECT SUM(p.amount_received_fx) FROM payments p WHERE p.invoice_id = i.id AND p.status = 'posted'), 0) AS paid_fx,
               COALESCE((SELECT SUM(cn.amount_fx) FROM credit_notes cn WHERE cn.invoice_id = i.id AND cn.refund_channel = 'ar_credit'), 0) AS credited_fx,
               {open_ar_i} AS open_ar_bdt
        FROM invoices i
        JOIN clients c ON c.id = i.client_id
        ORDER BY i.id DESC
        LIMIT %s OFFSET %s
        """,  # nosec B608  # fragment is a fixed literal or built from fixed clauses; values bound, see docs/security/SQL_REVIEW.md
        (per_page, (page - 1) * per_page),
    )
    payments = query_all(
        """
        SELECT p.*, i.invoice_number, c.company_name AS client_name
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id
        JOIN clients c ON c.id = i.client_id
        ORDER BY p.id DESC
        LIMIT %s OFFSET %s
        """,
        (per_page, (pay_page - 1) * per_page),
    )
    expenses = query_all(
        """
        SELECT e.*, p.title AS project_title
        FROM expenses e
        LEFT JOIN projects p ON p.id = e.project_id
        ORDER BY e.id DESC
        LIMIT %s OFFSET %s
        """,
        (per_page, (exp_page - 1) * per_page),
    )
    tb = compute_trial_balance()
    fx_rates = query_all(
        "SELECT DISTINCT ON (currency) currency, rate_to_bdt, effective_date FROM fx_rates WHERE effective_date <= %s ORDER BY currency, effective_date DESC",
        (today_dhaka(),),
    )
    max_fx_age = int(clamped_setting("fx_rate_max_age_days", 14, 0, 365))
    fx_stale = [r for r in fx_rates if max_fx_age and (today_dhaka() - r["effective_date"]).days > max_fx_age]
    clients = query_all("SELECT id, company_name, billing_currency FROM clients ORDER BY company_name LIMIT 1000")
    projects = query_all("SELECT id, title, client_id, currency FROM projects ORDER BY id DESC LIMIT 200")
    profitability = query_all(
        """
        SELECT p.id, p.title, c.company_name,
               COALESCE((SELECT SUM(i.total_bdt_invoice_date - i.vat_bdt) FROM invoices i WHERE i.project_id = p.id AND i.status IN ('sent', 'partial', 'paid')), 0)
               - COALESCE((SELECT SUM(cn.amount_bdt - cn.vat_bdt) FROM credit_notes cn JOIN invoices ci ON ci.id = cn.invoice_id
                           WHERE ci.project_id = p.id AND ci.status <> 'voided'), 0) AS revenue_bdt,
               COALESCE((SELECT SUM(pi.amount_bdt) FROM pay_items pi WHERE pi.project_id = p.id AND pi.status IN ('approved', 'accrued', 'paid') AND pi.source_type IN ('project','bonus')), 0) AS editor_pay_bdt,
               COALESCE((SELECT SUM(ex.amount_bdt) FROM expenses ex WHERE ex.project_id = p.id AND ex.status IN ('approved','paid')), 0) AS direct_exp_bdt
        FROM projects p
        JOIN clients c ON c.id = p.client_id
        ORDER BY p.id DESC
        LIMIT %s OFFSET %s
        """,
        (per_page, (proj_page - 1) * per_page),
    )
    journal_entries = query_all(
        """
        SELECT je.*, COALESCE(SUM(jl.debit_bdt), 0) AS total_bdt
        FROM journal_entries je
        LEFT JOIN journal_lines jl ON jl.journal_entry_id = je.id
        GROUP BY je.id
        ORDER BY je.id DESC
        LIMIT %s OFFSET %s
        """,
        (je_per_page, (je_page - 1) * je_per_page),
    )
    return render_template(
        "accounting.html",
        invoices=invoices,
        open_ar_bdt=open_ar_bdt,
        total_inv_bdt=total_inv_bdt,
        total_cash_bdt=total_cash_bdt,
        total_invoices=total_invoices,
        total_payments=total_payments,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        pay_page=pay_page,
        pay_pages=pay_pages,
        exp_page=exp_page,
        exp_pages=exp_pages,
        proj_page=proj_page,
        proj_pages=proj_pages,
        je_page=je_page,
        je_pages=je_pages,
        payments=payments,
        expenses=expenses,
        tb=tb,
        fx_rates=fx_rates,
        fx_stale=fx_stale,
        fx_max_age_days=max_fx_age,
        clients=clients,
        projects=projects,
        profitability=profitability,
        journal_entries=journal_entries,
    )


def _fx_neighbour_rates(cur, currency: str, eff_date: date) -> tuple[dict | None, dict | None, dict | None]:
    """(previous rate in force before eff_date, next dated rate up to today, 30-day reference rate)."""
    cur.execute(
        "SELECT rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date < %s ORDER BY effective_date DESC LIMIT 1",
        (currency, eff_date),
    )
    prev_row = cur.fetchone()
    cur.execute(
        "SELECT rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date > %s AND effective_date <= %s ORDER BY effective_date ASC LIMIT 1",
        (currency, eff_date, today_dhaka()),
    )
    next_row = cur.fetchone()
    cur.execute(
        "SELECT rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date <= %s ORDER BY effective_date DESC LIMIT 1",
        (currency, eff_date - timedelta(days=30)),
    )
    ref30 = cur.fetchone()
    if ref30 is None:
        cur.execute(
            "SELECT rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date < %s ORDER BY effective_date ASC LIMIT 1",
            (currency, eff_date),
        )
        ref30 = cur.fetchone()
    return prev_row, next_row, ref30


def _fx_deviation_percent(rate: Decimal, rows: tuple) -> Decimal:
    worst = Decimal("0")
    for row in rows:
        raw = row.get("rate_to_bdt") if row else None
        if raw in (None, ""):
            continue
        ref = d4(raw)
        if ref <= Decimal("0"):
            continue
        worst = max(worst, abs(rate - ref) / ref * Decimal("100"))
    return worst


def guard_approved_fx_rate(cur, currency: str, rate: Decimal, eff_date: date, payload: dict) -> None:
    """Re-check a queued FX approval against the rates in force now. Refuse a stale snapshot.

    A first-rate approval is refused once any rate exists. Any other approval is refused when the
    move against the current neighbours is wider than both the configured band and the deviation
    that was actually reviewed.
    """
    if currency not in FOREIGN_CURRENCIES:
        raise ValueError("Invalid currency on the FX approval")
    # The runtime role has no UPDATE on fx_rates, so SELECT … FOR UPDATE is permission-denied.
    # The same advisory lock the save path takes serializes this re-check.
    cur.execute(
        "SELECT pg_advisory_xact_lock(%s::integer, hashtext(%s))",
        (_FX_RATE_LOCK_CLASS, f"{currency}|{eff_date.isoformat()}"),
    )
    cur.execute(
        "SELECT id, rate_to_bdt, effective_date FROM fx_rates WHERE currency = %s AND effective_date = %s",
        (currency, eff_date),
    )
    existing = cur.fetchone()
    if bool(payload.get("supersede")) != (existing is not None):
        raise ValueError(
            "The FX rate for this date no longer matches the approved request; submit a new request so the deviation is reviewed again"
        )
    prev_row, next_row, ref30 = _fx_neighbour_rates(cur, currency, eff_date)
    cur.execute("SELECT COUNT(*) AS c FROM fx_rates WHERE currency = %s", (currency,))
    first_rate = int(cur.fetchone()["c"] or 0) == 0
    change_pct = _fx_deviation_percent(rate, (existing, prev_row, next_row, ref30))
    max_change = clamped_setting("fx_rate_max_change_percent", 10.0, 0, 20)
    try:
        approved_change = Decimal(str(payload.get("change_percent") or "0"))
    except (InvalidOperation, ValueError):
        approved_change = Decimal("0")
    if bool(payload.get("first_rate")) and not first_rate:
        raise ValueError(
            "This request was approved as the first rate for the currency, but a rate is now in force; submit a new request so the deviation is reviewed"
        )
    reviewed_cap = max(d2(max_change), d2(approved_change))
    if d2(change_pct) > reviewed_cap:
        raise ValueError(
            f"The rate now moves {d2(change_pct)}% against current neighbours, beyond the reviewed {reviewed_cap}%; submit a new request"
        )


def apply_fx_rate_change(cur, currency: str, rate: Decimal, eff_date: date, created_by: int | None, supersede: bool = False) -> dict:
    """Insert a new dated FX rate, or (approved corrections only) supersede the rate for an existing date."""
    if supersede:
        cur.execute("SELECT * FROM sz_fx_correct_rate(%s, %s, %s, %s)", (currency, eff_date, rate, created_by))
        row = cur.fetchone()
        if row and row.get("id") is not None:
            return row
    cur.execute(
        """
        INSERT INTO fx_rates (currency, rate_to_bdt, effective_date, source, created_by)
        VALUES (%s, %s, %s, 'manual', %s)
        RETURNING *
        """,
        (currency, rate, eff_date, created_by),
    )
    return cur.fetchone()


@accounting_bp.route("/accounting/api/fx-rates", methods=["POST"])
@require_module("accounting", "edit")
def api_set_fx_rate():
    data = request.get_json(silent=True) or {}
    curr = str(data.get("currency") or "").strip().upper()
    if curr not in FOREIGN_CURRENCIES:
        return jsonify({"error": "currency must be one of USD, EUR, GBP (BDT is the base currency)"}), 400
    raw_rate = data.get("rate_to_bdt")
    if raw_rate is None or str(raw_rate).strip() == "":
        return jsonify({"error": "rate_to_bdt is required"}), 400
    try:
        rate = d4(raw_rate)
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "rate_to_bdt must be numeric"}), 400
    if rate <= Decimal("0") or rate > Decimal("1000000"):
        return jsonify({"error": "rate_to_bdt must be positive and below 1,000,000"}), 400
    business_today = today_dhaka()
    try:
        eff_date = date.fromisoformat(str(data.get("effective_date") or business_today.isoformat()))
    except ValueError:
        return jsonify({"error": "effective_date must be YYYY-MM-DD"}), 400
    if eff_date > business_today:
        return jsonify({"error": "effective_date cannot be in the future"}), 400
    if eff_date < business_today - timedelta(days=90):
        return jsonify({"error": "effective_date cannot be more than 90 days in the past"}), 400
    reason = (data.get("reason") or "").strip()

    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT pg_advisory_xact_lock(%s::integer, hashtext(%s))",
            (_FX_RATE_LOCK_CLASS, f"{curr}|{eff_date.isoformat()}"),
        )
        cur.execute("SELECT * FROM fx_rates WHERE currency = %s AND effective_date = %s", (curr, eff_date))
        existing = cur.fetchone()
        prev_row, next_row, ref30 = _fx_neighbour_rates(cur, curr, eff_date)
        cur.execute("SELECT COUNT(*) AS c FROM fx_rates WHERE currency = %s", (curr,))
        first_rate = int(cur.fetchone()["c"] or 0) == 0
        base_row = existing or prev_row or next_row
        base_rate = d4(base_row["rate_to_bdt"]) if base_row else None
        max_change = clamped_setting("fx_rate_max_change_percent", 10.0, 0, 20)

        def _deviation(row) -> Decimal:
            if not row or not d4(row["rate_to_bdt"]):
                return Decimal("0")
            ref = d4(row["rate_to_bdt"])
            return abs(rate - ref) / ref * Decimal("100")

        change_pct = max(_deviation(r) for r in (existing, prev_row, next_row, ref30))
        needs_approval = existing is not None or first_rate or change_pct > max_change
        if needs_approval:
            if not reason:
                why = (
                    "this is the first rate recorded for the currency" if first_rate
                    else "this change either corrects an existing dated rate or moves the rate by more than "
                         f"{max_change}% against the previous, next or 30-day reference rate"
                )
                return jsonify({
                    "error": f"A reason is required: {why}; it needs Owner approval.",
                    "approval_required": True,
                }), 400
            approval_id = create_approval_request(
                entity_type="fx_rate_change",
                entity_id=None,
                action_type="fx_rate_change",
                payload={
                    "currency": curr,
                    "rate_to_bdt": str(rate),
                    "effective_date": eff_date.isoformat(),
                    "supersede": existing is not None,
                    "previous_rate_to_bdt": str(base_rate) if base_rate else None,
                    "change_percent": str(d2(change_pct)),
                    "first_rate": first_rate,
                },
                reason=reason,
                creator_id=g.current_user["id"],
                cur=cur,
                fingerprint=request_fingerprint("fx", curr, eff_date.isoformat()),
            )
            return jsonify({"ok": True, "approval_required": True, "approval_id": approval_id, "status": "pending_approval"}), 202
        row = apply_fx_rate_change(cur, curr, rate, eff_date, g.current_user["id"])
        log_audit(
            "fx_rate_updated",
            "fx_rate",
            curr,
            old_data={"rate_to_bdt": str(base_rate) if base_rate else None},
            new_data={"rate_to_bdt": str(rate), "effective_date": eff_date.isoformat(), "change_percent": str(d2(change_pct))},
            cur=cur,
        )
    return jsonify({"ok": True, "fx_rate": row})


def _clean_text(value, limit: int, default: str = "") -> str:
    return str(value if value is not None else default).strip()[:limit]


def _parse_invoice_lines(raw_lines) -> tuple[list[dict], str | None]:
    if not isinstance(raw_lines, list) or not raw_lines:
        return [], "lines must be a non-empty array"
    if len(raw_lines) > MAX_INVOICE_LINES:
        return [], f"An invoice can have at most {MAX_INVOICE_LINES} lines"
    parsed: list[dict] = []
    for idx, ln in enumerate(raw_lines):
        if not isinstance(ln, dict):
            return [], f"lines[{idx}] must be an object"
        try:
            qty = Decimal(str(ln.get("qty", 1))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            unit = d2(ln.get("unit_price", 0))
        except (InvalidOperation, ValueError, TypeError):
            return [], f"lines[{idx}] has a non-numeric qty or unit_price"
        if qty <= Decimal("0") or unit <= Decimal("0.00"):
            return [], f"lines[{idx}] qty and unit_price must be positive"
        if qty > MAX_QTY or unit > Decimal("999999999.99"):
            return [], f"lines[{idx}] qty or unit_price out of range"
        parsed.append({
            "description": _clean_text(ln.get("description"), 500, "Service") or "Service",
            "qty": qty,
            "unit_price": unit,
            "line_total": d2(qty * unit),
        })
    return parsed, None


def _canonical_hash(payload: dict) -> str:
    body = {k: v for k, v in payload.items() if k != "idempotency_key"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()


@accounting_bp.route("/accounting/api/invoices", methods=["POST"])
@require_module("accounting", "create")
def api_create_invoice():
    data = request.get_json(silent=True) or {}
    try:
        client_id = int(data.get("client_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "client_id must be an integer"}), 400
    client_row = query_one("SELECT id, payment_terms_days FROM clients WHERE id = %s", (client_id,))
    if not client_row:
        return jsonify({"error": "Client not found"}), 404

    raw_currency = data.get("currency") or get_setting("accounting", "default_currency", "USD")
    if not isinstance(raw_currency, str):
        return jsonify({"error": "currency must be a string such as USD"}), 400
    currency = raw_currency.strip().upper()
    business_today = today_dhaka()
    try:
        issue_dt = date.fromisoformat(str(data.get("issue_date") or business_today.isoformat()))
        if data.get("due_date"):
            due_dt = date.fromisoformat(str(data["due_date"]))
        else:
            terms = client_row.get("payment_terms_days")
            if terms is None:
                terms = get_setting("clients", "default_payment_terms_days", 7)
            due_dt = issue_dt + timedelta(days=max(0, min(365, int(terms))))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid issue_date or due_date (expected YYYY-MM-DD)"}), 400
    if due_dt < issue_dt:
        return jsonify({"error": "due_date cannot precede issue_date"}), 400
    if issue_dt > business_today:
        return jsonify({"error": "issue_date cannot be in the future; revenue is recognised when the invoice is issued (use due_date for later payment terms)"}), 400
    try:
        fx_rate_d = resolve_fx_rate(currency, as_of=issue_dt, override_rate=data.get("fx_rate_to_bdt"))
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if (business_today - issue_dt).days > MAX_INVOICE_DATE_SKEW_DAYS:
        return jsonify({"error": f"issue_date must not be more than {MAX_INVOICE_DATE_SKEW_DAYS} days in the past"}), 400

    contract_id = data.get("contract_id") or None
    project_id = data.get("project_id") or None
    try:
        contract_id = int(contract_id) if contract_id is not None else None
        project_id = int(project_id) if project_id is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "contract_id and project_id must be integers"}), 400
    if contract_id is not None and not query_one("SELECT id FROM contracts WHERE id = %s AND client_id = %s", (contract_id, client_id)):
        return jsonify({"error": "contract_id does not belong to this client"}), 400
    if project_id is not None and not query_one("SELECT id FROM projects WHERE id = %s AND client_id = %s", (project_id, client_id)):
        return jsonify({"error": "project_id does not belong to this client"}), 400

    raw_lines = data.get("lines")
    if raw_lines in (None, [], ""):
        if data.get("total_amount") in (None, ""):
            return jsonify({"error": "Provide invoice lines or an explicit total_amount"}), 400
        raw_lines = [{"description": data.get("description") or "Video Production Services", "qty": 1, "unit_price": data.get("total_amount")}]
    lines, line_err = _parse_invoice_lines(raw_lines)
    if line_err:
        return jsonify({"error": line_err}), 400
    subtotal_fx = sum((ln["line_total"] for ln in lines), Decimal("0.00"))
    if subtotal_fx <= Decimal("0.00"):
        return jsonify({"error": "Invoice total must be positive"}), 400
    vat_mode = str(data.get("vat_mode") or "export_zero_rated").strip()
    if vat_mode not in ("export_zero_rated", "local_vat"):
        return jsonify({"error": "Invalid vat_mode (expected export_zero_rated or local_vat)"}), 400
    try:
        vat_pct = d2(data.get("vat_percent") if data.get("vat_percent") is not None else (get_setting("accounting", "tax_vat_percent", 0) if vat_mode == "local_vat" else 0))
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "vat_percent must be numeric"}), 400
    if vat_pct < Decimal("0.00") or vat_pct > Decimal("100.00"):
        return jsonify({"error": "vat_percent must be between 0 and 100"}), 400
    if vat_mode != "local_vat":
        vat_pct = Decimal("0.00")
    vat_fx = d2(subtotal_fx * vat_pct / Decimal("100.00")) if vat_mode == "local_vat" else Decimal("0.00")
    total_fx = d2(subtotal_fx + vat_fx)
    subtotal_bdt = d2(subtotal_fx * fx_rate_d)
    vat_bdt = d2(vat_fx * fx_rate_d)
    total_bdt = d2(subtotal_bdt + vat_bdt)
    milestone_type = data.get("milestone_type", "one_off")
    if milestone_type not in ("deposit", "midpoint", "delivery", "retainer", "extra_revision", "one_off"):
        return jsonify({"error": "Invalid milestone_type"}), 400

    ar_acc = query_one("SELECT id FROM accounts WHERE code = '1100'")
    rev_code = "4000" if milestone_type == "retainer" else "4010"
    rev_acc = query_one("SELECT id FROM accounts WHERE code = %s", (rev_code,))
    vat_acc = query_one("SELECT id FROM accounts WHERE code = '2210'") if vat_bdt > Decimal("0.00") else None
    if not ar_acc or not rev_acc or (vat_bdt > Decimal("0.00") and not vat_acc):
        return jsonify({"error": "Chart of accounts is missing a required account (1100, revenue, or 2210)"}), 409

    idem_key = _idempotency_key_from_request(data)
    req_hash = _canonical_hash(data)
    with db_cursor(commit=True) as cur:
        replay = _idempotent_replay(cur, _idem_scope("invoice_create"), idem_key, req_hash)
        if replay:
            return replay
        inv_num = allocate_invoice_number(cur, issue_dt)
        cur.execute(
            """
            INSERT INTO invoices
                (invoice_number, client_id, contract_id, project_id, milestone_type, currency,
                 subtotal, vat_mode, vat_percent, vat_bdt, total_amount, fx_rate_to_bdt, total_bdt_invoice_date, issue_date, due_date, status, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'sent', %s)
            RETURNING *
            """,
            (
                inv_num,
                client_id,
                contract_id,
                project_id,
                milestone_type,
                currency,
                subtotal_fx,
                vat_mode,
                vat_pct,
                vat_bdt,
                total_fx,
                fx_rate_d,
                total_bdt,
                issue_dt,
                due_dt,
                g.current_user["id"],
            ),
        )
        inv = cur.fetchone()
        for ln in lines:
            cur.execute(
                "INSERT INTO invoice_lines (invoice_id, description, qty, unit_price, line_total) VALUES (%s, %s, %s, %s, %s)",
                (inv["id"], ln["description"], ln["qty"], ln["unit_price"], ln["line_total"]),
            )

        inv_je_lines = [
            {"account_id": ar_acc["id"], "debit_bdt": total_bdt, "credit_bdt": 0, "currency": currency, "amount_fx": total_fx, "fx_rate": fx_rate_d, "memo": f"AR {inv_num}"},
        ]
        if vat_acc and vat_bdt > Decimal("0.00"):
            inv_je_lines.append({"account_id": rev_acc["id"], "debit_bdt": 0, "credit_bdt": subtotal_bdt, "currency": currency, "amount_fx": subtotal_fx, "fx_rate": fx_rate_d, "memo": f"Revenue {inv_num}"})
            inv_je_lines.append({"account_id": vat_acc["id"], "debit_bdt": 0, "credit_bdt": vat_bdt, "currency": currency, "amount_fx": vat_fx, "fx_rate": fx_rate_d, "memo": f"VAT {vat_pct}% {inv_num}"})
        else:
            inv_je_lines.append({"account_id": rev_acc["id"], "debit_bdt": 0, "credit_bdt": total_bdt, "currency": currency, "amount_fx": total_fx, "fx_rate": fx_rate_d, "memo": f"Revenue {inv_num}"})

        je_id = post_balanced_journal(
            cur,
            issue_dt,
            "invoice",
            inv["id"],
            f"Invoice {inv_num} issued ({currency} {total_fx} @ {fx_rate_d})",
            inv_je_lines,
            g.current_user["id"],
        )
        cur.execute("UPDATE invoices SET journal_entry_id = %s WHERE id = %s", (je_id, inv["id"]))
        inv["journal_entry_id"] = je_id
        audit_new = {"invoice_number": inv_num, "total_fx": str(total_fx), "total_bdt": str(total_bdt)}
        audit_new.update(fx_audit_meta(currency, data.get("fx_rate_to_bdt"), fx_rate_d, issue_dt, cur))
        log_audit("invoice_created", "invoice", inv["id"], new_data=audit_new, cur=cur)
        resp_body = {"ok": True, "invoice": inv}
        _store_idempotent_response(cur, _idem_scope("invoice_create"), idem_key, 201, resp_body, req_hash)

    return jsonify(resp_body), 201


def _gateway_fee_cap_pct(channel: str) -> Decimal:
    base = Decimal("0")
    try:
        for ch in get_setting("accounting", "payment_channels", []) or []:
            if isinstance(ch, dict) and ch.get("name") == channel:
                base = min(max(Decimal(str(ch.get("fee_percent", 0) or 0)), Decimal("0")), Decimal("10"))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("2.0")
    return base + clamped_setting("gateway_fee_tolerance_percent", 1.0, 0, 5)


def execute_invoice_settlement(
    cur,
    invoice_id: int,
    channel: str,
    pay_date: date,
    actual_bdt: Decimal,
    fee_bdt: Decimal,
    amount_fx_input: Decimal | None,
    reference_code: str,
    actor_user_id: int,
    allow_fx_variance_override: bool = False,
    requested_by_user_id: int | None = None,
    expected_settled_fx: Decimal | None = None,
) -> tuple[dict, int]:
    """Execute row-locked invoice settlement; enforces AR balance, credit-note deduction, fee cap & FX tolerance.

    `expected_settled_fx` pins an approved override to the invoice state it was reviewed against: when payments or AR
    credits moved the settled total since the request, the settlement is refused instead of booking a different amount.
    """
    cash_acc = query_one("SELECT id FROM accounts WHERE code = %s", (CHANNEL_ACCOUNT_CODE[channel],))
    ar_acc = query_one("SELECT id FROM accounts WHERE code = '1100'")
    fee_acc = query_one("SELECT id FROM accounts WHERE code = '5200'")
    fx_gain_acc = query_one("SELECT id FROM accounts WHERE code = '4200'")
    fx_loss_acc = query_one("SELECT id FROM accounts WHERE code = '5300'")
    if not (cash_acc and ar_acc and fee_acc and fx_gain_acc and fx_loss_acc):
        return {"error": "Chart of accounts is missing a required settlement account"}, 409

    cur.execute("SELECT * FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
    inv = cur.fetchone()
    if not inv:
        return {"error": "Invoice not found"}, 404
    if inv["status"] in ("paid", "voided", "draft") or inv.get("journal_entry_id") is None:
        return {"error": f"Cannot settle invoice in status '{inv['status']}' without a posted journal entry; issue draft invoices first."}, 409

    if reference_code:
        cur.execute(
            "SELECT id FROM payments WHERE invoice_id = %s AND reference_code = %s AND status = 'posted' LIMIT 1",
            (invoice_id, reference_code),
        )
        if cur.fetchone():
            return {"error": f"Duplicate payment reference_code '{reference_code}' for this invoice"}, 409

    cur.execute(
        "SELECT COALESCE(SUM(amount_received_fx), 0) AS fx FROM payments WHERE invoice_id = %s AND status = 'posted'",
        (invoice_id,),
    )
    prev_paid_fx = d2(cur.fetchone()["fx"])
    cur.execute(
        "SELECT COALESCE(SUM(amount_fx), 0) AS fx, COALESCE(SUM(amount_bdt), 0) AS bdt FROM credit_notes WHERE invoice_id = %s AND refund_channel = 'ar_credit'",
        (invoice_id,),
    )
    cn_row = cur.fetchone()
    prev_credited_fx = d2(cn_row["fx"])
    prev_credited_bdt = d2(cn_row["bdt"])

    remaining_fx = d2(d2(inv["total_amount"]) - prev_paid_fx - prev_credited_fx)
    if remaining_fx <= Decimal("0.00"):
        return {"error": "Invoice has zero remaining unpaid balance"}, 409
    if expected_settled_fx is not None and d2(prev_paid_fx + prev_credited_fx) != d2(expected_settled_fx):
        return {
            "error": "The invoice balance changed after this override was requested (another payment or credit posted); submit a new request",
            "settled_fx_now": str(d2(prev_paid_fx + prev_credited_fx)),
        }, 409
    if pay_date < inv["issue_date"]:
        return {"error": f"payment_date {pay_date} precedes the invoice issue date {inv['issue_date']}"}, 400
    if (today_dhaka() - pay_date).days > MAX_PAYMENT_BACKDATE_DAYS:
        return {"error": f"payment_date cannot be more than {MAX_PAYMENT_BACKDATE_DAYS} days in the past"}, 400

    amount_fx = d2(amount_fx_input) if amount_fx_input is not None else remaining_fx
    if amount_fx <= Decimal("0.00"):
        return {"error": "amount_received_fx must be positive"}, 400

    total_settled_fx = d2(prev_paid_fx + prev_credited_fx + amount_fx)
    if total_settled_fx > d2(inv["total_amount"]):
        return {
            "error": f"Overpayment rejected: remaining invoice balance is {remaining_fx} {inv['currency']}",
            "remaining_fx": str(remaining_fx),
        }, 400

    # Exact AR relief: on final settlement, relieve exact remaining posted AR from journal_lines minus ar_credits
    if total_settled_fx == d2(inv["total_amount"]):
        cur.execute(
            """
            SELECT COALESCE(SUM(jl.credit_bdt), 0) AS ar_relieved
            FROM payments p
            JOIN journal_lines jl ON jl.journal_entry_id = p.journal_entry_id
            WHERE p.invoice_id = %s AND p.status = 'posted' AND jl.account_id = %s
            """,
            (invoice_id, ar_acc["id"]),
        )
        prev_ar_relieved = d2(cur.fetchone()["ar_relieved"])
        ar_relief_bdt = max(Decimal("0.00"), d2(d2(inv["total_bdt_invoice_date"]) - prev_ar_relieved - prev_credited_bdt))
    else:
        ar_relief_bdt = d2(amount_fx * d4(inv["fx_rate_to_bdt"]))

    gross_settlement_bdt = d2(actual_bdt + fee_bdt)
    fx_diff = d2(gross_settlement_bdt - ar_relief_bdt)
    max_var_pct = clamped_setting("max_fx_variance_percent", 10.0, 0, 20)
    if ar_relief_bdt > Decimal("0.00"):
        variance_pct = abs(fx_diff) / ar_relief_bdt * Decimal("100.00")
    else:
        variance_pct = Decimal("100.00") if fx_diff != Decimal("0.00") else Decimal("0.00")

    fee_cap_pct = _gateway_fee_cap_pct(channel)
    fee_cap_bdt = d2(gross_settlement_bdt * fee_cap_pct / Decimal("100.00"))
    fee_excessive = fee_bdt > fee_cap_bdt

    if not allow_fx_variance_override and (
        (inv["currency"] == "BDT" and fx_diff != Decimal("0.00")) or variance_pct > max_var_pct or fee_excessive
    ):
        reason_txt = (
            f"Gateway fee {fee_bdt} BDT exceeds the {fee_cap_pct}% cap for {channel} ({fee_cap_bdt} BDT)."
            if fee_excessive and variance_pct <= max_var_pct
            else f"Settlement variance ({d2(variance_pct)}%, {fx_diff} BDT) exceeds +-{max_var_pct}% FX tolerance."
        )
        return {
            "error": f"{reason_txt} Submit as dual-control override approval (request_approval=true with reason).",
            "variance_percent": str(d2(variance_pct)),
            "fx_diff_bdt": str(fx_diff),
            "gateway_fee_cap_bdt": str(fee_cap_bdt),
            "amount_fx": str(amount_fx),
            "remaining_fx": str(remaining_fx),
            "settled_fx_before": str(d2(prev_paid_fx + prev_credited_fx)),
            "approval_required": True,
        }, 422

    j_lines = [
        {"account_id": cash_acc["id"], "debit_bdt": actual_bdt, "credit_bdt": 0, "currency": "BDT", "amount_fx": actual_bdt, "fx_rate": 1, "memo": f"{channel} settlement {inv['invoice_number']}"},
        {"account_id": ar_acc["id"], "debit_bdt": 0, "credit_bdt": ar_relief_bdt, "currency": inv["currency"], "amount_fx": amount_fx, "fx_rate": inv["fx_rate_to_bdt"], "memo": f"AR relief {inv['invoice_number']}"},
    ]
    if fee_bdt > Decimal("0.00"):
        j_lines.append({"account_id": fee_acc["id"], "debit_bdt": fee_bdt, "credit_bdt": 0, "currency": "BDT", "amount_fx": fee_bdt, "fx_rate": 1, "memo": f"{channel} gateway fee"})
    if fx_diff > Decimal("0.00"):
        j_lines.append({"account_id": fx_gain_acc["id"], "debit_bdt": 0, "credit_bdt": fx_diff, "currency": "BDT", "amount_fx": fx_diff, "fx_rate": 1, "memo": f"FX Gain on {inv['invoice_number']}"})
    elif fx_diff < Decimal("0.00"):
        j_lines.append({"account_id": fx_loss_acc["id"], "debit_bdt": abs(fx_diff), "credit_bdt": 0, "currency": "BDT", "amount_fx": abs(fx_diff), "fx_rate": 1, "memo": f"FX Loss on {inv['invoice_number']}"})

    new_inv_status = "paid" if total_settled_fx >= d2(inv["total_amount"]) else "partial"

    je_id = post_balanced_journal(
        cur,
        pay_date,
        "payment",
        invoice_id,
        f"Payment for {inv['invoice_number']} via {channel} (FX diff: {fx_diff} BDT)",
        j_lines,
        actor_user_id,
    )
    cur.execute(
        """
        INSERT INTO payments
            (invoice_id, payment_date, channel, currency_received, amount_received_fx,
             actual_bdt_received, gateway_fee_bdt, fx_gain_loss_bdt, reference_code, journal_entry_id, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            invoice_id, pay_date, channel, inv["currency"], amount_fx,
            actual_bdt, fee_bdt, fx_diff, reference_code, je_id, requested_by_user_id or actor_user_id,
        ),
    )
    payment = cur.fetchone()
    cur.execute("UPDATE invoices SET status = %s WHERE id = %s", (new_inv_status, invoice_id))
    if new_inv_status == "paid":
        cur.execute(
            "UPDATE commissions SET status = 'earned', earned_at = (NOW() AT TIME ZONE 'UTC') WHERE invoice_id = %s AND status = 'pending'",
            (invoice_id,),
        )
    from app.crm_service import is_crm_v3

    if is_crm_v3():
        try:
            from app.automation_engine import trigger_automations

            trigger_automations(
                "payment.received",
                {
                    "entity_type": "payment",
                    "entity_id": payment["id"],
                    "payment_id": payment["id"],
                    "invoice_id": invoice_id,
                    "invoice_number": inv["invoice_number"],
                    "client_id": inv["client_id"],
                    "currency": inv["currency"],
                    "invoice_status": new_inv_status,
                    "milestone_type": inv.get("milestone_type") or "one_off",
                },
                idempotency_key_base=f"payment.received:{payment['id']}",
                cur=cur,
            )
            if new_inv_status == "paid" and inv.get("milestone_type") == "deposit":
                cur.execute(
                    "SELECT id, lead_name, organization_id, owner_id FROM leads WHERE converted_client_id = %s OR organization_id = (SELECT organization_id FROM clients WHERE id = %s) ORDER BY id DESC LIMIT 1",
                    (inv["client_id"], inv["client_id"]),
                )
                ld = cur.fetchone()
                if ld:
                    trigger_automations(
                        "deal.won",
                        {
                            "entity_type": "lead",
                            "entity_id": ld["id"],
                            "lead_id": ld["id"],
                            "lead_name": ld["lead_name"],
                            "organization_id": ld.get("organization_id"),
                            "owner_id": ld.get("owner_id"),
                            "trigger_mode": "deposit_paid",
                        },
                        idempotency_key_base=f"deal.won:deposit:{ld['id']}:{invoice_id}",
                        cur=cur,
                    )
        except Exception:
            logging.getLogger("storyzenic.accounting").warning("payment.received trigger failed", exc_info=True)
    return {"ok": True, "payment": payment, "invoice_status": new_inv_status, "fx_gain_loss_bdt": str(fx_diff)}, 201


def _idem_scope(base: str) -> str:
    """Idempotency keys are namespaced per user so one user can never replay another user's stored response."""
    uid = (getattr(g, "current_user", None) or {}).get("id")
    return f"{base}:u{uid}" if uid is not None else base


def allocate_invoice_number(cur, issue_dt: date) -> str:
    """Every invoice (manual, retainer draft, deposit) draws from the one gapless counter and honours the prefix setting."""
    prefix = (get_setting("accounting", "invoice_prefix", "INV") or "INV").strip()
    return f"{prefix}-{issue_dt.strftime('%Y%m')}-{next_document_number(cur, 'invoice'):05d}"


def _idempotency_key_from_request(data: dict) -> str:
    raw = (request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "").strip()
    return raw[:128]


def _idempotent_replay(cur, scope: str, key: str, req_hash: str):
    """Serialize requests sharing a key, then replay the stored response or reject a body mismatch."""
    if not key:
        return None
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{scope}:{key}",))
    cur.execute(
        "SELECT status_code, response_json, request_hash FROM api_idempotency_keys WHERE scope = %s AND idempotency_key = %s",
        (scope, key),
    )
    row = cur.fetchone()
    if not row:
        return None
    if row["request_hash"] and row["request_hash"] != req_hash:
        return jsonify({"error": "Idempotency-Key was already used with a different request body"}), 422
    return jsonify(row["response_json"]), int(row["status_code"])


def _store_idempotent_response(cur, scope: str, key: str, status_code: int, payload: dict, req_hash: str = "") -> None:
    if not key:
        return
    clean = json.loads(json.dumps(payload, default=str))
    cur.execute(
        """
        INSERT INTO api_idempotency_keys (scope, idempotency_key, status_code, response_json, request_hash)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (scope, idempotency_key) DO NOTHING
        """,
        (scope, key, status_code, Jsonb(clean), req_hash),
    )
    cur.execute("DELETE FROM api_idempotency_keys WHERE created_at < (NOW() - INTERVAL '14 days')")


@accounting_bp.route("/accounting/api/invoices/<int:invoice_id>/issue", methods=["POST"])
@require_module("accounting", "edit")
def api_issue_draft_invoice(invoice_id: int):
    """Issue a draft invoice (e.g. monthly retainer draft): re-values it at the issue-date FX rate and posts AR/Revenue."""
    data = request.get_json(silent=True) or {}
    business_today = today_dhaka()
    try:
        issue_dt = date.fromisoformat(str(data.get("issue_date") or business_today.isoformat()))
    except ValueError:
        return jsonify({"error": "issue_date must be YYYY-MM-DD"}), 400
    if issue_dt > business_today:
        return jsonify({"error": "issue_date cannot be in the future"}), 400
    if (business_today - issue_dt).days > MAX_INVOICE_DATE_SKEW_DAYS:
        return jsonify({"error": f"issue_date must not be more than {MAX_INVOICE_DATE_SKEW_DAYS} days in the past"}), 400
    ar_acc = query_one("SELECT id FROM accounts WHERE code = '1100'")
    vat_acc = query_one("SELECT id FROM accounts WHERE code = '2210'")
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT * FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
            inv = cur.fetchone()
            if not inv:
                return jsonify({"error": "Invoice not found"}), 404
            if inv["status"] != "draft" or inv.get("journal_entry_id") is not None:
                return jsonify({"error": f"Invoice is already in status '{inv['status']}'"}), 409

            rev_code = "4000" if inv.get("milestone_type") == "retainer" else "4010"
            cur.execute("SELECT id FROM accounts WHERE code = %s", (rev_code,))
            rev_acc = cur.fetchone() or query_one("SELECT id FROM accounts WHERE code = '4010'")
            if not ar_acc or not rev_acc:
                return jsonify({"error": "Chart of accounts is missing a required account (1100 or revenue)"}), 409
            try:
                fx = resolve_fx_rate(inv["currency"], as_of=issue_dt, cur=cur)
            except MissingFXRateError as exc:
                return jsonify({"error": str(exc)}), 422

            subtotal_fx = d2(inv["subtotal"])
            total_fx = d2(inv["total_amount"])
            vat_fx = d2(total_fx - subtotal_fx)
            subtotal_bdt = d2(subtotal_fx * fx)
            vat_bdt = d2(vat_fx * fx) if vat_fx > Decimal("0.00") else Decimal("0.00")
            total_bdt = d2(subtotal_bdt + vat_bdt)
            if vat_bdt > Decimal("0.00") and not vat_acc:
                return jsonify({"error": "Chart of accounts is missing VAT payable account 2210"}), 409
            term_days = max(0, (inv["due_date"] - inv["issue_date"]).days) if inv.get("due_date") and inv.get("issue_date") else 7
            cur.execute(
                """
                UPDATE invoices SET fx_rate_to_bdt = %s, total_bdt_invoice_date = %s, vat_bdt = %s, issue_date = %s, due_date = %s
                WHERE id = %s
                """,
                (fx, total_bdt, vat_bdt, issue_dt, issue_dt + timedelta(days=term_days), invoice_id),
            )
            j_lines = [
                {"account_id": ar_acc["id"], "debit_bdt": total_bdt, "credit_bdt": 0, "currency": inv["currency"], "amount_fx": total_fx, "fx_rate": fx, "memo": f"AR {inv['invoice_number']}"},
                {"account_id": rev_acc["id"], "debit_bdt": 0, "credit_bdt": subtotal_bdt, "currency": inv["currency"], "amount_fx": subtotal_fx, "fx_rate": fx, "memo": f"Revenue {inv['invoice_number']}"},
            ]
            if vat_bdt > Decimal("0.00"):
                j_lines.append({"account_id": vat_acc["id"], "debit_bdt": 0, "credit_bdt": vat_bdt, "currency": inv["currency"], "amount_fx": vat_fx, "fx_rate": fx, "memo": f"VAT {inv['invoice_number']}"})

            je_id = post_balanced_journal(
                cur,
                issue_dt,
                "invoice",
                invoice_id,
                f"Issue Invoice {inv['invoice_number']} ({inv['currency']} {total_fx} @ {fx})",
                j_lines,
                g.current_user["id"],
            )
            cur.execute(
                "UPDATE invoices SET status = 'sent', journal_entry_id = %s WHERE id = %s RETURNING *",
                (je_id, invoice_id),
            )
            updated = cur.fetchone()
            log_audit(
                "invoice_issued", "invoice", invoice_id,
                old_data={"status": "draft", "fx_rate_to_bdt": str(inv["fx_rate_to_bdt"]), "issue_date": str(inv["issue_date"])},
                new_data={"status": "sent", "journal_entry_id": je_id, "fx_rate_to_bdt": str(fx), "issue_date": issue_dt.isoformat(), "total_bdt": str(total_bdt)},
                cur=cur,
            )
    except JournalPostingError as exc:
        return jsonify({"error": f"{exc} Choose an issue_date inside an open fiscal period."}), 409
    return jsonify({"ok": True, "invoice": updated, "journal_entry_id": je_id}), 200


@accounting_bp.route("/accounting/api/invoices/<int:invoice_id>/pay", methods=["POST"])
@require_module("accounting", "edit")
def api_settle_invoice(invoice_id: int):
    """Settle invoice with row-level lock, overpayment guard, FX tolerance guard & exact FX Gain/Loss."""
    data = request.get_json(silent=True) or {}
    idem_key = _idempotency_key_from_request(data)
    req_hash = _canonical_hash(data)
    channel = data.get("channel", "Wise")
    if channel not in CHANNEL_ACCOUNT_CODE:
        return jsonify({"error": "Invalid payment channel"}), 400

    try:
        pay_date = date.fromisoformat(data.get("payment_date") or today_dhaka().isoformat())
        fee_bdt = d2(data.get("gateway_fee_bdt", 0))
        actual_bdt = d2(data.get("actual_bdt_received"))
        amt_fx_in = d2(data["amount_received_fx"]) if data.get("amount_received_fx") not in (None, "") else None
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid payment_date or numeric payment amount"}), 400

    if actual_bdt <= Decimal("0.00") or fee_bdt < Decimal("0.00"):
        return jsonify({"error": "actual_bdt_received must be positive and gateway_fee_bdt non-negative"}), 400
    if pay_date > today_dhaka():
        return jsonify({"error": "payment_date cannot be in the future"}), 400

    ref_code = (data.get("reference_code") or "").strip()[:120]
    with db_cursor(commit=True) as cur:
        replay = _idempotent_replay(cur, _idem_scope(f"invoice_pay:{invoice_id}"), idem_key, req_hash)
        if replay:
            return replay
        res_payload, status_code = execute_invoice_settlement(
            cur,
            invoice_id=invoice_id,
            channel=channel,
            pay_date=pay_date,
            actual_bdt=actual_bdt,
            fee_bdt=fee_bdt,
            amount_fx_input=amt_fx_in,
            reference_code=ref_code,
            actor_user_id=g.current_user["id"],
        )
        if status_code < 400:
            payment = res_payload["payment"]
            log_audit(
                "invoice_settled",
                "payment",
                payment["id"],
                new_data={"invoice_id": invoice_id, "actual_bdt": str(actual_bdt), "fx_gain_loss_bdt": res_payload["fx_gain_loss_bdt"]},
                cur=cur,
            )
            _store_idempotent_response(cur, _idem_scope(f"invoice_pay:{invoice_id}"), idem_key, 201, res_payload, req_hash)

    if status_code == 422 and res_payload.get("approval_required") and data.get("request_approval"):
        reason = (data.get("reason") or "").strip()
        if not reason:
            return jsonify({"error": "Dual-control FX override requires a non-empty reason."}), 400
        approval_id = create_approval_request(
            entity_type="fx_settlement_override",
            entity_id=invoice_id,
            action_type="fx_settlement_override",
            payload={
                "channel": channel,
                "payment_date": pay_date.isoformat(),
                "actual_bdt_received": str(actual_bdt),
                "gateway_fee_bdt": str(fee_bdt),
                "amount_received_fx": res_payload.get("amount_fx"),
                "remaining_fx": res_payload.get("remaining_fx"),
                "settled_fx_before": res_payload.get("settled_fx_before"),
                "reference_code": ref_code,
                "variance_percent": res_payload.get("variance_percent"),
                "fx_diff_bdt": res_payload.get("fx_diff_bdt"),
            },
            reason=reason,
            creator_id=g.current_user["id"],
            fingerprint=request_fingerprint(ref_code, res_payload.get("amount_fx"), pay_date.isoformat(), actual_bdt),
        )
        return jsonify({
            "ok": True,
            "approval_required": True,
            "approval_id": approval_id,
            "status": "pending_approval",
            "variance_percent": res_payload.get("variance_percent"),
        }), 202

    if status_code >= 400:
        return jsonify(res_payload), status_code

    return jsonify(res_payload), 201


@accounting_bp.route("/accounting/api/invoices/<int:invoice_id>/void-request", methods=["POST"])
@require_module("accounting", "edit")
def api_void_invoice_request(invoice_id: int):
    """Voiding an invoice requires Dual-Control approval (creator_id != approver_id)."""
    inv = query_one("SELECT * FROM invoices WHERE id = %s", (invoice_id,))
    if not inv:
        return jsonify({"error": "Invoice not found"}), 404
    if inv["status"] == "voided":
        return jsonify({"error": "Invoice already voided"}), 409
    with db_cursor() as cur:
        blocker = invoice_void_blocker(cur, invoice_id)
    if blocker:
        return jsonify({"error": blocker}), 409
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "Void reason is mandatory"}), 400

    approval_id = create_approval_request(
        entity_type="invoice_void",
        entity_id=invoice_id,
        action_type="void_invoice",
        payload={"invoice_number": inv["invoice_number"], "reason": reason},
        reason=reason,
        creator_id=g.current_user["id"],
    )
    return jsonify({"ok": True, "approval_id": approval_id, "status": "pending"}), 201


@accounting_bp.route("/accounting/api/trial-balance", methods=["GET"])
@require_module("accounting", "view")
def api_trial_balance():
    return jsonify(compute_trial_balance())


@accounting_bp.route("/accounting/api/ledger/<int:account_id>", methods=["GET"])
@require_module("accounting", "view")
def api_account_ledger(account_id: int):
    acc = query_one("SELECT * FROM accounts WHERE id = %s", (account_id,))
    if not acc:
        return jsonify({"error": "Account not found"}), 404
    try:
        limit = min(2000, max(1, int(request.args.get("limit", 500))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "limit and offset must be integers"}), 400
    try:
        date_from = date.fromisoformat(request.args["from"]) if request.args.get("from") else None
        date_to = date.fromisoformat(request.args["to"]) if request.args.get("to") else None
    except ValueError:
        return jsonify({"error": "from/to must be YYYY-MM-DD"}), 400
    where = "jl.account_id = %s AND je.status = 'posted'"
    params: list = [account_id]
    if date_from:
        where += " AND je.entry_date >= %s"
        params.append(date_from)
    if date_to:
        where += " AND je.entry_date <= %s"
        params.append(date_to)
    totals = query_one(
        f"""
        SELECT COUNT(*) AS n, COALESCE(SUM(jl.debit_bdt), 0) AS total_debit, COALESCE(SUM(jl.credit_bdt), 0) AS total_credit
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_entry_id
        WHERE {where}
        """,  # nosec B608  # fragment is a fixed literal or built from fixed clauses; values bound, see docs/security/SQL_REVIEW.md
        tuple(params),
    )
    lines = query_all(
        f"""
        SELECT je.entry_number, je.entry_date, je.description, je.reference_type,
               jl.debit_bdt, jl.credit_bdt, jl.currency, jl.amount_fx, jl.memo
        FROM journal_lines jl
        JOIN journal_entries je ON je.id = jl.journal_entry_id
        WHERE {where}
        ORDER BY je.entry_date ASC, jl.id ASC
        LIMIT %s OFFSET %s
        """,  # nosec B608  # fragment is a fixed literal or built from fixed clauses; values bound, see docs/security/SQL_REVIEW.md
        tuple(params + [limit, offset]),
    )
    total_n = int(totals["n"] or 0)
    return jsonify({
        "account": acc,
        "lines": lines,
        "total_count": total_n,
        "total_debit": str(d2(totals["total_debit"])),
        "total_credit": str(d2(totals["total_credit"])),
        "limit": limit,
        "offset": offset,
        "next_offset": offset + limit if offset + limit < total_n else None,
    })


PAYMENT_ASSET_ACCOUNT_CODES = ("1010", "1020", "1030")


def _post_expense_payment(cur, exp: dict, payer_id: int, pay_acc_id: int) -> int:
    exp_acc = query_one("SELECT id FROM accounts WHERE code = '5400'")
    if not exp_acc:
        raise JournalPostingError("Chart of accounts is missing expense account 5400")
    return post_balanced_journal(
        cur,
        exp.get("expense_date") or today_dhaka(),
        "expense",
        exp["id"],
        f"Expense: {exp['category']} — {exp['description']}",
        [
            {"account_id": exp_acc["id"], "debit_bdt": exp["amount_bdt"], "credit_bdt": 0, "currency": exp["currency"], "amount_fx": exp["amount"], "fx_rate": exp["fx_rate_to_bdt"], "memo": exp["description"]},
            {"account_id": pay_acc_id, "debit_bdt": 0, "credit_bdt": exp["amount_bdt"], "currency": exp["currency"], "amount_fx": exp["amount"], "fx_rate": exp["fx_rate_to_bdt"], "memo": exp["description"]},
        ],
        payer_id,
    )


@accounting_bp.route("/accounting/api/expenses", methods=["POST"])
@require_module("accounting", "create")
def api_create_expense():
    data = request.get_json(silent=True) or {}
    category = _clean_text(data.get("category"), 120, "General") or "General"
    desc = _clean_text(data.get("description"), 500)
    receipt_url = (data.get("receipt_url") or "").strip()
    if receipt_url and not is_valid_external_link(receipt_url):
        return jsonify({"error": "receipt_url must be a valid http/https link"}), 400
    raw_curr = data.get("currency") or "BDT"
    if not isinstance(raw_curr, str):
        return jsonify({"error": "currency must be a string such as BDT"}), 400
    curr = raw_curr.strip().upper()
    business_today = today_dhaka()
    try:
        amt = d2(data.get("amount"))
        exp_date = date.fromisoformat(str(data.get("expense_date") or business_today.isoformat()))
        fx_rate = resolve_fx_rate(curr, as_of=exp_date, override_rate=data.get("fx_rate_to_bdt"))
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except (InvalidOperation, ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    if amt <= 0 or not desc:
        return jsonify({"error": "description and positive amount required"}), 400
    if exp_date > business_today or exp_date < business_today - timedelta(days=MAX_INVOICE_DATE_SKEW_DAYS):
        return jsonify({"error": "expense_date must not be in the future or older than 400 days"}), 400
    project_id = data.get("project_id") or None
    if project_id is not None:
        try:
            project_id = int(project_id)
        except (TypeError, ValueError):
            return jsonify({"error": "project_id must be an integer"}), 400
        if not query_one("SELECT id FROM projects WHERE id = %s", (project_id,)):
            return jsonify({"error": "Project not found"}), 404
    amt_bdt = d2(amt * fx_rate)
    threshold = approval_threshold_bdt("expense_approval_threshold_bdt")

    cash_acc = query_one("SELECT id FROM accounts WHERE code = '1010'")
    if not cash_acc:
        return jsonify({"error": "Chart of accounts is missing cash account 1010"}), 409

    idem_key = _idempotency_key_from_request(data)
    req_hash = _canonical_hash(data)
    with db_cursor(commit=True) as cur:
        replay = _idempotent_replay(cur, _idem_scope("expense_create"), idem_key, req_hash)
        if replay:
            return replay
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"expense_window:{g.current_user['id']}",))
        cur.execute(
            """
            SELECT COALESCE(SUM(amount_bdt), 0) AS recent_bdt,
                   COUNT(*) FILTER (WHERE lower(description) = lower(%s) AND amount_bdt = %s AND expense_date = %s) AS duplicates
            FROM expenses
            WHERE creator_id = %s AND status <> 'voided'
              AND source <> 'subscription_renewal'
              AND created_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours'
            """,
            (desc, amt_bdt, exp_date, g.current_user["id"]),
        )
        window = cur.fetchone()
        recent_bdt = d2(window["recent_bdt"])
        duplicate_suspected = int(window["duplicates"] or 0) > 0
        needs_second_approver = amt_bdt > threshold or d2(recent_bdt + amt_bdt) > threshold or duplicate_suspected
        cur.execute(
            """
            INSERT INTO expenses (expense_date, category, description, currency, amount, fx_rate_to_bdt, amount_bdt, receipt_url, project_id, status, creator_id, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, 'manual')
            RETURNING *
            """,
            (exp_date, category, desc, curr, amt, fx_rate, amt_bdt, receipt_url, project_id, g.current_user["id"]),
        )
        exp = cur.fetchone()
        audit_new = {
            "amount_bdt": str(amt_bdt), "category": category, "needs_second_approver": needs_second_approver,
            "rolling_24h_bdt": str(recent_bdt), "duplicate_suspected": duplicate_suspected,
        }
        audit_new.update(fx_audit_meta(curr, data.get("fx_rate_to_bdt"), fx_rate, exp_date, cur))
        if not needs_second_approver:
            je_id = _post_expense_payment(cur, exp, g.current_user["id"], cash_acc["id"])
            cur.execute(
                """
                UPDATE expenses SET status = 'paid', journal_entry_id = %s, paid_by = %s, paid_at = (NOW() AT TIME ZONE 'UTC'),
                       payment_account_id = %s
                WHERE id = %s RETURNING *
                """,
                (je_id, g.current_user["id"], cash_acc["id"], exp["id"]),
            )
            exp = cur.fetchone()
        log_audit("expense_recorded", "expense", exp["id"], new_data=audit_new, cur=cur)
        resp_body = {"ok": True, "expense": exp, "approval_required": needs_second_approver}
        _store_idempotent_response(cur, _idem_scope("expense_create"), idem_key, 201, resp_body, req_hash)
    return jsonify(resp_body), 201


@accounting_bp.route("/accounting/api/expenses/<int:expense_id>/approve-pay", methods=["POST"])
@require_module("accounting", "approve")
def api_approve_pay_expense(expense_id: int):
    """Second-approver step: post the cash credit for a pending expense (creator cannot approve their own spend)."""
    data = request.get_json(silent=True) or {}
    code = str(data.get("account_code") or "1010").strip()
    if code not in PAYMENT_ASSET_ACCOUNT_CODES:
        return jsonify({"error": f"account_code must be one of {', '.join(PAYMENT_ASSET_ACCOUNT_CODES)}"}), 400
    pay_acc = query_one("SELECT id FROM accounts WHERE code = %s AND account_type = 'ASSET'", (code,))
    if not pay_acc:
        return jsonify({"error": "Payment account not found"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM expenses WHERE id = %s FOR UPDATE", (expense_id,))
        exp = cur.fetchone()
        if not exp:
            return jsonify({"error": "Expense not found"}), 404
        if exp["status"] != "pending":
            return jsonify({"error": f"Expense is already {exp['status']}"}), 409
        if exp["creator_id"] == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: the creator cannot approve and pay their own expense"}), 403
        je_id = _post_expense_payment(cur, exp, g.current_user["id"], pay_acc["id"])
        cur.execute(
            """
            UPDATE expenses SET status = 'paid', approver_id = %s, journal_entry_id = %s, paid_by = %s,
                   paid_at = (NOW() AT TIME ZONE 'UTC'), payment_account_id = %s
            WHERE id = %s RETURNING *
            """,
            (g.current_user["id"], je_id, g.current_user["id"], pay_acc["id"], expense_id),
        )
        updated = cur.fetchone()
        log_audit(
            "expense_approved_paid", "expense", expense_id,
            old_data={"status": "pending"},
            new_data={"status": "paid", "journal_entry_id": je_id, "approver_id": g.current_user["id"]},
            cur=cur,
        )
    return jsonify({"ok": True, "expense": updated, "journal_entry_id": je_id})


@accounting_bp.route("/accounting/api/expenses/<int:expense_id>/reject", methods=["POST"])
@require_module("accounting", "approve")
def api_reject_expense(expense_id: int):
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "A rejection reason is required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM expenses WHERE id = %s FOR UPDATE", (expense_id,))
        exp = cur.fetchone()
        if not exp:
            return jsonify({"error": "Expense not found"}), 404
        if exp["status"] != "pending":
            return jsonify({"error": f"Expense is already {exp['status']}"}), 409
        if exp["creator_id"] == g.current_user["id"]:
            return jsonify({"error": "Dual-control violation: the creator cannot decide their own expense"}), 403
        cur.execute("UPDATE expenses SET status = 'voided', approver_id = %s WHERE id = %s RETURNING *", (g.current_user["id"], expense_id))
        updated = cur.fetchone()
        log_audit("expense_rejected", "expense", expense_id, old_data={"status": "pending"}, new_data={"status": "voided", "reason": reason}, cur=cur)
    return jsonify({"ok": True, "expense": updated})


@accounting_bp.route("/accounting/subscriptions")
@require_module("subscriptions", "view")
def subscriptions_view():
    subs = query_all(
        """
        SELECT s.*, e.full_name AS owner_name, a.name AS account_name,
               (s.renewal_date - %s::date) AS days_until_renewal
        FROM subscriptions s
        LEFT JOIN employees e ON e.id = s.owner_employee_id
        LEFT JOIN accounts a ON a.id = s.payment_account_id
        ORDER BY s.renewal_date ASC, s.vendor_name ASC
        """,
        (today_dhaka(),),
    )
    alerts = [s for s in subs if s["status"] == "active" and s["days_until_renewal"] <= s["auto_alert_days"]]
    return render_template("subscriptions.html", subs=subs, alerts=alerts)


def _subscription_pay_account(cur, sub: dict) -> dict:
    if sub.get("payment_account_id"):
        cur.execute(
            """
            SELECT id, code FROM accounts
            WHERE id = %s AND account_type = 'ASSET' AND is_active = TRUE AND code = ANY(%s)
            """,
            (sub["payment_account_id"], list(PAYMENT_ASSET_ACCOUNT_CODES)),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Subscription payment account must be an active cash or bank account (1010, 1020 or 1030)")
        return row
    cur.execute("SELECT id, code FROM accounts WHERE code = '1020' AND account_type = 'ASSET' AND is_active = TRUE")
    row = cur.fetchone()
    if not row:
        raise ValueError("Chart of accounts is missing cash account 1020")
    return row


def _creator_recent_spend_bdt(cur, creator_id: int) -> Decimal:
    """Non-voided spend this user recorded in the last 24 hours, including subscription renewals."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"expense_window:{creator_id}",))
    cur.execute(
        """
        SELECT COALESCE(SUM(amount_bdt), 0) AS recent_bdt
        FROM expenses
        WHERE creator_id = %s AND status <> 'voided'
          AND created_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours'
        """,
        (creator_id,),
    )
    return d2(cur.fetchone()["recent_bdt"])


def _subscription_terms_match(sub: dict, payload: dict) -> bool:
    raw_pay = payload.get("payment_account_id")
    try:
        pay_id = int(raw_pay) if raw_pay not in (None, "", "None") else None
    except (TypeError, ValueError):
        return False
    try:
        same_cost = d2(sub["cost"]) == d2(payload.get("cost"))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return (
        same_cost
        and str(sub["currency"]) == str(payload.get("currency") or "")
        and str(sub["billing_cycle"]) == str(payload.get("billing_cycle") or "")
        and (sub.get("payment_account_id") or None) == pay_id
    )


def post_subscription_renewal(cur, sub: dict, *, poster_id: int, requested_by: int, approver_id: int | None) -> dict:
    """Post a renewal from the already-locked subscription row (cost, currency, cycle, account)."""
    if sub["status"] != "active":
        raise ValueError(f"Subscription is {sub['status']}; only active subscriptions can be paid")
    if not sub.get("terms_approved"):
        raise ValueError("Subscription cost, currency and payment account must be approved before a renewal can be paid")
    if d2(sub["cost"]) <= Decimal("0.00"):
        raise ValueError("Subscription cost must be positive to post a renewal")
    if sub.get("last_paid_at") is not None:
        min_gap_days = 300 if sub["billing_cycle"] == "yearly" else 20
        if (utc_now() - sub["last_paid_at"]).days < min_gap_days:
            raise ValueError("Subscription was already paid for the current billing cycle.")
    fx_rate = resolve_fx_rate(sub["currency"], cur=cur)
    cost = d2(sub["cost"])
    amt_bdt = d2(cost * fx_rate)
    cur.execute("SELECT id FROM accounts WHERE code = '5100'")
    exp_acc = cur.fetchone()
    pay_acc = _subscription_pay_account(cur, sub)
    if not exp_acc:
        raise ValueError("Chart of accounts is missing subscription expense account 5100")
    delta_days = 365 if sub["billing_cycle"] == "yearly" else 30
    cur.execute(
        """
        INSERT INTO expenses (
            expense_date, category, description, currency, amount, fx_rate_to_bdt, amount_bdt,
            project_id, status, creator_id, approver_id, source
        )
        VALUES (%s, 'subscription', %s, %s, %s, %s, %s, NULL, 'approved', %s, %s, 'subscription_renewal')
        RETURNING id
        """,
        (today_dhaka(), f"Subscription renewal: {sub['vendor_name']}", sub["currency"], cost, fx_rate, amt_bdt, requested_by, approver_id),
    )
    exp_id = cur.fetchone()["id"]
    je_id = post_balanced_journal(
        cur,
        today_dhaka(),
        "subscription",
        sub["id"],
        f"Subscription renewal: {sub['vendor_name']}",
        [
            {"account_id": exp_acc["id"], "debit_bdt": amt_bdt, "credit_bdt": 0, "currency": sub["currency"], "amount_fx": cost, "fx_rate": fx_rate, "memo": sub["vendor_name"]},
            {"account_id": pay_acc["id"], "debit_bdt": 0, "credit_bdt": amt_bdt, "currency": sub["currency"], "amount_fx": cost, "fx_rate": fx_rate, "memo": sub["vendor_name"]},
        ],
        poster_id,
    )
    cur.execute(
        """
        UPDATE expenses
        SET status = 'paid', journal_entry_id = %s, paid_by = %s, paid_at = (NOW() AT TIME ZONE 'UTC'), payment_account_id = %s
        WHERE id = %s
        """,
        (je_id, poster_id, pay_acc["id"], exp_id),
    )
    cur.execute(
        "UPDATE subscriptions SET last_paid_at = NOW(), renewal_date = renewal_date + (%s || ' days')::interval WHERE id = %s",
        (delta_days, sub["id"]),
    )
    log_audit(
        "subscription_paid", "subscription", sub["id"],
        new_data={"amount_bdt": str(amt_bdt), "je_id": je_id, "expense_id": exp_id, "account_code": pay_acc["code"]},
        actor_id=poster_id,
        cur=cur,
    )
    return {"journal_entry_id": je_id, "expense_id": exp_id, "amount_bdt": amt_bdt, "account_code": pay_acc["code"]}


def execute_subscription_payment(cur, sub_id: int, payload: dict, approver_id: int, requested_by: int) -> dict:
    """Apply an approved renewal. Refuse if the locked terms no longer match the reviewed snapshot."""
    cur.execute("SELECT * FROM subscriptions WHERE id = %s FOR UPDATE", (sub_id,))
    sub = cur.fetchone()
    if not sub:
        raise ValueError("Subscription not found")
    if not _subscription_terms_match(sub, payload):
        raise ValueError("Subscription terms changed since this payment was requested; submit a new payment")
    return post_subscription_renewal(cur, sub, poster_id=approver_id, requested_by=requested_by, approver_id=approver_id)


@accounting_bp.route("/accounting/api/subscriptions/<int:sub_id>/pay", methods=["POST"])
@require_module("subscriptions", "edit")
def api_pay_subscription(sub_id: int):
    actor_id = g.current_user["id"]
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT * FROM subscriptions WHERE id = %s FOR UPDATE", (sub_id,))
            sub = cur.fetchone()
            if not sub:
                return jsonify({"error": "Subscription not found"}), 404
            if sub["status"] != "active":
                return jsonify({"error": f"Subscription is {sub['status']}; only active subscriptions can be paid"}), 409
            if not sub.get("terms_approved"):
                return jsonify({"error": "Subscription cost, currency and payment account must be approved before a renewal can be paid"}), 409
            if d2(sub["cost"]) <= Decimal("0.00"):
                return jsonify({"error": "Subscription cost must be positive to post a renewal"}), 409
            if sub.get("last_paid_at") is not None:
                min_gap_days = 300 if sub["billing_cycle"] == "yearly" else 20
                if (utc_now() - sub["last_paid_at"]).days < min_gap_days:
                    return jsonify({"error": "Subscription was already paid for the current billing cycle."}), 409
            try:
                _subscription_pay_account(cur, sub)
                fx_rate = resolve_fx_rate(sub["currency"], cur=cur)
            except MissingFXRateError as exc:
                return jsonify({"error": str(exc)}), 422
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            amt_bdt = d2(d2(sub["cost"]) * fx_rate)
            threshold = approval_threshold_bdt("expense_approval_threshold_bdt")
            recent_bdt = _creator_recent_spend_bdt(cur, actor_id)
            if amt_bdt > threshold or d2(recent_bdt + amt_bdt) > threshold:
                approval_id = create_approval_request(
                    entity_type="subscription_change",
                    entity_id=sub_id,
                    action_type="subscription_payment",
                    payload={
                        "cost": str(d2(sub["cost"])),
                        "currency": sub["currency"],
                        "billing_cycle": sub["billing_cycle"],
                        "payment_account_id": sub.get("payment_account_id"),
                        "amount_bdt": str(amt_bdt),
                        "rolling_24h_bdt": str(recent_bdt),
                    },
                    reason=f"Subscription renewal {sub['vendor_name']} {amt_bdt} BDT",
                    creator_id=actor_id,
                    cur=cur,
                )
                return jsonify({"ok": True, "approval_required": True, "approval_id": approval_id, "status": "pending_approval"}), 202
            posted = post_subscription_renewal(cur, sub, poster_id=actor_id, requested_by=actor_id, approver_id=None)
    except MissingFXRateError as exc:
        return jsonify({"error": str(exc)}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, **posted})


SUBSCRIPTION_CURRENCIES = ("USD", "EUR", "GBP", "BDT")
SUBSCRIPTION_COST_FIELDS = ("cost", "currency", "billing_cycle", "payment_account_id")


def _parse_subscription_fields(data: dict, partial: bool) -> tuple[dict, str | None]:
    """Validate subscription input; with partial=True only supplied keys are returned."""
    out: dict = {}
    try:
        if not partial or "vendor_name" in data:
            vendor = _clean_text(data.get("vendor_name"), 200)
            if not vendor:
                return {}, "vendor_name is required"
            out["vendor_name"] = vendor
        if not partial or "domain" in data:
            out["domain"] = _clean_text(data.get("domain"), 200, "").lower()
            if not out["domain"] and not partial:
                return {}, "domain is required"
        if "category" in data or not partial:
            out["category"] = _clean_text(data.get("category"), 80, "Software") or "Software"
        if "cost" in data or not partial:
            cost = d2(data.get("cost"))
            if cost <= Decimal("0.00") or cost > Decimal("999999999.99"):
                return {}, "cost must be positive"
            out["cost"] = cost
        if "currency" in data or not partial:
            ccy = data.get("currency") or "USD"
            if not isinstance(ccy, str) or ccy.strip().upper() not in SUBSCRIPTION_CURRENCIES:
                return {}, "currency must be one of USD, EUR, GBP, BDT"
            out["currency"] = ccy.strip().upper()
        if "billing_cycle" in data or not partial:
            cycle = str(data.get("billing_cycle") or "monthly").strip()
            if cycle not in ("monthly", "yearly"):
                return {}, "billing_cycle must be monthly or yearly"
            out["billing_cycle"] = cycle
        if "renewal_date" in data or not partial:
            out["renewal_date"] = date.fromisoformat(str(data.get("renewal_date") or ""))
        if "seats_total" in data or not partial:
            seats = int(data.get("seats_total", 1))
            if seats < 1 or seats > 100000:
                return {}, "seats_total must be between 1 and 100000"
            out["seats_total"] = seats
        if "auto_alert_days" in data or not partial:
            alert = int(data.get("auto_alert_days", 14))
            if alert < 0 or alert > 365:
                return {}, "auto_alert_days must be between 0 and 365"
            out["auto_alert_days"] = alert
        if "owner_employee_id" in data:
            out["owner_employee_id"] = int(data["owner_employee_id"]) if data.get("owner_employee_id") not in (None, "") else None
        if "payment_account_id" in data:
            out["payment_account_id"] = int(data["payment_account_id"]) if data.get("payment_account_id") not in (None, "") else None
        if "status" in data:
            if data["status"] not in ("active", "paused", "cancelled"):
                return {}, "status must be active, paused or cancelled"
            out["status"] = data["status"]
    except (InvalidOperation, ValueError, TypeError):
        return {}, "Invalid numeric or date value (renewal_date must be YYYY-MM-DD)"
    return out, None


def _subscription_update_sql(fields: dict):
    """UPDATE with identifiers quoted by psycopg; keys always come from _parse_subscription_fields."""
    return pg_sql.SQL("UPDATE subscriptions SET {} WHERE id = %s RETURNING *").format(
        pg_sql.SQL(", ").join(pg_sql.SQL("{} = %s").format(pg_sql.Identifier(col)) for col in fields)
    )


def _check_subscription_refs(cur, fields: dict) -> str | None:
    if fields.get("owner_employee_id") is not None:
        cur.execute("SELECT id FROM employees WHERE id = %s", (fields["owner_employee_id"],))
        if not cur.fetchone():
            return "owner_employee_id not found"
    if fields.get("payment_account_id") is not None:
        cur.execute(
            """
            SELECT id FROM accounts
            WHERE id = %s AND account_type = 'ASSET' AND is_active = TRUE AND code = ANY(%s)
            """,
            (fields["payment_account_id"], list(PAYMENT_ASSET_ACCOUNT_CODES)),
        )
        if not cur.fetchone():
            return "payment_account_id must be an active cash or bank account (1010, 1020 or 1030)"
    return None


@accounting_bp.route("/accounting/api/subscriptions", methods=["POST"])
@require_module("subscriptions", "create")
def api_create_subscription():
    data = request.get_json(silent=True) or {}
    fields, err = _parse_subscription_fields(data, partial=False)
    if err:
        return jsonify({"error": err}), 400
    fields.setdefault("owner_employee_id", None)
    fields.setdefault("payment_account_id", None)
    with db_cursor(commit=True) as cur:
        ref_err = _check_subscription_refs(cur, fields)
        if ref_err:
            return jsonify({"error": ref_err}), 400
        cur.execute(
            """
            INSERT INTO subscriptions (vendor_name, domain, category, cost, currency, billing_cycle, renewal_date, seats_total,
                                       owner_employee_id, payment_account_id, auto_alert_days, status, terms_approved)
            VALUES (%(vendor_name)s, %(domain)s, %(category)s, %(cost)s, %(currency)s, %(billing_cycle)s, %(renewal_date)s, %(seats_total)s,
                    %(owner_employee_id)s, %(payment_account_id)s, %(auto_alert_days)s, 'active', FALSE)
            RETURNING *
            """,
            fields,
        )
        sub = cur.fetchone()
        approval_id = create_approval_request(
            entity_type="subscription_change",
            entity_id=sub["id"],
            action_type="subscription_terms_change",
            payload={
                "cost": str(fields["cost"]),
                "currency": fields["currency"],
                "billing_cycle": fields["billing_cycle"],
                "payment_account_id": fields.get("payment_account_id"),
                "initial": True,
            },
            reason="Initial subscription cost, currency and payment account",
            creator_id=g.current_user["id"],
            cur=cur,
        )
        log_audit(
            "subscription_created", "subscription", sub["id"],
            new_data={k: str(v) for k, v in fields.items()},
            cur=cur,
        )
    return jsonify({
        "ok": True,
        "subscription": sub,
        "approval_required": True,
        "approval_id": approval_id,
        "status": "pending_approval",
    }), 201


def execute_subscription_change(cur, sub_id: int, changes: dict, actor_id: int) -> dict:
    """Apply validated subscription changes (cost, currency, cycle, payment account) inside the caller's transaction."""
    fields, err = _parse_subscription_fields(changes, partial=True)
    if err:
        raise ValueError(err)
    fields = {k: v for k, v in fields.items() if k in SUBSCRIPTION_COST_FIELDS}
    if not fields:
        raise ValueError("No applicable subscription changes")
    fields["terms_approved"] = True
    ref_err = _check_subscription_refs(cur, fields)
    if ref_err:
        raise ValueError(ref_err)
    cur.execute("SELECT * FROM subscriptions WHERE id = %s FOR UPDATE", (sub_id,))
    old = cur.fetchone()
    if not old:
        raise ValueError("Subscription not found")
    cur.execute(_subscription_update_sql(fields), (*fields.values(), sub_id))
    updated = cur.fetchone()
    log_audit(
        "subscription_terms_changed", "subscription", sub_id,
        old_data={k: str(old[k]) for k in fields},
        new_data={k: str(v) for k, v in fields.items()},
        actor_id=actor_id,
        cur=cur,
    )
    return updated


@accounting_bp.route("/accounting/api/subscriptions/<int:sub_id>/edit", methods=["POST"])
@require_module("subscriptions", "edit")
def api_edit_subscription(sub_id: int):
    """Cost, currency, billing cycle and payment-account changes are dual-control; other fields apply immediately."""
    data = request.get_json(silent=True) or {}
    fields, err = _parse_subscription_fields(data, partial=True)
    if err:
        return jsonify({"error": err}), 400
    if not fields:
        return jsonify({"error": "Nothing to change"}), 400
    sensitive = {k: v for k, v in fields.items() if k in SUBSCRIPTION_COST_FIELDS}
    immediate = {k: v for k, v in fields.items() if k not in SUBSCRIPTION_COST_FIELDS}
    reason = (data.get("reason") or "").strip()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM subscriptions WHERE id = %s FOR UPDATE", (sub_id,))
        old = cur.fetchone()
        if not old:
            return jsonify({"error": "Subscription not found"}), 404
        ref_err = _check_subscription_refs(cur, fields)
        if ref_err:
            return jsonify({"error": ref_err}), 400
        sensitive = {k: v for k, v in sensitive.items() if str(old[k]) != str(v)}
        approval_id = None
        if sensitive:
            if not reason:
                return jsonify({"error": "A reason is required: changing cost, currency, billing cycle or payment account needs dual-control approval"}), 400
            approval_id = create_approval_request(
                entity_type="subscription_change",
                entity_id=sub_id,
                action_type="subscription_terms_change",
                payload={k: (str(v) if not isinstance(v, (int, type(None))) else v) for k, v in sensitive.items()},
                reason=reason,
                creator_id=g.current_user["id"],
                cur=cur,
            )
        updated = old
        if immediate:
            cur.execute(_subscription_update_sql(immediate), (*immediate.values(), sub_id))
            updated = cur.fetchone()
            log_audit(
                "subscription_updated", "subscription", sub_id,
                old_data={k: str(old[k]) for k in immediate}, new_data={k: str(v) for k, v in immediate.items()}, cur=cur,
            )
    body = {"ok": True, "subscription": updated}
    if approval_id is not None:
        body.update({"approval_required": True, "approval_id": approval_id, "status": "pending_approval"})
        return jsonify(body), 202
    return jsonify(body)


def derive_period_range(period_key: str) -> tuple[date, date, str] | None:
    """Derive (start, end, fiscal_year) from 'YYYY-MM' or Bangladesh FY key 'FY2026-27' (Jul 1 - Jun 30)."""
    import calendar
    import re

    m = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", period_key)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        fy_start = y if mo >= 7 else y - 1
        return date(y, mo, 1), date(y, mo, calendar.monthrange(y, mo)[1]), f"FY{fy_start}-{(fy_start + 1) % 100:02d}"
    m = re.fullmatch(r"FY(\d{4})-(\d{2})", period_key)
    if m:
        y = int(m.group(1))
        if int(m.group(2)) != (y + 1) % 100:
            return None
        return date(y, 7, 1), date(y + 1, 6, 30), f"FY{y}-{(y + 1) % 100:02d}"
    return None


@accounting_bp.route("/accounting/api/periods", methods=["GET", "POST"])
@require_module("accounting", "approve")
def api_accounting_periods():
    if request.method == "GET":
        return jsonify({"ok": True, "periods": query_all("SELECT * FROM accounting_periods ORDER BY start_date DESC")})
    data = request.get_json(silent=True) or {}
    period_key = (data.get("period_key") or "").strip()
    status = (data.get("status") or "open").strip()
    reason = (data.get("reason") or "").strip()
    if status not in ("open", "closed") or not period_key:
        return jsonify({"error": "period_key and valid status required"}), 400
    derived = derive_period_range(period_key)
    if not derived:
        return jsonify({"error": "period_key must be YYYY-MM or a Bangladesh fiscal year such as FY2026-27"}), 400
    sd, ed, fiscal_year = derived
    try:
        if data.get("start_date") and date.fromisoformat(str(data["start_date"]).strip()) != sd:
            return jsonify({"error": f"start_date does not match period_key (expected {sd.isoformat()})"}), 400
        if data.get("end_date") and date.fromisoformat(str(data["end_date"]).strip()) != ed:
            return jsonify({"error": f"end_date does not match period_key (expected {ed.isoformat()})"}), 400
    except ValueError:
        return jsonify({"error": "Invalid start_date or end_date format (YYYY-MM-DD required)"}), 400

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM accounting_periods WHERE period_key = %s FOR UPDATE", (period_key,))
        existing = cur.fetchone()
        if existing and existing["status"] == status:
            return jsonify({"ok": True, "period": existing, "unchanged": True}), 200
        cur.execute(
            """
            SELECT period_key FROM accounting_periods
            WHERE period_key <> %s AND daterange(start_date, end_date, '[]') && daterange(%s, %s, '[]')
            LIMIT 1
            """,
            (period_key, sd, ed),
        )
        clash = cur.fetchone()
        if clash:
            return jsonify({"error": f"Period overlaps existing fiscal period '{clash['period_key']}'"}), 409
        if existing and existing["status"] == "closed" and status == "open":
            from app.rbac import is_superadmin_user

            if not is_superadmin_user(g.current_user):
                return jsonify({"error": "Only Owner can reopen a closed fiscal period"}), 403
            if existing.get("closed_by") == g.current_user["id"]:
                return jsonify({"error": "Dual-control violation: the user who closed a fiscal period cannot reopen it"}), 403
            if not reason:
                return jsonify({"error": "A mandatory reason is required to reopen a closed fiscal period"}), 400

        if existing:
            cur.execute(
                """
                UPDATE accounting_periods SET
                    status = %s,
                    closed_by = CASE WHEN %s = 'closed' THEN %s ELSE NULL END,
                    closed_at = CASE WHEN %s = 'closed' THEN NOW() ELSE NULL END,
                    reopen_reason = CASE WHEN %s = 'open' THEN %s ELSE reopen_reason END,
                    reopened_by = CASE WHEN %s = 'open' THEN %s ELSE reopened_by END,
                    reopened_at = CASE WHEN %s = 'open' THEN NOW() ELSE reopened_at END
                WHERE period_key = %s
                RETURNING *
                """,
                (status, status, g.current_user["id"], status, status, reason, status, g.current_user["id"], status, period_key),
            )
        else:
            cur.execute(
                """
                INSERT INTO accounting_periods (period_key, fiscal_year, start_date, end_date, status, closed_by, closed_at)
                VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s = 'closed' THEN NOW() ELSE NULL END)
                RETURNING *
                """,
                (period_key, fiscal_year, sd, ed, status, g.current_user["id"] if status == "closed" else None, status),
            )
        row = cur.fetchone()
        log_audit(
            "accounting_period_updated",
            "accounting_period",
            row["id"],
            old_data={"status": existing["status"], "closed_by": existing.get("closed_by")} if existing else None,
            new_data={"period_key": period_key, "status": status, "reason": reason},
            cur=cur,
        )
    return jsonify({"ok": True, "period": row}), 201


def _credit_note_vat_split(
    inv: dict,
    amount_fx: Decimal,
    fx: Decimal,
    prev_all_fx: Decimal = Decimal("0.00"),
    prev_vat_fx: Decimal = Decimal("0.00"),
    prev_vat_bdt: Decimal = Decimal("0.00"),
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return (revenue_fx, vat_fx, revenue_bdt, vat_bdt).

    VAT in transaction currency is allocated cumulatively and the credit note that exhausts the invoice reverses exactly
    the VAT (FX and BDT) that is left, so per-note rounding never leaves a residual.
    """
    vat_total_bdt = d2(inv.get("vat_bdt") or 0)
    total_fx = d2(inv["total_amount"])
    vat_total_fx = d2(total_fx - d2(inv["subtotal"])) if vat_total_bdt > Decimal("0.00") else Decimal("0.00")
    if vat_total_fx <= Decimal("0.00") or total_fx <= Decimal("0.00"):
        amt_bdt = d2(amount_fx * fx)
        return amount_fx, Decimal("0.00"), amt_bdt, Decimal("0.00")
    cum_fx = d2(prev_all_fx + amount_fx)
    amt_bdt = d2(amount_fx * fx)
    if cum_fx >= total_fx:
        vat_fx = max(d2(vat_total_fx - prev_vat_fx), Decimal("0.00"))
        vat_bdt = max(d2(vat_total_bdt - prev_vat_bdt), Decimal("0.00"))
    else:
        vat_fx = min(max(d2(d2(vat_total_fx * cum_fx / total_fx) - prev_vat_fx), Decimal("0.00")), amount_fx)
        vat_bdt = d2(vat_fx * fx)
    vat_bdt = min(vat_bdt, amt_bdt)
    return d2(amount_fx - vat_fx), vat_fx, d2(amt_bdt - vat_bdt), vat_bdt


def credit_note_requires_approval(refund_channel: str, amount_bdt: Decimal, prior_credited_bdt: Decimal = Decimal("0.00")) -> bool:
    """Cash refunds always need a second person; AR credits when the note, or the invoice's running total, exceeds the threshold."""
    if refund_channel != "ar_credit":
        return True
    threshold = approval_threshold_bdt("credit_note_approval_threshold_bdt")
    return amount_bdt > threshold or d2(prior_credited_bdt + amount_bdt) > threshold


def _adjust_commissions_for_credit(cur, invoice_id: int, remaining_before_fx: Decimal, amount_fx: Decimal) -> None:
    """Scale (or cancel when the invoice is fully credited) unpaid commissions of a credited invoice."""
    if remaining_before_fx <= Decimal("0.00"):
        return
    remaining_after = d2(remaining_before_fx - amount_fx)
    ratio = max(remaining_after, Decimal("0.00")) / remaining_before_fx
    cur.execute(
        "SELECT id, base_amount, commission_amount, status FROM commissions WHERE invoice_id = %s AND status IN ('pending', 'earned', 'paid') FOR UPDATE",
        (invoice_id,),
    )
    for com in cur.fetchall():
        if com["status"] == "paid":
            log_audit(
                "commission_clawback_review", "commission", com["id"],
                new_data={"invoice_id": invoice_id, "credited_fx": str(amount_fx), "note": "Paid commission on a credited invoice needs manual review"},
                cur=cur,
            )
            continue
        if remaining_after <= Decimal("0.00"):
            cur.execute("UPDATE commissions SET status = 'cancelled' WHERE id = %s", (com["id"],))
        else:
            cur.execute(
                "UPDATE commissions SET base_amount = %s, commission_amount = %s WHERE id = %s",
                (d2(com["base_amount"] * ratio), d2(com["commission_amount"] * ratio), com["id"]),
            )
        log_audit(
            "commission_adjusted_for_credit", "commission", com["id"],
            old_data={"base_amount": str(com["base_amount"]), "commission_amount": str(com["commission_amount"]), "status": com["status"]},
            new_data={"invoice_id": invoice_id, "credited_fx": str(amount_fx), "cancelled": remaining_after <= Decimal("0.00")},
            cur=cur,
        )


def execute_credit_note(
    cur,
    invoice_id: int,
    amount_fx: Decimal,
    refund_channel: str,
    reason: str,
    refund_reference: str,
    creator_id: int,
    poster_id: int,
    approved_by: int | None = None,
    dry_run: bool = False,
    actual_bdt_refunded: Decimal | None = None,
) -> tuple[dict, int]:
    """Validate and post a credit note / refund (row-locks the invoice). Shared by the API and approval apply."""
    ar_acc = query_one("SELECT id FROM accounts WHERE code = '1100'")
    vat_acc = query_one("SELECT id FROM accounts WHERE code = '2210'")
    cr_acc = ar_acc if refund_channel == "ar_credit" else query_one("SELECT id FROM accounts WHERE code = %s", (CHANNEL_ACCOUNT_CODE[refund_channel],))
    if not ar_acc or not cr_acc:
        return {"error": "Chart of accounts is missing a required account"}, 409

    cur.execute("SELECT * FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
    inv = cur.fetchone()
    if not inv:
        return {"error": "Invoice not found"}, 404
    if inv["status"] in ("voided", "draft") or inv.get("journal_entry_id") is None:
        return {"error": f"Cannot issue credit note on invoice in status '{inv['status']}'"}, 409

    rev_code = "4000" if inv.get("milestone_type") == "retainer" else "4010"
    cur.execute("SELECT id FROM accounts WHERE code = %s", (rev_code,))
    rev_acc = cur.fetchone() or query_one("SELECT id FROM accounts WHERE code = '4010'")

    cur.execute("SELECT COALESCE(SUM(amount_received_fx), 0) AS fx FROM payments WHERE invoice_id = %s AND status = 'posted'", (invoice_id,))
    paid_fx = d2(cur.fetchone()["fx"])
    cur.execute(
        """
        SELECT COALESCE(SUM(amount_fx), 0) AS all_fx,
               COALESCE(SUM(CASE WHEN refund_channel = 'ar_credit' THEN amount_fx ELSE 0 END), 0) AS ar_fx,
               COALESCE(SUM(CASE WHEN refund_channel = 'ar_credit' THEN amount_bdt ELSE 0 END), 0) AS ar_bdt,
               COALESCE(SUM(CASE WHEN refund_channel <> 'ar_credit' THEN amount_fx ELSE 0 END), 0) AS cash_fx,
               COALESCE(SUM(CASE WHEN refund_channel = %s THEN amount_fx ELSE 0 END), 0) AS channel_fx,
               COALESCE(SUM(vat_fx), 0) AS vat_fx,
               COALESCE(SUM(vat_bdt), 0) AS vat_bdt
        FROM credit_notes WHERE invoice_id = %s
        """,
        (refund_channel, invoice_id),
    )
    cn_totals = cur.fetchone()
    prev_all_fx = d2(cn_totals["all_fx"])
    prev_ar_fx = d2(cn_totals["ar_fx"])
    prev_ar_bdt = d2(cn_totals["ar_bdt"])
    prev_cash_fx = d2(cn_totals["cash_fx"])
    prev_channel_fx = d2(cn_totals["channel_fx"])

    inv_total_fx = d2(inv["total_amount"])
    if d2(prev_all_fx + amount_fx) > inv_total_fx:
        return {"error": "Cumulative credit notes cannot exceed invoice total"}, 400
    channel_bdt = channel_fx_received = Decimal("0.00")
    if refund_channel == "ar_credit":
        remaining_ar_fx = d2(inv_total_fx - paid_fx - prev_ar_fx)
        if amount_fx > remaining_ar_fx:
            return {"error": f"AR credit ({amount_fx}) exceeds remaining unpaid AR balance ({remaining_ar_fx})"}, 400
    else:
        refundable_cash_fx = d2(paid_fx - prev_cash_fx)
        if amount_fx > refundable_cash_fx:
            return {"error": f"Cash refund ({amount_fx}) exceeds net paid amount ({refundable_cash_fx}); use ar_credit for unpaid balances."}, 400
        cur.execute(
            """
            SELECT COALESCE(SUM(amount_received_fx), 0) AS fx, COALESCE(SUM(actual_bdt_received), 0) AS bdt
            FROM payments WHERE invoice_id = %s AND status = 'posted' AND channel = %s
            """,
            (invoice_id, refund_channel),
        )
        ch_row = cur.fetchone()
        channel_fx_received = d2(ch_row["fx"])
        channel_bdt = d2(ch_row["bdt"])
        if amount_fx > d2(channel_fx_received - prev_channel_fx):
            return {"error": f"Refund channel '{refund_channel}' did not receive enough of this invoice's payments to refund {amount_fx}"}, 400
        if not refund_reference:
            return {"error": "refund_reference (bank / wallet transfer reference) is required for cash refunds"}, 400

    fx = d4(inv["fx_rate_to_bdt"])
    amt_bdt = d2(amount_fx * fx)
    refund_actual = None
    refund_fx_diff = Decimal("0.00")
    if refund_channel != "ar_credit":
        expected_actual = d2(amount_fx * channel_bdt / channel_fx_received) if channel_fx_received > Decimal("0.00") and channel_bdt > Decimal("0.00") else amt_bdt
        refund_actual = d2(actual_bdt_refunded) if actual_bdt_refunded is not None else expected_actual
        if refund_actual <= Decimal("0.00"):
            return {"error": "actual_bdt_refunded must be positive"}, 400
        max_var_pct = clamped_setting("max_fx_variance_percent", 10.0, 0, 20)
        if expected_actual > Decimal("0.00") and abs(refund_actual - expected_actual) / expected_actual * Decimal("100") > max_var_pct:
            return {
                "error": f"actual_bdt_refunded {refund_actual} deviates more than {max_var_pct}% from the BDT originally received for this amount ({expected_actual})",
            }, 400
        refund_fx_diff = d2(amt_bdt - refund_actual)

    if dry_run:
        return {"ok": True, "dry_run": True}, 200

    closing_ar = refund_channel == "ar_credit" and d2(paid_fx + prev_ar_fx + amount_fx) >= inv_total_fx
    if closing_ar:
        cur.execute(
            """
            SELECT COALESCE(SUM(jl.credit_bdt), 0) AS ar_relieved
            FROM payments p JOIN journal_lines jl ON jl.journal_entry_id = p.journal_entry_id
            WHERE p.invoice_id = %s AND p.status = 'posted' AND jl.account_id = %s
            """,
            (invoice_id, ar_acc["id"]),
        )
        amt_bdt = max(Decimal("0.00"), d2(d2(inv["total_bdt_invoice_date"]) - d2(cur.fetchone()["ar_relieved"]) - prev_ar_bdt))
    rev_fx, vat_fx, rev_bdt, vat_bdt = _credit_note_vat_split(
        inv, amount_fx, fx, prev_all_fx, d2(cn_totals["vat_fx"]), d2(cn_totals["vat_bdt"]),
    )
    if closing_ar:
        vat_bdt = min(vat_bdt, amt_bdt)
        rev_bdt = d2(amt_bdt - vat_bdt)
    if vat_bdt > Decimal("0.00") and not vat_acc:
        return {"error": "Chart of accounts is missing VAT payable account 2210"}, 409
    fx_gain_acc = fx_loss_acc = None
    if refund_fx_diff != Decimal("0.00"):
        fx_gain_acc = query_one("SELECT id FROM accounts WHERE code = '4200'")
        fx_loss_acc = query_one("SELECT id FROM accounts WHERE code = '5300'")
        if not fx_gain_acc or not fx_loss_acc:
            return {"error": "Chart of accounts is missing FX gain/loss accounts (4200/5300)"}, 409
    cn_num = f"CN-{today_dhaka().strftime('%Y%m%d')}-{next_document_number(cur, 'credit_note'):06d}"
    je_lines = [
        {"account_id": rev_acc["id"], "debit_bdt": rev_bdt, "credit_bdt": 0, "currency": inv["currency"], "amount_fx": rev_fx, "fx_rate": fx, "memo": f"Revenue reversal {cn_num}"},
    ]
    if vat_bdt > Decimal("0.00"):
        je_lines.append({"account_id": vat_acc["id"], "debit_bdt": vat_bdt, "credit_bdt": 0, "currency": inv["currency"], "amount_fx": vat_fx, "fx_rate": fx, "memo": f"VAT reversal {cn_num}"})
    if refund_channel != "ar_credit" and refund_fx_diff != Decimal("0.00"):
        je_lines.append({"account_id": cr_acc["id"], "debit_bdt": 0, "credit_bdt": refund_actual, "currency": "BDT", "amount_fx": refund_actual, "fx_rate": 1, "memo": f"Cash refund {cn_num} ({refund_channel})"})
        if refund_fx_diff > Decimal("0.00"):
            je_lines.append({"account_id": fx_gain_acc["id"], "debit_bdt": 0, "credit_bdt": refund_fx_diff, "currency": "BDT", "amount_fx": refund_fx_diff, "fx_rate": 1, "memo": f"FX gain on refund {cn_num}"})
        else:
            je_lines.append({"account_id": fx_loss_acc["id"], "debit_bdt": abs(refund_fx_diff), "credit_bdt": 0, "currency": "BDT", "amount_fx": abs(refund_fx_diff), "fx_rate": 1, "memo": f"FX loss on refund {cn_num}"})
    else:
        je_lines.append({"account_id": cr_acc["id"], "debit_bdt": 0, "credit_bdt": amt_bdt, "currency": inv["currency"], "amount_fx": amount_fx, "fx_rate": fx, "memo": f"Credit {cn_num} ({refund_channel})"})
    je_id = post_balanced_journal(
        cur,
        today_dhaka(),
        "credit_note",
        invoice_id,
        f"Credit Note {cn_num} for {inv['invoice_number']}: {reason}",
        je_lines,
        poster_id,
    )
    cur.execute(
        """
        INSERT INTO credit_notes (credit_note_number, invoice_id, client_id, currency, amount_fx, fx_rate_to_bdt, amount_bdt,
                                  vat_bdt, vat_fx, refund_channel, refund_reference, reason, journal_entry_id, created_by, approved_by,
                                  refund_actual_bdt, refund_fx_diff_bdt)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (cn_num, invoice_id, inv["client_id"], inv["currency"], amount_fx, fx, amt_bdt, vat_bdt, vat_fx, refund_channel,
         refund_reference, reason, je_id, creator_id, approved_by, refund_actual, refund_fx_diff),
    )
    cn = cur.fetchone()
    if refund_channel == "ar_credit":
        settled_fx = d2(paid_fx + prev_ar_fx + amount_fx)
        new_status = "paid" if settled_fx >= inv_total_fx else ("partial" if inv["status"] in ("sent", "draft") else inv["status"])
        if new_status != inv["status"]:
            cur.execute("UPDATE invoices SET status = %s WHERE id = %s", (new_status, invoice_id))
    _adjust_commissions_for_credit(cur, invoice_id, d2(inv_total_fx - prev_all_fx), amount_fx)
    log_audit(
        "credit_note_issued", "credit_note", cn["id"],
        new_data={"credit_note_number": cn_num, "amount_bdt": str(amt_bdt), "vat_bdt": str(vat_bdt), "refund_channel": refund_channel,
                  "creator_id": creator_id, "approved_by": approved_by,
                  "refund_actual_bdt": str(refund_actual) if refund_actual is not None else None, "refund_fx_diff_bdt": str(refund_fx_diff)},
        cur=cur,
    )
    return {"ok": True, "credit_note": cn}, 201


@accounting_bp.route("/accounting/api/credit-notes", methods=["POST"])
@require_module("accounting", "approve")
def api_create_credit_note():
    """Issue a Credit Note or Client Refund with balanced DR Revenue (+VAT) / CR AR (or Cash) journal.

    Cash refunds and credits above the configured threshold (per note or cumulative per invoice) are queued as
    dual-control approvals. Cash refunds are booked at the BDT actually paid out (`actual_bdt_refunded`).
    """
    data = request.get_json(silent=True) or {}
    try:
        invoice_id = int(data.get("invoice_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "invoice_id, positive amount_fx, and reason are required"}), 400
    reason = _clean_text(data.get("reason"), 500)
    try:
        amount_fx = d2(data.get("amount_fx", 0))
        actual_refunded = d2(data["actual_bdt_refunded"]) if data.get("actual_bdt_refunded") not in (None, "") else None
    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Valid numeric amount_fx (and actual_bdt_refunded) is required"}), 400
    refund_channel = str(data.get("refund_channel") or "ar_credit").strip()
    refund_reference = _clean_text(data.get("refund_reference"), 120)
    if refund_channel != "ar_credit" and refund_channel not in CHANNEL_ACCOUNT_CODE:
        return jsonify({"error": "Invalid refund_channel"}), 400
    if refund_channel == "ar_credit" and actual_refunded is not None:
        return jsonify({"error": "actual_bdt_refunded only applies to cash refunds"}), 400
    if not reason or amount_fx <= Decimal("0.00"):
        return jsonify({"error": "invoice_id, positive amount_fx, and reason are required"}), 400

    idem_key = _idempotency_key_from_request(data)
    req_hash = _canonical_hash(data)
    scope = _idem_scope(f"credit_note:{invoice_id}")
    with db_cursor(commit=True) as cur:
        replay = _idempotent_replay(cur, scope, idem_key, req_hash)
        if replay:
            return replay
        cur.execute("SELECT currency, fx_rate_to_bdt FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
        inv_hdr = cur.fetchone()
        if not inv_hdr:
            return jsonify({"error": "Invoice not found"}), 404
        amt_bdt_est = d2(amount_fx * d4(inv_hdr["fx_rate_to_bdt"]))
        cur.execute("SELECT COALESCE(SUM(amount_bdt), 0) AS prior FROM credit_notes WHERE invoice_id = %s", (invoice_id,))
        prior_bdt = d2(cur.fetchone()["prior"])
        approval_needed = credit_note_requires_approval(refund_channel, amt_bdt_est, prior_bdt)
        res, code = execute_credit_note(
            cur, invoice_id, amount_fx, refund_channel, reason, refund_reference,
            g.current_user["id"], g.current_user["id"], dry_run=approval_needed, actual_bdt_refunded=actual_refunded,
        )
        if code >= 400:
            return jsonify(res), code
        if approval_needed:
            approval_id = create_approval_request(
                entity_type="credit_note",
                entity_id=None,
                action_type="credit_note_issue",
                payload={
                    "invoice_id": invoice_id,
                    "amount_fx": str(amount_fx),
                    "refund_channel": refund_channel,
                    "refund_reference": refund_reference,
                    "actual_bdt_refunded": str(actual_refunded) if actual_refunded is not None else None,
                    "reason": reason,
                },
                reason=reason,
                creator_id=g.current_user["id"],
                cur=cur,
            )
            resp_body = {"ok": True, "approval_required": True, "approval_id": approval_id, "status": "pending_approval"}
            _store_idempotent_response(cur, scope, idem_key, 202, resp_body, req_hash)
            return jsonify(resp_body), 202
        resp_body = res
        _store_idempotent_response(cur, scope, idem_key, 201, resp_body, req_hash)
    return jsonify(resp_body), 201


@accounting_bp.route("/accounting/api/payments/<int:payment_id>/reconcile", methods=["POST"])
@require_module("accounting", "edit")
def api_reconcile_payment(payment_id: int):
    """Reconcile Bank/Wise/Payoneer/bKash settlement with statement_ref & optional BD PRC / C-Form."""
    data = request.get_json(silent=True) or {}
    stmt_ref = (data.get("statement_ref") or "").strip()
    if not stmt_ref:
        return jsonify({"error": "statement_ref is required"}), 400
    re_reason = (data.get("re_reconcile_reason") or "").strip()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM payments WHERE id = %s FOR UPDATE", (payment_id,))
        old = cur.fetchone()
        if not old:
            return jsonify({"error": "Payment not found"}), 404
        if old["status"] != "posted":
            return jsonify({"error": f"Cannot reconcile a {old['status']} payment"}), 409
        if old.get("reconciled_at") is not None and not re_reason:
            return jsonify({"error": "Payment is already reconciled; provide re_reconcile_reason to overwrite the references"}), 409
        cur.execute(
            """
            UPDATE payments
            SET statement_ref = %s,
                prc_reference = COALESCE(NULLIF(%s, ''), prc_reference),
                c_form_reference = COALESCE(NULLIF(%s, ''), c_form_reference),
                reconciled_at = (NOW() AT TIME ZONE 'UTC'),
                reconciled_by = %s
            WHERE id = %s
            RETURNING *
            """,
            (stmt_ref[:120], (data.get("prc_reference") or "").strip()[:120], (data.get("c_form_reference") or "").strip()[:120], g.current_user["id"], payment_id),
        )
        row = cur.fetchone()
        log_audit(
            "payment_reconciled", "payment", payment_id,
            old_data={"statement_ref": old["statement_ref"], "prc_reference": old["prc_reference"], "c_form_reference": old["c_form_reference"],
                      "reconciled_by": old.get("reconciled_by")},
            new_data={"statement_ref": row["statement_ref"], "prc_reference": row["prc_reference"], "c_form_reference": row["c_form_reference"],
                      "re_reconcile_reason": re_reason},
            cur=cur,
        )
    return jsonify({"ok": True, "payment": row})
