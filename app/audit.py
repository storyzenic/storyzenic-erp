"""Immutable audit logging and notification helpers."""
from __future__ import annotations

from typing import Any

from flask import g, has_request_context, request
from psycopg.types.json import Jsonb

from app.db import db_cursor, query_one


def log_audit(
    action: str,
    entity_type: str,
    entity_id: str | int = "",
    old_data: dict[str, Any] | None = None,
    new_data: dict[str, Any] | None = None,
    source: str = "web",
    actor_id: int | None = None,
    actor_email: str | None = None,
    commit: bool = True,
    cur: Any = None,
) -> None:
    if actor_id is None and has_request_context():
        user = getattr(g, "current_user", None)
        if user:
            actor_id = user["id"]
            actor_email = user["email"]
    if actor_id is not None and not actor_email and has_request_context():
        user = getattr(g, "current_user", None)
        if user and user["id"] == actor_id:
            actor_email = user["email"]
    if actor_id is not None and not actor_email:
        found = query_one("SELECT email FROM users WHERE id = %s", (actor_id,))
        actor_email = found["email"] if found else None
    ip_addr = request.remote_addr or "" if has_request_context() else ""
    email = actor_email or "system"

    sql = """
        INSERT INTO audit_log (actor_id, actor_email, action, entity_type, entity_id, old_data, new_data, ip_address, source)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    params = (
        actor_id,
        email,
        action,
        entity_type,
        str(entity_id) if entity_id is not None else "",
        Jsonb(old_data) if old_data is not None else None,
        Jsonb(new_data) if new_data is not None else None,
        ip_addr,
        source,
    )
    if cur is not None:
        cur.execute(sql, params)
        return

    with db_cursor(commit=commit) as _cur:
        _cur.execute(sql, params)


def push_notification(
    title: str,
    body: str = "",
    link: str = "",
    severity: str = "info",
    user_id: int | None = None,
    role_code: str | None = None,
    commit: bool = True,
) -> None:
    with db_cursor(commit=commit) as cur:
        cur.execute(
            """
            INSERT INTO notifications (user_id, role_code, title, body, link, severity)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (user_id, role_code, title, body, link, severity),
        )
