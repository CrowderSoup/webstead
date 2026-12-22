"""Keeps themes from before widgets were removed rendering.

crowdersoup.com's `terminal` theme has {% load widgets %} and
{% render_widget_area %} in its base.html, so without this library every page
of it is a 500. Delete this file and theme_bundle.RETIRED_TEMPLATE_LIBRARIES
once no stored theme that could still be activated loads `widgets`.
"""
from django import template

register = template.Library()


@register.simple_tag
def render_widget_area(area_slug):
    return ""
