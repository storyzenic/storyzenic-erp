"""Safe server-side Markdown renderer & XSS sanitizer for Internal Wiki & SOP Hub."""
from __future__ import annotations

import html
import math
import re
from typing import Any

import bleach
from markupsafe import Markup
import markdown

ALLOWED_TAGS = [
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "br", "hr", "blockquote", "pre", "code",
    "ul", "ol", "li", "dl", "dt", "dd",
    "strong", "em", "del", "s", "b", "i", "u", "mark",
    "a", "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    "div", "span",
]

ALLOWED_ATTRS = {
    "*": ["class"],
    "a": ["href", "title", "target", "rel"],
    "th": ["align"],
    "td": ["align"],
}

ALLOWED_PROTOCOLS = ["http", "https", "mailto"]


def _slugify(text: str) -> str:
    clean = re.sub(r"<[^>]+>", "", text or "")
    slug = re.sub(r"[^a-z0-9\u0980-\u09ff]+", "-", clean.lower()).strip("-")
    return slug or "section"


def render_sop_markdown(raw_md: str) -> dict[str, Any]:
    """Render Markdown to strictly sanitized HTML, extract H2/H3 TOC, and compute reading minutes."""
    source = raw_md or ""
    words = len(re.findall(r"\S+", source))
    read_minutes = max(1, math.ceil(words / 200))

    # Convert GitHub-style task checkboxes to safe unicode spans (no <input> tag needed in bleach allowlist)
    preprocessed = re.sub(
        r"^(\s*[-*])\s+\[( |x|X)\]\s+",
        lambda m: f"{m.group(1)} <span class=\"sz-chk\">{'☑' if m.group(2).lower() == 'x' else '☐'}</span> ",
        source,
        flags=re.MULTILINE,
    )

    rendered = markdown.markdown(
        preprocessed,
        extensions=["tables", "fenced_code", "nl2br", "sane_lists"],
        output_format="html",
    )

    cleaned = bleach.clean(
        rendered,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )

    # Inject stable heading IDs for auto-TOC & build TOC list
    toc: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}

    def _add_heading_id(match: re.Match[str]) -> str:
        level = int(match.group(1))
        inner = match.group(2)
        plain = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        base = _slugify(plain)
        count = seen_ids.get(base, 0) + 1
        seen_ids[base] = count
        hid = base if count == 1 else f"{base}-{count}"
        if level in (2, 3) and plain:
            toc.append({"level": level, "id": hid, "text": plain})
        return f"<h{level} id=\"{hid}\">{inner}</h{level}>"

    cleaned = re.sub(r"<h([1-4])(?:[^>]*)>(.*?)</h\1>", _add_heading_id, cleaned, flags=re.DOTALL)

    # Enhance fenced <pre><code> blocks with header & copy button (server-generated after bleach)
    def _wrap_code_block(match: re.Match[str]) -> str:
        body = match.group(1)
        return (
            "<div class=\"sz-code-wrap\">"
            "<div class=\"sz-code-bar\"><span>CODE / SNIPPET</span>"
            "<button type=\"button\" class=\"sz-code-copy\" aria-label=\"Copy code snippet\">Copy</button></div>"
            f"<pre><code>{body}</code></pre></div>"
        )

    cleaned = re.sub(r"<pre><code(?:[^>]*)>(.*?)</code></pre>", _wrap_code_block, cleaned, flags=re.DOTALL)

    # Add callout styling to blockquotes starting with Note / Tip / Warning / Important
    def _style_callout(match: re.Match[str]) -> str:
        inner = match.group(1)
        lowered = re.sub(r"<[^>]+>", "", inner).strip().lower()
        cls = "sz-callout"
        if lowered.startswith(("warning:", "caution:", "danger:", "সতর্কতা")):
            cls += " warn"
        elif lowered.startswith(("tip:", "pro tip:", "টিপস")):
            cls += " tip"
        elif lowered.startswith(("important:", "rule:", "গুরুত্বপূর্ণ")):
            cls += " note"
        return f"<blockquote class=\"{cls}\">{inner}</blockquote>"

    cleaned = re.sub(r"<blockquote>(.*?)</blockquote>", _style_callout, cleaned, flags=re.DOTALL)

    return {
        "html": Markup(cleaned),
        "toc": toc,
        "read_minutes": read_minutes,
        "word_count": words,
    }
