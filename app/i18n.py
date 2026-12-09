"""Bilingual English/Bangla UI and notification string dictionary + BDT formatting."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

EN: dict[str, str] = {
    # Attendance channel replies
    "att.checked_in": "Checked in {time} ({channel})",
    "att.checked_out": "Checked out {time} ({channel})",
    "att.presence_logged": "Presence recorded at {time} ({channel})",
    "att.leave_logged": "Leave notice recorded for {date}",
    "att.wfh_logged": "Work-from-home notice recorded for {date}",
    "att.duplicate_ignored": "Already recorded for {date}",
    "att.unlinked": "Not recorded: link your {channel} account in ERP",
    "att.retracted": "Message deleted; event retracted for {date}",
    "att.outage_notice": "Channel disruption detected; attendance flagged for HR review",
    # Attendance page & states (Bangla preference or general reuse)
    "att.page_title": "Attendance & Channel Log",
    "att.subtitle": "Multi-channel reconciliation, late streaks, overtime and off-day awards",
    "att.check_in_btn": "Check In (Web)",
    "att.check_out_btn": "Check Out (Web)",
    "att.explain_late": "Explain Late",
    "att.submit_explanation": "Submit Explanation",
    "att.withdraw_explanation": "Withdraw",
    "att.overtime": "Overtime",
    "att.off_day_awards": "Off-Day Work Awards",
    "att.late_streak": "Late Streak",
    "att.status.present": "Present",
    "att.status.late": "Late",
    "att.status.absent": "Absent",
    "att.status.on_leave": "On Leave",
    "att.status.holiday": "Holiday",
    "att.status.weekend": "Weekend",
    "att.status.half_day": "Half Day",
    "att.status.missing_out": "Missing Out",
    "att.state.legacy": "Legacy",
    "att.state.verified": "Verified",
    "att.state.uncorroborated": "Uncorroborated",
    "att.state.conflict": "Conflict",
    "att.state.pending_review": "Pending Review",
    "att.state.manual": "Manual",
    # Red flags notifications
    "rf.flagged_title": "Unnotified absence flagged ({date})",
    "rf.flagged_body": "No check-in or leave notice recorded before {cutoff} for {date}. Salary display/disbursement is on hold pending HR review.",
    "rf.held_outage_hr_body": "Attendance absence scan on {date} entered held_outage state for {count} staff member(s); confirm or void in Red Flags.",
    "rf.reminder_title": "Salary hold reminder ({date})",
    "rf.reminder_body": "Your open red flag from {date} is holding salary payout. Contact HR or submit an acknowledgement.",
    "rf.late_checkin_hr_body": "{name} checked in late on {date} after an unnotified absence flag was opened.",
    "rf.unblocked_body": "Your red flag for {date} has been resolved ({treatment}).",
    "rf.salary_hold_banner": "Salary on hold, contact HR",
    # Late & Overtime & Payroll labels
    "pay.base_salary": "Base Salary",
    "pay.absence_deduction": "Unnotified / Unexcused Absence Deduction",
    "pay.unpaid_leave_deduction": "Unpaid Leave Deduction",
    "pay.late_penalty": "Late Streak Penalty ({dates})",
    "pay.late_penalty_reversal": "Late Penalty Reversal ({dates})",
    "pay.overtime": "Approved Overtime ({minutes} min)",
    "pay.off_day_premium": "Off-Day Work Premium ({kind})",
    "pay.off_day_lunch": "Off-Day Lunch Allowance",
    "pay.held_notice": "Salary disbursement is held pending open red flag resolution.",
    "pay.pay_item_addition": "Bonus / Addition",
    "pay.points_incentive": "Performance incentive ({points} pts)",
    "pay.pay_item_deduction": "Deduction",
    "pay.advance_recovery": "Advance / Loan Recovery",
    "pay.tax": "Income Tax / TDS",
    "pay.pdf_title": "PAYSLIP",
    "pay.pdf_company": "STORYZENIC DIGITAL",
    "pay.pdf_employee": "Employee",
    "pay.pdf_department": "Department",
    "pay.pdf_designation": "Designation",
    "pay.pdf_month": "Salary Month",
    "pay.pdf_status": "Run Status",
    "pay.pdf_payout": "Payout Account",
    "pay.pdf_col_desc": "Component",
    "pay.pdf_col_kind": "Type",
    "pay.pdf_col_calc": "Calculation",
    "pay.pdf_col_amt": "Amount (BDT)",
    "pay.kind_earning": "Earning",
    "pay.kind_deduction": "Deduction",
    "pay.kind_tax": "Tax",
    "pay.pdf_gross": "Gross Earnings",
    "pay.pdf_ded": "Deductions & Tax",
    "pay.pdf_net": "Net Payable",
    "pay.pdf_hash": "Verification Hash",
    "pay.pdf_held_banner": "HOLD: Salary disbursement is paused pending HR review of open red flag(s).",
    "pay.hold_escalated": "Payout hold statutory deadline approaching for {name} ({month}) due {deadline}",
}

BN: dict[str, str] = {
    # Attendance channel replies
    "att.checked_in": "চেক-ইন সম্পন্ন {time} ({channel})",
    "att.checked_out": "চেক-আউট সম্পন্ন {time} ({channel})",
    "att.presence_logged": "উপস্থিতি নথিভুক্ত {time} ({channel})",
    "att.leave_logged": "{date} তারিখের ছুটির বার্তা নথিভুক্ত হয়েছে",
    "att.wfh_logged": "{date} তারিখের বাসা থেকে কাজের বার্তা নথিভুক্ত হয়েছে",
    "att.duplicate_ignored": "{date} তারিখে ইতিমধ্যে নথিভুক্ত আছে",
    "att.unlinked": "নথিভুক্ত হয়নি: অনুগ্রহ করে ইআরপিতে আপনার {channel} অ্যাকাউন্ট লিংক করুন",
    "att.retracted": "বার্তা মুছে ফেলা হয়েছে; {date} তারিখের ইভেন্ট বাতিল করা হয়েছে",
    "att.outage_notice": "চ্যানেল বিভ্রাট শনাক্ত হয়েছে; এইচআর পর্যালোচনার জন্য চিহ্নিত",
    # Attendance page & states
    "att.page_title": "উপস্থিতি ও চ্যানেল লগ",
    "att.subtitle": "মাল্টি-চ্যানেল সমন্বয়, দেরির ধারা, ওভারটাইম ও ছুটির দিনের কাজ",
    "att.check_in_btn": "চেক-ইন (ওয়েব)",
    "att.check_out_btn": "চেক-আউট (ওয়েব)",
    "att.explain_late": "দেরির কারণ দিন",
    "att.submit_explanation": "ব্যাখ্যা জমা দিন",
    "att.withdraw_explanation": "প্রত্যাহার করুন",
    "att.overtime": "ওভারটাইম",
    "att.off_day_awards": "ছুটির দিনের কাজের ভাতা",
    "att.late_streak": "টানা দেরির হিসাব",
    "att.status.present": "উপস্থিত",
    "att.status.late": "বিলম্বিত",
    "att.status.absent": "অনুপস্থিত",
    "att.status.on_leave": "ছুটিতে",
    "att.status.holiday": "সরকারি ছুটি",
    "att.status.weekend": "সাপ্তাহিক ছুটি",
    "att.status.half_day": "অর্ধ-দিবস",
    "att.status.missing_out": "চেক-আউট অনুপস্থিত",
    "att.state.legacy": "পুরনো রেকর্ড",
    "att.state.verified": "যাচাইকৃত",
    "att.state.uncorroborated": "অসমর্থিত",
    "att.state.conflict": "তথ্যে অসঙ্গতি",
    "att.state.pending_review": "পর্যালোচনাধীন",
    "att.state.manual": "ম্যানুয়াল অনুমোদিত",
    # Red flags notifications
    "rf.flagged_title": "অজানা অনুপস্থিতি চিহ্নিত ({date})",
    "rf.flagged_body": "{date} তারিখে {cutoff}-এর আগে কোনো উপস্থিতি বা ছুটির নোটিশ পাওয়া যায়নি। এইচআর পর্যালোচনা পর্যন্ত বেতন স্থগিত থাকবে।",
    "rf.held_outage_hr_body": "{date} তারিখের অনুপস্থিতি স্ক্যানে {count} জন কর্মীর জন্য held_outage অবস্থা তৈরি হয়েছে; রেড ফ্ল্যাগে নিশ্চিত বা বাতিল করুন।",
    "rf.reminder_title": "বেতন স্থগিতের অনুস্মারক ({date})",
    "rf.reminder_body": "{date} তারিখের অমীমাংসিত রেড ফ্ল্যাগের কারণে আপনার বেতন স্থগিত আছে। এইচআর-এর সাথে যোগাযোগ করুন।",
    "rf.late_checkin_hr_body": "অজানা অনুপস্থিতি ফ্ল্যাগ খোলার পর {date} তারিখে {name} বিলম্বে চেক-ইন করেছেন।",
    "rf.unblocked_body": "{date} তারিখের রেড ফ্ল্যাগ সমাধান হয়েছে ({treatment})।",
    "rf.salary_hold_banner": "বেতন স্থগিত আছে, এইচআর-এর সাথে যোগাযোগ করুন",
    # Late & Overtime & Payroll labels
    "pay.base_salary": "মূল বেতন",
    "pay.absence_deduction": "অজানা অনুপস্থিতি কর্তন",
    "pay.unpaid_leave_deduction": "বিনা বেতনে ছুটি কর্তন",
    "pay.late_penalty": "টানা দেরির জরিমানা ({dates})",
    "pay.late_penalty_reversal": "দেরির জরিমানা ফেরত ({dates})",
    "pay.overtime": "অনুমোদিত ওভারটাইম ({minutes} মিনিট)",
    "pay.off_day_premium": "ছুটির দিনের বিশেষ ভাতা ({kind})",
    "pay.off_day_lunch": "ছুটির দিনের দুপুরের খাবার ভাতা",
    "pay.held_notice": "অমীমাংসিত রেড ফ্ল্যাগের কারণে বেতন প্রদান স্থগিত আছে।",
    "pay.pay_item_addition": "বোনাস ও সংযোজন",
    "pay.points_incentive": "পারফরম্যান্স প্রণোদনা ({points} পয়েন্ট)",
    "pay.pay_item_deduction": "অন্যান্য কর্তন",
    "pay.advance_recovery": "অগ্রিম / ঋণ সমন্বয়",
    "pay.tax": "আয়কর / টিডিএস",
    "pay.pdf_title": "বেতন স্লিপ (চূড়ান্ত সংরক্ষণ)",
    "pay.pdf_company": "স্টোরিজেনিক ডিজিটাল",
    "pay.pdf_employee": "কর্মচারী",
    "pay.pdf_department": "বিভাগ",
    "pay.pdf_designation": "পদবি",
    "pay.pdf_month": "বেতনের মাস",
    "pay.pdf_status": "অবস্থা",
    "pay.pdf_payout": "পেমেন্ট অ্যাকাউন্ট",
    "pay.pdf_col_desc": "বিবরণ",
    "pay.pdf_col_kind": "ধরন",
    "pay.pdf_col_calc": "হিসাব",
    "pay.pdf_col_amt": "পরিমাণ (টাকা)",
    "pay.kind_earning": "আয়",
    "pay.kind_deduction": "কর্তন",
    "pay.kind_tax": "কর",
    "pay.pdf_gross": "মোট আয়",
    "pay.pdf_ded": "মোট কর্তন ও কর",
    "pay.pdf_net": "চূড়ান্ত নিট প্রাপ্য",
    "pay.pdf_hash": "সংরক্ষণ যাচাইকরণ হ্যাশ",
    "pay.pdf_held_banner": "স্থগিত: অপেক্ষমাণ রেড ফ্ল্যাগ নিরীক্ষণ সম্পন্ন না হওয়া পর্যন্ত বেতন প্রদান স্থগিত।",
    "pay.hold_escalated": "{name}-এর ({month}) স্থগিত বেতনের আইনি সময়সীমা {deadline} নিকটবর্তী",
}


def to_bn_digits(value: Any) -> str:
    """Convert ASCII 0-9 digits in a value string into Bangla ০-৯ numerals."""
    return str(value).translate(BN_DIGITS)


def format_lakh_bdt(amount: Any, bn: bool = False) -> str:
    """Format an amount in Bangladesh lakh/crore grouping (e.g. 1,23,456.00)."""
    try:
        dec = Decimal(str(amount if amount is not None else "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        dec = Decimal("0.00")
    sign = "-" if dec < 0 else ""
    abs_str = f"{abs(dec):.2f}"
    whole, frac = abs_str.split(".")
    if len(whole) <= 3:
        grouped = whole
    else:
        tail = whole[-3:]
        rest = whole[:-3]
        chunks = []
        while len(rest) > 2:
            chunks.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            chunks.append(rest)
        grouped = ",".join(reversed(chunks)) + "," + tail
    out = f"{sign}{grouped}.{frac}"
    return to_bn_digits(out) if bn else out


def t(key: str, lang: str = "en", **kwargs: Any) -> str:
    """Translate a message key into English ('en') or Bangla ('bn')."""
    table = BN if (lang or "en").lower() == "bn" else EN
    template = table.get(key) or EN.get(key) or key
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError):
        return template
