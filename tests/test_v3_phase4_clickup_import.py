"""ERP v3 Phase 4: ClickUp Importer (Steps A-F), Pacing (<80/min), 429 Resume, Drift Report, Retirement & UI/CSP."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re

import pytest

from app import adapters as adapters_mod
from app.clickup_import import (
    ClickUpClient,
    ClickUpRatePacer,
    FixtureClickUpTransport,
    approve_mapping,
    build_mapping_proposal,
    get_clickup_client,
    run_clickup_drift_report,
    run_cutover,
    run_dry_run,
    run_import,
    run_inventory,
)
from app.db import db_cursor, query_all, query_one
from tests.conftest import login_as

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "clickup" / "workspace_sample.json"
INLINE_ON_ATTR_RE = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)


def _load_bundle() -> dict:
    bundle = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    # Add 31 comments on cu-task-101 to verify 25/page pagination across 2 pages
    bundle["comments_by_task"] = {
        "cu-task-101": [
            {
                "id": f"cu-cmt-{i}",
                "comment_text": f"ClickUp review comment #{i}",
                "date": str(1764551000000 + i * 1000),
                "user": {"email": "editor@storyzenic.com" if i % 2 == 0 else "guest@client.example", "username": "Reviewer"},
            }
            for i in range(1, 32)
        ],
        "cu-task-102": [
            {
                "id": "cu-cmt-closed-1",
                "comment_text": "Approved final export",
                "date": "1764498000000",
                "user": {"email": "pm@storyzenic.com", "username": "PM"},
            }
        ],
    }
    return bundle


def _fast_pacer(rpm: int = 75) -> ClickUpRatePacer:
    now = [1000.0]

    def clock() -> float:
        return now[0]

    def sleep(sec: float) -> None:
        now[0] += float(sec)

    return ClickUpRatePacer(max_per_minute=rpm, clock_fn=clock, sleep_fn=sleep)


@pytest.fixture(autouse=True)
def _block_real_http_and_mock_dns(monkeypatch):
    def _forbid_http(*args, **kwargs):
        raise AssertionError(f"Real external HTTP is forbidden in tests: {args[:2]}")

    monkeypatch.setattr(adapters_mod, "safe_http_request", _forbid_http)
    import app.clickup_import as cu_imp

    monkeypatch.setattr(cu_imp, "safe_http_request", _forbid_http)

    # Keep is_valid_external_link deterministic offline for public sample domains while still rejecting private/localhost IPs
    from app import utils as app_utils

    def _fake_lookup(host: str) -> list[str]:
        h = (host or "").strip().lower()
        if h in ("127.0.0.1", "localhost", "10.0.0.1", "169.254.169.254"):
            return ["127.0.0.1"]
        return ["93.184.216.34"]

    monkeypatch.setattr(app_utils, "lookup_host_addresses", _fake_lookup)


def test_clickup_rate_pacer_strictly_under_80_rpm():
    with pytest.raises(ValueError):
        ClickUpRatePacer(80)
    with pytest.raises(ValueError):
        ClickUpRatePacer(100)

    pacer = _fast_pacer(rpm=75)
    for _ in range(120):
        pacer.acquire()

    assert len(pacer.recorded_timestamps) == 120
    assert pacer.sleep_calls, "Pacer must sleep between calls to pace < 80 req/min"
    # In any 60-second sliding window, at most 75 (< 80) requests occur
    ts = pacer.recorded_timestamps
    for i, t0 in enumerate(ts):
        in_window = sum(1 for t1 in ts[i:] if t1 - t0 < 60.0)
        assert in_window < 80, f"Exceeded <80 rpm in 60s window: {in_window}"


def test_clickup_adapter_disabled_by_default(app):
    with app.app_context():
        assert get_clickup_client() is None
        res = run_clickup_drift_report()
        assert res["bindings_checked"] == 0


def test_clickup_steps_a_through_f_end_to_end(app):
    bundle = _load_bundle()
    # An https link on a host outside production.allowed_link_domains is rejected like any asset link (ADR-051, M4).
    task_101 = next(t for t in bundle["tasks_by_list"]["cu-list-p4"] if t["id"] == "cu-task-101")
    task_101["attachments"].append({"id": "att-bad-3", "title": "Unlisted Host", "url": "https://files.unlisted-host.example/cut.mp4"})
    transport = FixtureClickUpTransport(bundle)
    client = ClickUpClient(transport, pacer=_fast_pacer())

    with app.app_context():
        owner = query_one("SELECT id FROM users WHERE email = 'owner@storyzenic.com'")
        owner_id = int(owner["id"])

        # Seed a client with prefix HOLY and a project so "HOLY #136..." resolves by task-name prefix
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO clients (company_name, primary_contact_name, primary_email, task_prefix)
                VALUES ('Holy Creators Studio', 'Holy Contact', 'holy@creator.example', 'HOLY')
                ON CONFLICT (task_prefix) DO UPDATE SET company_name = EXCLUDED.company_name
                RETURNING id
                """
            )
            holy_client_id = int(cur.fetchone()["id"])
            cur.execute("SELECT id FROM projects WHERE client_id = %s LIMIT 1", (holy_client_id,))
            prow = cur.fetchone()
            if prow:
                holy_proj_id = int(prow["id"])
            else:
                cur.execute(
                    "INSERT INTO projects (client_id, title, status, pm_id) VALUES (%s, 'Holy Retainer', 'active', %s) RETURNING id",
                    (holy_client_id, owner_id),
                )
                holy_proj_id = int(cur.fetchone()["id"])

            cur.execute(
                """
                INSERT INTO clickup_list_bindings (clickup_list_id, project_id, status_map_json, direction, conflict_policy, is_enabled, created_by)
                VALUES ('cu-list-p4', %s, '{"to do":"to_do","in progress":"in_progress","in review":"in_review","completed":"completed"}'::jsonb, 'two_way', 'erp_wins', TRUE, %s)
                RETURNING id
                """,
                (holy_proj_id, owner_id),
            )
            binding_id = int(cur.fetchone()["id"])

        # Step A: Inventory (read-only)
        inv_res = run_inventory(client, binding_id=binding_id, actor_user_id=owner_id)
        assert inv_res["ok"] is True
        assert inv_res["counts"]["spaces"] == 1
        assert inv_res["counts"]["folders"] == 1
        assert inv_res["counts"]["lists"] == 1
        assert inv_res["counts"]["tasks"] == 3  # includes closed task cu-task-102
        assert inv_res["counts"]["counts_by_status"]["completed"] == 1

        # Step B: Mapping proposal & approval
        map_res = build_mapping_proposal(inv_res["inventory"], binding_id=binding_id, actor_user_id=owner_id)
        assert map_res["ok"] is True
        mapping = map_res["mapping"]
        assert mapping["status_map"]["in progress"] == "in_progress"
        assert mapping["status_map"]["completed"] == "completed"
        assert "editor@storyzenic.com" in mapping["member_map"]
        assert "HOLY" in mapping["prefix_map"]
        assert mapping["counts"] if "counts" in mapping else map_res["counts"]["members_unmatched"] >= 1

        app_res = approve_mapping(map_res["run_id"], actor_user_id=owner_id)
        assert app_res["ok"] is True
        assert app_res["mapping"]["approved"] is True
        approved_map = app_res["mapping"]

        # Step C: Dry Run (zero production deliverables created!)
        before_delivs = query_one("SELECT COUNT(*) AS c FROM deliverables")["c"]
        dry_res = run_dry_run(client, "cu-list-p4", approved_map, binding_id=binding_id, actor_user_id=owner_id)
        assert dry_res["ok"] is True
        assert dry_res["counts"]["total_tasks"] == 3
        assert dry_res["counts"]["total_subtasks"] == 2
        assert dry_res["counts"]["tasks_without_client_count"] == 1  # cu-task-103 has no prefix/default
        assert "unmatched.freelancer@external.example" in dry_res["counts"]["unmatched_people"]
        assert dry_res["counts"]["invalid_attachments_count"] == 3
        assert query_one("SELECT COUNT(*) AS c FROM deliverables")["c"] == before_delivs

        # Step D: Simulated 429 mid-import -> saves cursor_json -> resume completes cleanly
        # Call 1 = /list/cu-list-p4/task; Call 2 = /task/cu-task-101/comment (page 1); Call 3 = page 2 -> trigger 429 on call 3!
        t429 = FixtureClickUpTransport(bundle, fail_on_call=3)
        c429 = ClickUpClient(t429, pacer=_fast_pacer())
        paused = run_import(c429, "cu-list-p4", approved_map, binding_id=binding_id, actor_user_id=owner_id)
        assert paused["ok"] is False
        assert paused["paused_rate_limit"] is True
        run_id_d = paused["run_id"]
        saved_run = query_one("SELECT * FROM clickup_import_runs WHERE id = %s", (run_id_d,))
        assert saved_run["status"] == "paused_rate_limit"
        assert saved_run["cursor_json"]["last_task_id"] == "cu-task-101"
        assert saved_run["cursor_json"]["comment_start_id"] == "cu-cmt-25"

        # Resume from cursor_json using clean transport
        resume_client = ClickUpClient(FixtureClickUpTransport(bundle), pacer=_fast_pacer())
        resumed = run_import(resume_client, "cu-list-p4", run_id=run_id_d, actor_user_id=owner_id)
        assert resumed["ok"] is True
        assert resumed["status"] == "completed"

        # Verify closed task + subtasks + 31 comments (paged 25+6) + checklists + time entries + links-only + history
        link_101 = query_one("SELECT entity_id FROM external_object_links WHERE provider = 'clickup' AND external_id = 'cu-task-101'")
        link_102 = query_one("SELECT entity_id FROM external_object_links WHERE provider = 'clickup' AND external_id = 'cu-task-102'")
        assert link_101 is not None and link_102 is not None
        d101 = query_one("SELECT * FROM deliverables WHERE id = %s", (link_101["entity_id"],))
        d102 = query_one("SELECT * FROM deliverables WHERE id = %s", (link_102["entity_id"],))
        assert d101["status"] == "in_progress" and d101["client_id"] == holy_client_id
        assert d102["status"] == "completed" and d102["stage"] == "final_delivery"

        subs_101 = query_all("SELECT * FROM deliverable_subtasks WHERE deliverable_id = %s", (d101["id"],))
        subs_102 = query_all("SELECT * FROM deliverable_subtasks WHERE deliverable_id = %s", (d102["id"],))
        assert len(subs_101) == 1 and subs_101[0]["title"] == "HOLY #136 Thumbnail Concept"
        assert len(subs_102) == 1 and subs_102[0]["status"] == "done"

        cmts_101 = query_all(
            "SELECT * FROM chatter_messages WHERE entity_type = 'deliverable' AND entity_id = %s AND message_type = 'note'",
            (d101["id"],),
        )
        assert len(cmts_101) == 31

        chks_101 = query_all("SELECT * FROM deliverable_checklist_items WHERE deliverable_id = %s", (d101["id"],))
        assert len(chks_101) == 2

        te_101 = query_all("SELECT * FROM time_entries WHERE deliverable_id = %s", (d101["id"],))
        assert len(te_101) == 1 and te_101[0]["subtask_id"] == subs_101[0]["id"]

        # Attachments stored as links only; unsafe links rejected
        links_101 = query_all("SELECT * FROM asset_links WHERE deliverable_id = %s", (d101["id"],))
        assert [r["url"] for r in links_101] == ["https://drive.google.com/drive/folders/holy136raw"]
        rejected_issues = query_all("SELECT * FROM clickup_import_issues WHERE run_id = %s AND kind = 'invalid_attachment'", (run_id_d,))
        assert len(rejected_issues) == 3

        # History rows marked "imported from ClickUp"
        hist_stages = query_all("SELECT note FROM deliverable_stages WHERE deliverable_id = %s", (d101["id"],))
        hist_chatter = query_all(
            "SELECT body FROM chatter_messages WHERE entity_type = 'deliverable' AND entity_id = %s AND message_type = 'system'",
            (d101["id"],),
        )
        assert any("imported from ClickUp" in r["note"] for r in hist_stages)
        assert any("imported from ClickUp" in r["body"] for r in hist_chatter)

        # Idempotent re-run creates NOTHING new
        deliv_count_after = query_one("SELECT COUNT(*) AS c FROM deliverables")["c"]
        sub_count_after = query_one("SELECT COUNT(*) AS c FROM deliverable_subtasks")["c"]
        cmt_count_after = query_one("SELECT COUNT(*) AS c FROM chatter_messages")["c"]
        te_count_after = query_one("SELECT COUNT(*) AS c FROM time_entries")["c"]
        rerun_client = ClickUpClient(FixtureClickUpTransport(bundle), pacer=_fast_pacer())
        rerun = run_import(rerun_client, "cu-list-p4", approved_map, binding_id=binding_id, actor_user_id=owner_id)
        assert rerun["ok"] is True
        assert rerun["counts"]["tasks_created"] == 0
        assert rerun["counts"]["comments_imported"] == 0
        assert rerun["counts"]["subtasks_imported"] == 0
        assert rerun["counts"]["time_entries_imported"] == 0
        assert query_one("SELECT COUNT(*) AS c FROM deliverables")["c"] == deliv_count_after
        assert query_one("SELECT COUNT(*) AS c FROM deliverable_subtasks")["c"] == sub_count_after
        assert query_one("SELECT COUNT(*) AS c FROM chatter_messages")["c"] == cmt_count_after
        assert query_one("SELECT COUNT(*) AS c FROM time_entries")["c"] == te_count_after

        # Step E: Drift report flags status mismatch & missing task into clickup_import_issues & My Inbox
        drift_bundle = copy.deepcopy(bundle)
        # Change status of cu-task-101 in ClickUp -> mismatch against ERP 'in_progress'
        drift_bundle["tasks_by_list"]["cu-list-p4"][0]["status"] = {"status": "IN REVIEW", "type": "custom"}
        # Remove cu-task-102 from ClickUp -> missing_in_clickup; cu-task-103 was skipped -> missing_in_erp
        drift_bundle["tasks_by_list"]["cu-list-p4"] = [
            t for t in drift_bundle["tasks_by_list"]["cu-list-p4"] if t["id"] != "cu-task-102"
        ]
        drift_client = ClickUpClient(FixtureClickUpTransport(drift_bundle), pacer=_fast_pacer())
        drift_res = run_clickup_drift_report(drift_client, binding_id=binding_id, actor_user_id=owner_id)
        assert drift_res["bindings_checked"] == 1
        assert drift_res["total_drift"] == 3
        drift_run_id = drift_res["runs"][0]["run_id"]
        drift_kinds = {
            r["kind"] for r in query_all("SELECT kind FROM clickup_import_issues WHERE run_id = %s", (drift_run_id,))
        }
        assert drift_kinds == {"status_mismatch", "missing_in_erp", "missing_in_clickup"}
        notif = query_one(
            "SELECT * FROM notifications WHERE user_id = %s AND title LIKE 'ClickUp Drift Detected%%' ORDER BY id DESC LIMIT 1",
            (owner_id,),
        )
        assert notif is not None

        # Step F: Cutover disables binding & records summary report
        cut_bundle = copy.deepcopy(bundle)
        cut_client = ClickUpClient(FixtureClickUpTransport(cut_bundle), pacer=_fast_pacer())
        cut_res = run_cutover(cut_client, binding_id, mapping=approved_map, actor_user_id=owner_id)
        assert cut_res["ok"] is True
        assert cut_res["summary"]["binding_archived"] is True
        binding_after = query_one("SELECT is_enabled FROM clickup_list_bindings WHERE id = %s", (binding_id,))
        assert binding_after["is_enabled"] is False


def test_integrations_clickup_import_ui_rbac_csrf_and_csp(app, client):
    # Unauthenticated / editor blocked; CSRF enforced; disabled adapter refuses cleanly with 409
    assert client.get("/integrations/api/clickup/import/runs").status_code in (302, 401)

    csrf_ed = login_as(client, "editor@storyzenic.com", "Editor!2026")
    assert client.post("/integrations/api/clickup/import/inventory", json={}, headers={"X-CSRF-Token": csrf_ed}).status_code == 403

    csrf_owner = login_as(client, "owner@storyzenic.com", "StoryZenic!2026")
    # Missing CSRF -> 403
    assert client.post("/integrations/api/clickup/import/inventory", json={}).status_code == 403
    # Adapter disabled by default -> 409 (zero real HTTP)
    r_disabled = client.post("/integrations/api/clickup/import/inventory", json={}, headers={"X-CSRF-Token": csrf_owner})
    assert r_disabled.status_code == 409

    r_runs = client.get("/integrations/api/clickup/import/runs")
    assert r_runs.status_code == 200
    assert r_runs.get_json()["ok"] is True

    # Integrations UI renders ClickUp Retirement panel with CSP nonce & zero inline on*=
    resp = client.get("/integrations")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "CLICKUP RETIREMENT (STEPS A-F)" in html
    assert "cu-binding-select" in html
    html_no_scripts = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    assert not INLINE_ON_ATTR_RE.search(html_no_scripts)
    for tag in re.findall(r"<script\b[^>]*>", html, re.IGNORECASE):
        if "src=" not in tag:
            assert 'nonce="' in tag
