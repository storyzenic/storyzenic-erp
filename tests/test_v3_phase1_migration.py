"""ERP v3 Phase 1: migrations 052/053/054 on empty DB and v1 legacy fixture, twice, validated constraints, backfills & DML role."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import psycopg
import pytest

import migrate
from tests.conftest import _runtime_role_enabled, assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_052 = ROOT / "migrations" / "052_work_status_v3.sql"
MIGRATION_053 = ROOT / "migrations" / "053_work_types_checklists.sql"
MIGRATION_054 = ROOT / "migrations" / "054_time_capacity_v3.sql"

NEW_CONSTRAINTS = (
    ("deliverables", "fk_deliverables_status"),
    ("deliverables", "chk_deliverables_seq_pos"),
    ("deliverables", "fk_deliverables_work_type"),
    ("deliverable_stages", "fk_deliverable_stages_from_status"),
    ("deliverable_stages", "fk_deliverable_stages_to_status"),
    ("status_transition_rules", "fk_str_role_code"),
    ("status_transition_rules", "fk_str_from_status"),
    ("status_transition_rules", "fk_str_to_status"),
    ("status_transition_rules", "chk_str_not_self"),
    ("clients", "chk_clients_task_prefix"),
    ("deliverable_subtasks", "fk_ds_subtask_type"),
    ("deliverable_subtasks", "chk_ds_estimate_minutes"),
    ("deliverable_subtasks", "chk_ds_points_override"),
    ("time_entries", "time_entries_source_check"),
    ("time_entries", "fk_te_subtask"),
    ("time_entries", "chk_te_subtask_deliverable"),
    ("time_entries", "fk_te_replaces_entry"),
    ("time_entries", "chk_te_not_replaces_self"),
)


def _swap_db(dsn: str, name: str) -> str:
    return urlunparse(urlparse(dsn)._replace(path=f"/{name}"))


def _recreate(test_db_url: str, suffix: str) -> tuple[str, str, str]:
    base = urlparse(test_db_url).path.lstrip("/")
    name = f"{base}_v3p1_{suffix}"
    dsn = _swap_db(test_db_url, name)
    assert_safe_test_database(dsn)
    admin = _swap_db(test_db_url, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return name, dsn, admin


def _drop(admin: str, name: str) -> None:
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _assert_phase1_schema_and_seeds(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for mig in ("052_work_status_v3.sql", "053_work_types_checklists.sql", "054_time_capacity_v3.sql"):
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (mig,)).fetchone() is not None, mig

        for table, conname in NEW_CONSTRAINTS:
            row = conn.execute(
                "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
                (table, conname),
            ).fetchone()
            assert row is not None, f"missing constraint {table}.{conname}"
            assert row[0] is True, f"{table}.{conname} is NOT VALID"

        statuses = conn.execute(
            "SELECT key, label, category, sla_mode, sort_order FROM work_statuses ORDER BY sort_order"
        ).fetchall()
        assert [s[0] for s in statuses] == [
            "to_do", "awaiting_assets", "in_progress", "in_review", "in_revision",
            "delivered", "client_feedback", "completed", "rejected", "on_hold",
        ]
        assert dict((s[0], (s[2], s[3])) for s in statuses)["awaiting_assets"] == ("waiting_client", "not_started")
        assert dict((s[0], (s[2], s[3])) for s in statuses)["delivered"] == ("waiting_client", "paused")
        assert dict((s[0], (s[2], s[3])) for s in statuses)["completed"] == ("done", "stopped")

        # Transition rules: 90 for super_admin, 90 for project_manager, 4 for editor
        rule_counts = dict(
            conn.execute("SELECT role_code, COUNT(*) FROM status_transition_rules GROUP BY role_code").fetchall()
        )
        assert rule_counts["super_admin"] == 90
        assert rule_counts["project_manager"] == 90
        assert rule_counts["editor"] == 4
        editor_moves = set(
            conn.execute("SELECT from_status, to_status FROM status_transition_rules WHERE role_code = 'editor'").fetchall()
        )
        assert editor_moves == {
            ("to_do", "in_progress"),
            ("in_progress", "in_review"),
            ("client_feedback", "in_revision"),
            ("in_revision", "in_review"),
        }

        # Work types & checklist templates
        wt_rows = {
            r[0]: (float(r[1]), r[2], r[3], r[4])
            for r in conn.execute(
                """
                SELECT wt.key, wt.points, wt.default_estimate_minutes, wt.default_sla_hours, ct.name
                FROM work_types wt
                LEFT JOIN checklist_templates ct ON ct.id = wt.checklist_template_id
                """
            ).fetchall()
        }
        assert wt_rows == {
            "long_form": (4.0, 720, 72, "Long form"),
            "short_form": (2.0, 180, 24, "Short form"),
            "demo_video": (1.0, 120, 24, "Demo"),
            "thumbnail_pack": (0.0, 60, 24, "Thumbnail"),
            "internal": (0.0, None, None, None),
        }

        sub_types = {
            r[0]: float(r[1])
            for r in conn.execute("SELECT key, points FROM subtask_types").fetchall()
        }
        assert set(sub_types) == {
            "thumbnail", "script", "color_grade", "sound_design",
            "motion_graphics", "captions", "shorts_cutdown", "research",
        }
        assert all(pts == 0.0 for pts in sub_types.values())

        # Re-executing the raw SQL files directly must be a safe, non-duplicating no-op.
        before_counts = (
            conn.execute("SELECT COUNT(*) FROM work_statuses").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM status_transition_rules").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM work_types").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM subtask_types").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM checklist_templates").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM checklist_template_items").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM deliverable_tags").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM employee_capacity").fetchone()[0],
        )
        for path in (MIGRATION_052, MIGRATION_053, MIGRATION_054):
            conn.execute(path.read_text(encoding="utf-8"))
        after_counts = (
            conn.execute("SELECT COUNT(*) FROM work_statuses").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM status_transition_rules").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM work_types").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM subtask_types").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM checklist_templates").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM checklist_template_items").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM deliverable_tags").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM employee_capacity").fetchone()[0],
        )
        assert after_counts == before_counts


def _assert_constraint_behavior(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        # Invalid status_transition_rules self-move
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO status_transition_rules (role_code, from_status, to_status) VALUES ('editor', 'to_do', 'to_do')"
            )

        # Client task_prefix: auto-assignment + collision avoidance + invalid checks
        c1 = conn.execute("INSERT INTO clients (company_name, status) VALUES ('Holy Studio', 'active') RETURNING id, task_prefix").fetchone()
        c2 = conn.execute("INSERT INTO clients (company_name, status) VALUES ('Holy Studio', 'active') RETURNING id, task_prefix").fetchone()
        assert c1[1] != c2[1]
        assert len(c1[1]) >= 2 and c1[1].isupper()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO clients (company_name, task_prefix) VALUES ('Bad Prefix', 'ab')")
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO clients (company_name, task_prefix) VALUES ('Too Short', 'A')")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO clients (company_name, task_prefix) VALUES ('Dup', %s)", (c1[1],))

        # Project & deliverable seq auto-assignment + v3-only status without stage check clash
        p1 = conn.execute(
            "INSERT INTO projects (client_id, title) VALUES (%s, 'Test Project') RETURNING id",
            (c1[0],),
        ).fetchone()[0]
        d1 = conn.execute(
            """
            INSERT INTO deliverables (project_id, client_id, title, stage, status, due_at)
            VALUES (%s, %s, 'V3 Only Status Card', 'footage_received', 'awaiting_assets', NOW() + INTERVAL '2 days')
            RETURNING id, seq, work_type_key
            """,
            (p1, c1[0]),
        ).fetchone()
        d2 = conn.execute(
            """
            INSERT INTO deliverables (project_id, client_id, title, stage, status, due_at)
            VALUES (%s, %s, 'On Hold Card', 'client_review', 'on_hold', NOW() + INTERVAL '2 days')
            RETURNING id, seq
            """,
            (p1, c1[0]),
        ).fetchone()
        assert d1[1] == 1 and d2[1] == 2
        assert d1[2] == "long_form"
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO deliverables (project_id, client_id, title, status, due_at) VALUES (%s, %s, 'Bad', 'bogus', NOW())",
                (p1, c1[0]),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                "INSERT INTO deliverables (project_id, client_id, title, seq, due_at) VALUES (%s, %s, 'DupSeq', 1, NOW())",
                (p1, c1[0]),
            )

        # Subtask checks
        st_id = conn.execute(
            """
            INSERT INTO deliverable_subtasks (deliverable_id, title, subtask_type_key, estimate_minutes, points_override)
            VALUES (%s, 'Grade scene 1', 'color_grade', 45, 0.50)
            RETURNING id
            """,
            (d1[0],),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO deliverable_subtasks (deliverable_id, title, estimate_minutes) VALUES (%s, 'Neg Est', -5)",
                (d1[0],),
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO deliverable_subtasks (deliverable_id, title, points_override) VALUES (%s, 'Neg Pts', -1)",
                (d1[0],),
            )

        # Time entries & timesheet_weeks & capacity checks
        emp_id = conn.execute(
            "INSERT INTO employees (employee_code, full_name, work_email, weekly_capacity_hours) VALUES ('T-001', 'Emp One', 'emp1@test.local', 40.00) RETURNING id"
        ).fetchone()[0]
        te1 = conn.execute(
            """
            INSERT INTO time_entries (employee_id, deliverable_id, subtask_id, started_at, ended_at, source, auto_stopped)
            VALUES (%s, %s, %s, NOW() - INTERVAL '1 hour', NOW(), 'auto', TRUE)
            RETURNING id
            """,
            (emp_id, d1[0], st_id),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO time_entries (employee_id, subtask_id, started_at, ended_at, source) VALUES (%s, %s, NOW() - INTERVAL '1 hour', NOW(), 'auto')",
                (emp_id, st_id),
            )
        te2 = conn.execute(
            """
            INSERT INTO time_entries (employee_id, deliverable_id, started_at, ended_at, source, replaces_entry_id)
            VALUES (%s, %s, NOW() - INTERVAL '30 minutes', NOW(), 'manual', %s)
            RETURNING id
            """,
            (emp_id, d1[0], te1),
        ).fetchone()[0]
        assert te2 != te1

        conn.execute("INSERT INTO timesheet_weeks (employee_id, week_start, status) VALUES (%s, DATE '2026-12-07', 'submitted')", (emp_id,))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO timesheet_weeks (employee_id, week_start) VALUES (%s, DATE '2026-12-07')", (emp_id,))
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM timesheet_weeks WHERE employee_id = %s", (emp_id,))

        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO employee_capacity (employee_id, weekday, minutes) VALUES (%s, 7, 480)", (emp_id,))
        conn.execute("INSERT INTO capacity_overrides (employee_id, on_date, minutes, reason) VALUES (%s, DATE '2026-12-08', 240, 'Half day')", (emp_id,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO capacity_overrides (employee_id, on_date, minutes) VALUES (%s, DATE '2026-12-09', -10)", (emp_id,))


def test_052_053_054_on_empty_database_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "empty")
    try:
        applied = migrate.run_migrations(dsn)
        assert "052_work_status_v3.sql" in applied
        assert "053_work_types_checklists.sql" in applied
        assert "054_time_capacity_v3.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase1_schema_and_seeds(dsn)
        _assert_constraint_behavior(dsn)
    finally:
        _drop(admin, name)


def test_052_053_054_on_legacy_v1_fixture_twice(test_db_url):
    name, dsn, admin = _recreate(test_db_url, "legacy")
    try:
        all_files = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
        v1_files = [f for f in all_files if int(f.name.split("_", 1)[0]) <= 40]
        pre_p1_files = [f for f in all_files if 41 <= int(f.name.split("_", 1)[0]) <= 51]
        with psycopg.connect(dsn) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL DEFAULT '',
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC')
                )
                """
            )
            for f in v1_files:
                sql = f.read_text(encoding="utf-8").lstrip("\ufeff")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (f.name, migrate._sha256_text(sql)))
            conn.commit()
        with psycopg.connect(dsn) as conn:
            conn.execute((ROOT / "tests" / "fixtures" / "v1_snapshot.sql").read_text(encoding="utf-8"))
            conn.commit()
        with psycopg.connect(dsn) as conn:
            for f in pre_p1_files:
                sql = f.read_text(encoding="utf-8").lstrip("\ufeff")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (f.name, migrate._sha256_text(sql)))
            conn.commit()

        # Add pre-052 edge cases: colliding clients, all 7 v2 stages, work types, [tag] notes, and existing QC checklist.
        with psycopg.connect(dsn) as conn:
            c_north = conn.execute("SELECT id FROM clients WHERE company_name = 'Northline Studio'").fetchone()[0]
            c_dup = conn.execute("INSERT INTO clients (company_name, status) VALUES ('Northline Media', 'active') RETURNING id").fetchone()[0]
            c_short = conn.execute("INSERT INTO clients (company_name, status) VALUES ('X', 'active') RETURNING id").fetchone()[0]
            proj_id = conn.execute("INSERT INTO projects (client_id, title) VALUES (%s, 'Legacy Production') RETURNING id", (c_north,)).fetchone()[0]
            proj_dup = conn.execute("INSERT INTO projects (client_id, title) VALUES (%s, 'Second Client Proj') RETURNING id", (c_dup,)).fetchone()[0]

            stages_and_types = [
                ("footage_received", "YouTube Video", "Intro cut [urgent] [q4_launch] [!!!]"),
                ("rough_cut", "", "Rough pass [urgent]"),
                ("sound_color", "Shorts Pack", "Audio polish"),
                ("internal_qc", "Demo", "QC in progress"),
                ("client_review", "Thumbnail", "Sent to client"),
                ("revisions", "CustomLegacyType", "Round 1 tweaks"),
                ("final_delivery", None, "Done"),
            ]
            deliv_ids: dict[str, int] = {}
            for idx, (st, dtype, notes) in enumerate(stages_and_types):
                did = conn.execute(
                    """
                    INSERT INTO deliverables (project_id, client_id, title, deliverable_type, stage, brief_notes, due_at, created_at)
                    VALUES (%s, %s, %s, COALESCE(%s, 'YouTube Video'), %s, %s, NOW() + INTERVAL '2 days', NOW() + (%s || ' minutes')::interval)
                    RETURNING id
                    """,
                    (proj_id, c_north, f"D-{st}", dtype, st, notes, str(idx)),
                ).fetchone()[0]
                if dtype is None:
                    # Simulate NULL or blank deliverable_type if present
                    conn.execute("UPDATE deliverables SET deliverable_type = '' WHERE id = %s", (did,))
                deliv_ids[st] = did

            # Also test a sound_color Long-form deliverable to verify "Rough cut" ticked & "Sound & color" open
            sc_long_id = conn.execute(
                """
                INSERT INTO deliverables (project_id, client_id, title, deliverable_type, stage, due_at, created_at)
                VALUES (%s, %s, 'D-sound_color-long', 'YouTube Video', 'sound_color', NOW() + INTERVAL '2 days', NOW() + '10 minutes'::interval)
                RETURNING id
                """,
                (proj_id, c_north),
            ).fetchone()[0]

            # Pre-existing QC checklist item on internal_qc must be preserved untouched
            conn.execute(
                "INSERT INTO deliverable_checklist_items (deliverable_id, pass_no, label, is_required, revision_round) VALUES (%s, 1, 'Existing QC check', TRUE, 0)",
                (deliv_ids["internal_qc"],),
            )
            conn.execute(
                "INSERT INTO deliverables (project_id, client_id, title, stage, due_at) VALUES (%s, %s, 'Other Client Video', 'rough_cut', NOW() + INTERVAL '1 day')",
                (proj_dup, c_dup),
            )
            conn.execute("UPDATE employees SET weekly_capacity_hours = 48.00 WHERE employee_code = 'SZ-004'")
            conn.commit()
            assert c_short > 0

        applied = migrate.run_migrations(dsn)
        assert "052_work_status_v3.sql" in applied
        assert "053_work_types_checklists.sql" in applied
        assert "054_time_capacity_v3.sql" in applied
        assert migrate.run_migrations(dsn) == []
        assert migrate.run_migrations(dsn, check_only=True) == []
        _assert_phase1_schema_and_seeds(dsn)

        with psycopg.connect(dsn, autocommit=True) as conn:
            # 1. Stage -> Status backfill across all 7 v2 stages
            rows = dict(
                conn.execute("SELECT stage, status FROM deliverables WHERE client_id = %s", (c_north,)).fetchall()
            )
            assert rows == {
                "footage_received": "to_do",
                "rough_cut": "in_progress",
                "sound_color": "in_progress",
                "internal_qc": "in_review",
                "client_review": "delivered",
                "revisions": "in_revision",
                "final_delivery": "completed",
            }

            # 2. Client task_prefix deterministic & collision-free (including blank '   ' and 'X')
            prefixes = conn.execute("SELECT id, company_name, task_prefix FROM clients ORDER BY id").fetchall()
            seen_prefixes = [r[2] for r in prefixes]
            assert len(seen_prefixes) == len(set(seen_prefixes))
            assert all(p and 2 <= len(p) <= 12 and p.isupper() and p.isalnum() for p in seen_prefixes), prefixes

            # 3. Deliverable seq ordered per client
            seqs_north = [
                r[0]
                for r in conn.execute(
                    "SELECT seq FROM deliverables WHERE client_id = %s ORDER BY created_at ASC, id ASC",
                    (c_north,),
                ).fetchall()
            ]
            assert seqs_north == [1, 2, 3, 4, 5, 6, 7, 8]
            seqs_dup = [
                r[0] for r in conn.execute("SELECT seq FROM deliverables WHERE client_id = %s", (c_dup,)).fetchall()
            ]
            assert seqs_dup == [1]

            # 4. Tags backfilled safely from [tag] tokens
            tag_slugs = {r[0] for r in conn.execute("SELECT slug FROM tags").fetchall()}
            assert {"urgent", "q4_launch"}.issubset(tag_slugs)
            d_tags = {
                r[0]
                for r in conn.execute(
                    """
                    SELECT t.slug FROM deliverable_tags dt
                    JOIN tags t ON t.id = dt.tag_id
                    WHERE dt.deliverable_id = %s
                    """,
                    (deliv_ids["footage_received"],),
                ).fetchall()
            }
            assert d_tags == {"urgent", "q4_launch"}

            # 5. Work types backfilled accurately
            wt_by_stage = dict(
                conn.execute("SELECT stage, work_type_key FROM deliverables WHERE client_id = %s", (c_north,)).fetchall()
            )
            assert wt_by_stage["footage_received"] == "long_form"
            assert wt_by_stage["rough_cut"] == "long_form"
            assert wt_by_stage["sound_color"] == "short_form"
            assert wt_by_stage["internal_qc"] == "demo_video"
            assert wt_by_stage["client_review"] == "thumbnail_pack"
            assert wt_by_stage["revisions"] == "long_form"
            assert wt_by_stage["final_delivery"] == "long_form"

            # 6. Checklists backfilled per section 3.2 without overwriting internal_qc or final_delivery
            iqc_labels = [
                r[0]
                for r in conn.execute(
                    "SELECT label FROM deliverable_checklist_items WHERE deliverable_id = %s",
                    (deliv_ids["internal_qc"],),
                ).fetchall()
            ]
            assert iqc_labels == ["Existing QC check"]
            assert conn.execute(
                "SELECT COUNT(*) FROM deliverable_checklist_items WHERE deliverable_id = %s",
                (deliv_ids["final_delivery"],),
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM deliverable_checklist_items WHERE deliverable_id = %s",
                (deliv_ids["footage_received"],),
            ).fetchone()[0] == 8
            rough_item = conn.execute(
                "SELECT checked_at FROM deliverable_checklist_items WHERE deliverable_id = %s AND label = 'Rough cut'",
                (deliv_ids["rough_cut"],),
            ).fetchone()
            assert rough_item is not None and rough_item[0] is None
            sc_items = conn.execute(
                "SELECT label, checked_at FROM deliverable_checklist_items WHERE deliverable_id = %s",
                (deliv_ids["sound_color"],),
            ).fetchall()
            assert len(sc_items) == 6  # Short form checklist
            sc_long_items = dict(
                conn.execute(
                    "SELECT label, checked_at FROM deliverable_checklist_items WHERE deliverable_id = %s",
                    (sc_long_id,),
                ).fetchall()
            )
            assert sc_long_items["Rough cut"] is not None
            assert sc_long_items["Sound & color"] is None

            # 7. Employee capacity seeded from weekly_capacity_hours (Friday=4 is 0)
            cap_sz4 = dict(
                conn.execute(
                    """
                    SELECT ec.weekday, ec.minutes
                    FROM employee_capacity ec
                    JOIN employees e ON e.id = ec.employee_id
                    WHERE e.employee_code = 'SZ-004'
                    """
                ).fetchall()
            )
            assert cap_sz4 == {0: 480, 1: 480, 2: 480, 3: 480, 4: 0, 5: 480, 6: 480}
    finally:
        _drop(admin, name)


@pytest.mark.skipif(shutil.which("psql") is None and not os.environ.get("CI"), reason="psql client not installed")
def test_dml_role_privileges_on_phase1_tables(test_db_url):
    """Apply scripts/setup_dml_role.sql and verify least-privilege DML role on Phase 1 objects (including TCP if reachable)."""
    name, dsn, admin = _recreate(test_db_url, "dml")
    role, password = "sz_p1_dml_test_role", "P1-Dml-Role-Pass-012345"
    env = {**os.environ, "APP_DB_USER": role, "APP_DB_PASSWORD": password}
    try:
        migrate.run_migrations(dsn)
        subprocess.run(
            ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(ROOT / "scripts" / "setup_dml_role.sql"), dsn],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        parsed = urlparse(dsn)
        # Prefer explicit TCP localhost if available, else reuse parsed netloc
        app_dsn = urlunparse(parsed._replace(netloc=f"{quote(role, safe='')}:{quote(password, safe='')}@{parsed.hostname or 'localhost'}:{parsed.port or 5432}"))
        try:
            test_conn = psycopg.connect(app_dsn, autocommit=True)
            test_conn.close()
        except psycopg.OperationalError:
            # Fallback to TCP host=127.0.0.1 if socket path auth differed
            tcp_dsn = f"postgresql://{quote(role, safe='')}:{quote(password, safe='')}@127.0.0.1:{parsed.port or 5432}/{name}"
            app_dsn = tcp_dsn

        with psycopg.connect(app_dsn, autocommit=True) as conn:
            for table in (
                "work_statuses", "status_transition_rules", "tags", "deliverable_tags", "internal_task_tags",
                "work_types", "subtask_types", "employee_capacity", "capacity_overrides",
                "clients", "deliverables", "deliverable_subtasks", "timesheet_weeks", "time_entries",
            ):
                for priv in ("SELECT", "INSERT", "UPDATE"):
                    assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, priv)).fetchone()[0], (table, priv)

            # Financial / time history must NOT grant DELETE to runtime role
            for no_del in ("time_entries", "timesheet_weeks", "audit_log"):
                assert not conn.execute("SELECT has_table_privilege(%s, %s, 'DELETE')", (role, no_del)).fetchone()[0], no_del
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"DELETE FROM {no_del}")

            # Non-financial Phase 1 tables allow DELETE and normal DML + triggers
            c_id = conn.execute(
                "INSERT INTO clients (company_name, status) VALUES ('DML Client', 'active') RETURNING id"
            ).fetchone()[0]
            p_id = conn.execute(
                "INSERT INTO projects (client_id, title) VALUES (%s, 'DML Proj') RETURNING id", (c_id,)
            ).fetchone()[0]
            d_id = conn.execute(
                "INSERT INTO deliverables (project_id, client_id, title, due_at) VALUES (%s, %s, 'DML Deliv', NOW() + INTERVAL '1 day') RETURNING id",
                (p_id, c_id),
            ).fetchone()[0]
            tag_id = conn.execute(
                "INSERT INTO tags (name, slug) VALUES ('DML Tag', 'dml-tag') RETURNING id"
            ).fetchone()[0]
            conn.execute("INSERT INTO deliverable_tags (deliverable_id, tag_id) VALUES (%s, %s)", (d_id, tag_id))
            conn.execute("DELETE FROM deliverable_tags WHERE deliverable_id = %s AND tag_id = %s", (d_id, tag_id))

            # DDL blocked
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("CREATE TABLE sz_p1_ddl_probe (id INT)")
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM "{role}"')
            conn.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM "{role}"')
            conn.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{name}" FROM "{role}"')
            conn.execute(f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}"')
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')
        _drop(admin, name)


def test_runtime_role_flag_mode_covers_phase1_tables(test_db_url):
    if not _runtime_role_enabled():
        pytest.skip("runs in the TEST_RUNTIME_DB_ROLE=1 suite")
    role = os.environ.get("TEST_RUNTIME_DB_USER", "sz_runtime_test")
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        for table in ("work_statuses", "work_types", "subtask_types", "employee_capacity", "capacity_overrides", "timesheet_weeks"):
            assert conn.execute("SELECT has_table_privilege(%s, %s, 'INSERT')", (role, table)).fetchone()[0], table
        assert not conn.execute("SELECT has_table_privilege(%s, 'timesheet_weeks', 'DELETE')", (role,)).fetchone()[0]
        assert not conn.execute("SELECT has_table_privilege(%s, 'time_entries', 'DELETE')", (role,)).fetchone()[0]


def test_phase1_settings_and_env_flag_registered():
    from app.settings_engine import IMMEDIATE_MODULE_SETTINGS, MODULE_DEFAULTS, unclassified_module_settings, validate_module_settings

    assert unclassified_module_settings() == set()
    for key in ("auto_timer", "auto_assign", "stale_hours"):
        assert ("production", key) in IMMEDIATE_MODULE_SETTINGS
        assert key in MODULE_DEFAULTS["production"]
    cleaned = validate_module_settings("production", {"auto_timer": False, "auto_assign": True, "stale_hours": {"in_progress": 6}})
    assert cleaned == {"auto_timer": False, "auto_assign": True, "stale_hours": {"in_progress": 6}}
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "BOARD_STATUS_MODEL=legacy" in env_example
