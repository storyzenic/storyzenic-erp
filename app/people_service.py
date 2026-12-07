"""People Directory, Profiles, Re-Encoded Avatar Pipeline & Legacy Identity Migration."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, TimeoutError as FuturesTimeoutError
import hashlib
import io
import logging
import multiprocessing
import os
from pathlib import Path
import re
import threading

from flask import current_app, has_app_context
from PIL import Image, ImageOps, UnidentifiedImageError

from app.audit import log_audit
from app.crypto_vault import decrypt_sensitive_field, encrypt_sensitive_field
from app.db import db_cursor, query_all, query_one

MAX_AVATAR_UPLOAD_BYTES = 600 * 1024  # 600 KB multipart limit
MAX_AVATAR_OUTPUT_BYTES = 512 * 1024  # 512 KB DB & disk cap
MAX_IMAGE_PIXELS = 16_000_000
AVATAR_SIZE_PX = 512
AVATAR_DECODE_TIMEOUT_SEC = 3.0

_POOL_LOCK = threading.Lock()
_AVATAR_POOL: ProcessPoolExecutor | None = None


def _pool_warmup() -> bool:
    return True


def _get_avatar_pool() -> ProcessPoolExecutor:
    global _AVATAR_POOL
    with _POOL_LOCK:
        if _AVATAR_POOL is None:
            pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
            pool.submit(_pool_warmup).result(timeout=10.0)
            _AVATAR_POOL = pool
        return _AVATAR_POOL


def _reset_avatar_pool(old_pool: ProcessPoolExecutor) -> None:
    global _AVATAR_POOL
    with _POOL_LOCK:
        if _AVATAR_POOL is old_pool:
            _AVATAR_POOL = None
    try:
        for proc in list(getattr(old_pool, "_processes", {}).values()):
            proc.kill()
        old_pool.shutdown(wait=False, cancel_futures=True)
    except OSError as exc:
        logging.getLogger("storyzenic.people").debug("Avatar worker pool cleanup skipped: %s", exc)


class AvatarValidationError(ValueError):
    """Raised when an uploaded avatar fails magic-byte, decode, dimension, or size checks."""


def avatar_storage_dir() -> Path:
    raw = os.environ.get("AVATAR_STORAGE_DIR")
    if not raw and has_app_context():
        raw = current_app.config.get("AVATAR_STORAGE_DIR")
    return Path(raw or "/data/avatars")


def sniff_avatar_magic(raw_bytes: bytes) -> str | None:
    """Return 'image/jpeg' or 'image/webp' from raw magic bytes, ignoring declared Content-Type."""
    if not raw_bytes or len(raw_bytes) < 12:
        return None
    if raw_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def _process_avatar_bytes(raw_bytes: bytes) -> bytes:
    """Isolated worker entry point: decode, strip metadata, center-crop square, resize 512x512 WebP."""
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(raw_bytes)) as img:
        w0, h0 = img.size
        if w0 < 1 or h0 < 1 or w0 * h0 > MAX_IMAGE_PIXELS:
            raise Image.DecompressionBombError(f"Image dimensions {w0}x{h0} exceed {MAX_IMAGE_PIXELS} pixels.")
        img.load()
        transposed = ImageOps.exif_transpose(img)
        if transposed.mode in ("RGBA", "LA") or (transposed.mode == "P" and "transparency" in transposed.info):
            clean = transposed.convert("RGBA")
        else:
            clean = transposed.convert("RGB")
        w, h = clean.size
        if w < 1 or h < 1 or w * h > MAX_IMAGE_PIXELS:
            raise Image.DecompressionBombError("Transposed image dimensions exceed limit.")
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        cropped = clean.crop((left, top, left + side, top + side))
        resized = cropped.resize((AVATAR_SIZE_PX, AVATAR_SIZE_PX), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        # EXIF, XMP, ICC profiles are intentionally omitted (re-encode strips all metadata).
        resized.save(out, format="WEBP", quality=82, method=4)
        return out.getvalue()


def reencode_avatar(raw_bytes: bytes, timeout_sec: float = AVATAR_DECODE_TIMEOUT_SEC) -> tuple[bytes, str]:
    """Sniff magic bytes, decode/re-encode inside a single-worker process pool, return (webp_bytes, sha256)."""
    if not raw_bytes or len(raw_bytes) > MAX_AVATAR_UPLOAD_BYTES:
        raise AvatarValidationError("Avatar payload exceeds maximum upload size (600 KB).")
    if sniff_avatar_magic(raw_bytes) is None:
        raise AvatarValidationError("Unsupported image format; JPEG or WebP magic bytes required.")
    pool = _get_avatar_pool()
    try:
        webp_bytes = pool.submit(_process_avatar_bytes, raw_bytes).result(timeout=timeout_sec)
    except FuturesTimeoutError as exc:
        _reset_avatar_pool(pool)
        raise AvatarValidationError("Avatar image decoding timed out.") from exc
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        raise AvatarValidationError(f"Invalid or corrupted image file: {exc}") from exc
    except Exception as exc:
        _reset_avatar_pool(pool)
        raise AvatarValidationError(f"Avatar worker failure: {exc}") from exc

    if not webp_bytes or len(webp_bytes) > MAX_AVATAR_OUTPUT_BYTES:
        raise AvatarValidationError("Re-encoded WebP avatar exceeds 512 KB limit.")
    digest = hashlib.sha256(webp_bytes).hexdigest()
    return webp_bytes, digest


def store_avatar_file(webp_bytes: bytes, sha256: str) -> Path:
    """Persist content-addressed WebP atomically using O_EXCL."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise AvatarValidationError("Invalid avatar digest.")
    root = avatar_storage_dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f"{sha256}.webp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(dest), flags, 0o644)
    except FileExistsError:
        existing_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
        if existing_hash != sha256:
            raise AvatarValidationError("Avatar storage digest collision detected.") from None
        return dest
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(webp_bytes)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest


def _extract_last4(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z]", "", value or "")
    return cleaned[-4:] if cleaned else ""


def _parse_legacy_emergency_phone(raw_text: str) -> str:
    txt = (raw_text or "").strip()
    if re.fullmatch(r"\+?[0-9 -]{8,}", txt):
        return txt
    m = re.search(r"(\+?[0-9][0-9 \-]{7,}[0-9])", txt)
    if m:
        return m.group(1).strip()
    return txt


def migrate_legacy_identity(actor_id: int | None = None) -> dict[str, int]:
    """Encrypt legacy employees.nid and employees.emergency_contact, verify round trip, and blank legacy columns."""
    rows = query_all(
        """
        SELECT id, full_name, COALESCE(nid, '') AS nid, COALESCE(emergency_contact, '') AS emergency_contact
        FROM employees
        WHERE COALESCE(nid, '') <> '' OR COALESCE(emergency_contact, '') <> ''
        ORDER BY id
        """
    )
    migrated_nid = 0
    migrated_contacts = 0
    blanked_employees = 0

    for row in rows:
        emp_id = int(row["id"])
        raw_nid = str(row["nid"] or "").strip()
        raw_ec = str(row["emergency_contact"] or "").strip()

        with db_cursor(commit=True) as cur:
            cur.execute(
                "SELECT COALESCE(nid, '') AS nid, COALESCE(emergency_contact, '') AS emergency_contact FROM employees WHERE id = %s FOR UPDATE",
                (emp_id,),
            )
            locked = cur.fetchone()
            if not locked:
                continue
            raw_nid = str(locked["nid"] or "").strip()
            raw_ec = str(locked["emergency_contact"] or "").strip()
            if not raw_nid and not raw_ec:
                continue

            if raw_nid:
                cur.execute(
                    "SELECT id FROM employee_identity_docs WHERE employee_id = %s AND doc_type = 'nid' AND status = 'active'",
                    (emp_id,),
                )
                if not cur.fetchone():
                    enc_nid = encrypt_sensitive_field(raw_nid, force=True)
                    if decrypt_sensitive_field(enc_nid, strict=True) != raw_nid:
                        raise RuntimeError(f"Round-trip NID verification failed for employee {emp_id}")
                    cur.execute(
                        """
                        INSERT INTO employee_identity_docs
                            (employee_id, doc_type, number_encrypted, number_last4, status, created_by)
                        VALUES (%s, 'nid', %s, %s, 'active', %s)
                        """,
                        (emp_id, enc_nid, _extract_last4(raw_nid), actor_id),
                    )
                    migrated_nid += 1

            if raw_ec:
                phone_val = _parse_legacy_emergency_phone(raw_ec)
                enc_phone = encrypt_sensitive_field(phone_val, force=True)
                if decrypt_sensitive_field(enc_phone, strict=True) != phone_val:
                    raise RuntimeError(f"Round-trip emergency phone verification failed for employee {emp_id}")
                cur.execute(
                    "SELECT 1 FROM employee_emergency_contacts WHERE employee_id = %s AND is_primary = TRUE",
                    (emp_id,),
                )
                has_primary = cur.fetchone() is not None
                cur.execute(
                    """
                    INSERT INTO employee_emergency_contacts
                        (employee_id, full_name, relationship, phone_encrypted, phone_last4, is_primary)
                    VALUES (%s, %s, 'unspecified', %s, %s, %s)
                    """,
                    (emp_id, raw_ec[:200], enc_phone, _extract_last4(phone_val), not has_primary),
                )
                migrated_contacts += 1

            cur.execute(
                "UPDATE employees SET nid = '', emergency_contact = '', updated_at = NOW() WHERE id = %s",
                (emp_id,),
            )
            blanked_employees += 1
            log_audit(
                "legacy_identity_migrated",
                "employee",
                emp_id,
                actor_id=actor_id,
                new_data={"nid_migrated": bool(raw_nid), "emergency_contact_migrated": bool(raw_ec)},
                cur=cur,
            )

    return {
        "employees_processed": blanked_employees,
        "nids_migrated": migrated_nid,
        "emergency_contacts_migrated": migrated_contacts,
    }


def migrate_payout_last4() -> dict[str, int]:
    """Populate employee_payout_methods.account_last4 for rows backfilled by 047 SQL."""
    rows = query_all(
        """
        SELECT id, account_number_encrypted
        FROM employee_payout_methods
        WHERE account_number_encrypted <> '' AND account_last4 = ''
        ORDER BY id
        """
    )
    updated = 0
    for row in rows:
        plain = decrypt_sensitive_field(str(row["account_number_encrypted"]), strict=True)
        last4 = _extract_last4(plain)
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE employee_payout_methods SET account_last4 = %s WHERE id = %s", (last4, row["id"]))
        updated += 1
    return {"payout_methods_updated": updated}


def is_employee_salary_blocked(employee_id: int) -> bool:
    """Safe check that works in Phase 1 (before 045) and Phase 2+ (after v_employee_salary_block exists)."""
    has_view = query_one("SELECT to_regclass('public.v_employee_salary_block') AS v")
    if not has_view or not has_view.get("v"):
        return False
    row = query_one("SELECT 1 AS blocked FROM v_employee_salary_block WHERE employee_id = %s LIMIT 1", (employee_id,))
    return bool(row)
