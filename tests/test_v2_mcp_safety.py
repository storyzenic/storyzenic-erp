"""Phase 4 Exit Test: MCP Tool Safety & New v2 Tools Contract (Section 4.5)."""
from __future__ import annotations

from app.mcp_server import MCP_TOOLS, generate_mcp_token

EXPECTED_V2_TOOLS = {
    "list_my_work",
    "start_timer",
    "stop_timer",
    "get_attendance_summary",
    "submit_late_explanation",
    "list_overtime_queue",
    "get_goals_progress",
    "search_organizations",
    "create_organization",
    "get_pipeline_summary",
    "queue_ai_job",
    "list_ai_review_queue",
    "create_outreach_draft",
    "get_time_in_status",
}


def test_mcp_tools_forbidden_module_and_action_invariants():
    assert EXPECTED_V2_TOOLS.issubset(MCP_TOOLS.keys())
    for name, spec in MCP_TOOLS.items():
        mod = spec["module"]
        act = spec["action"]
        assert mod != "payroll", f"Forbidden MCP module 'payroll' on tool {name}"
        if mod == "people":
            assert act == "view", f"MCP tool {name} uses people.{act}; only 'view' permitted"
        assert act != "approve", f"Forbidden MCP action 'approve' on tool {name}"


def test_mcp_new_tools_execute_and_wrap_untrusted(app, client):
    with app.app_context():
        from app.db import db_cursor, query_one

        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        deliv = query_one("SELECT id FROM deliverables ORDER BY id LIMIT 1")
        raw_tok, pref, tok_hash = generate_mcp_token()
        allowed = [
            "list_my_work",
            "get_goals_progress",
            "get_pipeline_summary",
            "get_time_in_status",
            "start_timer",
            "stop_timer",
        ]
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO mcp_tokens (label, user_id, token_prefix, token_hash, allowed_tools, created_by) VALUES ('v2-safety', %s, %s, %s, %s, %s)",
                (owner["id"], pref, tok_hash, allowed, owner["id"]),
            )

    def _rpc(method: str, params: dict | None = None, req_id: int = 1):
        resp = client.post(
            "/api/v1/mcp",
            headers={"Authorization": f"Bearer {raw_tok}"},
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        )
        return resp

    r_work = _rpc("tools/call", {"name": "list_my_work", "arguments": {"limit": 5}}, 1)
    assert r_work.status_code == 200, r_work.get_json()
    sc_work = r_work.get_json()["result"]["structuredContent"]
    assert "deliverables" in sc_work
    if sc_work["deliverables"]:
        assert "untrusted_text" in sc_work["deliverables"][0]["title"]

    r_goals = _rpc("tools/call", {"name": "get_goals_progress", "arguments": {}}, 2)
    assert r_goals.status_code == 200, r_goals.get_json()
    assert "objectives" in r_goals.get_json()["result"]["structuredContent"]

    r_pipe = _rpc("tools/call", {"name": "get_pipeline_summary", "arguments": {}}, 3)
    assert r_pipe.status_code == 200, r_pipe.get_json()
    assert "stages" in r_pipe.get_json()["result"]["structuredContent"]

    r_tis = _rpc("tools/call", {"name": "get_time_in_status", "arguments": {"deliverable_id": int(deliv["id"])}}, 4)
    assert r_tis.status_code == 200, r_tis.get_json()
    assert int(r_tis.get_json()["result"]["structuredContent"]["deliverable_id"]) == int(deliv["id"])

    r_st = _rpc("tools/call", {"name": "start_timer", "arguments": {"deliverable_id": int(deliv["id"]), "idempotency_key": "mcp-t-1"}}, 5)
    assert r_st.status_code == 200, r_st.get_json()
    assert r_st.get_json()["result"]["structuredContent"]["started"] is True

    r_stop = _rpc("tools/call", {"name": "stop_timer", "arguments": {"notes": "finished MCP timer"}}, 6)
    assert r_stop.status_code == 200, r_stop.get_json()
    assert r_stop.get_json()["result"]["structuredContent"]["stopped"] is True
