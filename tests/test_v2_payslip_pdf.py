"""Phase 3 Exit Test: English-only PDF payslip generation, golden PNG/text check, Hind Siliguri shaping & 404 scoping."""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess

from PIL import Image, ImageChops
import psycopg
import pytest
import uharfbuzz as hb

from app.i18n import format_lakh_bdt
from app.pdf_engine import FONTS_DIR, build_payslip_pdf
from tests.conftest import login_as

GOLDEN_PATH = Path(__file__).resolve().parent / "fixtures" / "golden_payslip_en.png"


def _fixture_payslip_payload() -> tuple[dict, dict, dict, list[dict]]:
    ps = {
        "id": 9001,
        "month_key": "2026-11",
        "gross_bdt": "123456.00",
        "deductions_bdt": "3456.00",
        "net_bdt": "120000.00",
        "payout_held": True,
        "lines_sha256": "deadbeef12345678" * 4,
        "document_language": "bn",
        "snapshot_json": {},
    }
    emp = {
        "full_name": "Rafiqul Islam",
        "employee_code": "SZ-004",
        "department": "Production",
        "designation_title": "Senior Video Editor",
        "payout_display": "Dutch-Bangla Bank",
        "account_last4": "4821",
        "preferred_language": "bn",
    }
    run = {"status": "finalized", "month_key": "2026-11"}
    lines = [
        {
            "component": "base_salary",
            "kind": "earning",
            "quantity": 1,
            "unit": "month",
            "rate_bdt": "120000.0000",
            "multiplier": 1,
            "amount_bdt": "120000.00",
            "description_en": "Base Salary (2026-11)",
            "description_bn": "মূল বেতন (২০২৬-১১)",
        },
        {
            "component": "overtime",
            "kind": "earning",
            "quantity": "2.5000",
            "unit": "hour",
            "rate_bdt": "691.2000",
            "multiplier": "2.0000",
            "amount_bdt": "3456.00",
            "description_en": "Approved Overtime (2026-11-12)",
            "description_bn": "অনুমোদিত ওভারটাইম (নিরীক্ষণ ও চূড়ান্ত)",
        },
        {
            "component": "late_penalty",
            "kind": "deduction",
            "quantity": 1,
            "unit": "day",
            "rate_bdt": "3456.0000",
            "multiplier": 1,
            "amount_bdt": "3456.00",
            "description_en": "Late Streak Penalty",
            "description_bn": "টানা দেরির জরিমানা (সংরক্ষণ)",
        },
    ]
    return ps, emp, run, lines


def test_uharfbuzz_bengali_conjuncts_shaping_regression():
    font_path = FONTS_DIR / "hind-siliguri" / "HindSiliguri-Regular.ttf"
    blob = hb.Blob.from_file_path(str(font_path))
    face = hb.Face(blob)
    font = hb.Font(face)

    # Conjuncts ক+্+ষ (ক্ষ) and ন+্+ত (ন্ত) must shape into fewer glyphs than raw Unicode codepoints
    for cluster in ("\u0995\u09cd\u09b7", "\u09a8\u09cd\u09a4"):
        buf = hb.Buffer()
        buf.add_str(cluster)
        buf.guess_segment_properties()
        hb.shape(font, buf)
        assert len(buf.glyph_infos) < len(cluster), f"Shaping failed to form ligature for {cluster!r}"


def test_english_only_payslip_pdf_generation_and_golden_image(tmp_path):
    assert format_lakh_bdt("123456.00", bn=False) == "1,23,456.00"

    ps, emp, run, lines = _fixture_payslip_payload()
    # Even if input metadata has preferred_language='bn' / lang='bn', payslips must be strictly English-only
    pdf_default = build_payslip_pdf(ps, emp, run, run_lines=lines)
    pdf_en = build_payslip_pdf(ps, emp, run, lang="en", run_lines=lines)
    pdf_forced = build_payslip_pdf(ps, emp, run, lang="bn", run_lines=lines)

    assert pdf_default.startswith(b"%PDF") and b"/Count 1" in pdf_default
    assert pdf_en.startswith(b"%PDF") and b"/Count 1" in pdf_en
    assert pdf_forced.startswith(b"%PDF") and b"/Count 1" in pdf_forced

    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        pdf_file = tmp_path / "payslip_en.pdf"
        pdf_file.write_bytes(pdf_default)
        extracted = subprocess.run([pdftotext, str(pdf_file), "-"], check=True, capture_output=True, text=True).stdout
        assert "PAYSLIP 2026-11" in extracted
        assert "Base Salary (2026-11)" in extracted
        assert "1,20,000.00" in extracted
        assert not re.search(r"[\u0980-\u09ff]", extracted), "Payslip PDF must not contain Bengali script"

    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        pytest.skip("pdftoppm not installed for PNG rasterization")

    pdf_file = tmp_path / "payslip_en.pdf"
    out_prefix = tmp_path / "rendered_en"
    pdf_file.write_bytes(pdf_en)
    subprocess.run([pdftoppm, "-png", "-r", "150", "-singlefile", str(pdf_file), str(out_prefix)], check=True)
    rendered_png = out_prefix.with_suffix(".png")
    assert rendered_png.exists()

    assert GOLDEN_PATH.exists(), f"Missing golden reference {GOLDEN_PATH}"
    im_ref = Image.open(GOLDEN_PATH).convert("RGB")
    im_cur = Image.open(rendered_png).convert("RGB")
    assert im_ref.size == im_cur.size
    diff = ImageChops.difference(im_ref, im_cur)
    # Count pixels with channel delta > 8 (antialiased tolerance)
    bad = sum(1 for r, g, b in diff.getdata() if max(r, g, b) > 8)
    pct_diff = bad / (im_ref.size[0] * im_ref.size[1])
    assert pct_diff <= 0.002, f"English PDF visual diff {pct_diff:.4%} exceeded 0.2% threshold"


def test_payslip_pdf_route_scoping_404_and_no_store_headers(app, client, test_db_url, tmp_path):
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        owner_id = conn.execute("SELECT id FROM users WHERE email = 'owner@storyzenic.com'").fetchone()[0]
        ed_uid = conn.execute("SELECT id FROM users WHERE email = 'editor@storyzenic.com'").fetchone()[0]
        ed_emp = conn.execute("SELECT id FROM employees WHERE user_id = %s", (ed_uid,)).fetchone()[0]
        run_id = conn.execute(
            "INSERT INTO payroll_runs (month_key, total_bdt, status, created_by) VALUES ('2033-02', 0.00, 'finalized', %s) ON CONFLICT DO NOTHING RETURNING id",
            (owner_id,),
        ).fetchone()
        run_id = run_id[0] if run_id else conn.execute("SELECT id FROM payroll_runs WHERE month_key = '2033-02'").fetchone()[0]
        ps_row = conn.execute("SELECT id FROM payslips WHERE payroll_run_id = %s AND employee_id = %s", (run_id, ed_emp)).fetchone()
        ps_id = ps_row[0] if ps_row else conn.execute(
            """
            INSERT INTO payslips (payroll_run_id, employee_id, month_key, gross_bdt, deductions_bdt, net_bdt, snapshot_json, lines_sha256, document_language)
            VALUES (%s, %s, '2033-02', 35000.00, 0.00, 35000.00, '{"lines":[]}', repeat('a', 64), 'en')
            RETURNING id
            """,
            (run_id, ed_emp),
        ).fetchone()[0]

    # Editor 2 cannot fetch Editor 1's payslip -> 404 (not 403/200)
    login_as(client, "editor2@storyzenic.com", "Editor!2026")
    r_other = client.get(f"/payroll/payslips/{ps_id}.pdf")
    assert r_other.status_code == 404

    # Editor 1 fetches own payslip in English -> 200 with Cache-Control: no-store
    login_as(client, "editor@storyzenic.com", "Editor!2026")
    r_own = client.get(f"/payroll/payslips/{ps_id}.pdf")
    assert r_own.status_code == 200
    assert r_own.headers.get("Content-Type", "").startswith("application/pdf")
    assert r_own.headers.get("Cache-Control") == "no-store"
    assert r_own.data.startswith(b"%PDF")
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        tmp_pdf = tmp_path / "test_route_payslip.pdf"
        tmp_pdf.write_bytes(r_own.data)
        txt = subprocess.run([pdftotext, str(tmp_pdf), "-"], check=True, capture_output=True, text=True).stdout
        assert "PAYSLIP 2033-02" in txt
        assert not re.search(r"[\u0980-\u09ff]", txt)
