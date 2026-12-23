import functools
import hashlib
import re
from pathlib import Path

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.utils import timezone
from django.utils.text import Truncator
from django.utils.timesince import timesince

from site_admin.navigation import destinations, navigation
from strava_integration import stats

register = template.Library()


@register.filter
def admin_post_title(post):
    """Replace timestamp-generated titles with a useful admin-only excerpt."""
    title = (getattr(post, "title", "") or "").strip()
    kind_label = post.get_kind_display()
    if re.fullmatch(rf"{re.escape(kind_label)}: \d+", title):
        content = (getattr(post, "content", "") or "").strip()
        if content:
            return Truncator(content.replace("\n", " ")).chars(72)
        return f"Untitled {kind_label.lower()}"
    return title


@register.filter
def admin_post_excerpt(post):
    title = (getattr(post, "title", "") or "").strip()
    kind_label = post.get_kind_display()
    if re.fullmatch(rf"{re.escape(kind_label)}: \d+", title):
        return ""
    content = (getattr(post, "content", "") or "").strip().replace("\n", " ")
    return Truncator(content).chars(110) if content else ""


@register.filter
def admin_post_status(post):
    if post is None:
        return "draft"
    if post.deleted:
        return "deleted"
    if not post.published_on:
        return "draft"
    if post.published_on > timezone.now():
        return "scheduled"
    return "published"


@register.filter
def ago(moment):
    """How long ago in its biggest unit: "3 days ago", or "just now"."""
    if (timezone.now() - moment).total_seconds() < 60:
        return "just now"
    return f"{timesince(moment, depth=1)} ago"


@register.filter
def urldisplay(url):
    """An address the way people say it: no scheme, no slash at the end."""
    return url.split("://", 1)[-1].removeprefix("www.").rstrip("/")


@register.filter
def distance(meters):
    """Meters in the units the site shows, like "5.2 mi"."""
    return stats.distance_display(meters, stats.activity_units())


@functools.cache
def _file_version(path):
    found = finders.find(path)
    return hashlib.md5(Path(found).read_bytes(), usedforsecurity=False).hexdigest()[:10] if found else ""


@register.simple_tag
def admin_static(path):
    """``static`` with the file's version, because the CDN keeps a copy for a day."""
    version = "" if settings.DEBUG else _file_version(path)
    return f"{static(path)}?v={version}" if version else static(path)


@register.simple_tag(takes_context=True)
def admin_navigation(context):
    """The places in the admin, the current one, and what the command palette offers."""
    match = getattr(context.get("request"), "resolver_match", None)
    nav = navigation(match.url_name if match else "")
    return {**nav, "destinations": destinations(nav)}
