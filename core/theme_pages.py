"""Pages that exist only when the active theme has a template for them.

Two sites run this code, and a theme written before these pages keeps the site
it was written for. So /projects/, /stream/ and the rest are switched on by the
theme that renders the request, a preview included, and its own files are all
that counts: not the built-in theme or a template of an app.

Everything that depends on this redirects with a 302, because switching the
theme back moves the addresses back.
"""
from functools import wraps
from urllib.parse import urlencode

from django.http import Http404, HttpResponseRedirect
from django.urls import reverse

from .models import SiteConfiguration
from .theme_runtime import get_active_theme

# URL name -> the template that switches it on.
TEMPLATES = {
    "projects": "projects/index.html",
    "project": "projects/detail.html",
    "stream": "blog/stream.html",
    "writing": "blog/archive.html",
    "now": "core/now.html",
    "about": "core/about.html",
}
# Slugs of Pages that have moved from /page/<slug>/ to the page with that name.
MOVED_PAGES = ("projects", "now", "about")


def is_on(name: str) -> bool:
    return get_active_theme().has_template(TEMPLATES[name])


def page_urls() -> dict[str, str]:
    """The pages that are on, by name. ``project`` takes a slug, so it isn't here."""
    return {name: reverse(name) for name in TEMPLATES if name != "project" and is_on(name)}


def url_for_page(slug: str) -> str:
    """Where the Page with this slug is shown."""
    if slug in MOVED_PAGES and is_on(slug):
        return reverse(slug)
    return reverse("page", kwargs={"slug": slug})


def home_feed_mode() -> str:
    """The site's setting, unless the theme has a stream: that is then the only full listing."""
    if is_on("stream"):
        return SiteConfiguration.HOME_FEED_BLOG
    return SiteConfiguration.get_solo().home_feed_mode


def get_posts_index_url() -> str:
    if is_on("stream"):
        return reverse("stream")
    if home_feed_mode() == SiteConfiguration.HOME_FEED_HOME:
        return reverse("index")
    return reverse("posts")


def should_redirect_posts_index() -> bool:
    """Whether /blog/ redirects to the homepage."""
    config = SiteConfiguration.get_solo()
    return home_feed_mode() == SiteConfiguration.HOME_FEED_HOME and config.home_feed_redirect


def redirect_keeping(request, url: str, *names: str) -> HttpResponseRedirect:
    """A 302 that takes these query parameters along, and a theme preview."""
    query = urlencode(
        [(name, value) for name in (*names, "theme_preview") for value in request.GET.getlist(name)], safe=","
    )
    return HttpResponseRedirect(f"{url}?{query}" if query else url)


def theme_page(name: str, otherwise=None):
    """Serve a view only while its page is on; if not, 404 or call ``otherwise``.

    The routes are also there without their last slash. Left to APPEND_SLASH,
    /now would redirect to /now/ on sites that don't have the page.
    """

    def decorate(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not is_on(name):
                if otherwise is None:
                    raise Http404
                return otherwise(request)
            if not request.path.endswith("/"):
                return HttpResponseRedirect(request.get_full_path(force_append_slash=True))
            return view(request, *args, **kwargs)

        return wrapper

    return decorate
