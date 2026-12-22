"""Signed preview links that render one theme revision for a single request.

The token signs a theme and a revision, so it keeps showing exactly what was
previewed. Once that revision is gone (each change to a draft replaces the
revision), the link shows the live theme.
"""
from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import urlencode

from django.core import signing
from django.template.loader import render_to_string

from .theme_runtime import RenderTheme, ThemeUnavailable, builtin_theme, load_revision

PREVIEW_MAX_AGE = timedelta(days=7)
_SALT = "core.theme-preview.revision"
_BUILTIN = "builtin"
_BODY_OPEN_RE = re.compile(rb"<body\b[^>]*>", re.IGNORECASE)


def make_token(revision=None) -> str:
    """Sign a ThemeRevision, or the built-in theme when there is none."""
    value = f"{revision.theme_id}.{revision.pk}" if revision else _BUILTIN
    return signing.TimestampSigner(salt=_SALT).sign(value)


def preview_path(revision=None) -> str:
    return f"/?{urlencode({'theme_preview': make_token(revision)})}"


def theme_for_token(token: str, *, max_age: timedelta = PREVIEW_MAX_AGE) -> RenderTheme | None:
    """The theme to preview, or None when the token is no good any more."""
    from .models import ThemeRevision

    try:
        value = signing.TimestampSigner(salt=_SALT).unsign(token, max_age=max_age)
    except signing.BadSignature:
        return None
    if value == _BUILTIN:
        return builtin_theme()
    theme_id, revision_id = value.split(".")
    revision = (
        ThemeRevision.objects.select_related("theme").filter(pk=revision_id, theme_id=theme_id).first()
    )
    if revision is None:
        return None
    try:
        return load_revision(revision)
    except ThemeUnavailable:
        return None


def mark_preview_response(response, slug: str):
    """Keep a theme preview out of search engines, caches, and referrers."""
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Cache-Control"] = "private, no-store"
    # Not "no-referrer": OSM's tile policy requires a Referer, so maps would
    # break. Cross-origin requests still only get the origin, never the token.
    response["Referrer-Policy"] = "strict-origin-when-cross-origin"
    content_type = response.get("Content-Type", "")
    if "text/html" not in content_type or not hasattr(response, "content"):
        return response
    try:
        banner = render_to_string("core/_theme_preview_banner.html", {"slug": slug}).encode(response.charset)
    except Exception:
        return response
    content = response.content
    match = _BODY_OPEN_RE.search(content)
    if match:
        response.content = content[: match.end()] + banner + content[match.end() :]
    else:
        response.content = banner + content
    # Middleware that ran earlier may have set Content-Length for the
    # original body; a stale value makes browsers cut off the page's end.
    if response.has_header("Content-Length"):
        response["Content-Length"] = str(len(response.content))
    return response
