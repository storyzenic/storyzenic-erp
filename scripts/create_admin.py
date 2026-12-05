#!/usr/bin/env python3
"""Production-safe CLI to bootstrap the initial Owner account (SZ-001).

Usage:
    python scripts/create_admin.py --email owner@yourcompany.com --name "Your Name"
    # Prompts securely for password (or reads ADMIN_INITIAL_PASSWORD env var if --from-env is passed).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row
from werkzeug.security import generate_password_hash

from migrate import get_database_url


def create_owner_account(email: str, full_name: str, password: str, database_url: str | None = None) -> int:
    email_clean = (email or "").strip().lower()
    if "@" not in email_clean or "." not in email_clean.split("@")[-1]:
        raise ValueError("A valid email address is required.")
    if len(password or "") < 12:
        raise ValueError("Owner password must be at least 12 characters long.")
    if not (full_name or "").strip():
        raise ValueError("Full name is required.")

    dsn = database_url or get_database_url()
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM designations WHERE code = 'owner'")
            desig = cur.fetchone()
            if not desig:
                raise RuntimeError("Designations table is not initialized. Run `python migrate.py` first.")
            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s", (email_clean,))
            if cur.fetchone():
                raise ValueError(f"User with email '{email_clean}' already exists.")
            pw_hash = generate_password_hash(password, method="scrypt")
            cur.execute(
                """
                INSERT INTO users (email, password_hash, full_name, designation_id, status)
                VALUES (%s, %s, %s, %s, 'active')
                RETURNING id
                """,
                (email_clean, pw_hash, full_name.strip(), desig["id"]),
            )
            uid = cur.fetchone()["id"]
            cur.execute(
                """
                INSERT INTO employees (user_id, employee_code, full_name, work_email, department, employment_type, attendance_mode)
                VALUES (%s, %s, %s, %s, 'Executive', 'in_house', 'remote')
                ON CONFLICT (employee_code) DO NOTHING
                """,
                (uid, f"SZ-OWNER-{uid}", full_name.strip(), email_clean),
            )
        conn.commit()
    return uid


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Create initial StoryZenic ERP Owner account")
    parser.add_argument("--email", required=True, help="Owner work email")
    parser.add_argument("--name", required=True, help="Owner full name")
    parser.add_argument("--from-env", action="store_true", help="Read password from ADMIN_INITIAL_PASSWORD env var")
    args = parser.parse_args()

    if args.from_env:
        pw = os.environ.get("ADMIN_INITIAL_PASSWORD", "")
    else:
        pw = getpass.getpass("Enter strong Owner password (>=12 chars): ")
        pw2 = getpass.getpass("Confirm password: ")
        if pw != pw2:
            print("Error: passwords do not match.", file=sys.stderr)
            return 1

    try:
        uid = create_owner_account(args.email, args.name, pw)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Created Owner account id={uid} email={args.email.strip().lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
