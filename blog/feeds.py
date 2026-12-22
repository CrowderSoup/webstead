from django.contrib.syndication.views import Feed
from django.utils.feedgenerator import Rss201rev2Feed
from django.template.loader import render_to_string

from core.models import SiteConfiguration
from core.og import absolute_url
from core.theme_pages import get_posts_index_url
from . import placement
from .models import Post
from .views import _interaction_payload, _split_filter_values

MAX_ITEMS = 50


def posts_feed(request):
    # A Feed is normally one instance shared by every request. This one keeps
    # the request on itself, so each request gets its own.
    return PostsFeed(request)(request)


class PostsFeed(Feed):
    """The newest posts of the site's main feed kinds.

    ``?kind=`` picks kinds instead and ``?all=1`` takes every kind, though
    neither shows hidden ones. ``?tag=`` narrows any of these.
    """

    feed_type = Rss201rev2Feed

    def __init__(self, request):
        self.request = request

    def title(self):
        settings = SiteConfiguration.get_solo()
        return f"{settings.title} posts"

    def link(self):
        return get_posts_index_url()

    def description(self):
        settings = SiteConfiguration.get_solo()
        return settings.tagline

    def feed_url(self):
        return self.request.build_absolute_uri()

    def _kinds(self):
        stored = SiteConfiguration.get_solo().feed_placement
        visible = placement.visible_kinds(stored)
        valid = dict(Post.KIND_CHOICES)
        requested = [kind for kind in _split_filter_values(self.request.GET.getlist("kind")) if kind in valid]
        if requested:
            return [kind for kind in requested if kind in visible]
        if self.request.GET.get("all") == "1":
            return visible
        return placement.main_feed_kinds(stored)

    def items(self):
        queryset = (
            Post.objects.live()
            .filter(kind__in=self._kinds())
            .prefetch_related("attachments__asset")
            .order_by("-published_on")
        )
        for tag in _split_filter_values(self.request.GET.getlist("tag")):
            queryset = queryset.filter(tags__tag=tag)
        return queryset.distinct()[:MAX_ITEMS]

    def item_title(self, item):
        return item.title

    def item_description(self, item):
        request = self.request
        interaction = (
            _interaction_payload(item, request=request, fetch_remote=False)
            if item.kind in (Post.LIKE, Post.REPOST, Post.REPLY)
            else None
        )
        if interaction:
            target_url = interaction.get("target_url")
            if target_url:
                interaction["target_url"] = absolute_url(request, target_url)
            target = interaction.get("target")
            if target and target.get("original_url"):
                target["original_url"] = absolute_url(request, target["original_url"])
        media_items = []
        track_url = ""

        for attachment in item.attachments.all():
            asset = getattr(attachment, "asset", None)
            if not asset or not asset.file:
                continue
            url = absolute_url(request, asset.file.url)
            if attachment.role == "gpx":
                track_url = url
                continue
            media_items.append(
                {
                    "kind": asset.kind,
                    "url": url,
                    "alt": asset.alt_text,
                    "caption": asset.caption,
                    "name": asset.file.name.rsplit("/", 1)[-1],
                }
            )

        return render_to_string(
            "blog/feed_item.html",
            {
                "post": item,
                "post_url": absolute_url(request, item.get_absolute_url()),
                "interaction": interaction,
                "media_items": media_items,
                "track_url": track_url,
            },
        )

    def item_link(self, item):
        return item.get_absolute_url()

    def item_pubdate(self, item):
        return item.published_on
