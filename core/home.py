"""What the homepage can show besides articles.

Every value is a function that runs its queries once, when a template first
uses it. Templates call it by themselves, so a theme that shows none of this
pays for none of it.
"""
from functools import cache

from django.utils import timezone

from blog import placement
from blog.models import Post
from collectors.bench import current_bench
from goals.models import Goal
from goals.progress import progress_for
from projects.cards import public_cards, totals
from strava_integration.display import on_foot

RELEASES = 5
LATELY = 6


def bench():
    return cache(current_bench)


def goals():
    return cache(lambda: progress_for(Goal.objects.active()))


def home_context(settings) -> dict:
    visible = placement.visible_kinds(settings.feed_placement)

    project_cards = cache(public_cards)

    @cache
    def release_radar():
        if Post.RELEASE not in visible:
            return []
        return list(
            Post.objects.live()
            .filter(kind=Post.RELEASE)
            .select_related("project", "forge_release")
            .order_by("-published_on", "-pk")[:RELEASES]
        )

    @cache
    def lately():
        kinds = [kind for kind in (Post.NOTE, Post.PHOTO) if kind in visible]
        return list(
            Post.objects.live()
            .filter(kind__in=kinds)
            .select_related("project")
            .prefetch_related("attachments__asset")
            .defer("mf2")
            .order_by("-published_on", "-pk")[:LATELY]
        )

    @cache
    def articles_this_year():
        if Post.ARTICLE not in visible:
            return 0
        year = timezone.localdate().year
        return Post.objects.live().filter(kind=Post.ARTICLE, published_on__year=year).count()

    return {
        "bench": bench(),
        "project_cards": project_cards,
        "project_totals": cache(lambda: totals(project_cards())),
        "release_radar": release_radar,
        "lately": lately,
        "goals": goals(),
        "on_foot": cache(lambda: on_foot(timezone.now()) if Post.ACTIVITY in visible else None),
        "articles_this_year": articles_this_year,
    }
