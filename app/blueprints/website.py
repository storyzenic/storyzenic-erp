"""Website Studio CMS (/website), Visual Canvas Builder (/website/editor), Same-Server Hosting (/site) & Public API."""
from __future__ import annotations

import copy
import os
import re
import time
import re

from flask import Blueprint, abort, g, jsonify, make_response, render_template, request
from psycopg.types.json import Jsonb

from app.adapters import WebsiteBridgeAdapter
from app.audit import log_audit, push_notification
from app.db import db_cursor, query_all, query_one
from app.rbac import has_permission, require_module
from app.utils import utc_now

website_bp = Blueprint("website", __name__)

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


def _hydrated_settings(row: dict | None, use_draft: bool = False) -> dict:
    base = dict(row or {})
    if use_draft and isinstance(base.get("draft_state_json"), dict) and base["draft_state_json"]:
        d = base["draft_state_json"]
        for k in ("hero_eyebrow", "hero_headline", "hero_subheadline", "primary_cta_label", "primary_cta_url", "announcement_banner", "default_theme", "contact_email", "seo_title", "seo_description", "sections_json", "style_json", "animation_json"):
            if k in d and d[k] is not None:
                base[k] = d[k]

    if not base.get("sections_json"):
        base["sections_json"] = copy.deepcopy(DEFAULT_SECTIONS)
    if base.get("hero_headline") and isinstance(base["sections_json"], list):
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
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_SAFE_EASINGS = {"ease", "ease-in", "ease-out", "ease-in-out", "linear", "cubic-bezier(0.22, 1, 0.36, 1)", "cubic-bezier(0.16, 1, 0.3, 1)"}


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
    from app.utils import is_valid_external_link
    u = (url or "").strip()
    if not u:
        return fallback
    if u.startswith("/") and not u.startswith("//") and "\\" not in u:
        return u[:300]
    if is_valid_external_link(u):
        return u[:500]
    return fallback


def _allowed_origins() -> set[str]:
    raw = os.environ.get("ALLOWED_ORIGINS") or "http://localhost:5050,http://127.0.0.1:5050,https://app.storyzenic.com,https://storyzenic.com,https://www.storyzenic.com"
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}


def _with_cors(resp):
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    if not origin:
        resp.headers["Access-Control-Allow-Origin"] = (os.environ.get("PUBLIC_SITE_URL") or "https://storyzenic.com").rstrip("/")
    elif origin in _allowed_origins():
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


# ---------------------------------------------------------------------------
# Same-Server Public Website (/site & storyzenic.com)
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
    db_ver = str(raw_settings.get("updated_at") or "")
    if not use_draft:
        cached = _SITE_CACHE.get("html")
        if cached and cached[1] == db_ver and (time.monotonic() - cached[0]) < _SITE_CACHE_TTL_SEC:
            resp = make_response(cached[2])
            resp.headers["Cache-Control"] = "public, max-age=60"
            return resp

    settings = _hydrated_settings(raw_settings, use_draft=use_draft)
    projects = query_all("SELECT * FROM website_projects WHERE status = 'published' ORDER BY is_featured DESC, sort_order ASC, id DESC")
    creators = query_all("SELECT * FROM website_creators WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
    services = query_all("SELECT * FROM website_services WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
    testimonials = query_all("SELECT * FROM website_testimonials WHERE is_active = TRUE ORDER BY sort_order ASC, id DESC")
    html = render_template(
        "public_site.html",
        settings=settings,
        projects=projects,
        creators=creators,
        services=services,
        testimonials=testimonials,
        is_preview=use_draft,
    )
    if not use_draft:
        _SITE_CACHE["html"] = (time.monotonic(), db_ver, html)
        resp = make_response(html)
        resp.headers["Cache-Control"] = "public, max-age=60"
        return resp
    return html


@website_bp.route("/robots.txt")
def robots_txt():
    pub = (os.environ.get("PUBLIC_SITE_URL") or "https://storyzenic.com").rstrip("/")
    body = f"User-agent: *\nAllow: /site\nAllow: /\nDisallow: /admin\nDisallow: /api/\nSitemap: {pub}/sitemap.xml\n"
    return make_response(body, 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=3600"})


@website_bp.route("/sitemap.xml")
def sitemap_xml():
    pub = (os.environ.get("PUBLIC_SITE_URL") or "https://storyzenic.com").rstrip("/")
    urls = [f"{pub}/", f"{pub}/site"]
    items = "".join(f"<url><loc>{u}</loc><changefreq>weekly</changefreq></url>" for u in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
    return make_response(xml, 200, {"Content-Type": "application/xml; charset=utf-8", "Cache-Control": "public, max-age=3600"})


@website_bp.route("/llms.txt")
def llms_txt():
    pub = (os.environ.get("PUBLIC_SITE_URL") or "https://storyzenic.com").rstrip("/")
    raw = query_one("SELECT seo_title, seo_description, contact_email FROM website_settings WHERE id = 1") or {}
    body = (
        f"# {raw.get('seo_title') or 'StoryZenic Digital'}\n\n"
        f"> {raw.get('seo_description') or 'High-retention video post-production studio for creators and brands.'}\n\n"
        f"- Website: {pub}/site\n"
        f"- Contact: {raw.get('contact_email') or 'hello@storyzenic.com'}\n"
        f"- Sitemap: {pub}/sitemap.xml\n"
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


@website_bp.route("/website/api/editor/draft", methods=["POST"])
@require_module("website", "edit")
def api_save_website_draft():
    data = request.get_json(silent=True) or {}
    draft = {
        "hero_eyebrow": data.get("hero_eyebrow"),
        "hero_headline": data.get("hero_headline"),
        "hero_subheadline": data.get("hero_subheadline"),
        "primary_cta_label": data.get("primary_cta_label"),
        "primary_cta_url": data.get("primary_cta_url"),
        "announcement_banner": data.get("announcement_banner"),
        "default_theme": data.get("default_theme", "dark"),
        "sections_json": data.get("sections_json"),
        "style_json": data.get("style_json"),
        "animation_json": data.get("animation_json"),
    }
    clean_draft = {k: v for k, v in draft.items() if v is not None}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE website_settings SET draft_state_json = %s, updated_by = %s, updated_at = %s WHERE id = 1 RETURNING id",
            (Jsonb(clean_draft), g.current_user["id"], utc_now()),
        )
    log_audit("website_draft_saved", "website_settings", 1, new_data={"keys": sorted(list(clean_draft.keys()))})
    return jsonify({"ok": True, "draft": clean_draft})


@website_bp.route("/website/api/editor/publish", methods=["POST"])
@require_module("website", "edit")
def api_publish_website():
    data = request.get_json(silent=True) or {}
    raw = query_one("SELECT * FROM website_settings WHERE id = 1")
    merged = _hydrated_settings(raw, use_draft=True)
    for k in ("hero_eyebrow", "hero_headline", "hero_subheadline", "primary_cta_label", "primary_cta_url", "announcement_banner", "default_theme", "sections_json", "style_json", "animation_json"):
        if k in data and data[k] is not None:
            merged[k] = data[k]
    if data.get("hero_headline") and isinstance(merged.get("sections_json"), list):
        for sec in merged["sections_json"]:
            if sec.get("id") == "hero":
                sec["title"] = data["hero_headline"]

    note = (data.get("note") or "Published from Visual Canvas").strip()
    now = utc_now()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE website_settings
            SET hero_eyebrow = %s, hero_headline = %s, hero_subheadline = %s,
                primary_cta_label = %s, primary_cta_url = %s, announcement_banner = %s,
                default_theme = %s, sections_json = %s, style_json = %s, animation_json = %s,
                updated_by = %s, updated_at = %s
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
                Jsonb(merged["style_json"]),
                Jsonb(merged["animation_json"]),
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
    log_audit("website_published", "website_revision", rev["id"], new_data={"version": rev["version_number"], "note": note})
    return jsonify({"ok": True, "version": rev["version_number"], "settings": updated})


@website_bp.route("/website/api/revisions/<int:rev_id>/rollback", methods=["POST"])
@require_module("website", "edit")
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
                updated_by = %s, updated_at = %s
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
                Jsonb(snap.get("sections_json") or DEFAULT_SECTIONS),
                Jsonb(snap.get("style_json") or DEFAULT_STYLE),
                Jsonb(snap.get("animation_json") or DEFAULT_ANIMATION),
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


@website_bp.route("/website/api/settings", methods=["POST"])
@require_module("website", "edit")
def api_save_website_settings():
    data = request.get_json(silent=True) or {}
    theme = data.get("default_theme", "dark")
    if theme not in ("dark", "light"):
        theme = "dark"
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
                updated_by = %s,
                updated_at = %s
            WHERE id = 1
            RETURNING *
            """,
            (
                (data.get("hero_eyebrow") or "GLOBAL POST-PRODUCTION STUDIO").strip(),
                (data.get("hero_headline") or "Stories Cut to Hold Attention.").strip(),
                (data.get("hero_subheadline") or "").strip(),
                (data.get("primary_cta_label") or "Book a Call").strip(),
                _safe_site_url(data.get("primary_cta_url"), fallback="/contact"),
                (data.get("announcement_banner") or "").strip(),
                theme,
                (data.get("contact_email") or "hello@storyzenic.com").strip(),
                (data.get("seo_title") or "StoryZenic Digital").strip(),
                (data.get("seo_description") or "").strip(),
                _safe_site_url(data.get("og_image_url"), fallback=""),
                Jsonb(data.get("social_links_json") or {}),
                g.current_user["id"],
                utc_now(),
            ),
        )
        updated = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_settings_updated", "website_settings", 1, new_data={"hero_headline": updated["hero_headline"]})
    return jsonify({"ok": True, "settings": updated})


@website_bp.route("/website/api/projects", methods=["POST"])
@require_module("website", "edit")
def api_upsert_website_project():
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Project title is required"}), 400
    slug = re.sub(r"[^a-z0-9-]", "-", (data.get("slug") or title).lower()).strip("-")
    cat = data.get("category", "long-form")
    if cat not in ("long-form", "short-form", "ai-motion", "motion-graphics", "thumbnails"):
        cat = "long-form"
    status = data.get("status", "published")
    if status not in ("draft", "published"):
        status = "published"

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
                status = EXCLUDED.status,
                updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (
                slug,
                title,
                cat,
                (data.get("editorial_label") or "").strip(),
                (data.get("channel_name") or "").strip(),
                (data.get("channel_handle") or "").strip(),
                _safe_site_url(data.get("channel_url"), fallback=""),
                (data.get("subscribers") or "").strip(),
                (data.get("views_label") or "").strip(),
                (data.get("video_provider") or "youtube").strip(),
                (data.get("video_id") or "").strip(),
                _safe_site_url(data.get("video_url"), fallback=""),
                _safe_site_url(data.get("thumbnail_url"), fallback=""),
                (data.get("aspect_ratio") or "16:9").strip(),
                (data.get("duration") or "").strip(),
                (data.get("summary") or "").strip(),
                Jsonb(data.get("metrics_json") or {}),
                bool(data.get("is_featured", False)),
                int(data.get("sort_order", 100)),
                status,
                utc_now(),
            ),
        )
        proj = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_project_saved", "website_project", proj["id"], new_data={"slug": slug, "status": status})
    return jsonify({"ok": True, "project": proj}), 201


@website_bp.route("/website/api/creators", methods=["POST"])
@require_module("website", "edit")
def api_upsert_website_creator():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    handle = (data.get("handle") or "").strip()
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
                niche = EXCLUDED.niche,
                summary = EXCLUDED.summary,
                is_active = EXCLUDED.is_active
            RETURNING *
            """,
            (
                name,
                handle,
                _safe_site_url(data.get("channel_url"), fallback=""),
                _safe_site_url(data.get("avatar_url"), fallback=""),
                (data.get("metric") or "").strip(),
                (data.get("metric_label") or "Subscribers").strip(),
                (data.get("niche") or "").strip(),
                (data.get("summary") or "").strip(),
                bool(data.get("is_anonymous", False)),
                int(data.get("sort_order", 100)),
                bool(data.get("is_active", True)),
            ),
        )
        cr = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_creator_saved", "website_creator", cr["id"], new_data={"handle": handle})
    return jsonify({"ok": True, "creator": cr}), 201


@website_bp.route("/website/api/services", methods=["POST"])
@require_module("website", "edit")
def api_upsert_website_service():
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Service title required"}), 400
    slug = re.sub(r"[^a-z0-9-]", "-", (data.get("slug") or title).lower()).strip("-")
    feats = data.get("features_json") or []
    if isinstance(feats, str):
        feats = [f.strip() for f in feats.splitlines() if f.strip()]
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
            (slug, title, (data.get("tagline") or "").strip(), (data.get("price_label") or "").strip(), (data.get("turnaround_label") or "").strip(), Jsonb(feats), (data.get("cta_label") or "Book a Call").strip(), _safe_site_url(data.get("cta_href"), fallback="/contact"), bool(data.get("is_featured", False)), int(data.get("sort_order", 100))),
        )
        svc = cur.fetchone()
    _invalidate_site_cache()
    log_audit("website_service_saved", "website_service", svc["id"], new_data={"slug": slug})
    return jsonify({"ok": True, "service": svc}), 201


@website_bp.route("/website/api/testimonials", methods=["POST"])
@require_module("website", "edit")
def api_create_website_testimonial():
    data = request.get_json(silent=True) or {}
    author = (data.get("author_name") or "").strip()
    quote = (data.get("quote") or "").strip()
    if not author or not quote:
        return jsonify({"error": "author_name and quote required"}), 400
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_testimonials (author_name, author_role, company_or_channel, quote, metric_badge, is_featured, sort_order)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (author, (data.get("author_role") or "").strip(), (data.get("company_or_channel") or "").strip(), quote, (data.get("metric_badge") or "").strip(), bool(data.get("is_featured", True)), int(data.get("sort_order", 100))),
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
            INSERT INTO leads (lead_name, brand_name, contact_email, creator_channel_url, source, service_interest, stage, owner_id, idempotency_key, notes)
            VALUES (%s, %s, %s, %s, 'website_contact', %s, 'new', %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (sub["name"], sub["name"], sub["email"], sub["reference_url"], sub["project_type"], g.current_user["id"], idem, sub["brief"]),
        )
        lead_row = cur.fetchone()
        lead_id = lead_row["id"] if lead_row else query_one("SELECT id FROM leads WHERE idempotency_key = %s", (idem,))["id"]
        cur.execute("UPDATE website_submissions SET status = 'converted', converted_lead_id = %s WHERE id = %s", (lead_id, sub_id))
    log_audit("website_submission_converted", "website_submission", sub_id, new_data={"lead_id": lead_id})
    return jsonify({"ok": True, "lead_id": lead_id}), 201


@website_bp.route("/website/api/bridge/<action>", methods=["POST"])
@require_module("website", "edit")
def api_website_bridge_action(action: str):
    if action == "vercel-deploy":
        res = WebsiteBridgeAdapter.trigger_vercel_deploy("Manual trigger from Website Studio")
    elif action == "indexnow":
        projs = query_all("SELECT slug FROM website_projects WHERE status = 'published'")
        urls = ["https://storyzenic.com/", "https://storyzenic.com/portfolio", "https://storyzenic.com/services", "https://storyzenic.com/contact"] + [f"https://storyzenic.com/portfolio/{p['slug']}" for p in projs]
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
@website_bp.route("/api/public/v1/website/settings", methods=["GET", "OPTIONS"])
def public_website_settings():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    settings = _hydrated_settings(query_one("SELECT * FROM website_settings WHERE id = 1"))
    settings.pop("draft_state_json", None)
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
    rows = query_all("SELECT * FROM website_creators WHERE is_active = TRUE ORDER BY sort_order ASC, id ASC")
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


@website_bp.route("/api/public/v1/website/contact", methods=["POST", "OPTIONS"])
def public_website_contact():
    if request.method == "OPTIONS":
        return _with_cors(make_response("", 204))
    from flask import current_app
    data = request.get_json(silent=True) or {}
    # Honeypot field: silently reject bots that fill hidden trap field
    if (data.get("website_hp") or data.get("company_website_hp") or "").strip():
        return _with_cors(make_response(jsonify({"ok": True, "submission_id": 0}), 201))
    # Rate limit public contact submissions (max 5 per IP per 10 minutes via DB)
    if not current_app.config.get("DISABLE_IP_RATE_LIMIT"):
        ip = request.remote_addr or "unknown"
        rl_key = f"contact:{ip}"
        cnt_row = query_one(
            "SELECT COUNT(*) AS c FROM login_attempts WHERE ip = %s AND attempted_at > (NOW() AT TIME ZONE 'UTC') - INTERVAL '10 minutes'",
            (rl_key,),
        )
        if cnt_row and int(cnt_row["c"] or 0) >= 5:
            return _with_cors(make_response(jsonify({"ok": False, "error": "Too many inquiries. Please try again shortly."}), 429))
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO login_attempts (ip) VALUES (%s)", (rl_key,))
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    brief = (data.get("brief") or "").strip()
    if not name or "@" not in email or len(brief) < 10:
        return _with_cors(make_response(jsonify({"ok": False, "error": "Enter valid name, email, and brief (min 10 chars)."}), 400))

    ref = (data.get("referenceUrl") or data.get("reference_url") or "").strip()
    if ref and not ref.startswith(("http://", "https://")):
        return _with_cors(make_response(jsonify({"ok": False, "error": "referenceUrl must start with http:// or https://"}), 400))

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO website_submissions (name, email, project_type, brief, reference_url, timeline, budget, attribution_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, created_at
            """,
            (
                name[:120],
                email[:200],
                (data.get("projectType") or data.get("project_type") or "").strip()[:80],
                brief[:4000],
                ref[:500],
                (data.get("timeline") or "").strip()[:120],
                (data.get("budget") or "").strip()[:120],
                Jsonb(data.get("attribution") or {}),
            ),
        )
        sub = cur.fetchone()
    push_notification(title=f"Website Inquiry: {name}", body=brief[:160], link="/website", severity="info", role_code="bd")
    return _with_cors(make_response(jsonify({"ok": True, "submission_id": sub["id"]}), 201))
