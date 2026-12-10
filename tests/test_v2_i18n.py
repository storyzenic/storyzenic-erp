"""Phase 2 Exit Test: English/Bangla i18n key parity, numeral formatting, and Bangla preference UI."""
from __future__ import annotations

from app.i18n import BN, EN, format_lakh_bdt, t, to_bn_digits
from tests.conftest import login_as


def test_en_bn_dictionary_key_parity():
    assert set(EN.keys()) == set(BN.keys()), f"Key mismatch: EN-BN={set(EN)-set(BN)}, BN-EN={set(BN)-set(EN)}"
    for k, v in BN.items():
        assert v.strip(), f"Empty BN translation for {k}"


def test_bdt_lakh_formatting_and_bn_digits():
    assert format_lakh_bdt("123456.78") == "1,23,456.78"
    assert format_lakh_bdt("123456.78", bn=True) == "১,২৩,৪৫৬.৭৮"
    assert format_lakh_bdt("-30375", bn=False) == "-30,375.00"
    assert to_bn_digits("09:58") == "০৯:৫৮"
    assert "চেক-ইন" in t("att.checked_in", "bn", time="০৯:৫৮", channel="Slack")


def test_attendance_renders_lang_bn_when_preferred(app, client):
    login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    resp = client.get("/attendance?lang=bn")
    assert resp.status_code == 200
    assert 'lang="bn"' in resp.get_data(as_text=True)
