from __future__ import annotations

from django import template

from core.theme_runtime import RenderTheme, get_active_theme

register = template.Library()


@register.simple_tag(takes_context=True)
def theme_static(context, path):
    """Return the URL of one of the active theme's static files."""
    theme = context.get("active_theme")
    if not isinstance(theme, RenderTheme):
        theme = get_active_theme()
    return theme.static_url(str(path or ""))
