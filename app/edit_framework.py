"""Everything-editable framework (ERP v3 spec 06 section 6.4).

One PATCH pattern for every entity:

* an allow-list per entity (field -> validator, optional extra permission, minimum data scope, sensitivity);
* unknown or read-only fields answer 400;
* rights through ``app.permissions.decide(user, module, action, record)`` with the role's scope (all / team / own);
* row access through ``app.entity_access.can_access_entity``;
* optimistic concurrency: the body carries the record's ``updated_at``; a stale value answers 409 with the current row;
* controlled fields need a ``reason`` (5+ characters);
* one audit row per save, written with ``cur=cur`` in the same transaction as the change.

Column names come only from the literal allow-lists below the callers (``EntitySpec.fields``), never from the request.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any, Callable

from flask import jsonify
from psycopg.types.json import Jsonb

from app.audit import log_audit
from app.db import db_cursor, query_all
from app.entity_access import can_access_entity
from app.permissions import SCOPE_RANK, decide
from app.safe_input import ValidationError, clean_text, sql_identifier

REASON_MIN_LEN = 5
HISTORY_LIMIT = 50
_ISO_FRACTION_RE = re.compile(r"T\d{2}:\d{2}:\d{2}\.\d+")


class EditError(Exception):
    """Refusal with an HTTP status, a stable machine code and optional extra JSON keys."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def response(self):
        return jsonify({"error": self.message, "code": self.code, **self.extra}), self.status


@dataclass(frozen=True)
class FieldSpec:
    validate: Callable[[Any, dict[str, Any]], Any]
    permission: tuple[str, str] | None = None
    min_scope: str = "own"
    controlled: bool = False
    controlled_if: Callable[[dict[str, Any]], bool] | None = None


@dataclass(frozen=True)
class EntitySpec:
    entity_type: str
    table: str
    module: str
    fields: dict[str, FieldSpec]
    action: str = "edit"
    access_type: str | None = None
    scope_record: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # (cur, row, changes, cleaned_request, user) -> final column changes; may raise EditError.
    finalize: Callable[[Any, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    # (cur, old_row, new_row, changed_columns, reason) -> None; runs inside the same transaction.
    after_update: Callable[[Any, dict[str, Any], dict[str, Any], list[str], str], None] | None = None
    response_key: str = "record"
    archivable: bool = False
    meta_keys: tuple[str, ...] = field(default=("updated_at", "reason"))


def jsonable(value: Any) -> Any:
    """JSON-safe copy with exact ISO timestamps (Flask's default provider drops microseconds)."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def parse_version(raw: Any) -> tuple[datetime, bool]:
    """Parse the client's `updated_at` (ISO 8601, or the RFC 822 form Flask emits). Returns (value, exact)."""
    if not isinstance(raw, str) or not raw.strip():
        raise EditError(400, "updated_at_required", "updated_at (the record version you edited) is required")
    text = raw.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        exact = bool(_ISO_FRACTION_RE.search(text))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            raise EditError(400, "updated_at_invalid", "updated_at must be an ISO 8601 timestamp") from None
        exact = False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed, exact


def versions_match(stored: Any, given: tuple[datetime, bool]) -> bool:
    if not isinstance(stored, datetime):
        return False
    value, exact = given
    stored_utc = stored.astimezone(timezone.utc) if stored.tzinfo else stored.replace(tzinfo=timezone.utc)
    value_utc = value.astimezone(timezone.utc)
    if exact:
        return stored_utc == value_utc
    return stored_utc.replace(microsecond=0) == value_utc.replace(microsecond=0)


def _same(old: Any, new: Any) -> bool:
    if isinstance(old, (int, Decimal, float)) and not isinstance(old, bool) and isinstance(new, (int, Decimal, float)) and not isinstance(new, bool):
        try:
            return Decimal(str(old)) == Decimal(str(new))
        except InvalidOperation:
            return False
    return old == new


def _db_value(value: Any) -> Any:
    return Jsonb(value) if isinstance(value, (dict, list)) else value


def field_allowed(user: dict[str, Any], spec: FieldSpec, scope: str) -> bool:
    if SCOPE_RANK.get(scope, 0) < SCOPE_RANK.get(spec.min_scope, 1):
        return False
    if spec.permission is not None and not decide(user, spec.permission[0], spec.permission[1]).allowed:
        return False
    return True


def _scope_record(spec: EntitySpec, row: dict[str, Any]) -> dict[str, Any]:
    return spec.scope_record(row) if spec.scope_record else row


def check_row_rights(spec: EntitySpec, row: dict[str, Any], entity_id: int, user: dict[str, Any], action: str | None = None):
    """Row access + module/scope decision; returns the Decision or raises EditError(403)."""
    if spec.access_type and not can_access_entity(user, spec.access_type, entity_id):
        raise EditError(403, "forbidden_scope", "Forbidden: record is outside your assigned scope")
    dec = decide(user, spec.module, action or spec.action, record=_scope_record(spec, row))
    if not dec.allowed:
        raise EditError(403, "forbidden", f"Forbidden: missing {spec.module}.{action or spec.action} for this record")
    return dec


def editable_fields(spec: EntitySpec, row: dict[str, Any], entity_id: int, user: dict[str, Any]) -> list[str]:
    """Fields the user may change on this row (the UI renders the rest as plain text)."""
    try:
        dec = check_row_rights(spec, row, entity_id, user)
    except EditError:
        return []
    if spec.archivable and row.get("archived_at") is not None:
        return []
    return sorted(name for name, fs in spec.fields.items() if field_allowed(user, fs, dec.scope))


def field_history(entity_type: str, entity_id: int, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
    rows = query_all(
        """
        SELECT action, actor_email, old_data, new_data, created_at
        FROM audit_log
        WHERE entity_type = %s AND entity_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT %s
        """,
        (entity_type, str(entity_id), limit),
    )
    return [jsonable(r) for r in rows]


def _clean_reason(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise EditError(400, "validation_error", "reason must be text", fields={"reason": "must be text"})
    return clean_text(raw, 500, keep_newlines=False).strip()


def patch_entity(spec: EntitySpec, entity_id: int, data: dict[str, Any], user: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Apply an allow-listed partial update. Raises EditError for every refusal."""
    body = dict(data)
    version_raw = body.pop("updated_at", None)
    reason = _clean_reason(body.pop("reason", None))
    unknown = sorted(k for k in body if k not in spec.fields)
    if unknown:
        raise EditError(400, "unknown_fields", f"Unknown or read-only fields: {', '.join(unknown)}", fields=unknown)
    if not body:
        raise EditError(400, "no_changes", "No editable fields in the request body")
    version = parse_version(version_raw)
    table = sql_identifier(spec.table)

    with db_cursor(commit=True) as cur:
        cur.execute(f"SELECT * FROM {table} WHERE id = %s FOR UPDATE", (entity_id,))  # nosec B608  # table from a literal EntitySpec allow-list, see docs/security/SQL_REVIEW.md
        row = cur.fetchone()
        if not row:
            raise EditError(404, "not_found", f"{spec.entity_type.replace('_', ' ').capitalize()} not found")
        dec = check_row_rights(spec, row, entity_id, user)
        if spec.archivable and row.get("archived_at") is not None:
            raise EditError(409, "archived", "Archived records are read-only; restore it first", current=jsonable(row))
        denied = sorted(name for name in body if not field_allowed(user, spec.fields[name], dec.scope))
        if denied:
            raise EditError(403, "field_forbidden", f"Your role cannot change: {', '.join(denied)}", fields=denied)
        if not versions_match(row.get("updated_at"), version):
            raise EditError(409, "stale", "This record changed since you opened it; reload and try again", current=jsonable(row))

        cleaned: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for name, raw in body.items():
            try:
                cleaned[name] = spec.fields[name].validate(raw, row)
            except (ValidationError, ValueError, TypeError) as exc:
                errors[name] = str(exc) or "invalid value"
        if errors:
            raise EditError(400, "validation_error", "Some fields are invalid", fields=errors)

        changes = {k: v for k, v in cleaned.items() if not _same(row.get(k), v)}
        if spec.finalize is not None:
            changes = spec.finalize(cur, row, changes, cleaned, user)
        if not changes:
            return {"ok": True, spec.response_key: jsonable(row), "changed": []}, 200

        controlled = sorted(
            k for k in changes
            if k in spec.fields and (spec.fields[k].controlled or (spec.fields[k].controlled_if is not None and spec.fields[k].controlled_if(row)))
        )
        if controlled and len(reason) < REASON_MIN_LEN:
            raise EditError(400, "reason_required", f"A reason ({REASON_MIN_LEN}+ characters) is required to change: {', '.join(controlled)}", fields=controlled)

        columns = sorted(changes)
        set_sql = ", ".join(f"{sql_identifier(col)} = %s" for col in columns)
        cur.execute(
            f"UPDATE {table} SET {set_sql}, updated_at = NOW() WHERE id = %s RETURNING *",  # nosec B608  # table and columns from a literal EntitySpec allow-list, values bound, see docs/security/SQL_REVIEW.md
            (*[_db_value(changes[c]) for c in columns], entity_id),
        )
        updated = cur.fetchone()
        old_data = {c: jsonable(row.get(c)) for c in columns}
        new_data: dict[str, Any] = {c: jsonable(updated.get(c)) for c in columns}
        if reason:
            new_data["_reason"] = reason
        if controlled:
            new_data["_controlled"] = controlled
        log_audit(f"{spec.entity_type}_updated", spec.entity_type, entity_id, old_data=old_data, new_data=new_data, cur=cur)
        if spec.after_update is not None:
            spec.after_update(cur, row, updated, columns, reason)
    return {"ok": True, spec.response_key: jsonable(updated), "changed": columns}, 200


def set_archived(spec: EntitySpec, entity_id: int, user: dict[str, Any], *, archive: bool, data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Archive or restore a non-financial record (archived_at / archived_by), audited in the same transaction."""
    if not spec.archivable:
        raise EditError(400, "not_archivable", "This record type cannot be archived")
    unknown = sorted(k for k in data if k not in ("updated_at", "reason"))
    if unknown:
        raise EditError(400, "unknown_fields", f"Unknown fields: {', '.join(unknown)}", fields=unknown)
    version = parse_version(data["updated_at"]) if data.get("updated_at") is not None else None
    reason = _clean_reason(data.get("reason"))
    table = sql_identifier(spec.table)
    with db_cursor(commit=True) as cur:
        cur.execute(f"SELECT * FROM {table} WHERE id = %s FOR UPDATE", (entity_id,))  # nosec B608  # table from a literal EntitySpec allow-list, see docs/security/SQL_REVIEW.md
        row = cur.fetchone()
        if not row:
            raise EditError(404, "not_found", f"{spec.entity_type.replace('_', ' ').capitalize()} not found")
        check_row_rights(spec, row, entity_id, user)
        if version is not None and not versions_match(row.get("updated_at"), version):
            raise EditError(409, "stale", "This record changed since you opened it; reload and try again", current=jsonable(row))
        is_archived = row.get("archived_at") is not None
        if archive and is_archived:
            raise EditError(409, "already_archived", "Already archived", current=jsonable(row))
        if not archive and not is_archived:
            raise EditError(409, "not_archived", "Not archived", current=jsonable(row))
        if archive:
            cur.execute(
                f"UPDATE {table} SET archived_at = NOW(), archived_by = %s, updated_at = NOW() WHERE id = %s RETURNING *",  # nosec B608  # table from a literal EntitySpec allow-list, see docs/security/SQL_REVIEW.md
                (user["id"], entity_id),
            )
        else:
            cur.execute(
                f"UPDATE {table} SET archived_at = NULL, archived_by = NULL, updated_at = NOW() WHERE id = %s RETURNING *",  # nosec B608  # table from a literal EntitySpec allow-list, see docs/security/SQL_REVIEW.md
                (entity_id,),
            )
        updated = cur.fetchone()
        log_audit(
            f"{spec.entity_type}_{'archived' if archive else 'restored'}",
            spec.entity_type,
            entity_id,
            old_data={"archived_at": jsonable(row.get("archived_at"))},
            new_data={"archived_at": jsonable(updated.get("archived_at")), **({"_reason": reason} if reason else {})},
            cur=cur,
        )
    return {"ok": True, spec.response_key: jsonable(updated)}, 200


# ---------------------------------------------------------------------------
# Reusable validators
# ---------------------------------------------------------------------------

def v_text(min_len: int, max_len: int, *, multiline: bool = False) -> Callable[[Any, dict[str, Any]], str]:
    def check(value: Any, _row: dict[str, Any]) -> str:
        if not isinstance(value, str):
            raise ValidationError("must be text")
        text = clean_text(value, max_len + 1, keep_newlines=multiline).strip()
        if len(text) < min_len or len(text) > max_len:
            raise ValidationError(f"must be {min_len} to {max_len} characters")
        return text

    return check


def v_choice(choices: tuple[str, ...]) -> Callable[[Any, dict[str, Any]], str]:
    def check(value: Any, _row: dict[str, Any]) -> str:
        if not isinstance(value, str) or value.strip().lower() not in choices:
            raise ValidationError(f"must be one of {', '.join(choices)}")
        return value.strip().lower()

    return check


def v_int(lo: int, hi: int, *, nullable: bool = False) -> Callable[[Any, dict[str, Any]], int | None]:
    def check(value: Any, _row: dict[str, Any]) -> int | None:
        if value is None and nullable:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValidationError("must be a whole number")
        try:
            iv = int(str(value).strip())
        except ValueError:
            raise ValidationError("must be a whole number") from None
        if iv < lo or iv > hi:
            raise ValidationError(f"must be between {lo} and {hi}")
        return iv

    return check


def v_decimal(lo: Decimal, hi: Decimal, places: int = 2) -> Callable[[Any, dict[str, Any]], Decimal]:
    quant = Decimal(1).scaleb(-places)

    def check(value: Any, _row: dict[str, Any]) -> Decimal:
        if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
            raise ValidationError("must be a number")
        try:
            dv = Decimal(str(value).strip())
        except InvalidOperation:
            raise ValidationError("must be a number") from None
        if not dv.is_finite() or dv < lo or dv > hi:
            raise ValidationError(f"must be between {lo} and {hi}")
        return dv.quantize(quant)

    return check


def v_bool(value: Any, _row: dict[str, Any]) -> bool:
    if not isinstance(value, bool):
        raise ValidationError("must be true or false")
    return value
