"""ERP v3 Phase 0 shell API: Ctrl/Cmd+K palette search (QUICK_WINS_V3=on, 404 while off).

Login is the only route-level gate because one query spans modules; inside, every section re-checks the module `view`
right with `decide()` and every record row passes `can_access_entity` (app/nav_v3.py). Read-only GET, so no CSRF.
"""
from __future__ import annotations

from flask import Blueprint, g, jsonify, request

from app.nav_v3 import palette_payload
from app.quick_wins import require_quick_wins
from app.rate_limit import hit as rate_hit
from app.rbac import require_login

shell_v3_bp = Blueprint("shell_v3", __name__)

PALETTE_RATE_LIMIT = 120
PALETTE_RATE_WINDOW_SEC = 60


@shell_v3_bp.route("/api/v3/palette/search", methods=["GET"])
@require_login
@require_quick_wins
def api_palette_search():
    user = g.current_user
    if not rate_hit(f"palette:{int(user['id'])}", PALETTE_RATE_LIMIT, PALETTE_RATE_WINDOW_SEC):
        return jsonify({"error": "Too many searches; wait a moment and try again", "code": "rate_limited"}), 429
    return jsonify(palette_payload(user, request.args.get("q", "")))
