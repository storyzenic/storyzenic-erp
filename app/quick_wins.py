"""ERP v3 Phase 0 feature flag (QUICK_WINS_V3=off|on, default off).

While the flag is off every Phase 0 route answers 404 and the v2 behaviour (goal PATCH rules, manual website lead
conversion) is untouched. Read from the environment on every call, like ATTENDANCE_ENGINE.
"""
from __future__ import annotations

import os
from functools import wraps
from typing import Any, Callable

from flask import jsonify

_VALID_MODES = ("off", "on")


def quick_wins_mode() -> str:
    mode = os.environ.get("QUICK_WINS_V3", "off").strip().lower()
    return mode if mode in _VALID_MODES else "off"


def quick_wins_enabled() -> bool:
    return quick_wins_mode() == "on"


def require_quick_wins(fn: Callable[..., Any]) -> Callable[..., Any]:
    """404 for a Phase 0 route while QUICK_WINS_V3 is off.

    Place it under `@require_module(...)`: anonymous callers still get the normal login answer (401/redirect) and callers
    without the right get 403, so the "anonymous never reaches a state-changing route" invariant (test e26) holds.
    """

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not quick_wins_enabled():
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        return fn(*args, **kwargs)

    wrapper._sz_quick_wins = True  # type: ignore[attr-defined]
    return wrapper
