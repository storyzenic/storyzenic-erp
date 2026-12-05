"""Branded PDF Print Engine (Frappe-pattern server-side PDF generator via fpdf2)."""
from __future__ import annotations

from typing import Any

from pathlib import Path
from fpdf import FPDF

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


def build_invoice_pdf(invoice: dict[str, Any], client_rec: dict[str, Any], lines: list[dict[str, Any]], payments: list[dict[str, Any]]) -> bytes:
    pdf = _StoryZenicPDF(f"INVOICE {invoice.get('invoice_number', '')}")
    pdf.add_page()

    pdf.set_text_color(20, 24, 32)
    pdf.set_base_font("B", 13)
    pdf.cell(0, 7, pdf.t(f"Invoice #{invoice['invoice_number']}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(95, 5, pdf.t(f"Bill To: {client_rec.get('company_name', '')}"))
    pdf.cell(0, 5, pdf.t(f"Status: {str(invoice.get('status', '')).upper()}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Email: {client_rec.get('primary_email', '')}"))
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
    for ln in lines or [{"description": f"{invoice.get('milestone_type', 'Studio').title()} Billing", "qty": 1, "unit_price": invoice.get("total_amount"), "line_total": invoice.get("total_amount")}]:
        pdf.cell(105, 6.5, pdf.t(ln.get("description", ""))[:58], border="B")
        pdf.cell(20, 6.5, pdf.t(ln.get("qty", 1)), border="B", align="R")
        pdf.cell(30, 6.5, pdf.t(ln.get("unit_price", 0)), border="B", align="R")
        pdf.cell(35, 6.5, pdf.t(ln.get("line_total", 0)), border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(4)
    pdf.set_base_font("B", 11)
    pdf.cell(155, 7, pdf.t(f"Total ({invoice.get('currency')}):"), align="R")
    pdf.cell(35, 7, pdf.t(f"{invoice.get('total_amount')}"), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(155, 6, "Booked BDT Equivalent:", align="R")
    pdf.cell(35, 6, pdf.t(f"{invoice.get('total_bdt_invoice_date')} BDT"), align="R", new_x="LMARGIN", new_y="NEXT")

    if payments:
        pdf.ln(5)
        _section_heading(pdf, "Recorded Settlements")
        pdf.set_base_font("", 9)
        for p in payments:
            pdf.cell(0, 6, pdf.t(f"{p['payment_date']} | {p['channel']} | {p['currency_received']} {p['amount_received_fx']} -> {p['actual_bdt_received']} BDT (Ref: {p.get('reference_code') or '-'})"), new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def build_proposal_pdf(proposal: dict[str, Any], lead: dict[str, Any], items: list[dict[str, Any]]) -> bytes:
    pdf = _StoryZenicPDF(f"PROPOSAL #{proposal.get('id', '')}")
    pdf.add_page()

    pdf.set_text_color(20, 24, 32)
    pdf.set_base_font("B", 13)
    pdf.cell(0, 7, pdf.t(proposal.get("title", "Production Proposal")), new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(95, 5, pdf.t(f"Prepared For: {lead.get('brand_name') or lead.get('lead_name', '')}"))
    pdf.cell(0, 5, pdf.t(f"Status: {str(proposal.get('status', '')).upper()}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Contact: {lead.get('lead_name', '')} ({lead.get('contact_email', '')})"))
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
    for it in items:
        qty = it.get("qty", 1)
        unit = it.get("unit_price", 0)
        amt = round(float(qty) * float(unit), 2)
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


def build_payslip_pdf(payslip: dict[str, Any], employee: dict[str, Any], run: dict[str, Any]) -> bytes:
    pdf = _StoryZenicPDF(f"PAYSLIP {payslip.get('month_key', '')}")
    pdf.add_page()

    pdf.set_text_color(20, 24, 32)
    pdf.set_base_font("B", 13)
    pdf.cell(0, 7, pdf.t(f"Payslip - {payslip.get('month_key')}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("", 9.5)
    pdf.cell(95, 5, pdf.t(f"Employee: {employee.get('full_name', '')} ({employee.get('employee_code', '')})"))
    pdf.cell(0, 5, pdf.t(f"Department: {employee.get('department', '')}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Type: {employee.get('employment_type', '')}"))
    pdf.cell(0, 5, pdf.t(f"Run Date: {run.get('run_date', '')} | Status: {str(run.get('status', '')).upper()}"), new_x="LMARGIN", new_y="NEXT", align="R")
    pdf.cell(95, 5, pdf.t(f"Payout Bank/Wallet: {employee.get('bank_name') or employee.get('wallet_provider') or 'On File'}"))
    pdf.ln(6)

    snap = payslip.get("snapshot_json") or {}
    lines = snap.get("lines") or [{"kind": it.get("type", "earning"), "description": it.get("desc", ""), "amount_bdt": it.get("amount_bdt", "0.00")} for it in (snap.get("items") or [])]
    _section_heading(pdf, "Earnings & Deductions")
    pdf.set_base_font("B", 9)
    pdf.cell(35, 7, "Category", border="B")
    pdf.cell(115, 7, "Description", border="B")
    pdf.cell(40, 7, "Amount (BDT)", border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.set_base_font("", 9)
    for ln in lines:
        pdf.cell(35, 6.5, pdf.t(ln.get("kind", "")).upper(), border="B")
        pdf.cell(115, 6.5, pdf.t(ln.get("description", ""))[:62], border="B")
        pdf.cell(40, 6.5, pdf.t(ln.get("amount_bdt", "0.00")), border="B", align="R", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(5)
    pdf.set_base_font("", 9.5)
    pdf.cell(150, 6, "Gross Earnings (BDT):", align="R")
    pdf.cell(40, 6, pdf.t(payslip.get("gross_bdt")), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(150, 6, "Deductions & Tax (BDT):", align="R")
    pdf.cell(40, 6, pdf.t(payslip.get("deductions_bdt")), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_base_font("B", 11)
    pdf.cell(150, 7, "Net Payable (BDT):", align="R")
    pdf.cell(40, 7, pdf.t(f"{payslip.get('net_bdt')} BDT"), align="R", new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())
