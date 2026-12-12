"""Dedupe receipts for webhooks whose effects span several transactions.

Handlers that apply everything in one transaction insert their receipt in that transaction and do not need this.
The others claim the receipt first ('processing'), and only a clean finish makes it 'processed'. A failed attempt is
released ('failed') and an abandoned one expires, so the provider's retry is processed instead of being acknowledged
as a duplicate and lost.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from psycopg.types.json import Jsonb

from app.db import db_cursor

CLAIM_EXPIRES_SECONDS = 300
NEW, RETRY, DUPLICATE, BUSY = "new", "retry", "duplicate", "busy"


def _claim(provider: str, key: str, event_type: str, payload: dict[str, Any]) -> tuple[str, int | None]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO webhook_idempotency_events AS w (provider, idempotency_key, event_type, payload_json, status, created_at)
            VALUES (%s, %s, %s, %s, 'processing', NOW())
            ON CONFLICT (provider, idempotency_key) DO UPDATE SET status = 'processing', created_at = NOW()
                WHERE w.status = 'failed' OR (w.status = 'processing' AND w.created_at < NOW() - make_interval(secs => %s))
            RETURNING id, (xmax = 0) AS inserted
            """,
            (provider, key, event_type, Jsonb(payload), CLAIM_EXPIRES_SECONDS),
        )
        row = cur.fetchone()
        if row:
            return (NEW if row["inserted"] else RETRY), row["id"]
        cur.execute("SELECT status FROM webhook_idempotency_events WHERE provider = %s AND idempotency_key = %s", (provider, key))
        held = cur.fetchone()
        return (BUSY if held and held["status"] == "processing" else DUPLICATE), None


@contextmanager
def webhook_receipt(provider: str, key: str, event_type: str, payload: dict[str, Any]) -> Iterator[str]:
    """Yield 'new' or 'retry' (process it), 'duplicate' (already done) or 'busy' (another delivery is processing it now)."""
    state, receipt_id = _claim(provider, key, event_type, payload)
    outcome = "failed"
    try:
        yield state
        outcome = "processed"
    finally:
        if receipt_id is not None:
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE webhook_idempotency_events SET status = %s WHERE id = %s AND status = 'processing'", (outcome, receipt_id))
