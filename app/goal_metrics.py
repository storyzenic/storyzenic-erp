"""Goals & OKRs Metric Registry, Progress Roll-up Math & Hourly Worker Rollup."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.db import db_cursor


METRIC_REGISTRY: dict[str, dict[str, Any]] = {
    "sales.mrr_usd": {
        "label": "Active Retainer MRR (USD)",
        "unit": "usd",
        "auto": True,
        "params": {},
    },
    "sales.deals_won": {
        "label": "Deals Won in Period",
        "unit": "count",
        "auto": True,
        "params": {},
    },
    "sales.pipeline_value_usd": {
        "label": "Open Pipeline Value (USD)",
        "unit": "usd",
        "auto": True,
        "params": {},
    },
    "sales.outreach_reply_rate": {
        "label": "Outreach Reply Rate (%)",
        "unit": "percent",
        "auto": True,
        "params": {},
    },
    "ops.videos_delivered": {
        "label": "Videos Delivered in Period",
        "unit": "count",
        "auto": True,
        "params": {"deliverable_type": {"type": "str", "max_len": 60, "required": False}},
    },
    "ops.sla_on_time_pct": {
        "label": "SLA On-Time Delivery (%)",
        "unit": "percent",
        "auto": True,
        "params": {},
    },
    "ops.revision_rounds_avg": {
        "label": "Average Revision Rounds",
        "unit": "count",
        "auto": True,
        "params": {},
    },
    "ops.sold_vs_consumed_hours": {
        "label": "Consumed vs Estimated Hours (%)",
        "unit": "percent",
        "auto": True,
        "params": {},
    },
    "social.followers_delta": {
        "label": "Social Followers Delta (Manual Feed)",
        "unit": "count",
        "auto": False,
        "params": {"platform": {"type": "str", "max_len": 30, "required": False}},
    },
    "manual": {
        "label": "Manual Check-in",
        "unit": "count",
        "auto": False,
        "params": {"tolerance": {"type": "number", "min": 0, "required": False}},
    },
}


def validate_metric_params(metric_key: str, params: Any) -> dict[str, Any]:
    """Validate metric_key and parameter schema cleanly before saving a Key Result."""
    if metric_key not in METRIC_REGISTRY:
        raise ValueError(f"Unknown metric_key '{metric_key}'")
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("metric_params must be a JSON object")
    spec = METRIC_REGISTRY[metric_key]["params"]
    allowed_extra = {"tolerance"}
    cleaned: dict[str, Any] = {}
    for k, v in params.items():
        if k not in spec and k not in allowed_extra:
            raise ValueError(f"Unsupported metric_params key '{k}' for {metric_key}")
        if k == "tolerance":
            try:
                tol = float(v)
            except (TypeError, ValueError) as exc:
                raise ValueError("tolerance must be numeric") from exc
            if tol < 0:
                raise ValueError("tolerance must be >= 0")
            cleaned[k] = tol
            continue
        pdef = spec[k]
        if pdef["type"] == "str":
            s = str(v or "").strip()
            if pdef.get("required") and not s:
                raise ValueError(f"{k} is required")
            if len(s) > pdef.get("max_len", 80):
                raise ValueError(f"{k} exceeds max length")
            if s:
                cleaned[k] = s
        elif pdef["type"] == "number":
            try:
                num = float(v)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{k} must be numeric") from exc
            if "min" in pdef and num < pdef["min"]:
                raise ValueError(f"{k} must be >= {pdef['min']}")
            cleaned[k] = num
    return cleaned


def compute_kr_progress(
    direction: str,
    baseline: Any,
    target: Any,
    current: Any,
    params: dict[str, Any] | None = None,
) -> float:
    """Compute progress in [0.0, 1.0] for increase, decrease, and maintain KRs."""
    if current is None:
        return 0.0
    try:
        cur_v = Decimal(str(current))
        base_v = Decimal(str(baseline if baseline is not None else 0))
        tgt_v = Decimal(str(target))
    except (InvalidOperation, ValueError, TypeError):
        return 0.0

    if direction == "maintain":
        raw_tol = (params or {}).get("tolerance")
        if raw_tol is not None:
            tol = Decimal(str(raw_tol))
        else:
            tol = max(Decimal("0.01"), abs(tgt_v) * Decimal("0.05"))
        return 1.0 if abs(cur_v - tgt_v) <= tol else 0.0

    denom = tgt_v - base_v
    if denom == Decimal("0"):
        return 1.0 if cur_v == tgt_v else 0.0
    # Signs cancel cleanly for both increase (target > baseline) and decrease (target < baseline)
    ratio = float((cur_v - base_v) / denom)
    return max(0.0, min(1.0, ratio))


def compute_metric_value(cur: Any, metric_key: str, params: dict[str, Any], start_on: date, end_on: date) -> Decimal:
    """Evaluate a registered auto-metric query over the period window."""
    if metric_key == "sales.mrr_usd":
        cur.execute(
            """
            SELECT COALESCE(SUM(
                CASE WHEN cv.currency = 'BDT' THEN cv.monthly_fee / 120.0 ELSE cv.monthly_fee END
            ), 0) AS v
            FROM contracts c
            JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.status = 'active'
            """
        )
        return Decimal(str(cur.fetchone()["v"] or 0)).quantize(Decimal("0.01"))

    if metric_key == "sales.deals_won":
        cur.execute(
            "SELECT COUNT(*) AS v FROM leads WHERE stage = 'won' AND updated_at::DATE BETWEEN %s AND %s",
            (start_on, end_on),
        )
        return Decimal(int(cur.fetchone()["v"] or 0))

    if metric_key == "sales.pipeline_value_usd":
        cur.execute(
            """
            SELECT COALESCE(SUM(
                CASE WHEN currency = 'BDT' THEN COALESCE(estimated_budget, 0) / 120.0 ELSE COALESCE(estimated_budget, 0) END
            ), 0) AS v
            FROM leads
            WHERE stage NOT IN ('won', 'lost')
            """
        )
        return Decimal(str(cur.fetchone()["v"] or 0)).quantize(Decimal("0.01"))

    if metric_key == "sales.outreach_reply_rate":
        cur.execute(
            """
            SELECT COUNT(*) AS total_cnt, COUNT(*) FILTER (WHERE status = 'replied') AS rep_cnt
            FROM email_sequence_enrollments
            WHERE created_at::DATE BETWEEN %s AND %s
            """,
            (start_on, end_on),
        )
        r = cur.fetchone()
        tot = int(r["total_cnt"] or 0)
        return Decimal("0.00") if tot == 0 else (Decimal(int(r["rep_cnt"] or 0)) * Decimal("100") / Decimal(tot)).quantize(Decimal("0.01"))

    if metric_key == "ops.videos_delivered":
        dtype = (params or {}).get("deliverable_type")
        if dtype:
            cur.execute(
                "SELECT COUNT(*) AS v FROM deliverables WHERE stage = 'final_delivery' AND status <> 'rejected' AND delivered_at::DATE BETWEEN %s AND %s AND deliverable_type = %s",
                (start_on, end_on, dtype),
            )
        else:
            cur.execute(
                "SELECT COUNT(*) AS v FROM deliverables WHERE stage = 'final_delivery' AND status <> 'rejected' AND delivered_at::DATE BETWEEN %s AND %s",
                (start_on, end_on),
            )
        return Decimal(int(cur.fetchone()["v"] or 0))

    if metric_key == "ops.sla_on_time_pct":
        cur.execute(
            """
            SELECT COUNT(*) AS tot, COUNT(*) FILTER (WHERE sla_status <> 'overdue') AS on_time
            FROM deliverables
            WHERE stage = 'final_delivery' AND status <> 'rejected' AND delivered_at::DATE BETWEEN %s AND %s
            """,
            (start_on, end_on),
        )
        r = cur.fetchone()
        tot = int(r["tot"] or 0)
        return Decimal("100.00") if tot == 0 else (Decimal(int(r["on_time"] or 0)) * Decimal("100") / Decimal(tot)).quantize(Decimal("0.01"))

    if metric_key == "ops.revision_rounds_avg":
        cur.execute(
            "SELECT COALESCE(AVG(revision_count), 0) AS v FROM deliverables WHERE stage = 'final_delivery' AND status <> 'rejected' AND delivered_at::DATE BETWEEN %s AND %s",
            (start_on, end_on),
        )
        return Decimal(str(cur.fetchone()["v"] or 0)).quantize(Decimal("0.01"))

    if metric_key == "ops.sold_vs_consumed_hours":
        cur.execute(
            """
            SELECT COALESCE(SUM(estimated_hours), 0) AS est, COALESCE(SUM(logged_hours), 0) AS logged
            FROM deliverables
            WHERE created_at::DATE BETWEEN %s AND %s
            """,
            (start_on, end_on),
        )
        r = cur.fetchone()
        est = Decimal(str(r["est"] or 0))
        if est <= 0:
            return Decimal("0.00")
        return (Decimal(str(r["logged"] or 0)) * Decimal("100") / est).quantize(Decimal("0.01"))

    return Decimal("0.00")


def build_goal_tree(goals: list[dict[str, Any]], krs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach KRs, child goals, and recursively compute weighted roll-up progress_pct on read."""
    krs_by_goal: dict[int, list[dict[str, Any]]] = {}
    for kr in krs:
        p = compute_kr_progress(
            kr["direction"],
            kr.get("baseline_value"),
            kr.get("target_value"),
            kr.get("current_value"),
            kr.get("metric_params") or {},
        )
        kr_copy = {**kr, "progress": p, "progress_pct": round(p * 100.0, 1)}
        krs_by_goal.setdefault(int(kr["goal_id"]), []).append(kr_copy)

    nodes: dict[int, dict[str, Any]] = {}
    children_map: dict[int, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for g in goals:
        gid = int(g["id"])
        nodes[gid] = {**g, "key_results": krs_by_goal.get(gid, []), "children": []}
    for g in goals:
        gid = int(g["id"])
        pid = g.get("parent_goal_id")
        if pid is not None and int(pid) in nodes:
            children_map.setdefault(int(pid), []).append(nodes[gid])
        else:
            roots.append(nodes[gid])
    for gid, ch in children_map.items():
        nodes[gid]["children"] = ch

    def _rollup(node: dict[str, Any], visited: set[int]) -> float:
        gid = int(node["id"])
        if gid in visited:
            return 0.0
        visited.add(gid)
        total_w = 0.0
        weighted_sum = 0.0
        for kr in node["key_results"]:
            w = float(kr.get("weight") or 1.0)
            total_w += w
            weighted_sum += w * kr["progress"]
        for ch in node["children"]:
            ch_prog = _rollup(ch, visited)
            total_w += 1.0
            weighted_sum += ch_prog
        prog = (weighted_sum / total_w) if total_w > 0 else 0.0
        node["progress"] = prog
        node["progress_pct"] = round(prog * 100.0, 1)
        return prog

    for root in roots:
        _rollup(root, set())
    return roots


def run_goal_rollups() -> dict[str, Any]:
    """Hourly worker job: update auto Key Results and append auto check-ins on value change."""
    updated = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT kr.*, gp.starts_on, gp.ends_on
            FROM goal_key_results kr
            JOIN goals g ON g.id = kr.goal_id
            JOIN goal_periods gp ON gp.id = g.period_id
            WHERE g.status = 'active' AND gp.status = 'active'
            ORDER BY kr.id
            """
        )
        rows = cur.fetchall()
        for kr in rows:
            mkey = kr["metric_key"]
            meta = METRIC_REGISTRY.get(mkey)
            if not meta or not meta.get("auto"):
                continue
            val = compute_metric_value(cur, mkey, kr.get("metric_params") or {}, kr["starts_on"], kr["ends_on"])
            cur_val = Decimal(str(kr["current_value"])) if kr["current_value"] is not None else None
            cur.execute(
                "UPDATE goal_key_results SET current_value = %s, current_computed_at = NOW() WHERE id = %s",
                (val, kr["id"]),
            )
            if cur_val is None or cur_val.quantize(Decimal("0.01")) != val.quantize(Decimal("0.01")):
                cur.execute(
                    """
                    INSERT INTO goal_checkins (key_result_id, value, source, note)
                    VALUES (%s, %s, 'auto', %s)
                    """,
                    (kr["id"], val, f"Auto rollup ({mkey})"),
                )
                updated += 1
    return {"updated": updated}
