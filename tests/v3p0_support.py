"""Shared helpers for the ERP v3 Phase 0 tests (QUICK_WINS_V3)."""
from __future__ import annotations

import contextlib
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row

OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
ACCOUNTS = ("accounts@storyzenic.com", "Accounts!2026")
PM = ("pm@storyzenic.com", "PM!2026")
EDITOR = ("editor@storyzenic.com", "Editor!2026")
EDITOR2 = ("editor2@storyzenic.com", "Editor!2026")
BD = ("bd@storyzenic.com", "BD!2026")


def connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row)


def one(dsn: str, sql: str, params: tuple = ()) -> dict[str, Any] | None:
    with connect(dsn) as conn:
        return conn.execute(sql, params).fetchone()


def all_rows(dsn: str, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with connect(dsn) as conn:
        return conn.execute(sql, params).fetchall()


def run(dsn: str, sql: str, params: tuple = ()) -> None:
    with connect(dsn) as conn:
        conn.execute(sql, params)


def user_id(dsn: str, email: str) -> int:
    return int(one(dsn, "SELECT id FROM users WHERE email = %s", (email,))["id"])


def employee_id(dsn: str, email: str) -> int:
    return int(one(dsn, "SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (email,))["id"])


@contextlib.contextmanager
def grant(dsn: str, email: str, module: str, actions: tuple[str, ...], scope: str) -> Iterator[None]:
    """Temporary per-user permission override (removed afterwards so other tests see the seeded roles)."""
    uid = user_id(dsn, email)
    owner = user_id(dsn, OWNER[0])
    with connect(dsn) as conn:
        for action in actions:
            conn.execute(
                """
                INSERT INTO user_permission_overrides (user_id, module_key, action, effect, data_scope, reason, granted_by)
                VALUES (%s, %s, %s, 'grant', %s, 'v3 phase 0 test grant', %s)
                ON CONFLICT (user_id, module_key, action) DO UPDATE SET effect = 'grant', data_scope = EXCLUDED.data_scope
                """,
                (uid, module, action, scope, owner),
            )
        conn.execute("UPDATE users SET permissions_version = permissions_version + 1 WHERE id = %s", (uid,))
    try:
        yield
    finally:
        with connect(dsn) as conn:
            conn.execute(
                "DELETE FROM user_permission_overrides WHERE user_id = %s AND module_key = %s AND action = ANY(%s)",
                (uid, module, list(actions)),
            )
            conn.execute("UPDATE users SET permissions_version = permissions_version + 1 WHERE id = %s", (uid,))


@contextlib.contextmanager
def manager_link(dsn: str, report_email: str, manager_email: str) -> Iterator[None]:
    report = employee_id(dsn, report_email)
    manager = employee_id(dsn, manager_email)
    before = one(dsn, "SELECT manager_employee_id FROM employees WHERE id = %s", (report,))["manager_employee_id"]
    run(dsn, "UPDATE employees SET manager_employee_id = %s WHERE id = %s", (manager, report))
    try:
        yield
    finally:
        run(dsn, "UPDATE employees SET manager_employee_id = %s WHERE id = %s", (before, report))


def audit_rows(dsn: str, entity_type: str, entity_id: int, action: str | None = None) -> list[dict[str, Any]]:
    if action:
        return all_rows(
            dsn,
            "SELECT * FROM audit_log WHERE entity_type = %s AND entity_id = %s AND action = %s ORDER BY id",
            (entity_type, str(entity_id), action),
        )
    return all_rows(dsn, "SELECT * FROM audit_log WHERE entity_type = %s AND entity_id = %s ORDER BY id", (entity_type, str(entity_id)))
