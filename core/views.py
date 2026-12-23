from functools import cache

from django.http import Http404, HttpResponse
from django.shortcuts import render, redirect
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from . import theme_pages
from .home import goals, home_context
from .models import Page, SiteConfiguration
from .og import absolute_url, first_attachment_image_url, first_content_image_url, summarize_markdown
from blog import placement
from blog.archive import start_here
from blog.models import Post
from blog.views import build_posts_listing_context
from core.theme_pages import home_feed_mode, should_redirect_posts_index
from projects.cards import public_cards
from projects.models import Project


def index(request):
    settings_obj = SiteConfiguration.get_solo()
    recent_blog_posts = Post.objects.live().filter(kind=Post.ARTICLE).order_by("-published_on")[:5]
    if Post.ARTICLE not in placement.visible_kinds(settings_obj.feed_placement):
        recent_blog_posts = Post.objects.none()
    home_page = settings_obj.home_page if settings_obj.home_page_id else None
    feed_context = {}
    if home_feed_mode() == SiteConfiguration.HOME_FEED_HOME:
        feed_context = build_posts_listing_context(request, include_og=False)

    return render(
        request,
        "core/index.html",
        {
            "recent_posts": recent_blog_posts,
            "home_page": home_page,
            **home_context(settings_obj),
            **feed_context,
        },
    )


@csrf_exempt
def microsub_gone(request, subscription_id=None):
    """410 for the retired Microsub endpoint and its WebSub callbacks, so clients and hubs stop calling."""
    return HttpResponse("Microsub is no longer available on this site.\n", status=410, content_type="text/plain")


def _page(slug):
    return (
        Page.objects.select_related("author")
        .prefetch_related("author__hcards", "attachments__asset")
        .filter(slug=slug)
        .first()
    )


def _page_context(request, page, *, title, url):
    """The variables of a page. ``page`` can be None on /now/ and /about/."""
    og_image, og_image_alt = first_attachment_image_url(page.attachments.all()) if page else ("", "")
    if page and not og_image:
        og_image, og_image_alt = first_content_image_url(page.content)
    return {
        "page": page,
        "og_title": page.title if page else title,
        "og_description": summarize_markdown(page.content, length=200) if page else "",
        "og_image": absolute_url(request, og_image),
        "og_image_alt": og_image_alt or (page.title if page else title),
        "og_url": request.build_absolute_uri(url),
        "og_type": "article",
    }


def page(request, slug):
    if slug in theme_pages.MOVED_PAGES and theme_pages.is_on(slug):
        return theme_pages.redirect_keeping(request, reverse(slug))
    page = _page(slug)
    if page is None:
        raise Http404
    url = reverse("page", kwargs={"slug": page.slug})
    return render(request, "core/page.html", _page_context(request, page, title=page.title, url=url))


@theme_pages.theme_page("now")
def now(request):
    context = _page_context(request, _page("now"), title="Now", url=reverse("now"))
    context["goals"] = goals()
    return render(request, theme_pages.TEMPLATES["now"], context)


@theme_pages.theme_page("about")
def about(request):
    settings = SiteConfiguration.get_solo()
    context = _page_context(request, _page("about"), title="About", url=reverse("about"))
    context |= {"start_here": cache(lambda: start_here(settings)), "project_cards": cache(public_cards)}
    return render(request, theme_pages.TEMPLATES["about"], context)


def robots_txt(request):
    config = SiteConfiguration.get_solo()
    return HttpResponse(config.robots_txt, content_type="text/plain")


def favicon(request):
    config = SiteConfiguration.get_solo()
    if config.favicon_id and config.favicon and config.favicon.file:
        return redirect(config.favicon.file.url)
    return redirect(static("favicon.svg"))


def sitemap(request):
    """Pages people can read. Addresses that redirect, like those of tags, are left out."""
    paths = {reverse("index"), reverse("posts_feed"), *theme_pages.page_urls().values()}
    if not theme_pages.is_on("stream") and not should_redirect_posts_index():
        paths.add(reverse("posts"))
    paths.update(theme_pages.url_for_page(slug) for slug in Page.objects.values_list("slug", flat=True))
    paths.update(
        reverse("post", kwargs={"slug": slug}) for slug in Post.objects.live().values_list("slug", flat=True)
    )
    if theme_pages.is_on("project"):
        paths.update(project.get_absolute_url() for project in Project.objects.public())
    urls = {request.build_absolute_uri(path) for path in paths}

    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for url in sorted(urls):
        xml_lines.append("  <url>")
        xml_lines.append(f"    <loc>{url}</loc>")
        xml_lines.append("  </url>")
    xml_lines.append("</urlset>")

    return HttpResponse("\n".join(xml_lines), content_type="application/xml")


def healthz(request):
    return HttpResponse("ok", content_type="text/plain")


def server_error(request):
    return render(request, "500.html", status=500)
