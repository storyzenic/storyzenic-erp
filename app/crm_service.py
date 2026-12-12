"""CRM v2 Engine: Organizations, People, Dedupe, Configurable Scoring, Pipeline Stages & YouTube Sync."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

from psycopg.types.json import Jsonb

from app.adapters import YouTubeDataAdapter
from app.audit import log_audit
from app.automation_engine import trigger_automations
from app.db import db_cursor, query_all, query_one
from app.safe_input import ValidationError, bounded_int, clean_email, clean_text
from app.settings_engine import get_custom_fields, get_custom_values, get_setting
from app.utils import is_valid_external_link, utc_now

_logger = logging.getLogger("storyzenic.crm_v2")

ORG_KINDS = ("creator", "brand", "agency", "media_company", "other")
ORG_LIFECYCLES = ("prospect", "active_client", "past_client", "partner", "disqualified")
PERSON_RELATIONSHIPS = ("owner", "manager", "producer", "editor", "finance", "contact")
CONSENT_BASES = ("legitimate_interest", "consent", "contract", "none")
SCORING_OPERATORS = ("eq", "neq", "in", "gte", "lte", "contains", "exists")

_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")
_YT_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")


def crm_ui_mode() -> str:
    """Return 'v2' (default) or 'v3' from CRM_UI env var."""
    mode = os.environ.get("CRM_UI", "v2").strip().lower()
    return mode if mode in ("v2", "v3") else "v2"


def is_crm_v3() -> bool:
    """True when CRM_UI=v3."""
    return crm_ui_mode() == "v3"


class DedupeConflictError(ValueError):
    """Raised when creating an organization or person matches active dedupe keys without ?force=1."""

    def __init__(self, matches: list[dict[str, Any]]):
        self.matches = matches
        super().__init__("Matching organization already exists.")


def normalize_domain(raw: str | None) -> str | None:
    text = (raw or "").strip().lower()
    if not text:
        return None
    if "://" in text:
        parsed = urlparse(text)
        text = (parsed.hostname or "").lower()
    else:
        text = text.split("/")[0].split(":")[0]
    text = text.removeprefix("www.")
    text = text.rstrip(".")
    if not text or not _DOMAIN_RE.fullmatch(text):
        return None
    return text


def extract_youtube_channel_id(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = _YT_ID_RE.search(text)
    return m.group(0) if m else None


def normalize_channel_url(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith("http://"):
        text = "https://" + text[7:]
    elif "://" not in text and "." in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").rstrip("/")
    # Keep YouTube UC... channel ID case-exact; lowercase handles/custom paths.
    if "/channel/" in path:
        idx = path.lower().find("/channel/")
        prefix = path[:idx].lower() + "/channel/"
        rest = path[idx + len("/channel/") :]
        path = prefix + rest
    else:
        path = path.lower()
    norm = f"https://{host}{path}"
    if not is_valid_external_link(norm):
        return ""
    return norm


def find_organization_dedupe_matches(
    primary_domain: str | None,
    youtube_channel_id: str | None,
    channel_url: str,
    exclude_org_id: int | None = None,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    seen_ids: set[tuple[int, str]] = set()
    if exclude_org_id is None:
        rows = query_all(
            "SELECT id, name, primary_domain, youtube_channel_id, channel_url FROM organizations WHERE merged_into_id IS NULL"
        )
    else:
        rows = query_all(
            "SELECT id, name, primary_domain, youtube_channel_id, channel_url FROM organizations WHERE merged_into_id IS NULL AND id <> %s",
            (exclude_org_id,),
        )
    norm_in = normalize_channel_url(channel_url) if channel_url else ""
    for row in rows:
        oid = int(row["id"])
        if primary_domain and (row.get("primary_domain") or "").lower() == primary_domain:
            key = (oid, "domain")
            if key not in seen_ids:
                seen_ids.add(key)
                matches.append({"id": oid, "name": row["name"], "match_key": "domain", "match_value": primary_domain})
        if youtube_channel_id and row.get("youtube_channel_id") == youtube_channel_id:
            key = (oid, "youtube_channel_id")
            if key not in seen_ids:
                seen_ids.add(key)
                matches.append({"id": oid, "name": row["name"], "match_key": "youtube_channel_id", "match_value": youtube_channel_id})
        row_norm = normalize_channel_url(row.get("channel_url") or "")
        if norm_in and row_norm and row_norm == norm_in:
            key = (oid, "channel_url")
            if key not in seen_ids:
                seen_ids.add(key)
                matches.append({"id": oid, "name": row["name"], "match_key": "channel_url", "match_value": norm_in})
    return matches


def _insert_dedupe_candidate(cur: Any, entity_kind: str, id_a: int, id_b: int, match_key: str, match_value: str) -> None:
    if id_a == id_b:
        return
    left_id, right_id = (id_a, id_b) if id_a < id_b else (id_b, id_a)
    cur.execute(
        """
        INSERT INTO crm_dedupe_candidates (entity_kind, left_id, right_id, match_key, match_value, status)
        VALUES (%s, %s, %s, %s, %s, 'open')
        ON CONFLICT (entity_kind, left_id, right_id, match_key) DO NOTHING
        """,
        (entity_kind, left_id, right_id, match_key, match_value[:300]),
    )


def create_organization(
    actor_id: int,
    data: dict[str, Any],
    *,
    force: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    name = clean_text(data.get("name"), 200, keep_newlines=False)
    if not name:
        raise ValidationError("Organization name is required (1-200 chars).")
    kind = str(data.get("kind") or "creator").strip().lower()
    if kind not in ORG_KINDS:
        raise ValidationError("Invalid organization kind.")
    lifecycle = str(data.get("lifecycle") or "prospect").strip().lower()
    if lifecycle not in ORG_LIFECYCLES:
        raise ValidationError("Invalid organization lifecycle.")

    raw_domain = str(data.get("primary_domain") or "").strip()
    primary_domain = normalize_domain(raw_domain) if raw_domain else None
    if raw_domain and not primary_domain:
        raise ValidationError("Invalid primary_domain (expected domain like studio.example).")

    raw_ch_url = str(data.get("channel_url") or "").strip()
    channel_url = normalize_channel_url(raw_ch_url) if raw_ch_url else ""
    if raw_ch_url and not channel_url:
        raise ValidationError("channel_url must be a valid public https:// URL.")

    raw_yt_id = str(data.get("youtube_channel_id") or "").strip()
    youtube_channel_id = extract_youtube_channel_id(raw_yt_id or channel_url)
    if raw_yt_id and not youtube_channel_id:
        raise ValidationError("youtube_channel_id must match UC followed by 22 chars.")

    sub_count = None
    if data.get("subscriber_count") not in (None, ""):
        sub_count = bounded_int(data.get("subscriber_count"), 0, 2_000_000_000)

    cadence = None
    if data.get("upload_cadence_per_month") not in (None, ""):
        try:
            cadence = max(Decimal("0"), Decimal(str(data.get("upload_cadence_per_month")).strip()))
        except InvalidOperation:
            raise ValidationError("upload_cadence_per_month must be numeric.") from None

    avg_min = None
    if data.get("avg_video_minutes") not in (None, ""):
        try:
            avg_min = max(Decimal("0"), Decimal(str(data.get("avg_video_minutes")).strip()))
        except InvalidOperation:
            raise ValidationError("avg_video_minutes must be numeric.") from None

    country_code = str(data.get("country_code") or "").strip().upper() or None
    if country_code and not re.fullmatch(r"[A-Z]{2}", country_code):
        raise ValidationError("country_code must be a 2-letter ISO code.")

    niche = clean_text(data.get("niche") or "", 120, keep_newlines=False)
    source = clean_text(data.get("source") or "manual", 80, keep_newlines=False) or "manual"
    owner_user_id = bounded_int(data.get("owner_user_id"), 1, 10_000_000) if data.get("owner_user_id") not in (None, "") else actor_id

    matches = find_organization_dedupe_matches(primary_domain, youtube_channel_id, channel_url)
    if matches and not force:
        raise DedupeConflictError(matches)
    if force and len(clean_text(reason, 300, keep_newlines=False)) < 3:
        raise ValidationError("A reason (min 3 chars) is required with force=1.")

    # When force=1 bypasses unique index collisions on domain/yt_id, store NULL for the colliding unique column
    # and record the match in crm_dedupe_candidates so the reviewer can merge cleanly.
    store_domain = primary_domain
    store_yt = youtube_channel_id
    if force and matches:
        matched_keys = {m["match_key"] for m in matches}
        if "domain" in matched_keys:
            store_domain = None
        if "youtube_channel_id" in matched_keys:
            store_yt = None

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO organizations (
                name, kind, primary_domain, youtube_channel_id, channel_url,
                subscriber_count, niche, upload_cadence_per_month, avg_video_minutes,
                country_code, owner_user_id, source, lifecycle
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                name, kind, store_domain, store_yt, channel_url,
                sub_count, niche, cadence, avg_min,
                country_code, owner_user_id, source, lifecycle,
            ),
        )
        org = cur.fetchone()
        for m in matches:
            _insert_dedupe_candidate(cur, "organization", org["id"], int(m["id"]), m["match_key"], m["match_value"])
        log_audit(
            "organization_created",
            "organization",
            org["id"],
            new_data={"name": name, "forced": bool(force), "reason": clean_text(reason, 300, keep_newlines=False)},
            actor_id=actor_id,
            cur=cur,
        )
        return org


def update_organization(org_id: int, actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM organizations WHERE id = %s AND merged_into_id IS NULL FOR UPDATE", (org_id,))
        old = cur.fetchone()
        if not old:
            raise LookupError("Organization not found or already merged.")

        name = clean_text(data["name"], 200, keep_newlines=False) if "name" in data else old["name"]
        if not name:
            raise ValidationError("Organization name cannot be blank.")
        kind = str(data.get("kind", old["kind"])).strip().lower()
        if kind not in ORG_KINDS:
            raise ValidationError("Invalid organization kind.")
        lifecycle = str(data.get("lifecycle", old["lifecycle"])).strip().lower()
        if lifecycle not in ORG_LIFECYCLES:
            raise ValidationError("Invalid organization lifecycle.")

        if "primary_domain" in data:
            raw_d = str(data.get("primary_domain") or "").strip()
            primary_domain = normalize_domain(raw_d) if raw_d else None
            if raw_d and not primary_domain:
                raise ValidationError("Invalid primary_domain.")
        else:
            primary_domain = old["primary_domain"]

        if "channel_url" in data:
            raw_c = str(data.get("channel_url") or "").strip()
            channel_url = normalize_channel_url(raw_c) if raw_c else ""
            if raw_c and not channel_url:
                raise ValidationError("Invalid channel_url.")
        else:
            channel_url = old["channel_url"]

        if "youtube_channel_id" in data:
            raw_y = str(data.get("youtube_channel_id") or "").strip()
            yt_id = extract_youtube_channel_id(raw_y) if raw_y else None
            if raw_y and not yt_id:
                raise ValidationError("Invalid youtube_channel_id.")
        else:
            yt_id = old["youtube_channel_id"] or extract_youtube_channel_id(channel_url)

        sub_count = old["subscriber_count"]
        if "subscriber_count" in data:
            sub_count = None if data["subscriber_count"] in (None, "") else bounded_int(data["subscriber_count"], 0, 2_000_000_000)

        cadence = old["upload_cadence_per_month"]
        if "upload_cadence_per_month" in data:
            if data["upload_cadence_per_month"] in (None, ""):
                cadence = None
            else:
                try:
                    cadence = max(Decimal("0"), Decimal(str(data["upload_cadence_per_month"]).strip()))
                except InvalidOperation:
                    raise ValidationError("upload_cadence_per_month must be numeric.") from None

        avg_min = old["avg_video_minutes"]
        if "avg_video_minutes" in data:
            if data["avg_video_minutes"] in (None, ""):
                avg_min = None
            else:
                try:
                    avg_min = max(Decimal("0"), Decimal(str(data["avg_video_minutes"]).strip()))
                except InvalidOperation:
                    raise ValidationError("avg_video_minutes must be numeric.") from None

        country_code = old["country_code"]
        if "country_code" in data:
            cc = str(data["country_code"] or "").strip().upper() or None
            if cc and not re.fullmatch(r"[A-Z]{2}", cc):
                raise ValidationError("country_code must be 2 letters.")
            country_code = cc

        niche = clean_text(data["niche"], 120, keep_newlines=False) if "niche" in data else old["niche"]
        owner_id = old["owner_user_id"]
        if "owner_user_id" in data:
            owner_id = None if data["owner_user_id"] in (None, "") else bounded_int(data["owner_user_id"], 1, 10_000_000)

        cur.execute(
            """
            UPDATE organizations
            SET name = %s,
                kind = %s,
                primary_domain = %s,
                youtube_channel_id = %s,
                channel_url = %s,
                subscriber_count = %s,
                niche = %s,
                upload_cadence_per_month = %s,
                avg_video_minutes = %s,
                country_code = %s,
                owner_user_id = %s,
                lifecycle = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (name, kind, primary_domain, yt_id, channel_url, sub_count, niche, cadence, avg_min, country_code, owner_id, lifecycle, org_id),
        )
        updated = cur.fetchone()
        log_audit(
            "organization_updated",
            "organization",
            org_id,
            old_data={"name": old["name"], "lifecycle": old["lifecycle"], "niche": old["niche"], "owner_user_id": old["owner_user_id"]},
            new_data={"name": name, "lifecycle": lifecycle, "niche": niche, "owner_user_id": owner_id},
            actor_id=actor_id,
            cur=cur,
        )
        return updated


def merge_organizations(source_id: int, target_id: int, actor_id: int, reason: str = "") -> dict[str, Any]:
    if source_id == target_id:
        raise ValidationError("Cannot merge an organization into itself.")
    with db_cursor(commit=True) as cur:
        first, second = sorted([source_id, target_id])
        cur.execute("SELECT * FROM organizations WHERE id = %s FOR UPDATE", (first,))
        row1 = cur.fetchone()
        cur.execute("SELECT * FROM organizations WHERE id = %s FOR UPDATE", (second,))
        row2 = cur.fetchone()
        rows = {r["id"]: r for r in (row1, row2) if r}
        src = rows.get(source_id)
        tgt = rows.get(target_id)
        if not src or not tgt:
            raise LookupError("Source or target organization not found.")
        if src.get("merged_into_id") or tgt.get("merged_into_id"):
            raise ValidationError("Cannot merge already-merged organizations.")

        # Capture snapshots before moving relations
        src_snap = {k: str(v) if hasattr(v, "isoformat") or isinstance(v, Decimal) else v for k, v in src.items()}
        tgt_snap = {k: str(v) if hasattr(v, "isoformat") or isinstance(v, Decimal) else v for k, v in tgt.items()}

        # Move organization_people carefully respecting PRIMARY KEY and uq_org_people_primary
        cur.execute("SELECT 1 FROM organization_people WHERE organization_id = %s AND is_primary LIMIT 1", (target_id,))
        target_has_primary = cur.fetchone() is not None
        cur.execute("SELECT person_id, relationship, is_primary FROM organization_people WHERE organization_id = %s", (source_id,))
        for op in cur.fetchall():
            cur.execute(
                "SELECT 1 FROM organization_people WHERE organization_id = %s AND person_id = %s",
                (target_id, op["person_id"]),
            )
            if cur.fetchone():
                cur.execute("DELETE FROM organization_people WHERE organization_id = %s AND person_id = %s", (source_id, op["person_id"]))
            else:
                make_prim = bool(op["is_primary"]) and not target_has_primary
                if make_prim:
                    target_has_primary = True
                cur.execute(
                    "UPDATE organization_people SET organization_id = %s, is_primary = %s WHERE organization_id = %s AND person_id = %s",
                    (target_id, make_prim, source_id, op["person_id"]),
                )

        cur.execute("UPDATE leads SET organization_id = %s WHERE organization_id = %s", (target_id, source_id))
        cur.execute("UPDATE clients SET organization_id = %s WHERE organization_id = %s", (target_id, source_id))
        cur.execute(
            "UPDATE chatter_messages SET entity_id = %s WHERE entity_type = 'organization' AND entity_id = %s",
            (target_id, source_id),
        )
        # Preserve unique fields onto target if target is missing them before marking source merged
        cur.execute(
            """
            UPDATE organizations
            SET primary_domain = COALESCE(primary_domain, %s),
                youtube_channel_id = COALESCE(youtube_channel_id, %s),
                channel_url = CASE WHEN channel_url = '' THEN %s ELSE channel_url END,
                subscriber_count = COALESCE(subscriber_count, %s),
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (src.get("primary_domain"), src.get("youtube_channel_id"), src.get("channel_url") or "", src.get("subscriber_count"), target_id),
        )
        merged_target = cur.fetchone()
        cur.execute(
            "UPDATE organizations SET merged_into_id = %s, updated_at = NOW() WHERE id = %s",
            (target_id, source_id),
        )
        cur.execute(
            """
            UPDATE crm_dedupe_candidates
            SET status = 'merged', decided_by = %s, decided_at = NOW()
            WHERE entity_kind = 'organization' AND status = 'open'
              AND ((left_id = %s AND right_id = %s) OR (left_id = %s AND right_id = %s))
            """,
            (actor_id, first, second, second, first),
        )
        log_audit(
            "organization_merged",
            "organization",
            target_id,
            old_data={"source": src_snap, "target": tgt_snap},
            new_data={"merged_source_id": source_id, "target_id": target_id, "reason": clean_text(reason, 300, keep_newlines=False)},
            actor_id=actor_id,
            cur=cur,
        )
        return merged_target


def list_organizations(user: dict[str, Any], q: str = "", lifecycle: str = "", limit: int = 100) -> list[dict[str, Any]]:
    from app.permissions import scope_sql

    pred, params = scope_sql(user, "crm", "view", alias="o")
    extra: list[str] = ["o.merged_into_id IS NULL"]
    extra_params: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        extra.append("(o.name ILIKE %s OR COALESCE(o.primary_domain, '') ILIKE %s OR o.niche ILIKE %s)")
        extra_params.extend([like, like, like])
    if lifecycle.strip():
        extra.append("o.lifecycle = %s")
        extra_params.append(lifecycle.strip())
    where_sql = f"{pred} AND {' AND '.join(extra)}"
    rows = query_all(
        f"""
        SELECT o.*, u.full_name AS owner_name,
               (SELECT MAX(created_at) FROM leads l WHERE l.organization_id = o.id) AS last_touch_at,
               (SELECT COUNT(*) FROM organization_people op WHERE op.organization_id = o.id) AS people_count,
               (SELECT COUNT(*) FROM leads l WHERE l.organization_id = o.id) AS leads_count
        FROM (SELECT organizations.*, owner_user_id AS owner_id FROM organizations) o
        LEFT JOIN users u ON u.id = o.owner_user_id
        WHERE {where_sql}
        ORDER BY o.updated_at DESC, o.id DESC
        LIMIT %s
        """,  # nosec B608  # pred from literal scope_sql allow-list and static filter literals
        tuple(params) + tuple(extra_params) + (bounded_int(limit, 1, 500),),
    )
    return rows


def get_organization_detail(org_id: int, include_finance: bool = False) -> dict[str, Any] | None:
    org = query_one(
        """
        SELECT o.*, u.full_name AS owner_name
        FROM organizations o
        LEFT JOIN users u ON u.id = o.owner_user_id
        WHERE o.id = %s AND o.merged_into_id IS NULL
        """,
        (org_id,),
    )
    if not org:
        return None
    people = query_all(
        """
        SELECT cp.*, op.relationship, op.is_primary
        FROM organization_people op
        JOIN crm_people cp ON cp.id = op.person_id
        WHERE op.organization_id = %s AND cp.merged_into_id IS NULL
        ORDER BY op.is_primary DESC, cp.id ASC
        """,
        (org_id,),
    )
    leads = query_all(
        """
        SELECT l.*, COALESCE(lss.score, 0) AS v2_score
        FROM leads l
        LEFT JOIN LATERAL (
            SELECT score FROM lead_score_snapshots s WHERE s.lead_id = l.id ORDER BY computed_at DESC, id DESC LIMIT 1
        ) lss ON TRUE
        WHERE l.organization_id = %s
        ORDER BY l.updated_at DESC, l.id DESC
        """,
        (org_id,),
    )
    lead_ids = [int(r["id"]) for r in leads]
    contracts = query_all(
        """
        SELECT c.id, c.contract_code, c.title, c.status, cv.billing_type, cv.monthly_fee, cv.currency
        FROM contracts c
        JOIN clients cl ON cl.id = c.client_id
        LEFT JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
        WHERE cl.organization_id = %s
        ORDER BY c.id DESC
        """,
        (org_id,),
    )
    deliverables = query_all(
        """
        SELECT d.id, d.title, d.stage, d.due_at
        FROM deliverables d
        JOIN clients cl ON cl.id = d.client_id
        WHERE cl.organization_id = %s
        ORDER BY d.id DESC
        LIMIT 30
        """,
        (org_id,),
    )
    invoices: list[dict[str, Any]] = []
    if include_finance:
        invoices = query_all(
            """
            SELECT i.id, i.invoice_number, i.status, i.total_amount, i.currency, i.total_bdt_invoice_date, i.issue_date
            FROM invoices i
            JOIN clients cl ON cl.id = i.client_id
            WHERE cl.organization_id = %s
            ORDER BY i.id DESC
            LIMIT 30
            """,
            (org_id,),
        )
    else:
        for row in contracts:
            row["monthly_fee"] = None

    # Build merged activity timeline (chatter, stage history, outreach messages, approved AI jobs)
    timeline: list[dict[str, Any]] = []
    chatter = query_all(
        """
        SELECT cm.id, cm.body AS summary, cm.created_at AS ts, u.full_name AS actor_name
        FROM chatter_messages cm
        LEFT JOIN users u ON u.id = cm.author_id
        WHERE (cm.entity_type = 'organization' AND cm.entity_id = %s)
           OR (cm.entity_type = 'lead' AND cm.entity_id = ANY(%s))
        ORDER BY cm.created_at DESC
        LIMIT 40
        """,
        (org_id, lead_ids or [-1]),
    )
    for r in chatter:
        timeline.append({"kind": "note", "ts": r["ts"], "actor": r.get("actor_name") or "Team", "title": "Note", "detail": r["summary"]})
    if lead_ids:
        hist = query_all(
            """
            SELECT lsh.*, u.full_name AS actor_name, l.lead_name
            FROM lead_stage_history lsh
            JOIN leads l ON l.id = lsh.lead_id
            LEFT JOIN users u ON u.id = lsh.changed_by
            WHERE lsh.lead_id = ANY(%s)
            ORDER BY lsh.created_at DESC
            LIMIT 40
            """,
            (lead_ids,),
        )
        for r in hist:
            timeline.append({
                "kind": "stage",
                "ts": r["created_at"],
                "actor": r.get("actor_name") or "System",
                "title": f"Stage {r.get('from_stage') or 'new'} -> {r['to_stage']} ({r['lead_name']})",
                "detail": r.get("next_action") or "",
            })
        emails = query_all(
            """
            SELECT em.sent_at AS ts, em.direction, em.from_email, em.snippet, et.subject
            FROM email_messages em
            JOIN email_threads et ON et.id = em.thread_id
            WHERE et.lead_id = ANY(%s)
            ORDER BY em.sent_at DESC
            LIMIT 30
            """,
            (lead_ids,),
        )
        for r in emails:
            timeline.append({
                "kind": "email",
                "ts": r["ts"],
                "actor": r["from_email"],
                "title": f"Email ({r['direction']}): {r.get('subject') or '(no subject)'}",
                "detail": r.get("snippet") or "",
            })
    ai_rows = query_all(
        """
        SELECT aj.id, aj.job_type, aj.status, aj.reviewed_at, aj.created_at, u.full_name AS actor_name
        FROM ai_jobs aj
        LEFT JOIN users u ON u.id = COALESCE(aj.reviewed_by, aj.requested_by)
        WHERE aj.status IN ('approved', 'fallback_done')
          AND ((aj.entity_kind = 'organization' AND aj.entity_id = %s)
               OR (aj.entity_kind = 'lead' AND aj.entity_id = ANY(%s)))
        ORDER BY COALESCE(aj.reviewed_at, aj.created_at) DESC
        LIMIT 20
        """,
        (org_id, lead_ids or [-1]),
    )
    for r in ai_rows:
        timeline.append({
            "kind": "ai",
            "ts": r.get("reviewed_at") or r["created_at"],
            "actor": r.get("actor_name") or "AI Center",
            "title": f"AI {r['job_type']} ({r['status']})",
            "detail": "",
        })
    timeline.sort(key=lambda item: item["ts"], reverse=True)

    return {
        "organization": org,
        "people": people,
        "leads": leads,
        "contracts": contracts,
        "deliverables": deliverables,
        "invoices": invoices,
        "timeline": timeline[:60],
        "custom_fields": get_custom_fields("organization"),
        "custom_values": get_custom_values("organization", org_id),
    }


def list_people(q: str = "", limit: int = 100) -> list[dict[str, Any]]:
    like = f"%{q.strip()}%" if q.strip() else "%"
    return query_all(
        """
        SELECT cp.*,
               (SELECT string_agg(o.name, ', ' ORDER BY op.is_primary DESC, o.id)
                FROM organization_people op JOIN organizations o ON o.id = op.organization_id
                WHERE op.person_id = cp.id AND o.merged_into_id IS NULL) AS organization_names
        FROM crm_people cp
        WHERE cp.merged_into_id IS NULL
          AND (cp.full_name ILIKE %s OR cp.email ILIKE %s OR cp.role_title ILIKE %s)
        ORDER BY cp.updated_at DESC, cp.id DESC
        LIMIT %s
        """,
        (like, like, like, bounded_int(limit, 1, 500)),
    )


def create_person(actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    full_name = clean_text(data.get("full_name"), 200, keep_newlines=False)
    if not full_name:
        raise ValidationError("full_name is required.")
    raw_email = str(data.get("email") or "").strip()
    email = clean_email(raw_email) if raw_email else ""
    if raw_email and not email:
        raise ValidationError("Invalid email format.")
    if email:
        dup = query_one("SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL", (email,))
        if dup:
            raise ValidationError(f"A person with email '{email}' already exists (#{dup['id']}).")
    phone = clean_text(data.get("phone") or "", 40, keep_newlines=False)
    role_title = clean_text(data.get("role_title") or "", 120, keep_newlines=False)
    tz = clean_text(data.get("timezone") or "", 64, keep_newlines=False)
    consent_basis = str(data.get("consent_basis") or "legitimate_interest").strip().lower()
    if consent_basis not in CONSENT_BASES:
        raise ValidationError("Invalid consent_basis.")
    handles = data.get("social_handles") if isinstance(data.get("social_handles"), dict) else {}
    org_id = bounded_int(data["organization_id"], 1, 10_000_000) if data.get("organization_id") not in (None, "") else None
    relationship = str(data.get("relationship") or "contact").strip().lower()
    if relationship not in PERSON_RELATIONSHIPS:
        raise ValidationError("Invalid relationship.")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO crm_people (full_name, email, phone, role_title, social_handles, timezone, consent_basis, email_unverified)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (full_name, email, phone, role_title, Jsonb(handles), tz, consent_basis, bool(data.get("email_unverified", True))),
        )
        person = cur.fetchone()
        if org_id is not None:
            cur.execute("SELECT 1 FROM organization_people WHERE organization_id = %s AND is_primary LIMIT 1", (org_id,))
            make_prim = bool(data.get("is_primary", False)) and cur.fetchone() is None
            cur.execute(
                """
                INSERT INTO organization_people (organization_id, person_id, relationship, is_primary)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (org_id, person["id"], relationship, make_prim),
            )
        log_audit("crm_person_created", "person", person["id"], new_data={"full_name": full_name, "email": email}, actor_id=actor_id, cur=cur)
        return person


def update_person(person_id: int, actor_id: int, data: dict[str, Any]) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM crm_people WHERE id = %s AND merged_into_id IS NULL FOR UPDATE", (person_id,))
        old = cur.fetchone()
        if not old:
            raise LookupError("Person not found.")
        full_name = clean_text(data["full_name"], 200, keep_newlines=False) if "full_name" in data else old["full_name"]
        if not full_name:
            raise ValidationError("full_name cannot be blank.")
        if "email" in data:
            raw_e = str(data.get("email") or "").strip()
            email = clean_email(raw_e) if raw_e else ""
            if raw_e and not email:
                raise ValidationError("Invalid email.")
            if email:
                cur.execute(
                    "SELECT id FROM crm_people WHERE email_lower = lower(%s) AND merged_into_id IS NULL AND id <> %s",
                    (email, person_id),
                )
                if cur.fetchone():
                    raise ValidationError("Duplicate email on another person.")
        else:
            email = old["email"]
        phone = clean_text(data["phone"], 40, keep_newlines=False) if "phone" in data else old["phone"]
        role_title = clean_text(data["role_title"], 120, keep_newlines=False) if "role_title" in data else old["role_title"]
        tz = clean_text(data["timezone"], 64, keep_newlines=False) if "timezone" in data else old["timezone"]
        consent_basis = str(data.get("consent_basis", old["consent_basis"])).strip().lower()
        if consent_basis not in CONSENT_BASES:
            raise ValidationError("Invalid consent_basis.")
        cur.execute(
            """
            UPDATE crm_people
            SET full_name = %s, email = %s, phone = %s, role_title = %s, timezone = %s, consent_basis = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING *
            """,
            (full_name, email, phone, role_title, tz, consent_basis, person_id),
        )
        updated = cur.fetchone()
        log_audit("crm_person_updated", "person", person_id, old_data={"full_name": old["full_name"], "email": old["email"]}, new_data={"full_name": full_name, "email": email}, actor_id=actor_id, cur=cur)
        return updated


def get_person_detail(person_id: int) -> dict[str, Any] | None:
    person = query_one("SELECT * FROM crm_people WHERE id = %s AND merged_into_id IS NULL", (person_id,))
    if not person:
        return None
    orgs = query_all(
        """
        SELECT o.*, op.relationship, op.is_primary
        FROM organization_people op
        JOIN organizations o ON o.id = op.organization_id
        WHERE op.person_id = %s AND o.merged_into_id IS NULL
        ORDER BY op.is_primary DESC, o.id ASC
        """,
        (person_id,),
    )
    leads = query_all("SELECT * FROM leads WHERE primary_person_id = %s ORDER BY id DESC", (person_id,))
    threads = query_all("SELECT * FROM email_threads WHERE person_id = %s ORDER BY last_message_at DESC NULLS LAST LIMIT 20", (person_id,))
    return {
        "person": person,
        "organizations": orgs,
        "leads": leads,
        "threads": threads,
        "custom_fields": get_custom_fields("person"),
        "custom_values": get_custom_values("person", person_id),
    }


def scan_crm_dedupe_candidates() -> dict[str, int]:
    """Scan active organizations & leads for exact normalized duplicates and set missing org primary contacts."""
    inserted = 0
    with db_cursor(commit=True) as cur:
        # Ensure each organization with linked people has one deterministic primary if unset.
        cur.execute(
            """
            WITH missing_prim AS (
                SELECT op.organization_id, MIN(op.person_id) AS first_pid
                FROM organization_people op
                WHERE NOT EXISTS (
                    SELECT 1 FROM organization_people x WHERE x.organization_id = op.organization_id AND x.is_primary
                )
                GROUP BY op.organization_id
            )
            UPDATE organization_people op
            SET is_primary = TRUE
            FROM missing_prim mp
            WHERE op.organization_id = mp.organization_id AND op.person_id = mp.first_pid
            """
        )

        cur.execute(
            "SELECT id, primary_domain, youtube_channel_id, channel_url FROM organizations WHERE merged_into_id IS NULL ORDER BY id ASC"
        )
        orgs = cur.fetchall()
        by_url: dict[str, list[int]] = {}
        by_yt: dict[str, list[int]] = {}
        by_dom: dict[str, list[int]] = {}
        for o in orgs:
            oid = int(o["id"])
            if o.get("primary_domain"):
                by_dom.setdefault(o["primary_domain"].lower(), []).append(oid)
            yt = o.get("youtube_channel_id") or extract_youtube_channel_id(o.get("channel_url"))
            if yt:
                by_yt.setdefault(yt, []).append(oid)
            norm = normalize_channel_url(o.get("channel_url") or "")
            if norm:
                by_url.setdefault(norm, []).append(oid)
        for mkey, groups in (("domain", by_dom), ("youtube_channel_id", by_yt), ("channel_url", by_url)):
            for val, ids in groups.items():
                if len(ids) > 1:
                    base_id = ids[0]
                    for other_id in ids[1:]:
                        cur.execute(
                            """
                            INSERT INTO crm_dedupe_candidates (entity_kind, left_id, right_id, match_key, match_value, status)
                            VALUES ('organization', %s, %s, %s, %s, 'open')
                            ON CONFLICT (entity_kind, left_id, right_id, match_key) DO NOTHING
                            """,
                            (base_id, other_id, mkey, val[:300]),
                        )
                        inserted += int(cur.rowcount or 0)

        # Open leads sharing same organization_id
        cur.execute(
            """
            SELECT l.id, l.organization_id
            FROM leads l
            JOIN crm_pipeline_stages s ON s.pipeline_id = l.pipeline_id AND s.stage_key = l.stage
            WHERE l.organization_id IS NOT NULL AND s.outcome = 'open'
            ORDER BY l.organization_id, l.id
            """
        )
        by_org: dict[int, list[int]] = {}
        for row in cur.fetchall():
            by_org.setdefault(int(row["organization_id"]), []).append(int(row["id"]))
        for org_id, lids in by_org.items():
            if len(lids) > 1:
                for other_id in lids[1:]:
                    cur.execute(
                        """
                        INSERT INTO crm_dedupe_candidates (entity_kind, left_id, right_id, match_key, match_value, status)
                        VALUES ('lead', %s, %s, 'domain', %s, 'open')
                        ON CONFLICT (entity_kind, left_id, right_id, match_key) DO NOTHING
                        """,
                        (lids[0], other_id, f"org:{org_id}"),
                    )
                    inserted += int(cur.rowcount or 0)
    return {"inserted": inserted}


def list_dedupe_candidates(status: str = "open") -> list[dict[str, Any]]:
    return query_all(
        """
        SELECT d.*,
               CASE WHEN d.entity_kind = 'organization' THEN lo.name WHEN d.entity_kind = 'lead' THEN ll.lead_name ELSE lp.full_name END AS left_label,
               CASE WHEN d.entity_kind = 'organization' THEN ro.name WHEN d.entity_kind = 'lead' THEN rl.lead_name ELSE rp.full_name END AS right_label
        FROM crm_dedupe_candidates d
        LEFT JOIN organizations lo ON d.entity_kind = 'organization' AND lo.id = d.left_id
        LEFT JOIN organizations ro ON d.entity_kind = 'organization' AND ro.id = d.right_id
        LEFT JOIN leads ll ON d.entity_kind = 'lead' AND ll.id = d.left_id
        LEFT JOIN leads rl ON d.entity_kind = 'lead' AND rl.id = d.right_id
        LEFT JOIN crm_people lp ON d.entity_kind = 'person' AND lp.id = d.left_id
        LEFT JOIN crm_people rp ON d.entity_kind = 'person' AND rp.id = d.right_id
        WHERE d.status = %s
        ORDER BY d.id DESC
        LIMIT 200
        """,
        (status,),
    )


def decide_dedupe_candidate(candidate_id: int, decision: str, actor_id: int) -> dict[str, Any]:
    if decision not in ("merge", "dismiss"):
        raise ValidationError("decision must be 'merge' or 'dismiss'.")
    cand = query_one("SELECT * FROM crm_dedupe_candidates WHERE id = %s", (candidate_id,))
    if not cand:
        raise LookupError("Dedupe candidate not found.")
    if cand["status"] != "open":
        raise ValidationError("Dedupe candidate is already decided.")
    if decision == "merge":
        if cand["entity_kind"] == "organization":
            merge_organizations(int(cand["right_id"]), int(cand["left_id"]), actor_id, reason=f"dedupe:{cand['match_key']}")
        else:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE crm_dedupe_candidates SET status = 'merged', decided_by = %s, decided_at = NOW() WHERE id = %s",
                    (actor_id, candidate_id),
                )
    else:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE crm_dedupe_candidates SET status = 'dismissed', decided_by = %s, decided_at = NOW() WHERE id = %s",
                (actor_id, candidate_id),
            )
    return query_one("SELECT * FROM crm_dedupe_candidates WHERE id = %s", (candidate_id,)) or {}


def compute_rules_sha256(rules: list[dict[str, Any]]) -> str:
    canonical = [
        {
            "id": int(r["id"]),
            "attribute": r["attribute"],
            "operator": r["operator"],
            "value_json": r.get("value_json"),
            "points": int(r["points"]),
        }
        for r in rules
    ]
    raw = json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _lead_scoring_context(lead_id: int, cur: Any = None) -> dict[str, Any]:
    sql_lead = """
        SELECT l.*, o.subscriber_tier, o.subscriber_count, o.niche, o.upload_cadence_per_month,
               o.avg_video_minutes, o.country_code, o.lifecycle, o.kind, o.ltv_bdt,
               p.email_unverified AS person_email_unverified, p.role_title AS person_role_title, p.consent_basis,
               (SELECT COALESCE((SELECT rate_to_bdt FROM fx_rates WHERE currency = 'USD' ORDER BY effective_date DESC, id DESC LIMIT 1), 120.0)) AS usd_fx
        FROM leads l
        LEFT JOIN organizations o ON o.id = l.organization_id
        LEFT JOIN crm_people p ON p.id = l.primary_person_id
        WHERE l.id = %s
    """
    if cur is not None:
        cur.execute(sql_lead, (lead_id,))
        row = cur.fetchone()
    else:
        row = query_one(sql_lead, (lead_id,))
    if not row:
        return {}
    sql_eng = """
        SELECT
            (SELECT COUNT(*) FROM email_threads et
             JOIN email_messages em ON em.thread_id = et.id
             WHERE et.lead_id = %s AND em.direction = 'inbound' AND em.sent_at >= NOW() - INTERVAL '30 days') AS replied_count,
            (SELECT COUNT(*) FROM email_deliveries ed
             WHERE ed.lead_id = %s AND ed.opened_at IS NOT NULL AND ed.opened_at >= NOW() - INTERVAL '30 days') AS opened_count,
            (SELECT COUNT(*) FROM lead_touchpoints lt
             WHERE lt.lead_id = %s AND lt.created_at >= NOW() - INTERVAL '30 days') AS touchpoints_count
    """
    if cur is not None:
        cur.execute(sql_eng, (lead_id, lead_id, lead_id))
        eng = cur.fetchone() or {}
    else:
        eng = query_one(sql_eng, (lead_id, lead_id, lead_id)) or {}

    budget = float(row.get("estimated_budget") or 0)
    ccy = (row.get("currency") or "USD").upper()
    if ccy == "BDT":
        usd_fx = float(row.get("usd_fx") or 120.0) or 120.0
        budget_usd = round(budget / usd_fx, 2)
    else:
        budget_usd = budget

    return {
        "organization": {
            "subscriber_tier": row.get("subscriber_tier") or "unknown",
            "subscriber_count": int(row["subscriber_count"]) if row.get("subscriber_count") is not None else None,
            "niche": row.get("niche") or "",
            "upload_cadence_per_month": float(row["upload_cadence_per_month"]) if row.get("upload_cadence_per_month") is not None else None,
            "avg_video_minutes": float(row["avg_video_minutes"]) if row.get("avg_video_minutes") is not None else None,
            "country_code": row.get("country_code"),
            "lifecycle": row.get("lifecycle") or "",
            "kind": row.get("kind") or "",
            "ltv_bdt": float(row.get("ltv_bdt") or 0),
        },
        "lead": {
            "estimated_budget": budget,
            "estimated_budget_usd": budget_usd,
            "source": row.get("source") or "",
            "stage": row.get("stage") or "new",
            "service_interest": row.get("service_interest") or "",
            "currency": ccy,
            "email_unverified": bool(row.get("email_unverified")),
        },
        "person": {
            "email_unverified": bool(row.get("person_email_unverified")) if row.get("person_email_unverified") is not None else bool(row.get("email_unverified")),
            "role_title": row.get("person_role_title") or "",
            "consent_basis": row.get("consent_basis") or "",
        },
        "engagement": {
            "replied_30d": int(eng.get("replied_count") or 0) > 0,
            "opened_30d": int(eng.get("opened_count") or 0) > 0,
            "touchpoints_30d": int(eng.get("touchpoints_count") or 0),
        },
    }


def _resolve_attr(ctx: dict[str, Any], path: str) -> Any:
    cur_val: Any = ctx
    for part in path.split("."):
        if isinstance(cur_val, dict) and part in cur_val:
            cur_val = cur_val[part]
        else:
            return None
    return cur_val


def _rule_matches(actual: Any, op: str, expected: Any) -> bool:
    if op == "exists":
        return actual is not None and actual != "" and actual != []
    if op == "eq":
        return actual == expected
    if op == "neq":
        return actual != expected
    if op == "in":
        return isinstance(expected, list) and actual in expected
    if op == "contains":
        if actual is None:
            return False
        return str(expected).lower() in str(actual).lower()
    if op in ("gte", "lte"):
        if actual is None or expected is None or isinstance(actual, bool):
            return False
        try:
            a_f = float(actual)
            e_f = float(expected)
        except (TypeError, ValueError):
            return False
        return a_f >= e_f if op == "gte" else a_f <= e_f
    return False


def score_lead(lead_id: int, cur: Any = None) -> dict[str, Any]:
    """Deterministically evaluate active lead_scoring_rules; insert snapshot only on score or ruleset change."""
    own_conn = cur is None
    with db_cursor(commit=True) as local_cur:
        c = local_cur if own_conn else cur
        ctx = _lead_scoring_context(lead_id, cur=c)
        if not ctx:
            raise LookupError("Lead not found.")
        c.execute("SELECT * FROM lead_scoring_rules WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
        rules = c.fetchall()
        rules_sha = compute_rules_sha256(rules)
        breakdown: list[dict[str, Any]] = []
        raw_total = 0
        for r in rules:
            actual = _resolve_attr(ctx, r["attribute"])
            if _rule_matches(actual, r["operator"], r.get("value_json")):
                pts = int(r["points"])
                raw_total += pts
                breakdown.append({
                    "rule_id": int(r["id"]),
                    "name": r["name"],
                    "attribute": r["attribute"],
                    "points": pts,
                })
        score = max(0, min(100, raw_total))
        c.execute(
            "SELECT score, rules_sha256 FROM lead_score_snapshots WHERE lead_id = %s ORDER BY computed_at DESC, id DESC LIMIT 1",
            (lead_id,),
        )
        prev = c.fetchone()
        changed = prev is None or int(prev["score"]) != score or prev["rules_sha256"] != rules_sha
        if changed:
            c.execute(
                """
                INSERT INTO lead_score_snapshots (lead_id, score, breakdown_json, rules_sha256)
                VALUES (%s, %s, %s, %s)
                RETURNING id, score, breakdown_json, rules_sha256, computed_at
                """,
                (lead_id, score, Jsonb(breakdown), rules_sha),
            )
            snap = c.fetchone()
            c.execute("UPDATE leads SET lead_score = %s WHERE id = %s", (score, lead_id))
            old_score = int(prev["score"]) if prev else 0
            try:
                trigger_automations("lead.score_changed", {"lead_id": lead_id, "old": old_score, "new": score}, cur=c)
            except Exception:
                _logger.warning("lead.score_changed automation trigger failed", exc_info=True)
        else:
            c.execute(
                "SELECT id, score, breakdown_json, rules_sha256, computed_at FROM lead_score_snapshots WHERE lead_id = %s ORDER BY computed_at DESC, id DESC LIMIT 1",
                (lead_id,),
            )
            snap = c.fetchone()
        return {"lead_id": lead_id, "score": score, "breakdown": snap["breakdown_json"], "rules_sha256": rules_sha, "changed": changed, "snapshot": snap}


def list_scoring_rules() -> list[dict[str, Any]]:
    return query_all("SELECT * FROM lead_scoring_rules ORDER BY sort_order ASC, id ASC")


def upsert_scoring_rule(actor_id: int, data: dict[str, Any], rule_id: int | None = None) -> dict[str, Any]:
    name = clean_text(data.get("name"), 120, keep_newlines=False)
    attr = str(data.get("attribute") or "").strip()
    op = str(data.get("operator") or "").strip().lower()
    if not name or not re.fullmatch(r"[a-z][a-z0-9_.]{1,60}", attr) or op not in SCORING_OPERATORS:
        raise ValidationError("Valid name, dotted attribute, and operator required.")
    pts = bounded_int(data.get("points", 0), -100, 100)
    sort_order = bounded_int(data.get("sort_order", 100), 1, 10000)
    is_active = bool(data.get("is_active", True))
    val_json = data.get("value_json")

    with db_cursor(commit=True) as cur:
        if rule_id is not None:
            cur.execute(
                """
                UPDATE lead_scoring_rules
                SET name = %s, attribute = %s, operator = %s, value_json = %s, points = %s, is_active = %s, sort_order = %s
                WHERE id = %s
                RETURNING *
                """,
                (name, attr, op, Jsonb(val_json), pts, is_active, sort_order, rule_id),
            )
            row = cur.fetchone()
            if not row:
                raise LookupError("Scoring rule not found.")
        else:
            cur.execute(
                """
                INSERT INTO lead_scoring_rules (name, attribute, operator, value_json, points, is_active, sort_order, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (name, attr, op, Jsonb(val_json), pts, is_active, sort_order, actor_id),
            )
            row = cur.fetchone()
        log_audit("scoring_rule_saved", "lead_scoring_rule", row["id"], new_data={"name": name, "points": pts}, actor_id=actor_id, cur=cur)
        return row


LEAD_SCORING_INTERVAL_SECONDS = 600
_last_lead_scoring: float | None = None


def run_lead_scoring(limit: int = 200) -> dict[str, int]:
    """Worker step: rescore the most recently updated leads, at most once per LEAD_SCORING_INTERVAL_SECONDS."""
    global _last_lead_scoring
    now = time.monotonic()
    if _last_lead_scoring is not None and now - _last_lead_scoring < LEAD_SCORING_INTERVAL_SECONDS:
        return {}
    _last_lead_scoring = now
    leads = query_all("SELECT id FROM leads ORDER BY updated_at DESC, id DESC LIMIT %s", (bounded_int(limit, 1, 1000),))
    scored = 0
    changed = 0
    for row in leads:
        res = score_lead(int(row["id"]))
        scored += 1
        if res.get("changed"):
            changed += 1
    return {"scored": scored, "changed": changed}


def get_pipeline_board(user: dict[str, Any], pipeline_id: int | None = None) -> dict[str, Any]:
    from app.permissions import scope_sql

    if pipeline_id is None:
        pl = query_one("SELECT * FROM crm_pipelines WHERE is_default = TRUE LIMIT 1")
    else:
        pl = query_one("SELECT * FROM crm_pipelines WHERE id = %s", (pipeline_id,))
    if not pl:
        return {"pipeline": None, "stages": [], "leads": []}
    stages = query_all(
        "SELECT * FROM crm_pipeline_stages WHERE pipeline_id = %s AND is_active = TRUE ORDER BY sort_order ASC",
        (pl["id"],),
    )
    pred, params = scope_sql(user, "crm", "view", alias="l")
    leads = query_all(
        f"""
        SELECT l.*, o.name AS organization_name, o.subscriber_tier,
               u.full_name AS owner_name,
               COALESCE((SELECT score FROM lead_score_snapshots s WHERE s.lead_id = l.id ORDER BY computed_at DESC, id DESC LIMIT 1), l.lead_score) AS v2_score
        FROM leads l
        LEFT JOIN organizations o ON o.id = l.organization_id
        LEFT JOIN users u ON u.id = l.owner_id
        WHERE l.pipeline_id = %s AND ({pred})
        ORDER BY l.updated_at DESC, l.id DESC
        LIMIT 400
        """,  # nosec B608  # pred from literal scope_sql allow-list
        (pl["id"],) + tuple(params),
    )
    stage_prob = {s["stage_key"]: int(s["probability_pct"]) for s in stages}
    stage_max_age = {s["stage_key"]: s.get("max_age_days") for s in stages}
    now = utc_now()
    for l in leads:
        prob = stage_prob.get(l["stage"], 0)
        l["weighted_value"] = round(float(l.get("estimated_budget") or 0) * prob / 100.0, 2)
        entered = l.get("stage_entered_at") or l.get("updated_at")
        days_in = max(0, int((now - entered).total_seconds() // 86400)) if entered else 0
        l["days_in_stage"] = days_in
        max_age = stage_max_age.get(l["stage"])
        l["is_aging"] = bool(max_age is not None and days_in > int(max_age))
    return {"pipeline": pl, "stages": stages, "leads": leads}


def move_lead(
    lead_id: int,
    to_stage: str,
    actor_id: int,
    *,
    next_action: str | None = None,
    next_action_due: date | str | None = None,
    field_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move a lead to target stage enforcing crm_pipeline_stages required_fields, next_action, and won evidence."""
    to_stage_clean = (to_stage or "").strip()
    updates = dict(field_updates or {})

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM leads WHERE id = %s FOR UPDATE", (lead_id,))
        lead = cur.fetchone()
        if not lead:
            raise LookupError("Lead not found.")
        cur.execute(
            "SELECT * FROM crm_pipeline_stages WHERE pipeline_id = %s AND stage_key = %s AND is_active = TRUE",
            (lead["pipeline_id"], to_stage_clean),
        )
        target_stage = cur.fetchone()
        if not target_stage:
            raise ValidationError(f"Unknown or inactive stage '{to_stage_clean}' for pipeline.")

        org_id = updates.get("organization_id", lead.get("organization_id"))
        if org_id in ("", None):
            org_id = None
        else:
            org_id = bounded_int(org_id, 1, 10_000_000)

        budget = lead.get("estimated_budget") or Decimal("0")
        if "estimated_budget" in updates and updates["estimated_budget"] not in (None, ""):
            try:
                budget = Decimal(str(updates["estimated_budget"]).strip())
            except InvalidOperation:
                raise ValidationError("estimated_budget must be numeric.") from None
            if budget < 0:
                raise ValidationError("estimated_budget must be non-negative.")

        lost_reason = clean_text(updates.get("lost_reason", lead.get("lost_reason") or ""), 500, keep_newlines=False)
        eff_next_action = clean_text(
            next_action if next_action is not None else updates.get("next_action", lead.get("next_action") or ""),
            300,
            keep_newlines=False,
        )
        eff_due = next_action_due if next_action_due is not None else updates.get("next_action_due", lead.get("next_action_due"))
        if isinstance(eff_due, str) and eff_due.strip():
            try:
                eff_due = date.fromisoformat(eff_due.strip())
            except ValueError:
                raise ValidationError("next_action_due must be YYYY-MM-DD.") from None
        elif eff_due == "":
            eff_due = None

        # Check required fields configured on stage
        missing: list[str] = []
        field_vals = {
            "organization_id": org_id,
            "estimated_budget": budget if budget and budget > 0 else None,
            "lost_reason": lost_reason,
            "next_action": eff_next_action,
            "primary_person_id": updates.get("primary_person_id", lead.get("primary_person_id")),
        }
        for req_f in target_stage.get("required_fields") or []:
            if not field_vals.get(req_f):
                missing.append(req_f)
        if missing:
            raise ValidationError(f"Stage '{to_stage_clean}' requires: {', '.join(missing)}.")

        if target_stage.get("requires_next_action") and not eff_next_action:
            raise ValidationError(f"Stage '{to_stage_clean}' requires a next_action.")

        if to_stage_clean == "won":
            cur.execute(
                """
                SELECT 1 FROM esign_requests er
                JOIN proposals p ON p.id = er.entity_id
                WHERE er.entity_type = 'proposal' AND er.status = 'signed' AND p.lead_id = %s
                LIMIT 1
                """,
                (lead_id,),
            )
            has_signed = cur.fetchone() is not None
            has_paid_deposit = False
            if not has_signed:
                cur.execute(
                    """
                    SELECT 1 FROM invoices i
                    WHERE i.status = 'paid' AND i.milestone_type = 'deposit'
                      AND (
                          i.client_id = %s
                          OR (%s::integer IS NOT NULL AND i.client_id IN (SELECT id FROM clients WHERE organization_id = %s))
                      )
                    LIMIT 1
                    """,
                    (lead.get("converted_client_id"), org_id, org_id),
                )
                has_paid_deposit = cur.fetchone() is not None
            if not (has_signed or has_paid_deposit):
                raise ValidationError("Entering 'won' requires a signed e-sign proposal or a paid deposit invoice.")

        now = utc_now()
        from_stage = lead["stage"]
        won_at = now if to_stage_clean == "won" else lead.get("won_at")
        lost_at = now if to_stage_clean == "lost" else lead.get("lost_at")
        cur.execute(
            """
            UPDATE leads
            SET stage = %s,
                organization_id = %s,
                estimated_budget = %s,
                lost_reason = %s,
                next_action = %s,
                next_action_due = %s,
                stage_entered_at = CASE WHEN stage IS DISTINCT FROM %s THEN %s ELSE stage_entered_at END,
                won_at = %s,
                lost_at = %s,
                updated_at = %s
            WHERE id = %s
            RETURNING *
            """,
            (
                to_stage_clean, org_id, budget, lost_reason, eff_next_action, eff_due,
                to_stage_clean, now, won_at, lost_at, now, lead_id,
            ),
        )
        updated = cur.fetchone()
        cur.execute(
            """
            INSERT INTO lead_stage_history (lead_id, from_stage, to_stage, changed_by, next_action, next_action_due)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (lead_id, from_stage, to_stage_clean, actor_id, eff_next_action, eff_due),
        )
        if to_stage_clean == "lost":
            cur.execute(
                "UPDATE email_sequence_enrollments SET status = 'stopped', stopped_reason = 'lead_lost' WHERE lead_id = %s AND status = 'active'",
                (lead_id,),
            )
        weighted = round(float(budget) * int(target_stage["probability_pct"]) / 100.0, 2)
        log_audit(
            "lead_moved",
            "lead",
            lead_id,
            old_data={"stage": from_stage},
            new_data={"stage": to_stage_clean, "weighted_value": weighted, "next_action": eff_next_action},
            actor_id=actor_id,
            cur=cur,
        )
        try:
            trigger_automations(
                "lead.stage_changed",
                {"lead_id": lead_id, "from": from_stage, "to": to_stage_clean, "weighted_value": weighted},
                previous={"stage": from_stage},
                cur=cur,
            )
            if is_crm_v3() and to_stage_clean in ("won", "lost"):
                ev = "deal.won" if to_stage_clean == "won" else "deal.lost"
                trigger_automations(
                    ev,
                    {
                        "entity_type": "lead",
                        "entity_id": lead_id,
                        "lead_id": lead_id,
                        "lead_name": updated.get("lead_name"),
                        "organization_id": updated.get("organization_id"),
                        "stage": to_stage_clean,
                        "owner_id": updated.get("owner_id"),
                        "outcome": to_stage_clean,
                    },
                    idempotency_key_base=f"{ev}:{lead_id}",
                    cur=cur,
                )
        except Exception:
            _logger.warning("lead.stage_changed automation trigger failed", exc_info=True)
        return updated


def run_youtube_metrics_refresh() -> dict[str, Any]:
    """Nightly YouTube Data API v3 sync capped by crm.youtube_daily_quota_units."""
    configured, _ = YouTubeDataAdapter.is_configured()
    if not configured:
        return {"status": "unconfigured", "updated": 0, "quota_used": 0}
    daily_cap = int(get_setting("crm", "youtube_daily_quota_units", 2000) or 2000)
    if daily_cap <= 0:
        return {"status": "quota_disabled", "updated": 0, "quota_used": 0}
    used_row = query_one(
        """
        SELECT COALESCE(SUM((payload_json ->> 'quota_units')::INTEGER), 0) AS used
        FROM integration_events
        WHERE provider = 'youtube_data' AND created_at >= DATE_TRUNC('day', NOW() AT TIME ZONE 'UTC')
        """
    )
    spent = int((used_row or {}).get("used") or 0)
    orgs = query_all(
        """
        SELECT id, youtube_channel_id
        FROM organizations
        WHERE merged_into_id IS NULL AND youtube_channel_id IS NOT NULL
        ORDER BY metrics_refreshed_at ASC NULLS FIRST, id ASC
        LIMIT 100
        """
    )
    updated = 0
    for org in orgs:
        if spent >= daily_cap:
            break
        res = YouTubeDataAdapter.fetch_channel_stats(org["youtube_channel_id"])
        q = int(res.get("quota_units") or 0)
        spent += q
        if q:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO integration_events (provider, event_type, payload_json, status) VALUES ('youtube_data', 'metrics_refresh', %s, %s)",
                    (Jsonb({"organization_id": org["id"], "quota_units": q}), "succeeded" if res.get("ok") else "failed"),
                )
        if res.get("ok"):
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """
                    UPDATE organizations
                    SET subscriber_count = %s,
                        upload_cadence_per_month = COALESCE(%s, upload_cadence_per_month),
                        avg_video_minutes = COALESCE(%s, avg_video_minutes),
                        metrics_refreshed_at = NOW(),
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (res.get("subscriber_count"), res.get("upload_cadence_per_month"), res.get("avg_video_minutes"), org["id"]),
                )
            updated += 1
    return {"status": "ok", "updated": updated, "quota_used": spent}


# ---------------------------------------------------------------------------
# ERP v3 Phase 5: Unified Deal Board, 3-Column Record View, Client Health & CSV Preview
# ---------------------------------------------------------------------------

def get_deal_board_v3(user: dict[str, Any], pipeline_id: int | None = None) -> dict[str, Any]:
    """Return deal board enriched with stage guardrails, missing_next_action & aging indicators."""
    base = get_pipeline_board(user, pipeline_id=pipeline_id)
    stages = base.get("stages") or []
    deals = base.get("leads") or []
    stage_meta = {s["stage_key"]: s for s in stages}

    person_ids = sorted({int(d["primary_person_id"]) for d in deals if d.get("primary_person_id")})
    people_map: dict[int, str] = {}
    if person_ids:
        for p in query_all("SELECT id, full_name FROM crm_people WHERE id = ANY(%s)", (person_ids,)):
            people_map[int(p["id"])] = p["full_name"]

    stage_totals: dict[str, dict[str, Any]] = {
        s["stage_key"]: {"count": 0, "weighted_total": 0.0, "raw_total": 0.0}
        for s in stages
    }
    for d in deals:
        st = stage_meta.get(d["stage"]) or {}
        req_next = bool(st.get("requires_next_action"))
        has_next = bool((d.get("next_action") or "").strip())
        d["missing_next_action"] = req_next and not has_next
        d["primary_person_name"] = people_map.get(int(d["primary_person_id"])) if d.get("primary_person_id") else ""
        owner_name = (d.get("owner_name") or "").strip()
        d["owner_initials"] = "".join(w[0].upper() for w in owner_name.split()[:2]) if owner_name else "?"
        bucket = stage_totals.get(d["stage"])
        if bucket is not None:
            bucket["count"] += 1
            bucket["weighted_total"] = round(bucket["weighted_total"] + float(d.get("weighted_value") or 0), 2)
            bucket["raw_total"] = round(bucket["raw_total"] + float(d.get("estimated_budget") or 0), 2)

    for s in stages:
        b = stage_totals.get(s["stage_key"]) or {"count": 0, "weighted_total": 0.0, "raw_total": 0.0}
        s["deal_count"] = b["count"]
        s["weighted_total"] = b["weighted_total"]
        s["raw_total"] = b["raw_total"]

    return {"pipeline": base.get("pipeline"), "stages": stages, "deals": deals}


def check_deal_move_requirements(lead_id: int, to_stage: str, data: dict[str, Any]) -> tuple[list[str], bool]:
    """Inspect target stage required_fields / requires_next_action before calling move_lead."""
    lead = query_one("SELECT * FROM leads WHERE id = %s", (lead_id,))
    if not lead:
        raise LookupError("Deal not found.")
    st = query_one(
        "SELECT * FROM crm_pipeline_stages WHERE pipeline_id = %s AND stage_key = %s AND is_active = TRUE",
        (lead["pipeline_id"], (to_stage or "").strip()),
    )
    if not st:
        raise ValidationError(f"Unknown or inactive stage '{to_stage}'.")

    updates = dict(data.get("fields") if isinstance(data.get("fields"), dict) else {})
    for k in ("organization_id", "estimated_budget", "lost_reason", "next_action", "primary_person_id"):
        if k in data and k not in updates:
            updates[k] = data[k]

    eff_org = updates.get("organization_id", lead.get("organization_id"))
    eff_budget = updates.get("estimated_budget", lead.get("estimated_budget"))
    try:
        budget_ok = Decimal(str(eff_budget)) > 0 if eff_budget not in (None, "") else False
    except (InvalidOperation, ValueError):
        budget_ok = False
    eff_lost = clean_text(updates.get("lost_reason", lead.get("lost_reason") or ""), 500, keep_newlines=False)
    eff_next = clean_text(updates.get("next_action", lead.get("next_action") or ""), 300, keep_newlines=False)
    eff_person = updates.get("primary_person_id", lead.get("primary_person_id"))

    vals = {
        "organization_id": eff_org if eff_org not in ("", None, 0) else None,
        "estimated_budget": eff_budget if budget_ok else None,
        "lost_reason": eff_lost or None,
        "next_action": eff_next or None,
        "primary_person_id": eff_person if eff_person not in ("", None, 0) else None,
    }
    missing = [f for f in (st.get("required_fields") or []) if not vals.get(f)]
    if (to_stage or "").strip() == "lost" and not eff_lost and "lost_reason" not in missing:
        missing.append("lost_reason")
    needs_next = bool(st.get("requires_next_action")) and not eff_next
    return missing, needs_next


def compute_client_health(*, org_id: int | None = None, client_id: int | None = None, include_finance: bool = False) -> dict[str, Any]:
    """Compute Organization/Client Health block: on-time delivery, revisions/video, days to pay, last contact, open deals, active retainers."""
    client_ids: list[int] = []
    if client_id:
        client_ids.append(int(client_id))
    if org_id:
        for r in query_all("SELECT id FROM clients WHERE organization_id = %s", (int(org_id),)):
            if int(r["id"]) not in client_ids:
                client_ids.append(int(r["id"]))

    on_time_rate: float | None = None
    revs_per_video: float = 0.0
    days_to_pay: float | None = None
    active_retainers = 0
    if client_ids:
        d_stats = query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE status IN ('delivered', 'completed') OR stage = 'final_delivery') AS finished,
                   COUNT(*) FILTER (WHERE (status IN ('delivered', 'completed') OR stage = 'final_delivery')
                                      AND (delivered_at IS NULL OR delivered_at <= due_at)) AS on_time,
                   COALESCE(AVG(revision_count), 0) AS avg_rev
            FROM deliverables
            WHERE client_id = ANY(%s)
            """,
            (client_ids,),
        ) or {}
        fin = int(d_stats.get("finished") or 0)
        on_time_rate = round((int(d_stats.get("on_time") or 0) / fin * 100.0), 1) if fin > 0 else None
        revs_per_video = round(float(d_stats.get("avg_rev") or 0), 2)

        ret_row = query_one(
            """
            SELECT COUNT(*) AS c
            FROM contracts ctr
            JOIN contract_versions cv ON cv.contract_id = ctr.id AND cv.version_number = ctr.current_version
            WHERE ctr.client_id = ANY(%s) AND ctr.status = 'active' AND cv.billing_type = 'retainer'
            """,
            (client_ids,),
        )
        active_retainers = int((ret_row or {}).get("c") or 0)

        if include_finance:
            dtp_row = query_one(
                """
                SELECT AVG((p.payment_date - i.issue_date)) AS avg_days
                FROM payments p
                JOIN invoices i ON i.id = p.invoice_id
                WHERE i.client_id = ANY(%s) AND p.status = 'posted'
                """,
                (client_ids,),
            )
            if dtp_row and dtp_row.get("avg_days") is not None:
                days_to_pay = round(float(dtp_row["avg_days"]), 1)

    open_deals = 0
    lead_ids: list[int] = []
    if org_id:
        for lr in query_all("SELECT id, stage FROM leads WHERE organization_id = %s", (int(org_id),)):
            lead_ids.append(int(lr["id"]))
            if lr["stage"] not in ("won", "lost"):
                open_deals += 1
    elif client_ids:
        for lr in query_all("SELECT id, stage FROM leads WHERE converted_client_id = ANY(%s)", (client_ids,)):
            lead_ids.append(int(lr["id"]))
            if lr["stage"] not in ("won", "lost"):
                open_deals += 1

    last_ts = None
    ts_candidates: list[Any] = []
    if lead_ids:
        r1 = query_one("SELECT MAX(em.sent_at) AS ts FROM email_messages em JOIN email_threads et ON et.id = em.thread_id WHERE et.lead_id = ANY(%s)", (lead_ids,))
        if r1 and r1.get("ts"):
            ts_candidates.append(r1["ts"])
        r2 = query_one("SELECT MAX(starts_at) AS ts FROM meetings WHERE lead_id = ANY(%s)", (lead_ids,))
        if r2 and r2.get("ts"):
            ts_candidates.append(r2["ts"])
        r3 = query_one("SELECT MAX(created_at) AS ts FROM lead_touchpoints WHERE lead_id = ANY(%s)", (lead_ids,))
        if r3 and r3.get("ts"):
            ts_candidates.append(r3["ts"])
    if org_id:
        r4 = query_one("SELECT MAX(created_at) AS ts FROM scheduled_activities WHERE entity_type = 'organization' AND entity_id = %s", (int(org_id),))
        if r4 and r4.get("ts"):
            ts_candidates.append(r4["ts"])
    if ts_candidates:
        last_ts = max(ts_candidates).isoformat()

    return {
        "on_time_delivery_rate": on_time_rate,
        "revisions_per_video": revs_per_video,
        "days_to_pay": days_to_pay,
        "last_contact_at": last_ts,
        "open_deals": open_deals,
        "active_retainers": active_retainers,
    }


def _collect_record_activity_stream(
    *,
    lead_ids: list[int],
    person_ids: list[int],
    org_id: int | None,
    client_ids: list[int],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    # 1. Notes / chatter
    clauses: list[str] = []
    params: list[Any] = []
    if lead_ids:
        clauses.append("(cm.entity_type = 'lead' AND cm.entity_id = ANY(%s))")
        params.append(lead_ids)
    if person_ids:
        clauses.append("(cm.entity_type = 'person' AND cm.entity_id = ANY(%s))")
        params.append(person_ids)
    if org_id:
        clauses.append("(cm.entity_type = 'organization' AND cm.entity_id = %s)")
        params.append(int(org_id))
    if client_ids:
        clauses.append("(cm.entity_type = 'client' AND cm.entity_id = ANY(%s))")
        params.append(client_ids)
    if clauses:
        for r in query_all(
            f"""
            SELECT cm.id, cm.body, cm.message_type, cm.created_at AS ts, u.full_name AS actor_name
            FROM chatter_messages cm LEFT JOIN users u ON u.id = cm.author_id
            WHERE {' OR '.join(clauses)}
            ORDER BY cm.created_at DESC LIMIT 40
            """,  # nosec B608  # clauses built from static literal entity filters; ids bound via %s
            tuple(params),
        ):
            events.append({"kind": "note", "ts": r["ts"], "actor": r.get("actor_name") or "Team", "title": "Note", "detail": r["body"]})

    # 2. Scheduled activities (calls, meetings, follow_ups)
    sa_clauses: list[str] = []
    sa_params: list[Any] = []
    if lead_ids:
        sa_clauses.append("(sa.entity_type = 'lead' AND sa.entity_id = ANY(%s))")
        sa_params.append(lead_ids)
    if person_ids:
        sa_clauses.append("(sa.entity_type = 'person' AND sa.entity_id = ANY(%s))")
        sa_params.append(person_ids)
    if org_id:
        sa_clauses.append("(sa.entity_type = 'organization' AND sa.entity_id = %s)")
        sa_params.append(int(org_id))
    if client_ids:
        sa_clauses.append("(sa.entity_type = 'client' AND sa.entity_id = ANY(%s))")
        sa_params.append(client_ids)
    if sa_clauses:
        for r in query_all(
            f"""
            SELECT sa.*, u.full_name AS actor_name
            FROM scheduled_activities sa LEFT JOIN users u ON u.id = COALESCE(sa.done_by, sa.created_by, sa.assigned_to)
            WHERE {' OR '.join(sa_clauses)}
            ORDER BY COALESCE(sa.done_at, sa.created_at) DESC LIMIT 40
            """,  # nosec B608  # sa_clauses built from static literal entity filters; ids bound via %s
            tuple(sa_params),
        ):
            kind = "call" if r["activity_type"] == "call" else ("meeting" if r["activity_type"] == "meeting" else "task")
            events.append({
                "kind": kind,
                "ts": r.get("done_at") or r["created_at"],
                "actor": r.get("actor_name") or "Team",
                "title": f"{r['activity_type'].replace('_', ' ').title()}: {r['summary']}",
                "detail": r.get("note") or "",
                "status": r["status"],
            })

    # 3. Emails
    e_clauses: list[str] = []
    e_params: list[Any] = []
    if lead_ids:
        e_clauses.append("et.lead_id = ANY(%s)")
        e_params.append(lead_ids)
    if person_ids:
        e_clauses.append("et.person_id = ANY(%s)")
        e_params.append(person_ids)
    if e_clauses:
        for r in query_all(
            f"""
            SELECT em.sent_at AS ts, em.direction, em.from_email, em.snippet, et.subject, et.category
            FROM email_messages em JOIN email_threads et ON et.id = em.thread_id
            WHERE {' OR '.join(e_clauses)}
            ORDER BY em.sent_at DESC LIMIT 30
            """,  # nosec B608  # e_clauses built from static literal filters; ids bound via %s
            tuple(e_params),
        ):
            events.append({
                "kind": "email",
                "ts": r["ts"],
                "actor": r["from_email"],
                "title": f"Email ({r['direction']}): {r.get('subject') or '(no subject)'}",
                "detail": r.get("snippet") or "",
                "category": r.get("category"),
            })

    # 4. Meetings
    m_clauses: list[str] = []
    m_params: list[Any] = []
    if lead_ids:
        m_clauses.append("m.lead_id = ANY(%s)")
        m_params.append(lead_ids)
    if person_ids:
        m_clauses.append("m.person_id = ANY(%s)")
        m_params.append(person_ids)
    if org_id:
        m_clauses.append("m.organization_id = %s")
        m_params.append(int(org_id))
    if m_clauses:
        for r in query_all(
            f"""
            SELECT m.*, u.full_name AS host_name
            FROM meetings m LEFT JOIN users u ON u.id = m.host_user_id
            WHERE {' OR '.join(m_clauses)}
            ORDER BY m.starts_at DESC LIMIT 20
            """,  # nosec B608  # m_clauses built from static literal filters; ids bound via %s
            tuple(m_params),
        ):
            events.append({
                "kind": "meeting",
                "ts": r["starts_at"],
                "actor": r.get("host_name") or "Host",
                "title": f"Meeting ({r['status']}): {r['title']}",
                "detail": r.get("outcome_notes") or r.get("event_type_name") or "",
            })

    # 5. Stage changes & Proposals & Internal tasks (for leads)
    if lead_ids:
        for r in query_all(
            """
            SELECT lsh.*, u.full_name AS actor_name, l.lead_name
            FROM lead_stage_history lsh JOIN leads l ON l.id = lsh.lead_id LEFT JOIN users u ON u.id = lsh.changed_by
            WHERE lsh.lead_id = ANY(%s) ORDER BY lsh.created_at DESC LIMIT 30
            """,
            (lead_ids,),
        ):
            events.append({
                "kind": "stage",
                "ts": r["created_at"],
                "actor": r.get("actor_name") or "System",
                "title": f"Stage: {r.get('from_stage') or 'new'} -> {r['to_stage']}",
                "detail": r.get("next_action") or "",
            })
        for r in query_all("SELECT id, title, status, total_amount, currency, created_at FROM proposals WHERE lead_id = ANY(%s) ORDER BY id DESC LIMIT 20", (lead_ids,)):
            events.append({
                "kind": "proposal",
                "ts": r["created_at"],
                "actor": "CRM",
                "title": f"Proposal: {r['title']} ({r['status']})",
                "detail": f"{r['currency']} {r['total_amount']}",
            })
        for r in query_all("SELECT id, title, status, due_on, created_at FROM internal_tasks WHERE lead_id = ANY(%s) ORDER BY id DESC LIMIT 20", (lead_ids,)):
            events.append({
                "kind": "task",
                "ts": r["created_at"],
                "actor": "Task",
                "title": f"Task ({r['status']}): {r['title']}",
                "detail": f"Due {r['due_on']}" if r.get("due_on") else "",
            })

    events.sort(key=lambda ev: ev["ts"], reverse=True)
    return events[:80]


def get_record_v3(user: dict[str, Any], kind: str, record_id: int) -> dict[str, Any] | None:
    """Unified 3-column record payload for deal | person | organization | client."""
    from app.crm_journey import lead_in_scope
    from app.permissions import decide
    from app.scheduling_service import configured_calendly_url

    k = (kind or "").strip().lower()
    if k not in ("deal", "person", "organization", "client"):
        raise ValidationError("Unsupported record kind; expected deal, person, organization, or client.")

    include_finance = decide(user, "accounting", "view").allowed
    lead_ids: list[int] = []
    person_ids: list[int] = []
    org_id: int | None = None
    client_ids: list[int] = []
    record: dict[str, Any] | None = None

    if k == "deal":
        record = query_one(
            """
            SELECT l.*, o.name AS organization_name, u.full_name AS owner_name, p.full_name AS primary_person_name
            FROM leads l
            LEFT JOIN organizations o ON o.id = l.organization_id
            LEFT JOIN users u ON u.id = l.owner_id
            LEFT JOIN crm_people p ON p.id = l.primary_person_id
            WHERE l.id = %s
            """,
            (record_id,),
        )
        if not record or not lead_in_scope(user, record):
            return None
        lead_ids = [int(record["id"])]
        if record.get("organization_id"):
            org_id = int(record["organization_id"])
        if record.get("primary_person_id"):
            person_ids = [int(record["primary_person_id"])]
        if record.get("converted_client_id"):
            client_ids = [int(record["converted_client_id"])]
    elif k == "person":
        detail = get_person_detail(record_id)
        if not detail:
            return None
        record = detail["person"]
        person_ids = [record_id]
        lead_ids = [int(l["id"]) for l in detail.get("leads") or []]
        if detail.get("organizations"):
            org_id = int(detail["organizations"][0]["id"])
    elif k == "organization":
        detail = get_organization_detail(record_id, include_finance=include_finance)
        if not detail:
            return None
        record = detail["organization"]
        org_id = record_id
        person_ids = [int(p["id"]) for p in detail.get("people") or []]
        lead_ids = [int(l["id"]) for l in detail.get("leads") or []]
        client_ids = [int(r["id"]) for r in query_all("SELECT id FROM clients WHERE organization_id = %s", (record_id,))]
    else:  # client
        record = query_one("SELECT * FROM clients WHERE id = %s", (record_id,))
        if not record:
            return None
        client_ids = [record_id]
        if record.get("organization_id"):
            org_id = int(record["organization_id"])
        for lr in query_all("SELECT id FROM leads WHERE converted_client_id = %s", (record_id,)):
            lead_ids.append(int(lr["id"]))

    if org_id and not client_ids:
        client_ids = [int(r["id"]) for r in query_all("SELECT id FROM clients WHERE organization_id = %s", (org_id,))]

    orgs = query_all("SELECT * FROM organizations WHERE id = %s AND merged_into_id IS NULL", (org_id,)) if org_id else []
    people = (
        query_all(
            """
            SELECT cp.*, op.relationship, op.is_primary
            FROM organization_people op JOIN crm_people cp ON cp.id = op.person_id
            WHERE op.organization_id = %s AND cp.merged_into_id IS NULL
            ORDER BY op.is_primary DESC, cp.id ASC
            """,
            (org_id,),
        )
        if org_id
        else (query_all("SELECT * FROM crm_people WHERE id = ANY(%s)", (person_ids,)) if person_ids else [])
    )
    deals = (
        query_all("SELECT * FROM leads WHERE id = ANY(%s) OR organization_id = %s ORDER BY id DESC LIMIT 30", (lead_ids or [-1], org_id))
        if org_id is not None
        else (query_all("SELECT * FROM leads WHERE id = ANY(%s) ORDER BY id DESC LIMIT 30", (lead_ids,)) if lead_ids else [])
    )
    proposals = query_all("SELECT * FROM proposals WHERE lead_id = ANY(%s) ORDER BY id DESC LIMIT 30", (lead_ids,)) if lead_ids else []
    contracts = (
        query_all(
            """
            SELECT c.*, cv.billing_type, cv.monthly_fee, cv.currency
            FROM contracts c
            LEFT JOIN contract_versions cv ON cv.contract_id = c.id AND cv.version_number = c.current_version
            WHERE c.client_id = ANY(%s) ORDER BY c.id DESC
            """,
            (client_ids,),
        )
        if client_ids
        else []
    )
    if not include_finance:
        for c in contracts:
            c["monthly_fee"] = None
    projects = query_all("SELECT id, title, status, pm_id, currency FROM projects WHERE client_id = ANY(%s) ORDER BY id DESC LIMIT 20", (client_ids,)) if client_ids else []
    deliverables = query_all("SELECT id, title, status, stage, due_at, sla_status FROM deliverables WHERE client_id = ANY(%s) ORDER BY id DESC LIMIT 30", (client_ids,)) if client_ids else []
    invoices = (
        query_all("SELECT id, invoice_number, status, total_amount, currency, issue_date, due_date FROM invoices WHERE client_id = ANY(%s) ORDER BY id DESC LIMIT 30", (client_ids,))
        if (include_finance and client_ids)
        else []
    )

    stream = _collect_record_activity_stream(lead_ids=lead_ids, person_ids=person_ids, org_id=org_id, client_ids=client_ids)
    health = compute_client_health(org_id=org_id, client_id=client_ids[0] if client_ids else None, include_finance=include_finance) if (org_id or client_ids) else None

    email_intel: dict[str, Any] | None = None
    if k in ("person", "organization"):
        th_q = (
            query_one(
                """
                SELECT et.category, et.last_message_at,
                       (SELECT COUNT(*) FROM email_messages em WHERE em.thread_id = et.id) AS msg_count
                FROM email_threads et
                WHERE (%s::int[] <> '{}' AND et.person_id = ANY(%s))
                   OR (%s::int[] <> '{}' AND et.lead_id = ANY(%s))
                ORDER BY et.last_message_at DESC NULLS LAST LIMIT 1
                """,
                (person_ids, person_ids, lead_ids, lead_ids),
            )
            if (person_ids or lead_ids)
            else None
        )
        cat = (th_q or {}).get("category")
        next_map = {
            "interested": "Send booking link / move to Discovery",
            "objection": "Address objection with case study",
            "ooo": "Reschedule follow-up after return",
            "unsubscribe": "Do not email (suppressed)",
            "bounce": "Verify alternate email",
        }
        org_row = orgs[0] if orgs else None
        email_intel = {
            "last_contact_at": (th_q or {}).get("last_message_at").isoformat() if (th_q and th_q.get("last_message_at")) else (health["last_contact_at"] if health else None),
            "email_count": int((th_q or {}).get("msg_count") or 0),
            "latest_reply_category": cat,
            "suggested_next_action": next_map.get(cat or "", "Follow up or schedule discovery call"),
            "youtube_stats": (
                {
                    "subscriber_count": org_row.get("subscriber_count"),
                    "subscriber_tier": org_row.get("subscriber_tier"),
                    "upload_cadence_per_month": float(org_row["upload_cadence_per_month"]) if org_row.get("upload_cadence_per_month") is not None else None,
                    "avg_video_minutes": float(org_row["avg_video_minutes"]) if org_row.get("avg_video_minutes") is not None else None,
                    "channel_url": org_row.get("channel_url") or "",
                }
                if org_row
                else None
            ),
        }

    base_book = configured_calendly_url()
    booking_url = base_book
    if base_book and k in ("deal", "person"):
        from urllib.parse import urlencode

        nm = record.get("full_name") or record.get("lead_name") or ""
        em = record.get("email") or record.get("contact_email") or ""
        qs = urlencode({kk: vv for kk, vv in (("name", nm), ("email", em)) if vv})
        if qs:
            sep = "&" if "?" in base_book else "?"
            booking_url = f"{base_book}{sep}{qs}"

    cf_kind = "lead" if k == "deal" else k
    return {
        "kind": k,
        "record": record,
        "activity_stream": stream,
        "related": {
            "organizations": orgs,
            "people": people,
            "deals": deals,
            "proposals": proposals,
            "contracts": contracts,
            "projects": projects,
            "deliverables": deliverables,
            "invoices": invoices,
        },
        "client_health": health,
        "email_intelligence": email_intel,
        "booking_url": booking_url,
        "custom_fields": get_custom_fields(cf_kind),
        "custom_values": get_custom_values(cf_kind, record_id),
    }


def log_record_call(user: dict[str, Any], kind: str, record_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """Log a completed call activity + chatter note + optional lead next_action update."""
    from app.crm_journey import record_touchpoint

    k = (kind or "").strip().lower()
    if k not in ("deal", "person", "organization", "client"):
        raise ValidationError("Unsupported record kind.")
    rec = get_record_v3(user, k, record_id)
    if not rec:
        raise LookupError(f"{k} #{record_id} not found.")

    summary = clean_text(data.get("summary") or data.get("outcome") or "Discovery call", 140, keep_newlines=False)
    notes = clean_text(data.get("notes") or data.get("detail") or "", 2000)
    next_act = clean_text(data.get("next_action") or "", 300, keep_newlines=False)
    next_due = None
    if data.get("next_action_due"):
        try:
            next_due = date.fromisoformat(str(data["next_action_due"]).strip())
        except ValueError:
            raise ValidationError("next_action_due must be YYYY-MM-DD") from None

    entity_type = "lead" if k == "deal" else k
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO scheduled_activities (
                entity_type, entity_id, activity_type, summary, note, due_date,
                assigned_to, created_by, status, done_at, done_by
            )
            VALUES (%s, %s, 'call', %s, %s, CURRENT_DATE, %s, %s, 'done', NOW(), %s)
            RETURNING *
            """,
            (entity_type, record_id, summary, notes, user["id"], user["id"], user["id"]),
        )
        act = cur.fetchone()
        cur.execute(
            "INSERT INTO chatter_messages (entity_type, entity_id, author_id, message_type, body) VALUES (%s, %s, %s, 'note', %s)",
            (entity_type, record_id, user["id"], f"[Call] {summary}" + (f" — {notes}" if notes else "")),
        )
        if k == "deal":
            if next_act:
                cur.execute(
                    "UPDATE leads SET next_action = %s, next_action_due = COALESCE(%s, next_action_due), updated_at = NOW() WHERE id = %s",
                    (next_act, next_due, record_id),
                )
            record_touchpoint(record_id, None, "call_logged", summary, notes, actor_id=user["id"], cur=cur)
        log_audit("crm_call_logged", entity_type, record_id, new_data={"summary": summary, "activity_id": act["id"]}, actor_id=user["id"], cur=cur)
        return act


def preview_contacts_csv_import(data: dict[str, Any]) -> dict[str, Any]:
    """Parse CSV text or JSON rows and preview duplicates against leads, crm_people, and organizations."""
    import csv
    import io

    rows_in = data.get("rows")
    if not rows_in and data.get("csv_text"):
        try:
            reader = csv.DictReader(io.StringIO(clean_text(data["csv_text"], 1_000_000)))
            rows_in = list(reader)
        except csv.Error:
            raise ValidationError("csv_text is malformed") from None
    if not isinstance(rows_in, list) or not rows_in:
        raise ValidationError("Provide a non-empty 'rows' array or 'csv_text'.")
    if len(rows_in) > 500:
        raise ValidationError("Maximum 500 rows per import preview.")

    preview_rows: list[dict[str, Any]] = []
    new_cnt = 0
    dup_cnt = 0
    inv_cnt = 0
    seen_emails: set[str] = set()

    for idx, raw in enumerate(rows_in):
        if not isinstance(raw, dict):
            inv_cnt += 1
            preview_rows.append({"index": idx, "status": "invalid", "match_reason": "Row must be an object", "matched_id": None, "cleaned": {}})
            continue
        name = clean_text(raw.get("lead_name") or raw.get("full_name") or raw.get("name"), 200, keep_newlines=False)
        email_raw = str(raw.get("contact_email") or raw.get("email") or "").strip()
        email = clean_email(email_raw) if email_raw else ""
        brand = clean_text(raw.get("brand_name") or raw.get("brand") or raw.get("organization") or "", 200, keep_newlines=False)
        ch_url = normalize_channel_url(raw.get("creator_channel_url") or raw.get("channel_url") or "")
        dom = normalize_domain(raw.get("primary_domain") or raw.get("domain") or "")
        yt_id = extract_youtube_channel_id(ch_url)

        if not name or (email_raw and not email):
            inv_cnt += 1
            preview_rows.append({
                "index": idx,
                "status": "invalid",
                "match_reason": "Missing name or invalid email",
                "matched_id": None,
                "cleaned": {"name": name, "email": email_raw, "brand_name": brand, "channel_url": ch_url},
            })
            continue

        match_reason = ""
        matched_id = None
        if email:
            low = email.lower()
            if low in seen_emails:
                match_reason = "duplicate_in_batch"
            else:
                seen_emails.add(low)
                p_hit = query_one("SELECT id FROM crm_people WHERE email_lower = %s AND merged_into_id IS NULL", (low,))
                if p_hit:
                    match_reason = "existing_person_email"
                    matched_id = int(p_hit["id"])
                else:
                    l_hit = query_one("SELECT id FROM leads WHERE lower(contact_email) = %s ORDER BY id DESC LIMIT 1", (low,))
                    if l_hit:
                        match_reason = "existing_lead_email"
                        matched_id = int(l_hit["id"])
        if not match_reason and (dom or yt_id or ch_url):
            org_hits = find_organization_dedupe_matches(dom, yt_id, ch_url)
            if org_hits:
                match_reason = f"existing_org_{org_hits[0]['match_key']}"
                matched_id = int(org_hits[0]["id"])

        if match_reason:
            dup_cnt += 1
            status = "duplicate"
        else:
            new_cnt += 1
            status = "new"

        preview_rows.append({
            "index": idx,
            "status": status,
            "match_reason": match_reason,
            "matched_id": matched_id,
            "cleaned": {
                "name": name,
                "email": email,
                "brand_name": brand,
                "channel_url": ch_url,
                "primary_domain": dom,
            },
        })

    return {
        "ok": True,
        "total": len(preview_rows),
        "new_count": new_cnt,
        "duplicate_count": dup_cnt,
        "invalid_count": inv_cnt,
        "rows": preview_rows,
    }


def patch_record_v3(user: dict[str, Any], kind: str, record_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """Inline field update for deal | person | organization | client with RBAC & audit."""
    from app.crm_journey import lead_in_scope

    k = (kind or "").strip().lower()
    if k == "organization":
        return update_organization(record_id, user["id"], data)
    if k == "person":
        return update_person(record_id, user["id"], data)
    if k == "client":
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT * FROM clients WHERE id = %s FOR UPDATE", (record_id,))
            old = cur.fetchone()
            if not old:
                raise LookupError("Client not found.")
            company = clean_text(data["company_name"], 200, keep_newlines=False) if "company_name" in data else old["company_name"]
            if not company:
                raise ValidationError("company_name cannot be blank.")
            contact = clean_text(data["primary_contact_name"], 200, keep_newlines=False) if "primary_contact_name" in data else old["primary_contact_name"]
            email = old["primary_email"]
            if "primary_email" in data:
                raw_e = str(data.get("primary_email") or "").strip()
                email = (clean_email(raw_e) or "") if raw_e else ""
                if raw_e and not email:
                    raise ValidationError("Invalid primary_email.")
            phone = clean_text(data["primary_phone"], 40, keep_newlines=False) if "primary_phone" in data else old["primary_phone"]
            terms_days = bounded_int(data["payment_terms_days"], 0, 365) if "payment_terms_days" in data else old["payment_terms_days"]
            status = str(data.get("status", old["status"])).strip().lower()
            if status not in ("active", "paused", "churned"):
                raise ValidationError("Invalid client status.")
            cur.execute(
                """
                UPDATE clients
                SET company_name = %s, primary_contact_name = %s, primary_email = %s,
                    primary_phone = %s, payment_terms_days = %s, status = %s, updated_at = NOW()
                WHERE id = %s RETURNING *
                """,
                (company, contact, email, phone, terms_days, status, record_id),
            )
            updated = cur.fetchone()
            log_audit("client_updated", "client", record_id, old_data={"status": old["status"]}, new_data={"company_name": company, "status": status}, actor_id=user["id"], cur=cur)
            return updated

    if k != "deal":
        raise ValidationError("Unsupported record kind.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM leads WHERE id = %s FOR UPDATE", (record_id,))
        old = cur.fetchone()
        if not old or not lead_in_scope(user, old):
            raise LookupError("Deal not found.")
        lead_name = clean_text(data["lead_name"], 200, keep_newlines=False) if "lead_name" in data else old["lead_name"]
        if not lead_name:
            raise ValidationError("lead_name cannot be blank.")
        brand_name = clean_text(data["brand_name"], 200, keep_newlines=False) if "brand_name" in data else old["brand_name"]
        contact_email = old["contact_email"]
        if "contact_email" in data:
            raw_e = str(data.get("contact_email") or "").strip()
            contact_email = (clean_email(raw_e) or "") if raw_e else ""
            if raw_e and not contact_email:
                raise ValidationError("Invalid contact_email.")
        contact_phone = clean_text(data["contact_phone"], 40, keep_newlines=False) if "contact_phone" in data else old["contact_phone"]
        service_interest = clean_text(data["service_interest"], 200, keep_newlines=False) if "service_interest" in data else old["service_interest"]
        notes = clean_text(data["notes"], 4000) if "notes" in data else old["notes"]
        next_action = clean_text(data["next_action"], 300, keep_newlines=False) if "next_action" in data else old["next_action"]
        next_due = old["next_action_due"]
        if "next_action_due" in data:
            raw_d = str(data.get("next_action_due") or "").strip()
            if not raw_d:
                next_due = None
            else:
                try:
                    next_due = date.fromisoformat(raw_d)
                except ValueError:
                    raise ValidationError("next_action_due must be YYYY-MM-DD.") from None
        budget = old["estimated_budget"]
        if "estimated_budget" in data and data["estimated_budget"] not in (None, ""):
            try:
                budget = max(Decimal("0"), Decimal(str(data["estimated_budget"]).strip()))
            except InvalidOperation:
                raise ValidationError("estimated_budget must be numeric.") from None
        org_id = old.get("organization_id")
        if "organization_id" in data:
            org_id = None if data["organization_id"] in (None, "", 0) else bounded_int(data["organization_id"], 1, 10_000_000)
        person_id = old.get("primary_person_id")
        if "primary_person_id" in data:
            person_id = None if data["primary_person_id"] in (None, "", 0) else bounded_int(data["primary_person_id"], 1, 10_000_000)

        cur.execute(
            """
            UPDATE leads
            SET lead_name = %s, brand_name = %s, contact_email = %s, contact_phone = %s,
                service_interest = %s, notes = %s, next_action = %s, next_action_due = %s,
                estimated_budget = %s, organization_id = %s, primary_person_id = %s, updated_at = NOW()
            WHERE id = %s RETURNING *
            """,
            (lead_name, brand_name, contact_email, contact_phone, service_interest, notes, next_action, next_due, budget, org_id, person_id, record_id),
        )
        updated = cur.fetchone()
        log_audit("deal_updated", "lead", record_id, new_data={"lead_name": lead_name, "next_action": next_action}, actor_id=user["id"], cur=cur)
        return updated


def list_contacts_v3(
    user: dict[str, Any],
    *,
    kind: str = "lead",
    q: str = "",
    stage: str = "",
    owner_id: int | None = None,
    lifecycle: str = "",
    logic: str = "and",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Filterable CRM v3 database query for leads/deals or people."""
    from app.crm_journey import lead_visibility_clause

    lim = bounded_int(limit, 1, 500)
    joiner = " OR " if (logic or "").strip().lower() == "or" else " AND "
    if kind == "person":
        clauses: list[str] = []
        params: list[Any] = []
        if q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(cp.full_name ILIKE %s OR cp.email ILIKE %s OR cp.role_title ILIKE %s)")
            params.extend([like, like, like])
        where_extra = f"({joiner.join(clauses)})" if clauses else "TRUE"
        return query_all(
            f"""
            SELECT cp.*,
                   (SELECT string_agg(o.name, ', ' ORDER BY op.is_primary DESC, o.id)
                    FROM organization_people op JOIN organizations o ON o.id = op.organization_id
                    WHERE op.person_id = cp.id AND o.merged_into_id IS NULL) AS organization_names
            FROM crm_people cp
            WHERE cp.merged_into_id IS NULL AND {where_extra}
            ORDER BY cp.updated_at DESC, cp.id DESC
            LIMIT %s
            """,  # nosec B608  # where_extra is built from static literal ILIKE clauses; q bound via %s
            tuple(params) + (lim,),
        )

    vis_sql, vis_params = lead_visibility_clause(user, "l")
    clauses = []
    params = []
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(l.lead_name ILIKE %s OR l.brand_name ILIKE %s OR l.contact_email ILIKE %s)")
        params.extend([like, like, like])
    if stage.strip():
        clauses.append("l.stage = %s")
        params.append(stage.strip())
    if owner_id is not None:
        clauses.append("l.owner_id = %s")
        params.append(int(owner_id))
    if lifecycle.strip():
        clauses.append("o.lifecycle = %s")
        params.append(lifecycle.strip())
    where_extra = f"({joiner.join(clauses)})" if clauses else "TRUE"
    return query_all(
        f"""
        SELECT l.*, o.name AS organization_name, o.lifecycle, u.full_name AS owner_name,
               p.full_name AS primary_person_name
        FROM leads l
        LEFT JOIN organizations o ON o.id = l.organization_id
        LEFT JOIN users u ON u.id = l.owner_id
        LEFT JOIN crm_people p ON p.id = l.primary_person_id
        WHERE ({vis_sql}) AND {where_extra}
        ORDER BY l.updated_at DESC, l.id DESC
        LIMIT %s
        """,  # nosec B608  # vis_sql from lead_visibility_clause and where_extra from static literal filters; values bound via %s
        tuple(vis_params) + tuple(params) + (lim,),
    )


