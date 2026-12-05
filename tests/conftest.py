"""Pytest fixtures for StoryZenic Digital ERP (isolated test database)."""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

from app import create_app
from app.db import init_pool
from migrate import run_migrations
from seed import run_seed


def _get_test_db_url() -> str:
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    base = os.environ.get(
        "DATABASE_URL",
        "postgresql://storyzenic:storyzenic_dev_pass@localhost:5432/storyzenic_erp",
    )
    parsed = urlparse(base)
    return urlunparse(parsed._replace(path="/storyzenic_test"))


@pytest.fixture(scope="session")
def test_db_url() -> str:
    dsn = _get_test_db_url()
    parsed = urlparse(dsn)
    admin_dsn = urlunparse(parsed._replace(path="/postgres"))
    target_db = parsed.path.lstrip("/")

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (target_db,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{target_db}"')
            cur.execute(f'CREATE DATABASE "{target_db}"')

    run_migrations(dsn)
    run_seed(dsn, allow_demo=True)
    return dsn


@pytest.fixture(scope="session")
def app(test_db_url: str):
    flask_app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": test_db_url,
            "SESSION_COOKIE_SECURE": False,
            "DISABLE_IP_RATE_LIMIT": True,
        }
    )
    init_pool(test_db_url)
    return flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def get_csrf_from_html(html: str) -> str:
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if m:
        return m.group(1)
    raise AssertionError("CSRF token not found in HTML")


def login_as(client, email: str, password: str) -> str:
    client.get("/logout")
    page = client.get("/login")
    csrf = get_csrf_from_html(page.get_data(as_text=True))
    resp = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": csrf},
        follow_redirects=True,
    )
    assert resp.status_code == 200, f"Login failed for {email}: {resp.status_code}"
    return get_csrf_from_html(resp.get_data(as_text=True))
