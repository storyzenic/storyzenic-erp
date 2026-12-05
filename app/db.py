"""Database connection and query helpers using psycopg v3 (plain SQL, no ORM)."""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from flask import current_app, g
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

logger = logging.getLogger("storyzenic.db")

_pool: ConnectionPool | None = None
_pool_pid: int | None = None
_CONN_TX_DEPTH: dict[int, int] = {}


def init_pool(database_url: str | None = None) -> ConnectionPool:
    global _pool, _pool_pid
    dsn = database_url or os.environ.get(
        "DATABASE_URL",
        "postgresql://storyzenic:storyzenic_dev_pass@localhost:5432/storyzenic_erp",
    )
    if _pool is not None:
        try:
            _pool.close()
        except Exception as exc:
            logger.warning("Closing previous DB pool failed: %s", exc)
    _pool = ConnectionPool(
        conninfo=dsn,
        min_size=1,
        max_size=10,
        open=True,
        check=ConnectionPool.check_connection,
        kwargs={
            "row_factory": dict_row,
            "options": "-c statement_timeout=15000 -c lock_timeout=5000 -c timezone=UTC",
        },
    )
    _pool_pid = os.getpid()
    return _pool


def get_pool() -> ConnectionPool:
    global _pool, _pool_pid
    # Fork safety for gunicorn pre-fork workers: never share a parent PID's pool
    if _pool is None or _pool_pid != os.getpid():
        dsn = None
        try:
            dsn = current_app.config.get("DATABASE_URL")
        except RuntimeError:
            pass
        return init_pool(dsn)
    return _pool


def get_conn() -> psycopg.Connection:
    if "db_conn" not in g:
        g.db_conn = get_pool().getconn()
    return g.db_conn


def close_conn(_exc: BaseException | None = None) -> None:
    conn = g.pop("db_conn", None)
    if conn is not None:
        _CONN_TX_DEPTH.pop(id(conn), None)
        try:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
        except Exception as exc:
            logger.warning("Connection rollback during teardown failed: %s", exc)
        get_pool().putconn(conn)


@contextmanager
def db_cursor(commit: bool = False) -> Iterator[psycopg.Cursor]:
    conn = get_conn()
    conn_key = id(conn)
    depth = _CONN_TX_DEPTH.get(conn_key, 0)
    _CONN_TX_DEPTH[conn_key] = depth + 1
    sp_name = f"sz_sp_{depth}" if depth > 0 else None
    with conn.cursor() as cur:
        try:
            if sp_name:
                cur.execute(f"SAVEPOINT {sp_name}")
            yield cur
            if sp_name:
                cur.execute(f"RELEASE SAVEPOINT {sp_name}")
            elif commit:
                conn.commit()
        except Exception:
            if sp_name:
                try:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    cur.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    conn.rollback()
            else:
                conn.rollback()
            raise
        finally:
            if depth == 0:
                _CONN_TX_DEPTH.pop(conn_key, None)
            else:
                _CONN_TX_DEPTH[conn_key] = depth


def query_all(sql: str, params: tuple[Any, ...] | dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with db_cursor(commit=False) as cur:
        cur.execute(sql, params if params else None)
        return list(cur.fetchall())


def query_one(sql: str, params: tuple[Any, ...] | dict[str, Any] | None = None) -> dict[str, Any] | None:
    with db_cursor(commit=False) as cur:
        cur.execute(sql, params if params else None)
        return cur.fetchone()


def execute(sql: str, params: tuple[Any, ...] | dict[str, Any] | None = None, commit: bool = True) -> int:
    with db_cursor(commit=commit) as cur:
        cur.execute(sql, params if params else None)
        return cur.rowcount


def execute_returning(sql: str, params: tuple[Any, ...] | dict[str, Any] | None = None, commit: bool = True) -> dict[str, Any] | None:
    with db_cursor(commit=commit) as cur:
        cur.execute(sql, params if params else None)
        return cur.fetchone()
