"""Zero-Hardcode Dynamic Module Settings & Custom Fields Engine."""
from __future__ import annotations

import logging
import copy
import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all, query_one
from app.utils import utc_now

MODULE_DEFAULTS: dict[str, dict[str, Any]] = {
    "crm": {
        "pipeline_stages": [
            {"key": "new", "label": "New", "color": "#94a3b8"},
            {"key": "discovery", "label": "Discovery", "color": "#38bdf8"},
            {"key": "proposal", "label": "Proposal", "color": "#a78bfa"},
            {"key": "negotiation", "label": "Negotiation", "color": "#f59e0b"},
            {"key": "deposit_paid", "label": "Deposit Paid", "color": "#34d399"},
            {"key": "won", "label": "Won", "color": "#4ade80"},
            {"key": "lost", "label": "Lost", "color": "#f87171"},
        ],
        "lead_sources": ["Website Contact", "Framer Form", "YouTube Inbound", "Referral", "Outbound LinkedIn", "Manual"],
        "followup_sla_days": 2,
        "auto_assign_mode": "round_robin",
        "youtube_daily_quota_units": 2000,
        "first_response_hours": 2,
        "free_mail_domains": [
            "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "ymail.com", "outlook.com", "hotmail.com",
            "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
            "gmx.com", "gmx.net", "mail.com", "yandex.com", "zoho.com",
        ],
    },
    "production": {
        "deliverable_stages": [
            {"key": "footage_received", "label": "Footage Received"},
            {"key": "rough_cut", "label": "Rough Cut"},
            {"key": "sound_color", "label": "Sound & Color"},
            {"key": "internal_qc", "label": "Internal QC"},
            {"key": "client_review", "label": "Client Review"},
            {"key": "revisions", "label": "Revisions"},
            {"key": "final_delivery", "label": "Final Delivery"},
        ],
        "sla_warning_percent": 80,
        "sla_overdue_percent": 100,
        "default_turnaround_hours": {"YouTube Video": 48, "Shorts Pack": 24, "VSL": 72, "Thumbnail": 12},
        "revision_overage_lock": True,
        "sla_pause_on_client_review": True,
        "wip_limits": {},
        "clickup_sync_enabled": True,
        "allowed_link_domains": ["drive.google.com", "docs.google.com", "dropbox.com", "frame.io", "youtube.com", "youtu.be", "vimeo.com"],
        "auto_timer": True,
        "auto_assign": False,
        "stale_hours": {"in_progress": 8, "in_review": 4},
    },
    "clients": {
        "default_payment_terms_days": 7,
        "default_rollover_rule": "none",
        "default_extra_revision_fee": 150,
        "burn_over_servicing_percent": 85,
        "hide_editor_names_default": True,
        "auto_send_client_ids": [],
    },
    "onboarding": {
        "start_on": "deposit",
    },
    "accounting": {
        "invoice_prefix": "INV",
        "quote_prefix": "PROP",
        "default_currency": "USD",
        "fx_rate_source": "manual",
        "tax_vat_percent": 0.0,
        "max_fx_variance_percent": 10.0,
        "fx_override_tolerance_percent": 5.0,
        "fx_rate_max_change_percent": 10.0,
        "fx_rate_max_age_days": 14,
        "gateway_fee_tolerance_percent": 1.0,
        "credit_note_approval_threshold_bdt": 50000,
        "expense_approval_threshold_bdt": 50000,
        "payment_channels": [
            {"name": "Wise", "fee_percent": 1.2},
            {"name": "Payoneer", "fee_percent": 2.0},
            {"name": "Stripe", "fee_percent": 2.9},
            {"name": "Bank", "fee_percent": 0.0},
            {"name": "bKash", "fee_percent": 1.85},
        ],
        "dunning_reminder_days": [3, 7, 14],
    },
    "payroll": {
        "tax_slabs_bdt": [
            {"up_to": 350000, "percent": 0},
            {"up_to": 450000, "percent": 5},
            {"up_to": 750000, "percent": 10},
            {"up_to": None, "percent": 15},
        ],
        "festival_bonus_percent": 50,
        "payout_budget_ceiling_percent": 35.0,
        "payout_ceiling_blocks": False,
        "pay_cycle_cutoff_day": 25,
        "autodraft_day": 1,
        "autodraft_time_local": "06:00",
    },
    "attendance": {
        "weekly_holiday": "Friday",
        "grace_minutes": 15,
        "half_day_hours": 4.5,
        "ot_threshold_hours": 9.0,
        "ot_rounding_minutes": 15,
        "duplicate_punch_merge_minutes": 2,
        "primary_channel": "slack",
    },
    "hr": {
        "office.start": "10:00",
        "office.end": "19:00",
        "office.weekly_holiday": "Friday",
        "office.timezone": "Asia/Dhaka",
        "late.grace_minutes": 15,
        "late.streak_length": 3,
        "late.penalty_days": "1.00",
        "late.penalty_mode": "deduct",
        "late.leave_breaks_streak": False,
        "late.absence_breaks_streak": True,
        "absence.unnotified_cutoff_local": "12:00",
        "absence.pending_leave_counts_as_notice": True,
        "absence.mass_absence_hold_percent": 40,
        "absence.auto_resolve_on_late_checkin": False,
        "overtime.start_after_local": "19:00",
        "overtime.min_minutes": 30,
        "overtime.rounding_minutes": 15,
        "overtime.multiplier": "2.00",
        "overtime.hourly_basis_hours": "8.00",
        "overtime.wage_base": "gross_monthly",
        "overtime.requires_approval": True,
        "overtime.max_minutes_per_day": 240,
        "off_day.pay_multiplier": "2.00",
        "off_day.pay_mode": "additional",
        "off_day.full_day_min_minutes": 360,
        "off_day.half_day_min_minutes": 180,
        "off_day.lunch_mode": "fixed",
        "off_day.lunch_amount_bdt": None,
        "off_day.lunch_reimbursement_cap_bdt": None,
        "off_day.excess_minutes_to_overtime": True,
        "off_day.holiday_treatment": "same_as_friday",
        "salary.daily_rate_divisor_mode": "fixed_30",
        "salary.daily_rate_divisor_custom": None,
        "salary.basic_percent": None,
        "reconcile.mode": "primary_with_door_guard",
        "reconcile.door_guard_minutes": 20,
        "reconcile.skew_tolerance_minutes": 10,
        "reconcile.require_corroboration_on_office_days": False,
    },
    "helpdesk": {
        "priority_slas_hours": {"urgent": 4, "high": 12, "normal": 24, "low": 48},
    },
    "assets": {
        "categories": ["Workstation", "Camera", "Audio", "Lighting", "Storage NAS", "Display", "Software Seat"],
    },
    "automations": {
        "v2_enabled": True,
        "max_chain_depth": 3,
        "max_retries": 3,
        "retry_backoff_minutes": 5,
        # Off by default (ADR-051): an operator turns each chain on after reviewing it.
        "playbooks_enabled": {"chain_a": False, "chain_b": False, "chain_c": False, "chain_d": False},
    },
    "ai": {
        "monthly_budget_usd": 25,
        "default_provider": "claude",
        "enabled": True,
    },
    "outreach": {
        "global_daily_cap": 150,
        "sending_enabled": True,
    },
    "gamification": {
        "auto_confirm_days": 7,
        "enabled": False,
    },
}


_ADMIN_SCOPED_SETTING_MODULES = ("automations",)
_PAYROLL_SCOPED_SETTING_MODULES = ("hr",)
_PEOPLE_SCOPED_SETTING_MODULES = ("gamification",)
_CRM_SCOPED_SETTING_MODULES = ("onboarding",)


def can_read_module_settings(user: dict[str, Any] | None, module_key: str) -> bool:
    """Super Admin / owner, or a holder of the module's own view right (settings/admin.view for automations)."""
    from app.rbac import has_permission, is_superadmin_user

    if not user:
        return False
    if is_superadmin_user(user):
        return True
    if module_key in _ADMIN_SCOPED_SETTING_MODULES:
        return has_permission(user, "admin", "view") or has_permission(user, "settings", "view")
    if module_key in _PAYROLL_SCOPED_SETTING_MODULES:
        return has_permission(user, "payroll", "view")
    if module_key in _PEOPLE_SCOPED_SETTING_MODULES:
        return has_permission(user, "people", "view") or has_permission(user, "settings", "view")
    if module_key in _CRM_SCOPED_SETTING_MODULES:
        return has_permission(user, "crm", "view") or has_permission(user, "clients", "view")
    return has_permission(user, module_key, "view")


def seed_default_module_settings() -> None:
    with db_cursor(commit=True) as cur:
        for mod, kv in MODULE_DEFAULTS.items():
            for skey, val in kv.items():
                cur.execute(
                    """
                    INSERT INTO module_settings (module_key, setting_key, value_json, description)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (module_key, setting_key) DO NOTHING
                    """,
                    (mod, skey, Jsonb({"value": val}), f"Default {mod}.{skey}"),
                )


def get_module_settings(module_key: str) -> dict[str, Any]:
    merged = copy.deepcopy(MODULE_DEFAULTS.get(module_key, {}))
    try:
        rows = query_all("SELECT setting_key, value_json FROM module_settings WHERE module_key = %s", (module_key,))
        for r in rows:
            raw = r["value_json"]
            if isinstance(raw, dict) and "value" in raw and len(raw) == 1:
                merged[r["setting_key"]] = raw["value"]
            else:
                merged[r["setting_key"]] = raw
    except Exception:
        logging.getLogger("storyzenic.settings").warning("module settings lookup failed; using fallbacks", exc_info=True)
    return merged


def get_setting(module_key: str, setting_key: str, fallback: Any = None) -> Any:
    cfg = get_module_settings(module_key)
    if setting_key in cfg:
        return cfg[setting_key]
    return fallback


MAX_SETTING_JSON_BYTES = 20000
_SLUG_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,11}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# (module, key) pairs that move money or tax: changes go through dual-control approvals.
FINANCIAL_MODULE_SETTINGS = {
    ("payroll", "tax_slabs_bdt"),
    ("payroll", "payout_budget_ceiling_percent"),
    ("payroll", "festival_bonus_percent"),
    ("accounting", "tax_vat_percent"),
    ("accounting", "default_currency"),
    ("accounting", "invoice_prefix"),
    ("accounting", "credit_note_approval_threshold_bdt"),
    ("accounting", "expense_approval_threshold_bdt"),
    ("accounting", "fx_override_tolerance_percent"),
    ("accounting", "max_fx_variance_percent"),
    ("accounting", "fx_rate_max_change_percent"),
    ("accounting", "fx_rate_max_age_days"),
    ("accounting", "gateway_fee_tolerance_percent"),
    ("accounting", "payment_channels"),
    ("payroll", "payout_ceiling_blocks"),
    ("payroll", "autodraft_day"),
    ("production", "revision_overage_lock"),
    ("production", "allowed_link_domains"),
    ("attendance", "primary_channel"),
    ("hr", "office.start"),
    ("hr", "office.end"),
    ("hr", "office.weekly_holiday"),
    ("hr", "office.timezone"),
    ("hr", "late.grace_minutes"),
    ("hr", "late.streak_length"),
    ("hr", "late.penalty_days"),
    ("hr", "late.penalty_mode"),
    ("hr", "late.leave_breaks_streak"),
    ("hr", "late.absence_breaks_streak"),
    ("hr", "absence.unnotified_cutoff_local"),
    ("hr", "absence.pending_leave_counts_as_notice"),
    ("hr", "absence.mass_absence_hold_percent"),
    ("hr", "absence.auto_resolve_on_late_checkin"),
    ("hr", "overtime.start_after_local"),
    ("hr", "overtime.min_minutes"),
    ("hr", "overtime.rounding_minutes"),
    ("hr", "overtime.multiplier"),
    ("hr", "overtime.hourly_basis_hours"),
    ("hr", "overtime.wage_base"),
    ("hr", "overtime.requires_approval"),
    ("hr", "overtime.max_minutes_per_day"),
    ("hr", "off_day.pay_multiplier"),
    ("hr", "off_day.pay_mode"),
    ("hr", "off_day.full_day_min_minutes"),
    ("hr", "off_day.half_day_min_minutes"),
    ("hr", "off_day.lunch_mode"),
    ("hr", "off_day.lunch_amount_bdt"),
    ("hr", "off_day.lunch_reimbursement_cap_bdt"),
    ("hr", "off_day.excess_minutes_to_overtime"),
    ("hr", "off_day.holiday_treatment"),
    ("hr", "salary.daily_rate_divisor_mode"),
    ("hr", "salary.daily_rate_divisor_custom"),
    ("hr", "salary.basic_percent"),
    ("hr", "reconcile.mode"),
    ("hr", "reconcile.door_guard_minutes"),
    ("hr", "reconcile.skew_tolerance_minutes"),
    ("hr", "reconcile.require_corroboration_on_office_days"),
    ("ai", "monthly_budget_usd"),
    ("gamification", "auto_confirm_days"),
    ("gamification", "enabled"),
    ("clients", "auto_send_client_ids"),
}

# Settings that may change immediately. Every MODULE_DEFAULTS key must be in exactly one of the two sets
# (enforced by tests): anything that gates an approval, tolerance or ceiling belongs in FINANCIAL_MODULE_SETTINGS.
IMMEDIATE_MODULE_SETTINGS = {
    ("crm", "pipeline_stages"),
    ("crm", "lead_sources"),
    ("crm", "followup_sla_days"),
    ("crm", "auto_assign_mode"),
    ("production", "deliverable_stages"),
    ("production", "sla_warning_percent"),
    ("production", "sla_overdue_percent"),
    ("production", "default_turnaround_hours"),
    ("production", "sla_pause_on_client_review"),
    ("production", "wip_limits"),
    ("production", "clickup_sync_enabled"),
    ("production", "auto_timer"),
    ("production", "auto_assign"),
    ("production", "stale_hours"),
    ("clients", "default_payment_terms_days"),
    ("clients", "default_rollover_rule"),
    ("clients", "default_extra_revision_fee"),
    ("clients", "burn_over_servicing_percent"),
    ("accounting", "quote_prefix"),
    ("accounting", "fx_rate_source"),
    ("accounting", "dunning_reminder_days"),
    ("payroll", "pay_cycle_cutoff_day"),
    ("payroll", "autodraft_time_local"),
    ("attendance", "weekly_holiday"),
    ("attendance", "grace_minutes"),
    ("attendance", "half_day_hours"),
    ("attendance", "ot_threshold_hours"),
    ("attendance", "ot_rounding_minutes"),
    ("attendance", "duplicate_punch_merge_minutes"),
    ("helpdesk", "priority_slas_hours"),
    ("assets", "categories"),
    ("clients", "hide_editor_names_default"),
    ("automations", "v2_enabled"),
    ("automations", "max_chain_depth"),
    ("automations", "max_retries"),
    ("automations", "retry_backoff_minutes"),
    ("crm", "youtube_daily_quota_units"),
    ("ai", "default_provider"),
    ("ai", "enabled"),
    ("outreach", "global_daily_cap"),
    ("outreach", "sending_enabled"),
    ("crm", "first_response_hours"),
    ("crm", "free_mail_domains"),
    ("onboarding", "start_on"),
    ("automations", "playbooks_enabled"),
}


def unclassified_module_settings() -> set[tuple[str, str]]:
    """Registered module settings that are in neither the approval-gated nor the immediate allow-list."""
    known = {(m, k) for m, kv in MODULE_DEFAULTS.items() for k in kv}
    return known - FINANCIAL_MODULE_SETTINGS - IMMEDIATE_MODULE_SETTINGS

# Dual-control parameters themselves: only an Owner may approve a change to them (a second `*.approve` user is not enough).
OWNER_ONLY_MODULE_SETTINGS = frozenset({
    ("accounting", "max_fx_variance_percent"),
    ("accounting", "fx_override_tolerance_percent"),
    ("accounting", "fx_rate_max_change_percent"),
    ("accounting", "fx_rate_max_age_days"),
    ("accounting", "gateway_fee_tolerance_percent"),
    ("accounting", "credit_note_approval_threshold_bdt"),
    ("accounting", "expense_approval_threshold_bdt"),
    ("accounting", "payment_channels"),
    ("payroll", "payout_ceiling_blocks"),
    ("hr", "overtime.multiplier"),
    ("hr", "late.penalty_mode"),
})

# Hard cap for approval thresholds: whatever is stored, code never treats a single-document threshold above this as valid.
APPROVAL_THRESHOLD_HARD_CAP_BDT = 500_000


def _fail(label: str, msg: str) -> None:
    raise ValueError(f"Setting '{label}' {msg}")


def _check_size(label: str, val: Any) -> None:
    try:
        size = len(json.dumps(val, default=str))
    except (TypeError, ValueError):
        _fail(label, "must be valid JSON.")
    if size > MAX_SETTING_JSON_BYTES:
        _fail(label, "is too large.")


def _to_decimal(label: str, val: Any) -> Decimal:
    if isinstance(val, bool):
        _fail(label, "must be numeric.")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        _fail(label, "must be numeric.")
    if not d.is_finite():
        _fail(label, "must be a finite number.")
    return d


def _v_num(lo: float, hi: float, integer: bool = False):
    def check(label: str, val: Any) -> Any:
        d = _to_decimal(label, val)
        if integer and d != d.to_integral_value():
            _fail(label, "must be an integer.")
        if d < Decimal(str(lo)) or d > Decimal(str(hi)):
            _fail(label, f"out of bounds ({lo}..{hi}).")
        return int(d) if (integer or d == d.to_integral_value()) else float(d)

    return check


def _v_bool(label: str, val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().lower() in ("true", "false", "1", "0"):
        return val.strip().lower() in ("true", "1")
    _fail(label, "must be a boolean.")
    return False


def _v_str(max_len: int, regex: re.Pattern | None = None, choices: tuple[str, ...] | None = None, allow_empty: bool = False):
    def check(label: str, val: Any) -> str:
        if not isinstance(val, str):
            _fail(label, "must be a string.")
        out = val.strip()
        if not out and not allow_empty:
            _fail(label, "must not be empty.")
        if len(out) > max_len:
            _fail(label, f"must be at most {max_len} characters.")
        if any(ord(c) < 32 for c in out):
            _fail(label, "contains control characters.")
        if choices is not None and out not in choices:
            _fail(label, f"must be one of: {', '.join(choices)}.")
        if regex is not None and not regex.fullmatch(out):
            _fail(label, "has an invalid format.")
        return out

    return check


def _v_list(max_items: int, item_check):
    def check(label: str, val: Any) -> list:
        if not isinstance(val, list):
            _fail(label, "must be a JSON array.")
        if len(val) > max_items:
            _fail(label, f"may contain at most {max_items} entries.")
        return [item_check(f"{label}[{i}]", v) for i, v in enumerate(val)]

    return check


def _v_stage(with_color: bool):
    def check(label: str, val: Any) -> dict:
        if not isinstance(val, dict):
            _fail(label, "must be an object.")
        allowed = {"key", "label"} | ({"color"} if with_color else set())
        if set(val) - allowed:
            _fail(label, f"has unknown fields: {', '.join(sorted(set(val) - allowed))}.")
        out = {
            "key": _v_str(40, _SLUG_RE)(f"{label}.key", val.get("key")),
            "label": _v_str(60)(f"{label}.label", val.get("label")),
        }
        if with_color and "color" in val:
            out["color"] = _v_str(7, _HEX_COLOR_RE)(f"{label}.color", val.get("color"))
        return out

    return check


def _unique_keys(label: str, items: list[dict]) -> list[dict]:
    keys = [i["key"] for i in items]
    if len(set(keys)) != len(keys):
        _fail(label, "stage keys must be unique.")
    return items


def _v_stage_list(with_color: bool):
    inner = _v_list(30, _v_stage(with_color))

    def check(label: str, val: Any) -> list:
        items = inner(label, val)
        if not items:
            _fail(label, "must contain at least one stage.")
        return _unique_keys(label, items)

    return check


def _v_str_num_map(max_items: int, lo: float, hi: float, allowed_keys: tuple[str, ...] | None = None):
    num = _v_num(lo, hi, integer=True)

    def check(label: str, val: Any) -> dict:
        if not isinstance(val, dict):
            _fail(label, "must be a JSON object.")
        if len(val) > max_items:
            _fail(label, f"may contain at most {max_items} entries.")
        out = {}
        for k, v in val.items():
            if allowed_keys is not None and k not in allowed_keys:
                _fail(label, f"has unknown key '{k}'.")
            out[_v_str(60)(f"{label} key", k)] = num(f"{label}.{k}", v)
        return out

    return check


def _v_payment_channels(label: str, val: Any) -> list:
    def one(lbl: str, item: Any) -> dict:
        if not isinstance(item, dict) or set(item) - {"name", "fee_percent"}:
            _fail(lbl, "must be an object with 'name' and 'fee_percent'.")
        return {
            "name": _v_str(40)(f"{lbl}.name", item.get("name")),
            "fee_percent": _v_num(0, 10)(f"{lbl}.fee_percent", item.get("fee_percent", 0)),
        }

    return _v_list(20, one)(label, val)


def _v_tax_slabs(label: str, val: Any) -> list:
    if not isinstance(val, list):
        _fail(label, "must be a JSON array.")
    if len(val) > 20:
        _fail(label, "may contain at most 20 slabs.")
    cleaned = []
    for idx, item in enumerate(val):
        if not isinstance(item, dict) or "percent" not in item:
            raise ValueError(f"tax_slabs_bdt[{idx}] must be an object with 'up_to' and 'percent'.")
        up_to = item.get("up_to")
        if up_to is not None:
            try:
                up_to_num = float(up_to)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"tax_slabs_bdt[{idx}].up_to must be numeric or null.") from exc
            if not math.isfinite(up_to_num) or up_to_num < 0 or up_to_num > 1e12:
                raise ValueError(f"tax_slabs_bdt[{idx}].up_to must be a finite non-negative number.")
        else:
            up_to_num = None
        try:
            pct = float(item["percent"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"tax_slabs_bdt[{idx}].percent must be numeric.") from exc
        if not math.isfinite(pct) or pct < 0 or pct > 100:
            raise ValueError(f"tax_slabs_bdt[{idx}].percent must be between 0 and 100.")
        cleaned.append({"up_to": up_to_num, "percent": pct})
    return cleaned


def _v_currency(label: str, val: Any) -> str:
    code = _v_str(3, re.compile(r"^[A-Z]{3}$"))(label, str(val).strip().upper() if isinstance(val, str) else val)
    if code != "BDT" and not query_one("SELECT 1 AS ok FROM fx_rates WHERE currency = %s LIMIT 1", (code,)):
        _fail(label, f"currency '{code}' has no FX rate configured.")
    return code


_DOMAIN_LIST = _v_list(100, lambda lbl, v: _v_str(253, _HOST_RE)(lbl, v.strip().lower() if isinstance(v, str) else v))
_PRIORITY_KEYS = ("urgent", "high", "normal", "low")

MODULE_SETTING_SPECS: dict[tuple[str, str], Any] = {
    ("crm", "pipeline_stages"): _v_stage_list(True),
    ("crm", "lead_sources"): _v_list(50, lambda lbl, v: _v_str(80)(lbl, v)),
    ("crm", "followup_sla_days"): _v_num(0, 365, True),
    ("crm", "auto_assign_mode"): _v_str(20, choices=("round_robin", "manual", "least_loaded")),
    ("production", "deliverable_stages"): _v_stage_list(False),
    ("production", "sla_warning_percent"): _v_num(1, 100, True),
    ("production", "sla_overdue_percent"): _v_num(1, 500, True),
    ("production", "default_turnaround_hours"): _v_str_num_map(50, 1, 2160),
    ("production", "revision_overage_lock"): _v_bool,
    ("production", "sla_pause_on_client_review"): _v_bool,
    ("production", "wip_limits"): _v_str_num_map(20, 1, 200),
    ("production", "clickup_sync_enabled"): _v_bool,
    ("production", "allowed_link_domains"): _DOMAIN_LIST,
    ("production", "auto_timer"): _v_bool,
    ("production", "auto_assign"): _v_bool,
    ("production", "stale_hours"): _v_str_num_map(20, 1, 720),
    ("clients", "default_payment_terms_days"): _v_num(0, 365, True),
    ("clients", "default_rollover_rule"): _v_str(40, _SLUG_RE),
    ("clients", "default_extra_revision_fee"): _v_num(0, 10_000_000),
    ("clients", "burn_over_servicing_percent"): _v_num(0, 100, True),
    ("accounting", "invoice_prefix"): _v_str(12, _PREFIX_RE),
    ("accounting", "quote_prefix"): _v_str(12, _PREFIX_RE),
    ("accounting", "default_currency"): _v_currency,
    ("accounting", "fx_rate_source"): _v_str(40, _SLUG_RE),
    ("accounting", "tax_vat_percent"): _v_num(0, 100),
    ("accounting", "payment_channels"): _v_payment_channels,
    ("accounting", "max_fx_variance_percent"): _v_num(0, 20),
    ("accounting", "fx_override_tolerance_percent"): _v_num(0, 20),
    ("accounting", "fx_rate_max_change_percent"): _v_num(0, 20),
    ("accounting", "fx_rate_max_age_days"): _v_num(0, 365, True),
    ("accounting", "gateway_fee_tolerance_percent"): _v_num(0, 5),
    ("accounting", "credit_note_approval_threshold_bdt"): _v_num(0, APPROVAL_THRESHOLD_HARD_CAP_BDT),
    ("accounting", "expense_approval_threshold_bdt"): _v_num(0, APPROVAL_THRESHOLD_HARD_CAP_BDT),
    ("accounting", "dunning_reminder_days"): _v_list(10, lambda lbl, v: _v_num(0, 365, True)(lbl, v)),
    ("payroll", "tax_slabs_bdt"): _v_tax_slabs,
    ("payroll", "festival_bonus_percent"): _v_num(0, 500),
    ("payroll", "payout_budget_ceiling_percent"): _v_num(0, 100),
    ("payroll", "pay_cycle_cutoff_day"): _v_num(1, 31, True),
    ("payroll", "autodraft_day"): _v_num(1, 28, True),
    ("payroll", "autodraft_time_local"): _v_str(5, _HHMM_RE),
    ("attendance", "weekly_holiday"): _v_str(10, choices=_WEEKDAYS),
    ("attendance", "grace_minutes"): _v_num(0, 240, True),
    ("attendance", "half_day_hours"): _v_num(0.5, 24),
    ("attendance", "ot_threshold_hours"): _v_num(0.5, 24),
    ("attendance", "ot_rounding_minutes"): _v_num(0, 60, True),
    ("attendance", "duplicate_punch_merge_minutes"): _v_num(0, 60, True),
    ("attendance", "primary_channel"): _v_str(32, _SLUG_RE),
    ("hr", "office.start"): _v_str(5, _HHMM_RE),
    ("hr", "office.end"): _v_str(5, _HHMM_RE),
    ("hr", "office.weekly_holiday"): _v_str(10, choices=_WEEKDAYS),
    ("hr", "office.timezone"): _v_str(40, choices=("Asia/Dhaka",)),
    ("hr", "late.grace_minutes"): _v_num(0, 240, True),
    ("hr", "late.streak_length"): _v_num(2, 30, True),
    ("hr", "late.penalty_days"): _v_num(0.25, 5.0),
    ("hr", "late.penalty_mode"): _v_str(20, choices=("deduct", "warning_only")),
    ("hr", "late.leave_breaks_streak"): _v_bool,
    ("hr", "late.absence_breaks_streak"): _v_bool,
    ("hr", "absence.unnotified_cutoff_local"): _v_str(5, _HHMM_RE),
    ("hr", "absence.pending_leave_counts_as_notice"): _v_bool,
    ("hr", "absence.mass_absence_hold_percent"): _v_num(5, 100, True),
    ("hr", "absence.auto_resolve_on_late_checkin"): _v_bool,
    ("hr", "overtime.start_after_local"): _v_str(5, _HHMM_RE),
    ("hr", "overtime.min_minutes"): _v_num(0, 480, True),
    ("hr", "overtime.rounding_minutes"): _v_num(1, 60, True),
    ("hr", "overtime.multiplier"): _v_num(1.0, 5.0),
    ("hr", "overtime.hourly_basis_hours"): _v_num(1.0, 24.0),
    ("hr", "overtime.wage_base"): _v_str(20, choices=("gross_monthly", "basic")),
    ("hr", "overtime.requires_approval"): lambda lbl, v: True if _v_bool(lbl, v) else _fail(lbl, "must remain true."),
    ("hr", "overtime.max_minutes_per_day"): _v_num(15, 720, True),
    ("hr", "off_day.pay_multiplier"): _v_num(1.0, 5.0),
    ("hr", "off_day.pay_mode"): _v_str(20, choices=("additional", "total")),
    ("hr", "off_day.full_day_min_minutes"): _v_num(60, 720, True),
    ("hr", "off_day.half_day_min_minutes"): _v_num(30, 720, True),
    ("hr", "off_day.lunch_mode"): _v_str(20, choices=("fixed", "reimbursement", "none")),
    ("hr", "off_day.lunch_amount_bdt"): lambda lbl, v: None if v is None else _v_num(0, 10000)(lbl, v),
    ("hr", "off_day.lunch_reimbursement_cap_bdt"): lambda lbl, v: None if v is None else _v_num(0, 10000)(lbl, v),
    ("hr", "off_day.excess_minutes_to_overtime"): _v_bool,
    ("hr", "off_day.holiday_treatment"): _v_str(20, choices=("same_as_friday",)),
    ("hr", "salary.daily_rate_divisor_mode"): _v_str(20, choices=("fixed_30", "calendar_days", "working_days", "custom")),
    ("hr", "salary.daily_rate_divisor_custom"): lambda lbl, v: None if v is None else _v_num(15, 31, True)(lbl, v),
    ("hr", "salary.basic_percent"): lambda lbl, v: None if v is None else _v_num(10, 100)(lbl, v),
    ("hr", "reconcile.mode"): _v_str(30, choices=("primary_with_door_guard",)),
    ("hr", "reconcile.door_guard_minutes"): _v_num(1, 240, True),
    ("hr", "reconcile.skew_tolerance_minutes"): _v_num(0, 120, True),
    ("hr", "reconcile.require_corroboration_on_office_days"): _v_bool,
    ("helpdesk", "priority_slas_hours"): _v_str_num_map(4, 1, 2160, _PRIORITY_KEYS),
    ("assets", "categories"): _v_list(50, lambda lbl, v: _v_str(60)(lbl, v)),
    ("clients", "hide_editor_names_default"): _v_bool,
    ("clients", "auto_send_client_ids"): _v_list(500, lambda lbl, v: _v_num(1, 10_000_000, True)(lbl, v)),
    ("onboarding", "start_on"): _v_str(20, choices=("signature", "deposit")),
    ("automations", "v2_enabled"): _v_bool,
    ("automations", "max_chain_depth"): _v_num(1, 3, True),
    ("automations", "max_retries"): _v_num(0, 10, True),
    ("automations", "retry_backoff_minutes"): _v_num(0, 1440, True),
    ("automations", "playbooks_enabled"): lambda lbl, v: _v_object_fields(
        {k: _v_bool for k in ("chain_a", "chain_b", "chain_c", "chain_d")}
    )(lbl, v),
    ("crm", "youtube_daily_quota_units"): _v_num(0, 1_000_000, True),
    ("crm", "first_response_hours"): _v_num(0.25, 72),
    ("crm", "free_mail_domains"): _DOMAIN_LIST,
    ("ai", "monthly_budget_usd"): _v_num(0, 10_000),
    ("ai", "default_provider"): _v_str(20, choices=("claude", "gemini", "grok")),
    ("ai", "enabled"): _v_bool,
    ("outreach", "global_daily_cap"): _v_num(1, 5_000, True),
    ("outreach", "sending_enabled"): _v_bool,
    ("gamification", "auto_confirm_days"): _v_num(0, 90, True),
    ("gamification", "enabled"): _v_bool,
}


def _generic_validator(expected: Any):
    if isinstance(expected, bool):
        return _v_bool
    if isinstance(expected, int):
        return _v_num(0, 1_000_000_000, True)
    if isinstance(expected, float):
        return _v_num(0, 1_000_000_000)
    if isinstance(expected, list):
        return lambda label, val: _generic_container(label, val, list)
    if isinstance(expected, dict):
        return lambda label, val: _generic_container(label, val, dict)
    return _v_str(500, allow_empty=True)


def _generic_container(label: str, val: Any, kind: type) -> Any:
    if not isinstance(val, kind):
        _fail(label, "must be a JSON array." if kind is list else "must be a JSON object.")
    if len(val) > 100:
        _fail(label, "has too many entries.")
    _check_size(label, val)
    return val


def _validate_module_setting(module_key: str, setting_key: str, val: Any) -> Any:
    """Validate setting key existence and value against the explicit per-key spec (type, bounds, formats)."""
    defaults = MODULE_DEFAULTS.get(module_key) or {}
    if setting_key not in defaults:
        raise ValueError(f"Unknown setting '{setting_key}' for module '{module_key}'.")
    label = f"{module_key}.{setting_key}"
    validator = MODULE_SETTING_SPECS.get((module_key, setting_key)) or _generic_validator(defaults[setting_key])
    cleaned = validator(label, val)
    _check_size(label, cleaned)
    return cleaned


def validate_module_settings(module_key: str, updates: Any) -> dict[str, Any]:
    if module_key not in MODULE_DEFAULTS:
        raise ValueError(f"Unknown module '{module_key}'.")
    if not isinstance(updates, dict):
        raise ValueError("Settings must be a JSON object.")
    return {skey: _validate_module_setting(module_key, skey, val) for skey, val in updates.items()}


def split_financial_settings(module_key: str, validated: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    immediate = {k: v for k, v in validated.items() if (module_key, k) in IMMEDIATE_MODULE_SETTINGS}
    financial = {k: v for k, v in validated.items() if (module_key, k) not in IMMEDIATE_MODULE_SETTINGS}
    return immediate, financial


def write_module_settings(cur: Any, module_key: str, updates: dict[str, Any], user_id: int | None) -> dict[str, Any]:
    """Validate, upsert and audit module settings inside the caller's transaction."""
    validated = validate_module_settings(module_key, updates)
    if not validated:
        return {}
    cur.execute(
        "SELECT setting_key, value_json FROM module_settings WHERE module_key = %s AND setting_key = ANY(%s) FOR UPDATE",
        (module_key, list(validated)),
    )
    defaults = MODULE_DEFAULTS.get(module_key, {})
    old: dict[str, Any] = {k: defaults.get(k) for k in validated}
    for r in cur.fetchall():
        raw = r["value_json"]
        old[r["setting_key"]] = raw["value"] if isinstance(raw, dict) and "value" in raw and len(raw) == 1 else raw
    now = utc_now()
    for skey, val in validated.items():
        cur.execute(
            """
            INSERT INTO module_settings (module_key, setting_key, value_json, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (module_key, setting_key) DO UPDATE SET
                value_json = EXCLUDED.value_json,
                updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at
            """,
            (module_key, skey, Jsonb({"value": val}), user_id, now),
        )
    log_audit(
        "module_settings_updated",
        "module_settings",
        module_key,
        old_data=old,
        new_data=validated,
        actor_id=user_id,
        cur=cur,
    )
    return validated


def save_module_settings(module_key: str, updates: dict[str, Any], user_id: int | None) -> dict[str, Any]:
    validated = validate_module_settings(module_key, updates)
    with db_cursor(commit=True) as cur:
        write_module_settings(cur, module_key, validated, user_id)
    return get_module_settings(module_key)


def _v_percent_object(label: str, val: Any, field: str = "percent", extra_note: bool = False) -> dict:
    if not isinstance(val, dict):
        _fail(label, "must be a JSON object.")
    allowed = {field} | ({"note"} if extra_note else set())
    if set(val) - allowed or field not in val:
        _fail(label, f"must contain '{field}'" + (" and optionally 'note'." if extra_note else " only."))
    out: dict[str, Any] = {field: _v_num(0, 100)(f"{label}.{field}", val[field])}
    if extra_note and "note" in val:
        out["note"] = _v_str(200, allow_empty=True)(f"{label}.note", val["note"])
    return out


def _v_minutes_object(label: str, val: Any) -> dict:
    if not isinstance(val, dict) or set(val) != {"minutes"}:
        _fail(label, "must be an object with 'minutes' only.")
    return {"minutes": _v_num(0, 60, True)(f"{label}.minutes", val["minutes"])}


def _v_object_fields(fields: dict[str, Any]):
    def check(label: str, val: Any) -> dict:
        if not isinstance(val, dict):
            _fail(label, "must be a JSON object.")
        unknown = set(val) - set(fields)
        if unknown:
            _fail(label, f"has unknown fields: {', '.join(sorted(unknown))}.")
        return {k: fields[k](f"{label}.{k}", v) for k, v in val.items()}

    return check


def _v_timezone(label: str, val: Any) -> str:
    name = _v_str(64)(label, val)
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _fail(label, "must be a valid IANA timezone.")
    return name


# key -> (validator, is_financial)
SYSTEM_SETTING_SPECS: dict[str, tuple[Any, bool]] = {
    "tax_withholding_percent": (lambda lbl, v: _v_percent_object(lbl, v, "percent", True), True),
    "payout_budget_ceiling_percent": (lambda lbl, v: _v_percent_object(lbl, v, "percent"), True),
    "duplicate_punch_merge_minutes": (_v_minutes_object, False),
    "office_schedule": (
        _v_object_fields(
            {
                "timezone": _v_timezone,
                "shift_start": _v_str(5, _HHMM_RE),
                "shift_end": _v_str(5, _HHMM_RE),
                "weekly_holiday": _v_str(10, choices=_WEEKDAYS),
                "grace_minutes": _v_num(0, 240, True),
                "break_minutes": _v_num(0, 240, True),
            }
        ),
        False,
    ),
    "crm_journey_config": (
        _v_object_fields(
            {
                "hot_score_threshold": _v_num(0, 100, True),
                "warm_score_threshold": _v_num(0, 100, True),
                "auto_create_onboarding": _v_bool,
                "default_email_provider": _v_str(40, _SLUG_RE),
            }
        ),
        False,
    ),
    "organization_profile": (
        _v_object_fields(
            {k: _v_str(300, allow_empty=True) for k in (
                "company_name", "legal_address", "primary_domain", "app_domain",
                "timezone", "functional_currency", "reporting_currency", "invoice_footer",
            )}
        ),
        False,
    ),
}


def validate_system_setting(key: str, value: Any) -> Any:
    spec = SYSTEM_SETTING_SPECS.get(key)
    if spec is None:
        raise ValueError(f"Unknown system setting '{key}'.")
    cleaned = spec[0](key, value)
    _check_size(key, cleaned)
    return cleaned


def is_financial_system_setting(key: str) -> bool:
    spec = SYSTEM_SETTING_SPECS.get(key)
    return bool(spec and spec[1])


def apply_system_setting(cur: Any, key: str, value: Any, user_id: int | None) -> Any:
    """Validate, upsert and audit one system setting inside the caller's transaction."""
    cleaned = validate_system_setting(key, value)
    cur.execute("SELECT value_json FROM system_settings WHERE key = %s FOR UPDATE", (key,))
    old = cur.fetchone()
    cur.execute(
        """
        INSERT INTO system_settings (key, value_json, updated_by, updated_at)
        VALUES (%s, %s, %s, (NOW() AT TIME ZONE 'UTC'))
        ON CONFLICT (key) DO UPDATE SET
            value_json = EXCLUDED.value_json,
            updated_by = EXCLUDED.updated_by,
            updated_at = EXCLUDED.updated_at
        """,
        (key, Jsonb(cleaned), user_id),
    )
    log_audit(
        "setting_updated",
        "system_setting",
        key,
        old_data=old["value_json"] if old else None,
        new_data={"value": cleaned},
        actor_id=user_id,
        cur=cur,
    )
    return cleaned


def get_custom_fields(entity_type: str) -> list[dict[str, Any]]:
    try:
        return query_all(
            "SELECT * FROM custom_field_definitions WHERE entity_type = %s AND is_active = TRUE ORDER BY sort_order ASC, id ASC",
            (entity_type,),
        )
    except Exception:
        return []


def validate_custom_field_definition(label: str, field_key: str, options_json: Any) -> list[str]:
    if not label or len(label) > 100 or any(ord(c) < 32 for c in label):
        raise ValueError("Custom field label must be 1-100 printable characters.")
    if not re.fullmatch(r"[a-z0-9_]{1,60}", field_key or ""):
        raise ValueError("Custom field key must be 1-60 characters of a-z, 0-9 or underscore.")
    if options_json in (None, ""):
        return []
    if not isinstance(options_json, list) or len(options_json) > 100:
        raise ValueError("options_json must be an array of at most 100 strings.")
    opts: list[str] = []
    for opt in options_json:
        if not isinstance(opt, str) or not opt.strip() or len(opt) > 100:
            raise ValueError("Each option must be a non-empty string of at most 100 characters.")
        opts.append(opt.strip())
    return opts


def upsert_custom_field(
    entity_type: str,
    field_key: str,
    label: str,
    field_type: str = "text",
    options_json: list[str] | None = None,
    is_required: bool = False,
    ref_entity_kind: str | None = None,
) -> dict[str, Any]:
    opts = validate_custom_field_definition(label, field_key, options_json)
    if field_type == "record_ref":
        if ref_entity_kind not in ("organization", "person", "lead"):
            raise ValueError("record_ref custom field requires ref_entity_kind in ('organization', 'person', 'lead').")
    else:
        ref_entity_kind = None
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT label, field_type, options_json, is_required, is_active, ref_entity_kind FROM custom_field_definitions WHERE entity_type = %s AND field_key = %s FOR UPDATE",
            (entity_type, field_key),
        )
        old = cur.fetchone()
        cur.execute(
            """
            INSERT INTO custom_field_definitions (entity_type, field_key, label, field_type, options_json, is_required, ref_entity_kind)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (entity_type, field_key) DO UPDATE SET
                label = EXCLUDED.label,
                field_type = EXCLUDED.field_type,
                options_json = EXCLUDED.options_json,
                is_required = EXCLUDED.is_required,
                ref_entity_kind = EXCLUDED.ref_entity_kind,
                is_active = TRUE
            RETURNING *
            """,
            (entity_type, field_key, label, field_type, Jsonb(opts), bool(is_required), ref_entity_kind),
        )
        row = cur.fetchone()
        log_audit(
            "custom_field_updated" if old else "custom_field_created",
            "custom_field_definition",
            f"{entity_type}.{field_key}",
            old_data=dict(old) if old else None,
            new_data={"label": label, "field_type": field_type, "options": opts, "is_required": bool(is_required), "ref_entity_kind": ref_entity_kind},
            cur=cur,
        )
        return row


def toggle_custom_field(field_id: int) -> dict[str, Any] | None:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, is_active FROM custom_field_definitions WHERE id = %s FOR UPDATE", (field_id,))
        row = cur.fetchone()
        if not row:
            return None
        nxt = not bool(row["is_active"])
        cur.execute("UPDATE custom_field_definitions SET is_active = %s WHERE id = %s RETURNING *", (nxt, field_id))
        updated = cur.fetchone()
        log_audit(
            "custom_field_toggled",
            "custom_field_definition",
            field_id,
            old_data={"is_active": bool(row["is_active"])},
            new_data={"is_active": nxt},
            cur=cur,
        )
        return updated


def get_custom_values(entity_type: str, entity_id: int) -> dict[str, str]:
    rows = query_all(
        "SELECT field_key, value_text FROM custom_field_values WHERE entity_type = %s AND entity_id = %s",
        (entity_type, entity_id),
    )
    return {r["field_key"]: r["value_text"] for r in rows}


CUSTOM_VALUE_MAX_LEN = 2000
VALID_CUSTOM_FIELD_ENTITIES = (
    "lead", "client", "contract", "project", "deliverable", "asset", "ticket",
    "organization", "person", "internal_task", "employee",
)
_RECORD_REF_QUERIES = {
    "organization": "SELECT id FROM organizations WHERE id = %s AND merged_into_id IS NULL",
    "person": "SELECT id FROM crm_people WHERE id = %s AND merged_into_id IS NULL",
    "lead": "SELECT id FROM leads WHERE id = %s",
}


def validate_custom_values(entity_type: str, values: dict[str, Any], existing: dict[str, str] | None = None) -> dict[str, str]:
    """Validate incoming custom field values against active definitions (type, options, required)."""
    from datetime import date as _date
    from decimal import Decimal, InvalidOperation

    if entity_type not in VALID_CUSTOM_FIELD_ENTITIES:
        raise ValueError(f"Unsupported custom field entity_type: {entity_type}")

    defs = {f["field_key"]: f for f in get_custom_fields(entity_type)}
    cleaned: dict[str, str] = {}
    incoming = values or {}
    prior = existing or {}

    for key, fdef in defs.items():
        if key in incoming:
            raw = incoming.get(key)
            val = "" if raw is None else str(raw).strip()
            if fdef.get("is_required") and not val:
                raise ValueError(f"Custom field '{fdef['label']}' is required.")
        else:
            if fdef.get("is_required") and not (prior.get(key) or "").strip():
                raise ValueError(f"Custom field '{fdef['label']}' is required.")
            continue
        if not val:
            cleaned[key] = ""
            continue
        if len(val) > CUSTOM_VALUE_MAX_LEN:
            raise ValueError(f"Custom field '{fdef['label']}' is limited to {CUSTOM_VALUE_MAX_LEN} characters.")
        ftype = (fdef.get("field_type") or "text").lower()
        if ftype == "number":
            try:
                number = Decimal(val)
            except InvalidOperation:
                raise ValueError(f"Custom field '{fdef['label']}' must be a valid number.") from None
            if not number.is_finite():
                raise ValueError(f"Custom field '{fdef['label']}' must be a finite number.")
        elif ftype == "date":
            try:
                _date.fromisoformat(val)
            except ValueError:
                raise ValueError(f"Custom field '{fdef['label']}' must be YYYY-MM-DD.") from None
        elif ftype == "url":
            if not (val.startswith("https://") or val.startswith("http://")):
                raise ValueError(f"Custom field '{fdef['label']}' must start with http:// or https://.")
        elif ftype == "select":
            opts = fdef.get("options_json") or []
            if opts and val not in opts:
                raise ValueError(f"Custom field '{fdef['label']}' must be one of: {', '.join(opts)}.")
        elif ftype in ("checkbox", "boolean"):
            if val.lower() not in ("true", "false", "1", "0", "yes", "no"):
                raise ValueError(f"Custom field '{fdef['label']}' must be a boolean.")
            val = "true" if val.lower() in ("true", "1", "yes") else "false"
        elif ftype == "user":
            try:
                uid = int(val)
            except (TypeError, ValueError):
                raise ValueError(f"Custom field '{fdef['label']}' must reference a valid active user id.") from None
            if not query_one("SELECT id FROM users WHERE id = %s AND status = 'active'", (uid,)):
                raise ValueError(f"Custom field '{fdef['label']}' references unknown or inactive user #{uid}.")
            val = str(uid)
        elif ftype == "record_ref":
            ref_kind = (fdef.get("ref_entity_kind") or "").strip()
            ref_sql = _RECORD_REF_QUERIES.get(ref_kind)
            if not ref_sql:
                raise ValueError(f"Custom field '{fdef['label']}' has unsupported ref_entity_kind.")
            try:
                rid = int(val)
            except (TypeError, ValueError):
                raise ValueError(f"Custom field '{fdef['label']}' must reference a valid {ref_kind} id.") from None
            if not query_one(ref_sql, (rid,)):
                raise ValueError(f"Custom field '{fdef['label']}' references unknown {ref_kind} #{rid}.")
            val = str(rid)
        cleaned[key] = val

    # Preserve any explicitly passed keys only if defined (ignore unknown junk)
    return cleaned


def save_custom_values(entity_type: str, entity_id: int, values: dict[str, Any]) -> dict[str, str]:
    existing = get_custom_values(entity_type, entity_id)
    cleaned = validate_custom_values(entity_type, values, existing=existing)
    now = utc_now()
    with db_cursor(commit=True) as cur:
        for k, v in cleaned.items():
            cur.execute(
                """
                INSERT INTO custom_field_values (entity_type, entity_id, field_key, value_text, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (entity_type, entity_id, field_key) DO UPDATE SET
                    value_text = EXCLUDED.value_text,
                    updated_at = EXCLUDED.updated_at
                """,
                (entity_type, entity_id, str(k), v, now),
            )
        changed = {k: v[:200] for k, v in cleaned.items() if (existing.get(k) or "") != v}
        if changed:
            log_audit(
                "custom_values_updated",
                "custom_field_values",
                f"{entity_type}:{entity_id}",
                old_data={k: (existing.get(k) or "")[:200] for k in changed},
                new_data=changed,
                cur=cur,
            )
    return get_custom_values(entity_type, entity_id)
