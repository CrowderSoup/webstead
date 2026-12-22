from __future__ import annotations

from django.urls import reverse

DEFAULT_THEME_SLUG = "webstead-default-2026"


def get_posts_index_url() -> str:
    from .models import SiteConfiguration

    if SiteConfiguration.get_solo().home_feed_mode == SiteConfiguration.HOME_FEED_HOME:
        return reverse("index")
    return reverse("posts")


def should_redirect_posts_index() -> bool:
    from .models import SiteConfiguration

    config = SiteConfiguration.get_solo()
    return config.home_feed_mode == SiteConfiguration.HOME_FEED_HOME and config.home_feed_redirect
