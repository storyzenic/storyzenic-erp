#!/usr/bin/env python3
"""Re-encrypt every vault ciphertext under the current primary key (R-A-15).

Usage:
    python scripts/reencrypt_vault.py            # dry run: report how many rows still need the fallback keys
    python scripts/reencrypt_vault.py --apply    # rewrite them with the primary key
    python scripts/reencrypt_vault.py --verify   # exit 1 unless every row decrypts with the primary key ALONE

After --verify succeeds, set INTEGRATION_ENCRYPTION_DROP_LEGACY=1 (and drop INTEGRATION_ENCRYPTION_PREVIOUS_KEYS) to retire
the legacy decrypt fallbacks.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from cryptography.fernet import Fernet, InvalidToken  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from psycopg import sql  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from app import crypto_vault as cv  # noqa: E402

TARGETS = (
    ("integration_connections", "credentials_encrypted", cv.PURPOSE_CREDENTIALS, ""),
    ("calendar_external_feeds", "feed_url_encrypted", cv.PURPOSE_CREDENTIALS, ""),
    ("devices", "comm_key_encrypted", cv.PURPOSE_CREDENTIALS, ""),
    ("users", "totp_secret_encrypted", cv.PURPOSE_TOTP, ""),
    ("users", "totp_pending_secret_encrypted", cv.PURPOSE_TOTP, ""),
    ("employees", "bank_account_number", cv.PURPOSE_BANK_PII, cv._SENSITIVE_PREFIX),
    ("employees", "bank_routing_number", cv.PURPOSE_BANK_PII, cv._SENSITIVE_PREFIX),
    ("employees", "wallet_number", cv.PURPOSE_BANK_PII, cv._SENSITIVE_PREFIX),
)


TOTP_COLUMNS = {("users", "totp_secret_encrypted"), ("users", "totp_pending_secret_encrypted")}


def primary_only(purpose: str) -> Fernet:
    primary = (os.getenv("INTEGRATION_ENCRYPTION_KEY") or "").strip()
    return cv._fernets_for(primary, purpose, cv._deployment_salt(), True)[0]


def _decrypt_with(fernet: Fernet, token: str) -> bytes | None:
    try:
        return fernet.decrypt(token.encode("utf-8"))
    except InvalidToken:
        return None


def _decrypt_any(purpose: str, token: str) -> tuple[bytes | None, bool]:
    """Return (plaintext, primary_only). primary_only is False when a fallback key was required."""
    primary = _decrypt_with(primary_only(purpose), token)
    if primary is not None:
        return primary, True
    try:
        plain = cv._derive_fernet(purpose).decrypt(token.encode("utf-8"))
    except InvalidToken:
        return None, False
    return plain, False


def _totp_is_bound(plaintext: bytes, user_id: int) -> bool:
    try:
        data = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and str(data.get("uid", "")) == str(user_id)


def _bind_totp(plaintext: bytes, user_id: int, purpose: str) -> str:
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("TOTP blob is not an object")
    data["uid"] = user_id
    return cv.encrypt_credentials(data, purpose=purpose)


def _empty_stats() -> dict[str, int]:
    return {"rows": 0, "primary": 0, "fallback": 0, "undecryptable": 0, "rewritten": 0}


def _rewrite_token(token: str, purpose: str, prefix: str, stats: dict[str, int], apply: bool, bind_user_id: int | None) -> str | None:
    """Return the replacement stored value when apply rewrote it, else None. Mutates stats."""
    body = token
    if prefix:
        if not token.startswith(prefix):
            return None
        body = token[len(prefix):]
    stats["rows"] += 1
    plain, on_primary = _decrypt_any(purpose, body)
    if plain is None:
        stats["undecryptable"] += 1
        return None
    needs_bind = bind_user_id is not None and not _totp_is_bound(plain, bind_user_id)
    if on_primary and not needs_bind:
        stats["primary"] += 1
        return None
    stats["fallback"] += 1
    if not apply:
        return None
    try:
        if bind_user_id is not None:
            fresh = _bind_totp(plain, bind_user_id, purpose)
        else:
            fresh = prefix + cv._derive_fernet(purpose).rotate(body.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        stats["undecryptable"] += 1
        stats["fallback"] -= 1
        return None
    stats["rewritten"] += 1
    return fresh if bind_user_id is not None else fresh


def _walk_payload(value, stats: dict[str, int], apply: bool):
    if isinstance(value, dict):
        out = {}
        changed = False
        for key, item in value.items():
            new_item, item_changed = _walk_payload(item, stats, apply)
            out[key] = new_item
            changed = changed or item_changed
        return out, changed
    if isinstance(value, list):
        out = []
        changed = False
        for item in value:
            new_item, item_changed = _walk_payload(item, stats, apply)
            out.append(new_item)
            changed = changed or item_changed
        return out, changed
    if isinstance(value, str) and value.startswith(cv._SENSITIVE_PREFIX):
        fresh = _rewrite_token(value, cv.PURPOSE_BANK_PII, cv._SENSITIVE_PREFIX, stats, apply, None)
        if fresh is None:
            return value, False
        return fresh, True
    return value, False


def process(conn: psycopg.Connection, apply: bool) -> dict[str, dict[str, int]]:
    report: dict[str, dict[str, int]] = {}
    with conn.cursor() as cur:
        for table, column, purpose, prefix in TARGETS:
            cur.execute("SELECT to_regclass(%s) AS t", (f"public.{table}",))
            if not cur.fetchone()["t"]:
                continue
            cur.execute(
                "SELECT 1 AS ok FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
                (table, column),
            )
            if not cur.fetchone():
                continue
            cur.execute(
                sql.SQL("SELECT id, {col} AS token FROM {tbl} WHERE {col} <> ''").format(col=sql.Identifier(column), tbl=sql.Identifier(table))
            )
            stats = _empty_stats()
            bind = (table, column) in TOTP_COLUMNS
            for row in cur.fetchall():
                fresh = _rewrite_token(row["token"] or "", purpose, prefix, stats, apply, row["id"] if bind else None)
                if apply and fresh is not None:
                    cur.execute(
                        sql.SQL("UPDATE {tbl} SET {col} = %s WHERE id = %s").format(col=sql.Identifier(column), tbl=sql.Identifier(table)),
                        (fresh, row["id"]),
                    )
            report[f"{table}.{column}"] = stats
        cur.execute("SELECT to_regclass('public.approvals') AS t")
        if cur.fetchone()["t"]:
            cur.execute("SELECT id, payload_json FROM approvals WHERE payload_json::text LIKE %s", ("%enc:v1:%",))
            stats = _empty_stats()
            for row in cur.fetchall():
                rewritten, changed = _walk_payload(row["payload_json"], stats, apply)
                if apply and changed:
                    cur.execute("UPDATE approvals SET payload_json = %s WHERE id = %s", (Jsonb(rewritten), row["id"]))
            report["approvals.payload_json"] = stats
    return report


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="rewrite rows that still depend on fallback keys")
    parser.add_argument("--verify", action="store_true", help="exit non-zero unless the primary key alone decrypts everything")
    args = parser.parse_args()
    dsn = os.getenv("MIGRATE_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        print("DATABASE_URL (or MIGRATE_DATABASE_URL) is required.", file=sys.stderr)
        return 2
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        report = process(conn, apply=args.apply)
        if args.apply:
            conn.commit()
    pending = 0
    for name, stats in report.items():
        print(f"{name}: {stats}")
        pending += stats["fallback"] - stats["rewritten"] + stats["undecryptable"]
    if args.verify and pending:
        print(f"{pending} value(s) still need fallback keys or cannot be decrypted; do not drop the legacy keys yet.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
