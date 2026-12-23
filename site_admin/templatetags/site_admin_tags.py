import re

from django import template
from django.utils import timezone
from django.utils.text import Truncator

from site_admin.navigation import destinations, navigation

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


@register.simple_tag(takes_context=True)
def admin_navigation(context):
    """The places in the admin, the current one, and what the command palette offers."""
    match = getattr(context.get("request"), "resolver_match", None)
    nav = navigation(match.url_name if match else "")
    return {**nav, "destinations": destinations(nav)}
