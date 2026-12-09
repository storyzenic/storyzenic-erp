"""Website Studio CMS (/website), Visual Canvas Builder (/website/editor), Same-Server Hosting (/site) & Public API."""
from __future__ import annotations

import copy
import logging
import os
import re
import time

from flask import Blueprint, abort, g, redirect, jsonify, make_response, render_template, request
from psycopg.types.json import Jsonb

from app.adapters import WebsiteBridgeAdapter
from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.quick_wins import quick_wins_enabled
from app.rate_limit import hit as rate_hit
from app.rbac import has_permission, require_module
from app.safe_input import (
    ValidationError,
    bounded_int,
    clean_email,
    clean_text,
    client_ip_bucket,
    ip_limits_disabled,
    json_body,
    register_input_error_handlers,
    safe_http_url,
)
from app.site_urls import app_base_url, is_production, public_site_url
from app.utils import utc_now

logger = logging.getLogger("storyzenic.website")

website_bp = Blueprint("website", __name__)
register_input_error_handlers(website_bp)


def _compute_asset_version() -> str:
    """Content fingerprint of the css/js assets so long-lived caches pick up fixed files after a deploy."""
    import hashlib
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent.parent / "static"
    digest = hashlib.sha256()
    for sub in ("css", "js"):
        folder = root / sub
        if folder.is_dir():
            for f in sorted(folder.rglob("*")):
                if f.is_file():
                    digest.update(f.name.encode())
                    digest.update(f.read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = _compute_asset_version()


@website_bp.app_url_defaults
def _version_static_assets(endpoint: str, values: dict) -> None:
    filename = str(values.get("filename") or "")
    if endpoint == "static" and "v" not in values and filename.endswith((".css", ".js")):
        values["v"] = ASSET_VERSION

SECTION_TYPES = ("hero", "metrics", "portfolio", "creators", "services", "process", "testimonials", "faq", "cta", "footer")
SECTION_ID_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
MAX_SECTIONS = 30

DEFAULT_SECTIONS = [
    {"id": "hero", "type": "hero", "title": "Stories Cut to Hold Attention.", "subtitle": "Dedicated post-production studio for YouTubers, agencies, and SaaS brands.", "enabled": True},
    {"id": "metrics", "type": "metrics", "title": "Studio Reach & Cadence", "subtitle": "Verified output across 9 public creator channels", "enabled": True},
    {"id": "portfolio", "type": "portfolio", "title": "Selected Cuts & Flagship Edits", "subtitle": "Long-form retention documentaries, viral Shorts, and AI-assisted motion.", "enabled": True},
    {"id": "creators", "type": "creators", "title": "Creators We Cut For", "subtitle": "Public YouTube partners and NDA agency rosters", "enabled": True},
    {"id": "services", "type": "services", "title": "Production Pods & Retainers", "subtitle": "Predictable turnaround with dedicated editing pods", "enabled": True},
    {"id": "process", "type": "process", "title": "48-Hour Studio Pipeline", "subtitle": "Raw footage ingest -> Rough cut -> Sound & color -> QC -> Delivery", "enabled": True},
    {"id": "testimonials", "type": "testimonials", "title": "Partner Notes", "subtitle": "Direct feedback from channel owners and executive producers", "enabled": True},
    {"id": "faq", "type": "faq", "title": "Frequently Asked Questions", "subtitle": "Turnaround, revision rounds, links-only workflow, and NDAs", "enabled": True},
    {"id": "cta", "type": "cta", "title": "Ready to Scale Output?", "subtitle": "Book a 15-minute scope call with our Dhaka studio producers.", "enabled": True},
    {"id": "footer", "type": "footer", "title": "StoryZenic Digital", "subtitle": "Dhaka · Serving Worldwide Creators", "enabled": True},
]

DEFAULT_STYLE = {
    "bg_canvas": "#030406",
    "bg_surface": "#090b0f",
    "accent_yellow": "#fff33e",
    "accent_light": "#8f7200",
    "radius_px": 16,
    "type_scale": 1.0,
    "glass_blur_px": 14,
    "default_theme": "dark",
}

DEFAULT_ANIMATION = {
    "reveal_preset": "fade-up",
    "duration_ms": 480,
    "delay_ms": 40,
    "stagger_ms": 70,
    "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
    "glow_intensity": 0.45,
    "gradient_angle": 135,
    "parallax_strength": 10,
    "hover_intensity": 0.5,
}


def validate_sections(raw, strict: bool = True) -> list[dict]:
    """Return a clean list of section dicts. strict=True raises ValidationError; otherwise bad entries are dropped."""
    if not isinstance(raw, list):
        if strict:
            raise ValidationError("sections_json must be a list")
        return []
    if strict and len(raw) > MAX_SECTIONS:
        raise ValidationError(f"sections_json may contain at most {MAX_SECTIONS} sections")
    out: list[dict] = []
    for sec in raw[:MAX_SECTIONS]:
        try:
            if not isinstance(sec, dict):
                raise ValidationError("Each section must be an object")
            sid = sec.get("id")
            if not isinstance(sid, str) or not SECTION_ID_RE.match(sid):
                raise ValidationError("Section id must match [a-z0-9_-]{1,40}")
            stype = sec.get("type")
            if stype not in SECTION_TYPES:
                raise ValidationError("Unknown section type")
            clean = {
                "id": sid,
                "type": stype,
                "enabled": bool(sec.get("enabled", True)),
                "title": clean_text(sec.get("title"), 300, keep_newlines=False),
                "subtitle": clean_text(sec.get("subtitle"), 300, keep_newlines=False),
            }
            if sec.get("_edited") is True:
                clean["_edited"] = True
        except ValidationError:
            if strict:
                raise
            continue
        out.append(clean)
    return out


def _hydrated_settings(row: dict | None, use_draft: bool = False) -> dict:
    base = dict(row or {})
    if use_draft and isinstance(base.get("draft_state_json"), dict) and base["draft_state_json"]:
        d = base["draft_state_json"]
        for k in ("hero_eyebrow", "hero_headline", "hero_subheadline", "primary_cta_label", "primary_cta_url", "announcement_banner", "default_theme", "contact_email", "seo_title", "seo_description", "sections_json", "style_json", "animation_json"):
            if k in d and d[k] is not None:
                base[k] = d[k]

    clean_sections = validate_sections(base.get("sections_json"), strict=False)
    base["sections_json"] = clean_sections or copy.deepcopy(DEFAULT_SECTIONS)
    if base.get("hero_headline"):
        for sec in base["sections_json"]:
            if sec.get("id") == "hero" and not sec.get("_edited"):
                sec["title"] = base["hero_headline"]
                if base.get("hero_subheadline"):
                    sec["subtitle"] = base["hero_subheadline"]
    style = copy.deepcopy(DEFAULT_STYLE)
    if isinstance(base.get("style_json"), dict):
        style.update(base["style_json"])
    base["style_json"] = style
    anim = copy.deepcopy(DEFAULT_ANIMATION)
    if isinstance(base.get("animation_json"), dict):
        anim.update(base["animation_json"])
    base["style_json"] = _sanitize_style(base.get("style_json") or {})
    base["animation_json"] = _sanitize_animation(anim)
    base["primary_cta_url"] = _safe_site_url(base.get("primary_cta_url") or "/contact")
    return base


_SITE_CACHE: dict[str, tuple[float, str]] = {}
_SITE_CACHE_TTL_SEC = 60.0
_SITE_NONCE_PLACEHOLDER = "__SZ_CSP_NONCE__"
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_SAFE_EASINGS = {"ease", "ease-in", "ease-out", "ease-in-out", "linear", "cubic-bezier(0.22, 1, 0.36, 1)", "cubic-bezier(0.16, 1, 0.3, 1)"}


_CREATOR_IDENTITY_FIELDS = ("handle", "channel_url", "avatar_url", "thumbnail_url", "video_url")


def _public_creators() -> list[dict]:
    rows = query_all(
        "SELECT id, name, handle, channel_url, avatar_url, metric, metric_label, niche, summary, "
        "thumbnail_url, video_url, is_anonymous, sort_order "
        "FROM website_creators WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC"
    )
    out = []
    for row in rows:
        item = dict(row)
        if item.get("is_anonymous"):
            item["name"] = "Confidential partner"
            for key in _CREATOR_IDENTITY_FIELDS:
                item[key] = ""
        out.append(item)
    return out


def _invalidate_site_cache() -> None:
    _SITE_CACHE.clear()


def _sanitize_style(style: dict) -> dict:
    out = copy.deepcopy(DEFAULT_STYLE)
    if not isinstance(style, dict):
        return out
    for ck in ("bg_canvas", "bg_surface", "accent_yellow", "accent_light"):
        v = str(style.get(ck) or "").strip()
        if _HEX_RE.match(v):
            out[ck] = v
    try:
        out["radius_px"] = max(0, min(40, int(style.get("radius_px", out["radius_px"]))))
    except (TypeError, ValueError):
        pass
    try:
        out["type_scale"] = max(0.8, min(1.4, round(float(style.get("type_scale", out["type_scale"])), 2)))
    except (TypeError, ValueError):
        pass
    try:
        out["glass_blur_px"] = max(0, min(40, int(style.get("glass_blur_px", out["glass_blur_px"]))))
    except (TypeError, ValueError):
        pass
    return out


def _sanitize_animation(anim: dict) -> dict:
    out = copy.deepcopy(DEFAULT_ANIMATION)
    if not isinstance(anim, dict):
        return out
    try:
        out["duration_ms"] = max(0, min(3000, int(anim.get("duration_ms", out["duration_ms"]))))
    except (TypeError, ValueError):
        pass
    try:
        out["delay_ms"] = max(0, min(1000, int(anim.get("delay_ms", out["delay_ms"]))))
    except (TypeError, ValueError):
        pass
    try:
        out["glow_intensity"] = max(0.0, min(1.0, round(float(anim.get("glow_intensity", out["glow_intensity"])), 2)))
    except (TypeError, ValueError):
        pass
    try:
        out["gradient_angle"] = max(0, min(360, int(anim.get("gradient_angle", out["gradient_angle"]))))
    except (TypeError, ValueError):
        pass
    easing = str(anim.get("easing") or "").strip()
    if easing in _SAFE_EASINGS:
        out["easing"] = easing
    preset = str(anim.get("reveal_preset") or "").strip()
    if preset in ("fade-up", "fade", "slide-in", "slide-left", "scale-reveal", "scale", "stagger-children", "none"):
        out["reveal_preset"] = preset
    return out


def _safe_site_url(url: str, fallback: str = "/contact") -> str:
    u = url.strip() if isinstance(url, str) else ""
    if not u or re.search(r"[\x00-\x20\x7f\\]", u):
        return fallback
    if u.startswith("/") and not u.startswith("//") and len(u) <= 300:
        return u
    return safe_http_url(u) or fallback


def _allowed_origins() -> set[str]:
    raw = os.environ.get("ALLOWED_ORIGINS")
    if raw:
        return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}
    origins = {public_site_url(), app_base_url()}
    if not is_production():
        origins |= {"http://localhost:5050", "http://127.0.0.1:5050"}
    return origins


def _with_cors(resp):
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    resp.headers["Vary"] = "Origin"
    if not origin:
        resp.headers["Access-Control-Allow-Origin"] = public_site_url()
    elif origin in _allowed_origins():
        resp.headers["Access-Control-Allow-Origin"] = origin
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


# ---------------------------------------------------------------------------
# Same-Server Public Website (/site)
# ---------------------------------------------------------------------------
@website_bp.route("/site")
def public_site():
    use_draft = False
    if request.args.get("preview") == "draft":
        if getattr(g, "current_user", None) and has_permission(g.current_user, "website", "view"):
            use_draft = True
        else:
            abort(403)
    raw_settings = query_one("SELECT * FROM website_settings WHERE id = 1") or {}
    from app.scheduling_service import configured_calendly_url

    calendly_url = configured_calendly_url()
    db_ver = f"{raw_settings.get('updated_at') or ''}|{calendly_url}"
    if not use_draft:
        cached = _SITE_CACHE.get("html")
        if cached and cached[1] == db_ver and (time.monotonic() - cached[0]) < _SITE_CACHE_TTL_SEC:
            resp = make_response(cached[2].replace(_SITE_NONCE_PLACEHOLDER, g.csp_nonce))
            resp.headers["Cache-Control"] = "public, max-age=60"
            return resp

    settings = _hydrated_settings(raw_settings, use_draft=use_draft)
    projects = query_all("SELECT * FROM website_projects WHERE status = 'published' ORDER BY is_featured DESC, sort_order ASC, id DESC")
    creators = _public_creators()
    services = query_all("SELECT * FROM website_services WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
    testimonials = query_all("SELECT * FROM website_testimonials WHERE is_active = TRUE ORDER BY sort_order ASC, id DESC")
    html = render_template(
        "public_site.html",
        settings=settings,
        projects=projects,
        creators=creators,
        services=services,
        testimonials=testimonials,
        calendly_url=calendly_url,
        is_preview=use_draft,
        csp_nonce=g.csp_nonce if use_draft else _SITE_NONCE_PLACEHOLDER,
    )
    if not use_draft:
        _SITE_CACHE["html"] = (time.monotonic(), db_ver, html)
        resp = make_response(html.replace(_SITE_NONCE_PLACEHOLDER, g.csp_nonce))
        resp.headers["Cache-Control"] = "public, max-age=60"
        return resp
    resp = make_response(html)
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@website_bp.route("/robots.txt")
def robots_txt():
    pub = public_site_url()
    body = f"User-agent: *\nAllow: /site\nAllow: /\nDisallow: /admin\nDisallow: /api/\nSitemap: {pub}/sitemap.xml\n"
    return make_response(body, 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=3600"})


@website_bp.route("/sitemap.xml")
def sitemap_xml():
    pub = public_site_url()
    urls = [f"{pub}/", f"{pub}/site"]
    items = "".join(f"<url><loc>{u}</loc><changefreq>weekly</changefreq></url>" for u in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
    return make_response(xml, 200, {"Content-Type": "application/xml; charset=utf-8", "Cache-Control": "public, max-age=3600"})


@website_bp.route("/llms.txt")
def llms_txt():
    pub = public_site_url()
    raw = query_one("SELECT seo_title, seo_description, contact_email FROM website_settings WHERE id = 1") or {}
    body = (
        f"# {raw.get('seo_title') or 'StoryZenic Digital'}\n\n"
        f"> {raw.get('seo_description') or 'High-retention video post-production studio for creators and brands.'}\n\n"
        "## Studio Links\n\n"
        f"- [Website]({pub}/site): StoryZenic Digital creator and brand post-production studio\n"
        f"- [Sitemap]({pub}/sitemap.xml): Public XML sitemap\n"
        + (f"- Contact: {raw.get('contact_email')}\n" if raw.get("contact_email") else "")
    )
    return make_response(body, 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=3600"})


# ---------------------------------------------------------------------------
# ERP Website Studio CMS UI & Visual Canvas Editor
# ---------------------------------------------------------------------------
@website_bp.route("/website")
@require_module("website", "view")
def website_studio():
    settings = _hydrated_settings(query_one("SELECT * FROM website_settings WHERE id = 1"))
    projects = query_all("SELECT * FROM website_projects ORDER BY is_featured DESC, sort_order ASC, id DESC")
    creators = query_all("SELECT * FROM website_creators ORDER BY sort_order ASC, id ASC")
    services = query_all("SELECT * FROM website_services ORDER BY sort_order ASC, id ASC")
    testimonials = query_all("SELECT * FROM website_testimonials ORDER BY sort_order ASC, id DESC")
    if quick_wins_enabled():
        submissions = query_all(
            """
            SELECT ws.*,
                   l.lead_name AS deal_name,
                   l.stage AS deal_stage,
                   l.primary_person_id AS person_id,
                   cp.full_name AS person_name
            FROM website_submissions ws
            LEFT JOIN leads l ON l.id = ws.converted_lead_id
            LEFT JOIN crm_people cp ON cp.id = l.primary_person_id
            ORDER BY ws.id DESC
            LIMIT 100
            """
        )
    else:
        submissions = query_all("SELECT * FROM website_submissions ORDER BY id DESC LIMIT 100")
    return render_template(
        "website.html",
        settings=settings,
        projects=projects,
        creators=creators,
        services=services,
        testimonials=testimonials,
        submissions=submissions,
    )


@website_bp.route("/website/editor")
@require_module("website", "view")
def website_visual_editor():
    raw = query_one("SELECT * FROM website_settings WHERE id = 1")
    settings = _hydrated_settings(raw, use_draft=True)
    revisions = query_all(
        """
        SELECT r.id, r.version_number, r.note, r.status, r.created_at, u.full_name AS author_name
        FROM website_revisions r
        LEFT JOIN users u ON u.id = r.created_by
        ORDER BY r.version_number DESC, r.id DESC LIMIT 25
        """
    )
    return render_template("website_editor.html", settings=settings, revisions=revisions)


HERO_TEXT_LIMITS = {
    "hero_eyebrow": 120,
    "hero_headline": 200,
    "hero_subheadline": 400,
    "primary_cta_label": 80,
    "announcement_banner": 300,
}


def _clean_site_payload(data: dict) -> dict:
    """Validate the editable website fields present in ``data``; unknown keys are ignored."""
    out: dict = {}
    for key, limit in HERO_TEXT_LIMITS.items():
        if data.get(key) is not None:
            out[key] = clean_text(data[key], limit, keep_newlines=False)
    if data.get("primary_cta_url") is not None:
        out["primary_cta_url"] = _safe_site_url(data["primary_cta_url"], fallback="/contact")
    if data.get("default_theme") is not None:
        out["default_theme"] = data["default_theme"] if data["default_theme"] in ("dark", "light") else "dark"
    if data.get("sections_json") is not None:
        out["sections_json"] = validate_sections(data["sections_json"], strict=True)
    for key, sanitizer in (("style_json", _sanitize_style), ("animation_json", _sanitize_animation)):
        if data.get(key) is not None:
            if not isinstance(data[key], dict):
                raise ValidationError(f"{key} must be an object")
            out[key] = sanitizer(data[key])
    return out


@website_bp.route("/website/api/editor/draft", methods=["POST"])
@require_module("website", "edit")
def api_save_website_draft():
    data = json_body()
    clean_draft = _clean_site_payload(data)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT draft_state_json FROM website_settings WHERE id = 1 FOR UPDATE")
        row = cur.fetchone() or {}
        existing = row.get("draft_state_json") if isinstance(row.get("draft_state_json"), dict) else {}
        merged_draft = {**existing, **clean_draft}
        merged_draft.setdefault("default_theme", "dark")
        cur.execute(
            "UPDATE website_settings SET draft_state_json = %s, updated_by = %s, updated_at = %s WHERE id = 1 RETURNING id",
            (Jsonb(merged_draft), g.current_user["id"], utc_now()),
        )
        log_audit("website_draft_saved", "website_settings", 1, new_data={"keys": sorted(clean_draft.keys())}, cur=cur)
    return jsonify({"ok": True, "draft": merged_draft})


@website_bp.route("/website/api/editor/publish", methods=["POST"])
@require_module("website", "approve")
def api_publish_website():
    data = json_body()
    payload = _clean_site_payload(data)
    note = clean_text(data.get("note") or "Published from Visual Canvas", 300, keep_newlines=False)
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT * FROM website_settings WHERE id = 1 FOR UPDATE")
        raw = cur.fetchone()
        merged = _hydrated_settings(raw, use_draft=True)
        merged.update(payload)
        if data.get("hero_headline") and isinstance(merged.get("sections_json"), list):
            for sec in merged["sections_json"]:
                if sec.get("id") == "hero":
                    sec["title"] = merged["hero_headline"]
        staged = raw.get("draft_state_json") if isinstance(raw.get("draft_state_json"), dict) else {}
        changed_keys = sorted(k for k in (set(staged) | set(payload)) if merged.get(k) != raw.get(k))
        cur.execute(
            """
            UPDATE website_settings
            SET hero_eyebrow = %s, hero_headline = %s, hero_subheadline = %s,
                primary_cta_label = %s, primary_cta_url = %s, announcement_banner = %s,
                default_theme = %s, sections_json = %s, style_json = %s, animation_json = %s,
                draft_state_json = '{}'::jsonb, updated_by = %s, updated_at = %s
            WHERE id = 1
            RETURNING *
            """,
            (
                merged.get("hero_eyebrow", "GLOBAL POST-PRODUCTION STUDIO"),
                merged.get("hero_headline", "Stories Cut to Hold Attention."),
                merged.get("hero_subheadline", ""),
                merged.get("primary_cta_label", "Book a Discovery Call"),
                merged.get("primary_cta_url", "/contact"),
                merged.get("announcement_banner", ""),
                merged.get("default_theme", "dark"),
                Jsonb(merged["sections_json"]),
                Jsonb(_sanitize_style(merged.get("style_json") or {})),
                Jsonb(_sanitize_animation(merged.get("animation_json") or {})),
                g.current_user["id"],
                now,
            ),
        )
        updated = cur.fetchone()
        cur.execute("SELECT COALESCE(MAX(version_number), 0) AS m FROM website_revisions")
        next_ver = int(cur.fetchone()["m"]) + 1
        snap = {
            "hero_eyebrow": updated["hero_eyebrow"],
            "hero_headline": updated["hero_headline"],
            "hero_subheadline": updated["hero_subheadline"],
            "primary_cta_label": updated["primary_cta_label"],
            "primary_cta_url": updated["primary_cta_url"],
            "announcement_banner": updated["announcement_banner"],
            "default_theme": updated["default_theme"],
            "sections_json": updated["sections_json"],
            "style_json": updated["style_json"],
            "animation_json": updated["animation_json"],
        }
        cur.execute(
            "INSERT INTO website_revisions (version_number, note, snapshot_json, status, created_by) VALUES (%s, %s, %s, 'published', %s) RETURNING id, version_number",
            (next_ver, note, Jsonb(snap), g.current_user["id"]),
        )
        rev = cur.fetchone()
    _invalidate_site_cache()
    log_audit(
        "website_published",
        "website_revision",
        rev["id"],
        new_data={"version": rev["version_number"], "note": note, "changed_keys": changed_keys, "staged_keys": sorted(staged)},
    )
    return jsonify({"ok": True, "version": rev["version_number"], "settings": updated, "changed_keys": changed_keys})


@website_bp.route("/website/api/revisions/<int:rev_id>/rollback", methods=["POST"])
@require_module("website", "approve")
def api_rollback_revision(rev_id: int):
    rev = query_one("SELECT * FROM website_revisions WHERE id = %s", (rev_id,))
    if not rev:
        return jsonify({"error": "Revision not found"}), 404
    snap = rev["snapshot_json"] or {}
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE website_settings
            SET hero_eyebrow = %s, hero_headline = %s, hero_subheadline = %s,
                primary_cta_label = %s, primary_cta_url = %s, announcement_banner = %s,
                default_theme = %s, sections_json = %s, style_json = %s, animation_json = %s,
                draft_state_json = '{}'::jsonb, updated_by = %s, updated_at = %s
            WHERE id = 1
            RETURNING *
            """,
            (
                snap.get("hero_eyebrow", "GLOBAL POST-PRODUCTION STUDIO"),
                snap.get("hero_headline", "Stories Cut to Hold Attention."),
                snap.get("hero_subheadline", ""),
                snap.get("primary_cta_label", "Book a Discovery Call"),
                snap.get("primary_cta_url", "/contact"),
                snap.get("announcement_banner", ""),
                snap.get("default_theme", "dark"),
                Jsonb(validate_sections(snap.get("sections_json"), strict=False) or DEFAULT_SECTIONS),
                Jsonb(_sanitize_style(snap.get("style_json") or {})),
                Jsonb(_sanitize_animation(snap.get("animation_json") or {})),
                g.current_user["id"],
                now,
            ),
        )
        cur.execute("SELECT COALESCE(MAX(version_number), 0) AS m FROM website_revisions")
        next_ver = int(cur.fetchone()["m"]) + 1
        cur.execute(
            "INSERT INTO website_revisions (version_number, note, snapshot_json, status, created_by) VALUES (%s, %s, %s, 'rolled_back', %s)",
            (next_ver, f"Rollback to v{rev['version_number']}", Jsonb(snap), g.current_user["id"]),
        )
    _invalidate_site_cache()
    log_audit("website_rolled_back", "website_revision", rev_id, new_data={"restored_version": rev["version_number"]})
    return jsonify({"ok": True, "restored_version": rev["version_number"]})


def _clean_social_links(raw) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict) or len(raw) > 20:
        raise ValidationError("social_links_json must be an object with at most 20 entries")
    out: dict[str, str] = {}
    for key, val in raw.items():
        label = clean_text(key, 40, keep_newlines=False)
        url = safe_http_url(val)
        if label and url:
            out[label] = url
    return out


LIVE_SETTINGS_DRAFT_KEYS = (
    "hero_eyebrow", "hero_headline", "hero_subheadline", "primary_cta_label", "primary_cta_url",
    "announcement_banner", "default_theme",
)


@website_bp.route("/website/api/settings", methods=["POST"])
@require_module("website", "approve")
def api_save_website_settings():
    data = json_body()
    current = query_one("SELECT * FROM website_settings WHERE id = 1")
    if not current:
        return jsonify({"error": "Website settings are not initialised"}), 404

    def kept_text(key: str, limit: int, fallback: str = "") -> str:
        if key not in data:
            return current.get(key) or fallback
        return clean_text(data.get(key), limit, keep_newlines=False)

    if "default_theme" in data and data.get("default_theme") in ("dark", "light"):
        theme = data.get("default_theme")
    else:
        theme = current.get("default_theme") or "dark"
    if "contact_email" in data:
        raw_email = data.get("contact_email")
        contact_email = clean_email(raw_email) if raw_email else ""
        if contact_email is None:
            return jsonify({"error": "contact_email must be a single valid e-mail address"}), 400
    else:
        contact_email = current.get("contact_email") or ""
    if "social_links_json" in data:
        social_links = _clean_social_links(data.get("social_links_json"))
    else:
        social_links = current.get("social_links_json") or {}
    cta_url = _safe_site_url(data.get("primary_cta_url"), fallback=current.get("primary_cta_url") or "/contact") if "primary_cta_url" in data else (current.get("primary_cta_url") or "/contact")
    og_image = _safe_site_url(data.get("og_image_url"), fallback=current.get("og_image_url") or "") if "og_image_url" in data else (current.get("og_image_url") or "")
    cleared = [key for key in LIVE_SETTINGS_DRAFT_KEYS if key in data]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE website_settings
            SET hero_eyebrow = %s,
                hero_headline = %s,
                hero_subheadline = %s,
                primary_cta_label = %s,
                primary_cta_url = %s,
                announcement_banner = %s,
                default_theme = %s,
                contact_email = %s,
                seo_title = %s,
                seo_description = %s,
                og_image_url = %s,
                social_links_json = %s,
                draft_state_json = draft_state_json - %s::text[],
                updated_by = %s,
                updated_at = %s
            WHERE id = 1
            RETURNING *
            """,
            (
                kept_text("hero_eyebrow", 120, "GLOBAL POST-PRODUCTION STUDIO"),
                kept_text("hero_headline", 200, "Stories Cut to Hold Attention."),
                kept_text("hero_subheadline", 400),
                kept_text("primary_cta_label", 80, "Book a Call"),
                cta_url,
                kept_text("announcement_banner", 300),
                theme,
                contact_email or "",
                kept_text("seo_title", 120, "StoryZenic Digital"),
                kept_text("seo_description", 300),
                og_image,
                Jsonb(social_links),
                cleared,
                g.current_user["id"],
                utc_now(),
            ),
        )
        updated = cur.fetchone()
        log_audit("website_settings_updated", "website_settings", 1, new_data={"hero_headline": updated["hero_headline"]}, cur=cur)
    _invalidate_site_cache()
    return jsonify({"ok": True, "settings": updated})


@website_bp.route("/website/api/projects", methods=["POST"])
@require_module("website", "approve")
def api_upsert_website_project():
    data = json_body()
    title = clean_text(data.get("title") or "", 500, keep_newlines=False)
    if not title:
        return jsonify({"error": "Project title is required"}), 400
    slug = re.sub(r"[^a-z0-9-]", "-", clean_text(data.get("slug") or title, 120, keep_newlines=False).lower()).strip("-")[:100] or "project"
    cat = data.get("category", "long-form")
    if cat not in ("long-form", "short-form", "ai-motion", "motion-graphics", "thumbnails"):
        cat = "long-form"
    status_omitted = "status" not in data
    status = data.get("status")
    if status not in ("draft", "published"):
        status = "draft"

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_projects
                (slug, title, category, editorial_label, channel_name, channel_handle, channel_url,
                 subscribers, views_label, video_provider, video_id, video_url, thumbnail_url,
                 aspect_ratio, duration, summary, metrics_json, is_featured, sort_order, status, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (slug) DO UPDATE SET
                title = EXCLUDED.title,
                category = EXCLUDED.category,
                editorial_label = EXCLUDED.editorial_label,
                channel_name = EXCLUDED.channel_name,
                channel_handle = EXCLUDED.channel_handle,
                channel_url = EXCLUDED.channel_url,
                views_label = EXCLUDED.views_label,
                video_provider = EXCLUDED.video_provider,
                video_id = EXCLUDED.video_id,
                video_url = EXCLUDED.video_url,
                thumbnail_url = EXCLUDED.thumbnail_url,
                summary = EXCLUDED.summary,
                is_featured = EXCLUDED.is_featured,
                sort_order = EXCLUDED.sort_order,
                status = CASE WHEN %s THEN website_projects.status ELSE EXCLUDED.status END,
                updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (
                slug,
                title,
                cat,
                clean_text(data.get("editorial_label") or "", 500, keep_newlines=False),
                clean_text(data.get("channel_name") or "", 500, keep_newlines=False),
                clean_text(data.get("channel_handle") or "", 500, keep_newlines=False),
                _safe_site_url(data.get("channel_url"), fallback=""),
                clean_text(data.get("subscribers") or "", 500, keep_newlines=False),
                clean_text(data.get("views_label") or "", 500, keep_newlines=False),
                clean_text(data.get("video_provider") or "youtube", 500, keep_newlines=False),
                clean_text(data.get("video_id") or "", 500, keep_newlines=False),
                _safe_site_url(data.get("video_url"), fallback=""),
                _safe_site_url(data.get("thumbnail_url"), fallback=""),
                clean_text(data.get("aspect_ratio") or "16:9", 500, keep_newlines=False),
                clean_text(data.get("duration") or "", 500, keep_newlines=False),
                clean_text(data.get("summary") or "", 500, keep_newlines=False),
                Jsonb(data.get("metrics_json") if isinstance(data.get("metrics_json"), dict) else {}),
                bool(data.get("is_featured", False)),
                bounded_int(data.get("sort_order"), -100000, 100000, default=100),
                status,
                utc_now(),
                status_omitted,
            ),
        )
        proj = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_project_saved", "website_project", proj["id"], new_data={"slug": slug, "status": status})
    return jsonify({"ok": True, "project": proj}), 201


@website_bp.route("/website/api/creators", methods=["POST"])
@require_module("website", "approve")
def api_upsert_website_creator():
    data = json_body()
    name = clean_text(data.get("name") or "", 500, keep_newlines=False)
    handle = clean_text(data.get("handle") or "", 500, keep_newlines=False)
    if not name or not handle:
        return jsonify({"error": "name and handle required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_creators
                (name, handle, channel_url, avatar_url, metric, metric_label, niche, summary, is_anonymous, sort_order, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (handle) DO UPDATE SET
                name = EXCLUDED.name,
                channel_url = EXCLUDED.channel_url,
                avatar_url = EXCLUDED.avatar_url,
                metric = EXCLUDED.metric,
                metric_label = EXCLUDED.metric_label,
                niche = EXCLUDED.niche,
                summary = EXCLUDED.summary,
                is_anonymous = EXCLUDED.is_anonymous,
                sort_order = EXCLUDED.sort_order,
                is_active = EXCLUDED.is_active
            RETURNING *
            """,
            (
                name,
                handle,
                _safe_site_url(data.get("channel_url"), fallback=""),
                _safe_site_url(data.get("avatar_url"), fallback=""),
                clean_text(data.get("metric") or "", 500, keep_newlines=False),
                clean_text(data.get("metric_label") or "Subscribers", 500, keep_newlines=False),
                clean_text(data.get("niche") or "", 500, keep_newlines=False),
                clean_text(data.get("summary") or "", 500, keep_newlines=False),
                bool(data.get("is_anonymous", False)),
                bounded_int(data.get("sort_order"), -100000, 100000, default=100),
                bool(data.get("is_active", True)),
            ),
        )
        cr = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_creator_saved", "website_creator", cr["id"], new_data={"handle": handle})
    return jsonify({"ok": True, "creator": cr}), 201


@website_bp.route("/website/api/services", methods=["POST"])
@require_module("website", "approve")
def api_upsert_website_service():
    data = json_body()
    title = clean_text(data.get("title") or "", 500, keep_newlines=False)
    if not title:
        return jsonify({"error": "Service title required"}), 400
    slug = re.sub(r"[^a-z0-9-]", "-", clean_text(data.get("slug") or title, 120, keep_newlines=False).lower()).strip("-")[:100] or "service"
    feats = data.get("features_json") or []
    if isinstance(feats, str):
        feats = [f.strip() for f in feats.splitlines() if f.strip()]
    if not isinstance(feats, list) or len(feats) > 30 or not all(isinstance(f, str) for f in feats):
        return jsonify({"error": "features_json must be a list of up to 30 strings"}), 400
    feats = [clean_text(f, 200, keep_newlines=False) for f in feats]
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_services
                (slug, title, tagline, price_label, turnaround_label, features_json, cta_label, cta_href, is_featured, sort_order, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
            ON CONFLICT (slug) DO UPDATE SET
                title = EXCLUDED.title,
                tagline = EXCLUDED.tagline,
                price_label = EXCLUDED.price_label,
                turnaround_label = EXCLUDED.turnaround_label,
                features_json = EXCLUDED.features_json,
                cta_label = EXCLUDED.cta_label,
                cta_href = EXCLUDED.cta_href,
                is_featured = EXCLUDED.is_featured
            RETURNING *
            """,
            (slug, title, clean_text(data.get("tagline") or "", 500, keep_newlines=False), clean_text(data.get("price_label") or "", 500, keep_newlines=False), clean_text(data.get("turnaround_label") or "", 500, keep_newlines=False), Jsonb(feats), clean_text(data.get("cta_label") or "Book a Call", 500, keep_newlines=False), _safe_site_url(data.get("cta_href"), fallback="/contact"), bool(data.get("is_featured", False)), bounded_int(data.get("sort_order"), -100000, 100000, default=100)),
        )
        svc = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_service_saved", "website_service", svc["id"], new_data={"slug": slug})
    return jsonify({"ok": True, "service": svc}), 201


@website_bp.route("/website/api/testimonials", methods=["POST"])
@require_module("website", "approve")
def api_create_website_testimonial():
    data = json_body()
    author = clean_text(data.get("author_name") or "", 500, keep_newlines=False)
    quote = clean_text(data.get("quote") or "", 1000)
    if not author or not quote:
        return jsonify({"error": "author_name and quote required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_testimonials (author_name, author_role, company_or_channel, quote, metric_badge, is_featured, sort_order)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (author, clean_text(data.get("author_role") or "", 500, keep_newlines=False), clean_text(data.get("company_or_channel") or "", 500, keep_newlines=False), quote, clean_text(data.get("metric_badge") or "", 500, keep_newlines=False), bool(data.get("is_featured", True)), bounded_int(data.get("sort_order"), -100000, 100000, default=100)),
        )
        t = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_testimonial_created", "website_testimonial", t["id"], new_data={"author": author})
    return jsonify({"ok": True, "testimonial": t}), 201


@website_bp.route("/website/api/submissions/<int:sub_id>/convert-lead", methods=["POST"])
@require_module("website", "edit")
def api_convert_submission_to_lead(sub_id: int):
    sub = query_one("SELECT * FROM website_submissions WHERE id = %s", (sub_id,))
    if not sub:
        return jsonify({"error": "Submission not found"}), 404
    if sub["converted_lead_id"]:
        return jsonify({"ok": True, "already_converted": True, "lead_id": sub["converted_lead_id"]})

    idem = f"websub:{sub_id}"
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, stage, owner_id, idempotency_key, notes, email_unverified)
            VALUES (%s, %s, %s, %s, 'website_contact', %s, 'new', %s, %s, %s, TRUE)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (
                sub["name"],
                sub["name"],
                clean_email(sub["email"]) or "",
                safe_http_url(sub["reference_url"]),
                sub["project_type"],
                g.current_user["id"],
                idem,
                sub["brief"],
            ),
        )
        lead_row = cur.fetchone()
        lead_id = lead_row["id"] if lead_row else query_one("SELECT id FROM leads WHERE idempotency_key = %s", (idem,))["id"]
        cur.execute("UPDATE website_submissions SET status = 'converted', converted_lead_id = %s WHERE id = %s", (lead_id, sub_id))
        if lead_row:
            from app.crm_journey import recompute_lead_score, record_touchpoint

            recompute_lead_score(lead_id, cur=cur)
            record_touchpoint(
                lead_id,
                None,
                "lead_created",
                "Website Contact Converted to Lead",
                sub["brief"][:200],
                actor_id=g.current_user["id"],
                cur=cur,
            )
        log_audit("website_submission_converted", "website_submission", sub_id, new_data={"lead_id": lead_id}, cur=cur)
    return jsonify({"ok": True, "lead_id": lead_id}), 201


@website_bp.route("/website/api/bridge/<action>", methods=["POST"])
@require_module("website", "approve")
def api_website_bridge_action(action: str):
    if action in ("vercel-deploy", "indexnow", "sanity-sync") and not rate_hit(f"website_bridge:{action}", 5, 600):
        return jsonify({"error": "Too many bridge actions. Try again shortly."}), 429
    if action == "vercel-deploy":
        res = WebsiteBridgeAdapter.trigger_vercel_deploy("Manual trigger from Website Studio")
    elif action == "indexnow":
        projs = query_all("SELECT slug FROM website_projects WHERE status = 'published'")
        base = public_site_url()
        urls = [f"{base}/", f"{base}/portfolio", f"{base}/services", f"{base}/contact"] + [f"{base}/portfolio/{p['slug']}" for p in projs]
        res = WebsiteBridgeAdapter.ping_indexnow(urls)
    elif action == "sanity-sync":
        cnt = query_one("SELECT COUNT(*) AS c FROM website_projects WHERE status = 'published'")["c"]
        res = WebsiteBridgeAdapter.sync_sanity(cnt)
    else:
        return jsonify({"error": "Unknown bridge action"}), 404
    log_audit(f"website_bridge_{action}", "website_settings", 1, new_data=res)
    return jsonify({"ok": True, "result": res})


# ---------------------------------------------------------------------------
# Headless Public JSON API for story-zenic-website-v2-main (Read-Only + Contact)
# ---------------------------------------------------------------------------
PUBLIC_SETTINGS_FIELDS = (
    "hero_eyebrow", "hero_headline", "hero_subheadline", "primary_cta_label", "primary_cta_url",
    "announcement_banner", "default_theme", "contact_email", "seo_title", "seo_description", "og_image_url",
    "studio_metrics_json", "sections_json", "style_json", "animation_json",
)


@website_bp.route("/api/public/v1/website/settings", methods=["GET", "OPTIONS"])
def public_website_settings():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    hydrated = _hydrated_settings(query_one("SELECT * FROM website_settings WHERE id = 1"))
    settings = {k: hydrated.get(k) for k in PUBLIC_SETTINGS_FIELDS}
    social = hydrated.get("social_links_json")
    settings["social_links_json"] = {k: v for k, v in ((str(k), safe_http_url(v)) for k, v in social.items()) if v} if isinstance(social, dict) else {}
    settings["og_image_url"] = _safe_site_url(settings.get("og_image_url"), fallback="")
    resp = make_response(jsonify({"ok": True, "settings": settings}))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return _with_cors(resp)


@website_bp.route("/api/public/v1/website/portfolio", methods=["GET", "OPTIONS"])
def public_website_portfolio():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    cat = (request.args.get("category") or "").strip()
    if cat:
        rows = query_all("SELECT * FROM website_projects WHERE status = 'published' AND category = %s ORDER BY is_featured DESC, sort_order ASC, id DESC", (cat,))
    else:
        rows = query_all("SELECT * FROM website_projects WHERE status = 'published' ORDER BY is_featured DESC, sort_order ASC, id DESC")
    resp = make_response(jsonify({"ok": True, "projects": rows}))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return _with_cors(resp)


@website_bp.route("/api/public/v1/website/creators", methods=["GET", "OPTIONS"])
def public_website_creators():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    rows = _public_creators()
    resp = make_response(jsonify({"ok": True, "creators": rows}))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return _with_cors(resp)


@website_bp.route("/api/public/v1/website/services", methods=["GET", "OPTIONS"])
def public_website_services():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    rows = query_all("SELECT * FROM website_services WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
    resp = make_response(jsonify({"ok": True, "services": rows}))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return _with_cors(resp)


@website_bp.route("/api/public/v1/website/testimonials", methods=["GET", "OPTIONS"])
def public_website_testimonials():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    rows = query_all("SELECT * FROM website_testimonials WHERE is_active = TRUE ORDER BY sort_order ASC, id DESC")
    resp = make_response(jsonify({"ok": True, "testimonials": rows}))
    resp.headers["Cache-Control"] = "public, max-age=60"
    return _with_cors(resp)


CONTACT_ATTRIBUTION_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "referrer", "landing_page")
CONTACT_NOTIFY_WINDOW_SEC = 900
CONTACT_GLOBAL_PER_MINUTE = 120
CONTACT_GLOBAL_PER_DAY = 5000


@website_bp.route("/api/public/v1/website/contact", methods=["POST", "OPTIONS"])
def public_website_contact():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    is_form_post = request.mimetype in ("application/x-www-form-urlencoded", "multipart/form-data")
    data = request.form.to_dict() if is_form_post else json_body()
    # Honeypot field: silently reject bots that fill the hidden trap field
    if clean_text(data.get("website_hp") or data.get("company_website_hp"), 200, keep_newlines=False):
        if is_form_post:
            return redirect("/site#contact", 303)
        return _with_cors(make_response(jsonify({"ok": True, "submission_id": 0}), 201))
    limited_response = _with_cors(make_response(jsonify({"ok": False, "error": "Too many inquiries. Please try again shortly."}), 429))
    if not ip_limits_disabled() and not rate_hit(f"contact:ip:{client_ip_bucket()}", 5, 600):
        return limited_response

    def _field(*keys: str, limit: int) -> str:
        for k in keys:
            if data.get(k) is not None:
                return clean_text(data[k], limit, keep_newlines=False)
        return ""

    name = _field("name", limit=120)
    email = clean_email(data.get("email") if isinstance(data.get("email"), str) else None)
    brief = clean_text(data.get("brief"), 4000)
    if not name or not email or len(brief) < 10:
        return _with_cors(make_response(jsonify({"ok": False, "error": "Enter valid name, email, and brief (min 10 chars)."}), 400))

    ref_raw = _field("referenceUrl", "reference_url", limit=500)
    ref = safe_http_url(ref_raw)
    if ref_raw and not ref:
        return _with_cors(make_response(jsonify({"ok": False, "error": "referenceUrl must be a valid http:// or https:// link"}), 400))

    if not ip_limits_disabled() and (
        not rate_hit("contact:global:minute", CONTACT_GLOBAL_PER_MINUTE, 60)
        or not rate_hit("contact:global:day", CONTACT_GLOBAL_PER_DAY, 86400)
    ):
        logger.warning("Public contact form global circuit breaker tripped")
        return limited_response

    raw_attr = data.get("attribution") if isinstance(data.get("attribution"), dict) else {}
    attribution = {k: clean_text(raw_attr[k], 200, keep_newlines=False) for k in CONTACT_ATTRIBUTION_KEYS if k in raw_attr and not isinstance(raw_attr[k], (dict, list))}
    auto_intake = quick_wins_enabled()

    with db_cursor(commit=True) as cur:
        if auto_intake:
            # v3 Phase 0: optional company field plus automatic intake (app/lead_intake.py) right after the insert.
            cur.execute(
                """
                INSERT INTO website_submissions
                    (name, email, project_type, brief, reference_url, timeline, budget, attribution_json, company, intake_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
                RETURNING id, created_at
                """,
                (
                    name,
                    email,
                    _field("projectType", "project_type", limit=80),
                    brief,
                    ref,
                    _field("timeline", limit=120),
                    _field("budget", limit=120),
                    Jsonb(attribution),
                    _field("company", "companyName", limit=120),
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO website_submissions (name, email, project_type, brief, reference_url, timeline, budget, attribution_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, created_at
                """,
                (
                    name,
                    email,
                    _field("projectType", "project_type", limit=80),
                    brief,
                    ref,
                    _field("timeline", limit=120),
                    _field("budget", limit=120),
                    Jsonb(attribution),
                ),
            )
        sub = cur.fetchone()
    if auto_intake:
        from app.lead_intake import process_website_submission

        try:
            process_website_submission(int(sub["id"]))
        except Exception:  # noqa: BLE001 - the inquiry is saved; the worker retries rows still 'pending'
            logger.exception("Automatic website lead intake failed for submission %s; left pending for the worker", sub["id"])
    # Aggregate staff notifications: at most one per window plus a pending count, so floods cannot spam inboxes.
    if ip_limits_disabled() or rate_hit("contact:notify", 1, CONTACT_NOTIFY_WINDOW_SEC):
        pending = query_one("SELECT COUNT(*) AS c FROM website_submissions WHERE status = 'new'")
        count = int((pending or {}).get("c") or 1)
        title = f"Website Inquiry: {name}" if count <= 1 else f"{count} new website inquiries (latest: {name})"
        push_notification(title=title, body=brief[:160], link="/website", severity="info", role_code="bd")
    if is_form_post:
        return redirect("/site#contact", 303)
    from app.scheduling_service import configured_calendly_url

    return _with_cors(make_response(jsonify({"ok": True, "submission_id": sub["id"], "calendly_url": configured_calendly_url()}), 201))
