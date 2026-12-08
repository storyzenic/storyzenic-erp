"""Branded PDF Print Engine (Frappe-pattern server-side PDF generator via fpdf2)."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from pathlib import Path
from fpdf import FPDF

from app.i18n import format_lakh_bdt, t, to_bn_digits
from app.utils import d2

MAX_PDF_ROWS = 200


def _clip(pdf: "FPDF", val: Any, limit: int) -> str:
    text = pdf.t(val)
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…" if pdf.unicode_ready else text[:limit]

FONTS_DIR = Path(__file__).resolve().parent.parent / "static" / "fonts"


def _has_unicode_fonts() -> bool:
    return (FONTS_DIR / "NotoSans-Regular.ttf").exists()


def _safe_text(val: Any, unicode_ready: bool = False) -> str:
    if unicode_ready:
        return "" if val is None else str(val)
    return _ascii(val)


def _ascii(val: Any) -> str:
    """Keep built-in Helvetica clean ASCII so PDF rendering never fails on Unicode symbols."""
    text = "" if val is None else str(val)
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2192": "->",
        "\u00b7": "|",
        "\u2022": "*",
        "\u2605": "*",
        "\u20b9": "INR ",
        "\u09f3": "BDT ",
        "\u20ac": "EUR ",
        "\u00a3": "GBP ",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    return text.encode("latin-1", "replace").decode("latin-1")


def _section_heading(pdf: "_StoryZenicPDF", title: str) -> None:
    pdf.set_base_font("B", 10)
    pdf.set_text_color(30, 35, 45)
    pdf.set_fill_color(242, 244, 248)
    pdf.cell(0, 7, f"  {pdf.t(title)}", fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)


class _StoryZenicPDF(FPDF):
    def __init__(self, doc_label: str):
        super().__init__()
        self.doc_label = doc_label
        self.unicode_ready = _has_unicode_fonts()
        self.base_font = "Helvetica"
        if self.unicode_ready:
            noto_sans = str(FONTS_DIR / "NotoSans-Regular.ttf")
            self.add_font("NotoSans", "", noto_sans)
            self.add_font("NotoSans", "B", noto_sans)
            self.base_font = "NotoSans"
            noto_bn = FONTS_DIR / "NotoSansBengali-Regular.ttf"
            if noto_bn.exists():
                self.add_font("NotoSansBengali", "", str(noto_bn))
                self.add_font("NotoSansBengali", "B", str(noto_bn))
                self.set_fallback_fonts(["NotoSansBengali"])
        self.set_auto_page_break(auto=True, margin=18)

    def set_base_font(self, style: str = "", size: float = 9.0) -> None:
        self.set_font(self.base_font, style, size)

    def t(self, val: Any) -> str:
        return _safe_text(val, self.unicode_ready)

    def header(self) -> None:
        self.set_fill_color(9, 11, 15)
        self.rect(0, 0, 210, 28, style="F")
        self.set_fill_color(255, 243, 62)
        self.rect(0, 28, 210, 1.5, style="F")

        self.set_xy(14, 8)
        self.set_base_font("B", 14)
        self.set_text_color(255, 243, 62)
        self.cell(100, 7, "STORYZENIC DIGITAL")

        self.set_xy(14, 15)
        self.set_base_font("", 8)
        self.set_text_color(180, 188, 200)
        self.cell(100, 5, "Creative Agency & Post-Production Studio | Dhaka / Global")

        self.set_xy(120, 10)
        self.set_base_font("B", 11)
        self.set_text_color(245, 246, 248)
        self.cell(76, 7, self.t(self.doc_label), align="R")
        self.ln(24)

    def footer(self) -> None:
        self.set_y(-13)
        self.set_base_font("", 8)
        self.set_text_color(110, 118, 130)
        self.cell(0, 8, self.t(f"StoryZenic Digital ERP | Generated Document | Page {self.page_no()}"), align="C")


def build_invoice_pdf(invoice: dict[str, Any], client_rec: dict[str, Any], lines: list[dict[str, Any]], payments: list[dict[str, Any]], credit_notes: list[dict[str, Any]] | None = None) -> bytes:
    pdf = _StoryZenicPDF(f"INVOICE {invoice.get('invoice_number', '')}")
    pdf.add_page()

    pdf.set_text_color(20, 24, 32)
    pdf.set_base_font("B", 13)
    pdf.cell(0, 7, pdf.t(f"Invoice #{invoice['invoice_number']}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(95, 5, _clip(pdf, f"Bill To: {client_rec.get('company_name', '')}", 48))
    pdf.cell(0, 5, pdf.t(f"Status: {str(invoice.get('status', '')).upper()}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, _clip(pdf, f"Email: {client_rec.get('primary_email', '')}", 48))
    pdf.cell(0, 5, pdf.t(f"Issue: {invoice.get('issue_date')} | Due: {invoice.get('due_date')}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Currency: {invoice.get('currency')} (FX: {invoice.get('fx_rate_to_bdt')})"))
    pdf.cell(0, 5, pdf.t(f"Milestone: {invoice.get('milestone_type')}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.ln(5)

    _section_heading(pdf, "Line Items")
    pdf.set_base_font("B", 9)
    pdf.cell(105, 7, "Description", border="B")
    pdf.cell(20, 7, "Qty", border="B", align="R")
    pdf.cell(30, 7, "Unit Price", border="B", align="R")
    pdf.cell(35, 7, "Line Total", border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.set_base_font("", 9)
    for ln in (lines or [])[:MAX_PDF_ROWS] or [{"description": f"{invoice.get('milestone_type', 'Studio').title()} Billing", "qty": 1, "unit_price": invoice.get("total_amount"), "line_total": invoice.get("total_amount")}]:
        pdf.cell(105, 6.5, pdf.t(ln.get("description", ""))[:58], border="B")
        pdf.cell(20, 6.5, pdf.t(ln.get("qty", 1)), border="B", align="R")
        pdf.cell(30, 6.5, pdf.t(ln.get("unit_price", 0)), border="B", align="R")
        pdf.cell(35, 6.5, pdf.t(ln.get("line_total", 0)), border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    ccy = invoice.get("currency")
    pdf.set_base_font("", 9.5)
    pdf.cell(155, 6, pdf.t(f"Subtotal ({ccy}):"), align="R")
    pdf.cell(35, 6, pdf.t(f"{invoice.get('subtotal')}"), align="R", new_x="LMARGIN", new_y="NEXT")
    vat_mode = invoice.get("vat_mode") or "export_zero_rated"
    if vat_mode == "local_vat":
        vat_fx = d2(d2(invoice.get("total_amount")) - d2(invoice.get("subtotal")))
        pdf.cell(155, 6, pdf.t(f"VAT {invoice.get('vat_percent')}% ({ccy}):"), align="R")
        pdf.cell(35, 6, pdf.t(f"{vat_fx}"), align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.cell(155, 6, "VAT (BDT):", align="R")
        pdf.cell(35, 6, pdf.t(f"{invoice.get('vat_bdt')} BDT"), align="R", new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.cell(155, 6, "VAT:", align="R")
        pdf.cell(35, 6, "0% export zero-rated", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("B", 11)
    pdf.cell(155, 7, pdf.t(f"Total ({ccy}):"), align="R")
    pdf.cell(35, 7, pdf.t(f"{invoice.get('total_amount')}"), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(155, 6, "Booked BDT Equivalent:", align="R")
    pdf.cell(35, 6, pdf.t(f"{invoice.get('total_bdt_invoice_date')} BDT"), align="R", new_x="LMARGIN", new_y="NEXT")
    credited = sum((d2(c.get("amount_fx")) for c in (credit_notes or []) if c.get("refund_channel") == "ar_credit"), Decimal("0.00"))
    paid = sum((d2(p.get("amount_received_fx")) for p in (payments or [])), Decimal("0.00"))
    if credit_notes:
        pdf.ln(3)
        _section_heading(pdf, "Credit Notes")
        pdf.set_base_font("", 9)
        for cn in credit_notes[:MAX_PDF_ROWS]:
            pdf.cell(0, 6, pdf.t(f"{cn.get('credit_note_number')} | {ccy} {cn.get('amount_fx')} (VAT {cn.get('vat_fx') or 0}) | {cn.get('refund_channel')} | {cn.get('reason', '')}")[:120], new_x="LMARGIN", new_y="NEXT")
        pdf.set_base_font("", 9.5)
    balance = max(Decimal("0.00"), d2(d2(invoice.get("total_amount")) - paid - credited))
    if str(invoice.get("status")) != "voided":
        pdf.set_base_font("B", 10)
        pdf.cell(155, 7, pdf.t(f"Balance Due ({ccy}):"), align="R")
        pdf.cell(35, 7, pdf.t(f"{balance}"), align="R", new_x="LMARGIN", new_y="NEXT")

    if payments:
        pdf.ln(5)
        _section_heading(pdf, "Recorded Settlements")
        pdf.set_base_font("", 9)
        for p in payments[:MAX_PDF_ROWS]:
            pdf.cell(0, 6, pdf.t(f"{p['payment_date']} | {p['channel']} | {p['currency_received']} {p['amount_received_fx']} -> {p['actual_bdt_received']} BDT (Ref: {p.get('reference_code') or '-'})"), new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def build_proposal_pdf(proposal: dict[str, Any], lead: dict[str, Any], items: list[dict[str, Any]]) -> bytes:
    pdf = _StoryZenicPDF(f"PROPOSAL #{proposal.get('id', '')}")
    pdf.add_page()

    pdf.set_text_color(20, 24, 32)
    pdf.set_base_font("B", 13)
    pdf.cell(0, 7, _clip(pdf, proposal.get("title", "Production Proposal"), 90), new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(95, 5, _clip(pdf, f"Prepared For: {lead.get('brand_name') or lead.get('lead_name', '')}", 48))
    pdf.cell(0, 5, pdf.t(f"Status: {str(proposal.get('status', '')).upper()}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, _clip(pdf, f"Contact: {lead.get('lead_name', '')} ({lead.get('contact_email', '')})", 52))
    pdf.cell(0, 5, pdf.t(f"Billing Type: {proposal.get('billing_type')} | SLA: {proposal.get('sla_turnaround_hours')}h"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Deliverables / Mo: {proposal.get('monthly_deliverables')} | Revisions: {proposal.get('included_revisions')}"))
    pdf.cell(0, 5, pdf.t(f"Deposit: {proposal.get('deposit_percent')}%"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.ln(5)

    _section_heading(pdf, "Scope & Commercial Breakdown")
    pdf.set_base_font("B", 9)
    pdf.cell(110, 7, "Deliverable / Package", border="B")
    pdf.cell(20, 7, "Qty", border="B", align="R")
    pdf.cell(30, 7, "Unit", border="B", align="R")
    pdf.cell(30, 7, "Amount", border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.set_base_font("", 9)
    for it in (items or [])[:MAX_PDF_ROWS]:
        if not isinstance(it, dict):
            continue
        try:
            qty_d = Decimal(str(it.get("qty", 1)))
            unit_d = Decimal(str(it.get("unit_price", 0)))
            if not (qty_d.is_finite() and unit_d.is_finite()):
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError):
            qty_d, unit_d = Decimal("0"), Decimal("0")
        qty, unit = qty_d, unit_d
        amt = (qty_d * unit_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        pdf.cell(110, 6.5, pdf.t(it.get("description", ""))[:60], border="B")
        pdf.cell(20, 6.5, pdf.t(qty), border="B", align="R")
        pdf.cell(30, 6.5, pdf.t(unit), border="B", align="R")
        pdf.cell(30, 6.5, pdf.t(amt), border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    pdf.set_base_font("", 9.5)
    pdf.cell(160, 6, pdf.t(f"Subtotal ({proposal.get('currency')}):"), align="R")
    pdf.cell(30, 6, pdf.t(proposal.get("subtotal")), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(160, 6, "Discount:", align="R")
    pdf.cell(30, 6, pdf.t(proposal.get("discount")), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("B", 11)
    pdf.cell(160, 7, pdf.t(f"Total ({proposal.get('currency')}):"), align="R")
    pdf.cell(30, 7, pdf.t(proposal.get("total_amount")), align="R", new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def _has_hind_siliguri() -> bool:
    return (FONTS_DIR / "hind-siliguri" / "HindSiliguri-Regular.ttf").exists()


def _payslip_calc_str(ln: dict[str, Any], bn: bool = False) -> str:
    unit = str(ln.get("unit") or "month")
    try:
        qty = Decimal(str(ln.get("quantity") if ln.get("quantity") is not None else 1))
        rate = Decimal(str(ln.get("rate_bdt") if ln.get("rate_bdt") is not None else 0))
        mult = Decimal(str(ln.get("multiplier") if ln.get("multiplier") is not None else 1))
    except (InvalidOperation, ValueError):
        return "-"
    if unit == "month" and qty == Decimal("1") and mult == Decimal("1"):
        return "-"
    if unit == "hour":
        s = f"{qty.normalize():f}h x {rate:.2f} x {mult:.2f}"
    elif unit == "day":
        s = f"{qty.normalize():f}d x {rate:.2f} x {mult:.2f}"
    elif unit == "item":
        s = f"{qty.normalize():f} x {rate:.2f}"
    else:
        s = f"{qty.normalize():f} {unit} x {rate:.2f}"
    return to_bn_digits(s) if bn else s


class _PayslipPDF(FPDF):
    def __init__(self, month_key: str, lang: str, lines_sha256: str = ""):
        super().__init__(format="A4")
        self.month_key = month_key
        self.lang = lang
        self.hash_short = (lines_sha256 or "")[:12] or "000000000000"
        self.unicode_ready = _has_unicode_fonts()
        self.has_hind = _has_hind_siliguri()
        self.latin_font = "Helvetica"
        self.bn_font = "Helvetica"
        if self.unicode_ready:
            noto_sans = str(FONTS_DIR / "NotoSans-Regular.ttf")
            self.add_font("NotoSans", "", noto_sans)
            self.add_font("NotoSans", "B", noto_sans)
            self.latin_font = "NotoSans"
        if self.has_hind:
            reg = str(FONTS_DIR / "hind-siliguri" / "HindSiliguri-Regular.ttf")
            sb = FONTS_DIR / "hind-siliguri" / "HindSiliguri-SemiBold.ttf"
            self.add_font("HindSiliguri", "", reg)
            self.add_font("HindSiliguri", "B", str(sb if sb.exists() else reg))
            self.bn_font = "HindSiliguri"
            if self.unicode_ready:
                self.set_fallback_fonts(["HindSiliguri"])
        else:
            noto_bn = FONTS_DIR / "NotoSansBengali-Regular.ttf"
            if noto_bn.exists():
                self.add_font("NotoSansBengali", "", str(noto_bn))
                self.add_font("NotoSansBengali", "B", str(noto_bn))
                self.bn_font = "NotoSansBengali"
                if self.unicode_ready:
                    self.set_fallback_fonts(["NotoSansBengali"])
        self.set_margins(12, 10, 12)
        self.set_auto_page_break(auto=True, margin=13)

    def use_latin(self, style: str = "", size: float = 9.0) -> None:
        self.set_text_shaping(use_shaping_engine=False)
        self.set_font(self.latin_font, style, size)

    def use_bn(self, style: str = "", size: float = 9.0) -> None:
        if self.bn_font != "Helvetica":
            self.set_text_shaping(use_shaping_engine=True, script="beng", language="ben")
        else:
            self.set_text_shaping(use_shaping_engine=False)
        self.set_font(self.bn_font, style, size)

    def header(self) -> None:
        self.set_fill_color(9, 11, 14)
        self.rect(0, 0, 210, 24, style="F")
        self.set_fill_color(255, 243, 62)
        self.rect(0, 24, 210, 1.3, style="F")

        self.set_xy(12, 6)
        self.set_text_color(255, 243, 62)
        if self.lang == "bn":
            self.use_bn("B", 13)
            self.cell(105, 7, t("pay.pdf_company", "bn"))
        else:
            self.use_latin("B", 13)
            self.cell(105, 7, "STORYZENIC DIGITAL")

        self.set_xy(12, 13.5)
        self.set_text_color(184, 192, 204)
        if self.lang == "bilingual":
            self.use_bn("", 9)
            self.cell(105, 5, t("pay.pdf_company", "bn"))
        else:
            self.use_latin("", 8)
            self.cell(105, 5, "Dhaka, Bangladesh | Payroll Statement")

        self.set_xy(118, 7)
        self.set_text_color(245, 246, 248)
        if self.lang == "bn":
            self.use_bn("B", 11)
            self.cell(80, 6, f"{t('pay.pdf_title', 'bn')} · {to_bn_digits(self.month_key)}", align="R")
        elif self.lang == "bilingual":
            self.use_latin("B", 10.5)
            self.cell(80, 5.5, f"PAYSLIP {self.month_key}", align="R")
            self.set_xy(118, 13)
            self.use_bn("", 8.5)
            self.cell(80, 5, t("pay.pdf_title", "bn"), align="R")
        else:
            self.use_latin("B", 11)
            self.cell(80, 6, f"PAYSLIP {self.month_key}", align="R")
        self.ln(18)

    def footer(self) -> None:
        self.set_y(-11)
        self.set_text_color(105, 114, 128)
        if self.lang == "bn":
            self.use_bn("", 8)
            txt = f"{t('pay.pdf_hash', 'bn')}: {to_bn_digits(self.hash_short)} | {t('pay.pdf_company', 'bn')}"
        elif self.lang == "bilingual":
            self.use_latin("", 7.5)
            txt = f"Hash: {self.hash_short} | StoryZenic Digital ERP | Page {self.page_no()}"
        else:
            self.use_latin("", 8)
            txt = f"Verification Hash: {self.hash_short} | StoryZenic Digital ERP | Page {self.page_no()}"
        self.cell(0, 6, txt, align="C")


def build_payslip_pdf(
    payslip: dict[str, Any],
    employee: dict[str, Any],
    run: dict[str, Any],
    lang: str | None = None,
    run_lines: list[dict[str, Any]] | None = None,
) -> bytes:
    # Payslips are strictly English-only (owner decision overriding D3 Bangla payslips)
    resolved_lang = "en"
    bn_mode = resolved_lang == "bn"
    month_key = str(payslip.get("month_key") or run.get("month_key") or "")
    snap = payslip.get("snapshot_json") or {}
    lines_sha = str(payslip.get("lines_sha256") or snap.get("lines_sha256") or run.get("inputs_sha256") or "")

    pdf = _PayslipPDF(month_key, resolved_lang, lines_sha)
    pdf.add_page()
    pdf.set_y(28)

    # Employee metadata grid
    desig = employee.get("designation_title") or employee.get("designation") or employee.get("employment_type") or "Staff"
    payout_label = employee.get("payout_display") or employee.get("bank_name") or employee.get("wallet_provider") or "On File"
    if employee.get("account_last4"):
        payout_label = f"{payout_label} ****{employee['account_last4']}"

    def meta_row(key: str, val_en: str, val_bn: str | None = None) -> None:
        pdf.set_text_color(70, 78, 92)
        if resolved_lang == "bn":
            pdf.use_bn("B", 9)
            pdf.cell(42, 5.5, t(key, "bn") + ":")
            pdf.set_text_color(20, 24, 32)
            pdf.use_bn("", 9)
            pdf.cell(0, 5.5, val_bn if val_bn is not None else to_bn_digits(val_en), new_x="LMARGIN", new_y="NEXT")
        elif resolved_lang == "bilingual":
            pdf.use_latin("B", 8.5)
            pdf.cell(34, 5.5, t(key, "en") + ":")
            pdf.use_bn("", 8.5)
            pdf.cell(38, 5.5, t(key, "bn"))
            pdf.set_text_color(20, 24, 32)
            pdf.use_latin("", 8.5)
            pdf.cell(0, 5.5, val_en, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.use_latin("B", 9)
            pdf.cell(42, 5.5, t(key, "en") + ":")
            pdf.set_text_color(20, 24, 32)
            pdf.use_latin("", 9)
            pdf.cell(0, 5.5, val_en, new_x="LMARGIN", new_y="NEXT")

    emp_str = f"{employee.get('full_name', '')} ({employee.get('employee_code', '')})"
    meta_row("pay.pdf_employee", emp_str, to_bn_digits(emp_str))
    meta_row("pay.pdf_designation", f"{desig} · {employee.get('department', '')}", to_bn_digits(f"{desig} · {employee.get('department', '')}"))
    meta_row("pay.pdf_month", f"{month_key} ({str(run.get('status', '')).upper()})", to_bn_digits(month_key))
    meta_row("pay.pdf_payout", str(payout_label), to_bn_digits(str(payout_label)))
    pdf.ln(3)

    if payslip.get("payout_held"):
        pdf.set_fill_color(254, 243, 199)
        pdf.set_draw_color(180, 83, 9)
        pdf.set_text_color(146, 64, 14)
        if resolved_lang == "bn":
            pdf.use_bn("B", 8.5)
            pdf.multi_cell(186, 5.5, t("pay.pdf_held_banner", "bn"), border=1, fill=True, new_x="LMARGIN", new_y="NEXT")
        elif resolved_lang == "bilingual":
            pdf.use_latin("B", 8)
            pdf.multi_cell(186, 5, t("pay.pdf_held_banner", "en"), border="LTR", fill=True, new_x="LMARGIN", new_y="NEXT")
            pdf.use_bn("", 8)
            pdf.multi_cell(186, 5, t("pay.pdf_held_banner", "bn"), border="LBR", fill=True, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.use_latin("B", 8.5)
            pdf.multi_cell(186, 5.5, t("pay.pdf_held_banner", "en"), border=1, fill=True, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)

    lines = run_lines or snap.get("lines") or [{"kind": it.get("type", "earning"), "description_en": it.get("desc", ""), "amount_bdt": it.get("amount_bdt", "0.00")} for it in (snap.get("items") or [])]

    # Table Header
    pdf.set_fill_color(242, 244, 248)
    pdf.set_draw_color(210, 215, 224)
    pdf.set_text_color(20, 24, 32)
    if resolved_lang == "bn":
        pdf.use_bn("B", 8.5)
        pdf.cell(90, 6.5, t("pay.pdf_col_desc", "bn"), border="TB", fill=True)
        pdf.cell(22, 6.5, t("pay.pdf_col_kind", "bn"), border="TB", fill=True)
        pdf.cell(44, 6.5, t("pay.pdf_col_calc", "bn"), border="TB", fill=True)
        pdf.cell(30, 6.5, t("pay.pdf_col_amt", "bn"), border="TB", fill=True, align="R", new_x="LMARGIN", new_y="NEXT")
    elif resolved_lang == "bilingual":
        pdf.use_latin("B", 8)
        pdf.cell(90, 6.5, f"{t('pay.pdf_col_desc', 'en')}", border="TB", fill=True)
        pdf.cell(22, 6.5, t("pay.pdf_col_kind", "en"), border="TB", fill=True)
        pdf.cell(44, 6.5, t("pay.pdf_col_calc", "en"), border="TB", fill=True)
        pdf.cell(30, 6.5, t("pay.pdf_col_amt", "en"), border="TB", fill=True, align="R", new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.use_latin("B", 8.5)
        pdf.cell(90, 6.5, t("pay.pdf_col_desc", "en"), border="TB", fill=True)
        pdf.cell(22, 6.5, t("pay.pdf_col_kind", "en"), border="TB", fill=True)
        pdf.cell(44, 6.5, t("pay.pdf_col_calc", "en"), border="TB", fill=True)
        pdf.cell(30, 6.5, t("pay.pdf_col_amt", "en"), border="TB", fill=True, align="R", new_x="LMARGIN", new_y="NEXT")

    for ln in lines[:MAX_PDF_ROWS]:
        kind = str(ln.get("kind") or "earning").lower()
        desc_en = str(ln.get("description_en") or ln.get("description") or ln.get("component") or "")
        desc_bn = str(ln.get("description_bn") or "")
        if not desc_bn and ln.get("component"):
            desc_bn = t(f"pay.{ln['component']}", "bn")
        calc_s = _payslip_calc_str(ln, bn=bn_mode)
        amt_s = format_lakh_bdt(ln.get("amount_bdt", "0.00"), bn=bn_mode)
        if kind in ("deduction", "tax"):
            amt_s = f"-{amt_s}"
        kind_lbl = t(f"pay.kind_{kind}" if kind in ("earning", "deduction", "tax") else "pay.kind_earning", "bn" if bn_mode else "en")

        pdf.set_text_color(20, 24, 32)
        if resolved_lang == "bilingual" and desc_bn:
            y0 = pdf.get_y()
            pdf.use_latin("", 8)
            pdf.cell(90, 4.4, desc_en[:56])
            pdf.cell(22, 8.8, kind_lbl.upper(), border="B")
            pdf.cell(44, 8.8, calc_s[:26], border="B")
            pdf.cell(30, 8.8, amt_s, border="B", align="R", new_x="LMARGIN", new_y="NEXT")
            pdf.set_xy(12, y0 + 4.4)
            pdf.use_bn("", 8)
            pdf.set_text_color(80, 90, 106)
            pdf.cell(90, 4.4, desc_bn[:64], border="B")
            pdf.set_xy(12, y0 + 8.8)
        elif resolved_lang == "bn":
            pdf.use_bn("", 8.5)
            pdf.cell(90, 6.2, (desc_bn or desc_en)[:64], border="B")
            pdf.cell(22, 6.2, kind_lbl, border="B")
            pdf.cell(44, 6.2, calc_s[:28], border="B")
            pdf.cell(30, 6.2, amt_s, border="B", align="R", new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.use_latin("", 8.5)
            pdf.cell(90, 6.2, desc_en[:58], border="B")
            pdf.cell(22, 6.2, kind_lbl.upper(), border="B")
            pdf.cell(44, 6.2, calc_s[:28], border="B")
            pdf.cell(30, 6.2, amt_s, border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(3)
    gross_s = format_lakh_bdt(payslip.get("gross_bdt"), bn=bn_mode)
    ded_s = format_lakh_bdt(payslip.get("deductions_bdt"), bn=bn_mode)
    net_s = format_lakh_bdt(payslip.get("net_bdt"), bn=bn_mode)

    def total_row(key: str, val_s: str, bold: bool = False) -> None:
        st = "B" if bold else ""
        sz = 10.5 if bold else 9.0
        pdf.set_text_color(20, 24, 32)
        if resolved_lang == "bn":
            pdf.use_bn(st, sz)
            pdf.cell(150, 6.5, t(key, "bn") + ":", align="R")
            pdf.cell(36, 6.5, f"{val_s} ৳", align="R", new_x="LMARGIN", new_y="NEXT")
        elif resolved_lang == "bilingual":
            pdf.use_latin(st, sz - 0.5)
            pdf.cell(96, 6.2, t(key, "en"), align="R")
            pdf.use_bn(st, sz - 0.5)
            pdf.cell(54, 6.2, f" / {t(key, 'bn')}:", align="L")
            pdf.use_latin(st, sz)
            pdf.cell(36, 6.2, f"BDT {val_s}", align="R", new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.use_latin(st, sz)
            pdf.cell(150, 6.5, t(key, "en") + ":", align="R")
            pdf.cell(36, 6.5, f"BDT {val_s}", align="R", new_x="LMARGIN", new_y="NEXT")

    total_row("pay.pdf_gross", gross_s)
    total_row("pay.pdf_ded", ded_s)
    total_row("pay.pdf_net", net_s, bold=True)

    return bytes(pdf.output())
