"""Phase 4 Exit Test: Every stored v1 rule matches identically under v2 evaluator."""
from __future__ import annotations

from app.automation_engine import matches_condition


def _v1_legacy_eval(cond: dict, payload: dict) -> bool:
    if not cond:
        return True
    if "all" in cond:
        return all(_v1_legacy_eval(c, payload) for c in cond["all"])
    if "any" in cond:
        return any(_v1_legacy_eval(c, payload) for c in cond["any"])
    field = cond.get("field", "")
    op = cond.get("op", "eq")
    expected = cond.get("value")
    actual = payload
    for part in str(field).split("."):
        if isinstance(actual, dict):
            actual = actual.get(part)
        else:
            actual = None
            break
    if op == "eq":
        return str(actual) == str(expected)
    if op == "neq":
        return str(actual) != str(expected)
    if op == "in" and isinstance(expected, list):
        return actual in expected or str(actual) in [str(x) for x in expected]
    if op == "contains":
        return str(expected or "").lower() in str(actual or "").lower()
    if op in ("gte", "lte"):
        try:
            a, b = float(actual), float(expected)
        except (TypeError, ValueError):
            return False
        return a >= b if op == "gte" else a <= b
    return False


def test_every_stored_v1_rule_matches_identically(app):
    with app.app_context():
        from app.db import query_all

        stored_v1_rules = query_all("SELECT id, condition_json FROM automation_rules WHERE COALESCE(engine_version, 1) = 1")
        fixtures = [
            {"stage": "final_delivery", "to_stage": "final_delivery", "priority": 1, "title": "Macro Cut"},
            {"stage": "editing", "to_stage": "editing", "priority": 3, "title": "Short Clip"},
            {"estimated_budget": 5000, "currency": "USD", "stage": "new"},
            {"late_minutes": 25, "channel": "slack"},
            {},
        ]
        # Check every stored DB v1 rule plus synthetic operator matrix
        synthetic = [
            {},
            {"field": "stage", "op": "eq", "value": "final_delivery"},
            {"field": "stage", "op": "neq", "value": "editing"},
            {"field": "stage", "op": "in", "value": ["final_delivery", "client_review"]},
            {"field": "title", "op": "contains", "value": "macro"},
            {"field": "priority", "op": "lte", "value": 2},
            {"field": "estimated_budget", "op": "gte", "value": 4000},
            {"all": [{"field": "stage", "op": "eq", "value": "editing"}, {"field": "priority", "op": "lte", "value": 3}]},
            {"any": [{"field": "currency", "op": "eq", "value": "USD"}, {"field": "late_minutes", "op": "gte", "value": 15}]},
        ]
        all_conds = [r.get("condition_json") or {} for r in stored_v1_rules] + synthetic
        for cond in all_conds:
            for payload in fixtures:
                assert matches_condition(cond, payload) == _v1_legacy_eval(cond, payload), (
                    f"Mismatch on cond={cond!r} payload={payload!r}"
                )
