"""/writing/: every article, by year, with a search.

The search looks for every word in titles and text with a plain LIKE. That
reads each article, which is fine for the thousands a personal site has, and
works the same on PostgreSQL and SQLite.
"""
from dataclasses import dataclass
from itertools import groupby
from urllib.parse import urlencode

from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import render
from django.utils import timezone

from core.models import SiteConfiguration
from core.theme_pages import TEMPLATES, theme_page
from projects.models import Project

from . import placement
from .models import Post, Tag

MAX_QUERY_LENGTH = 100
MAX_WORDS = 8
START_HERE_TAG = "start-here"
START_HERE = 3
TAG_SIZES = 4


@dataclass(frozen=True)
class Year:
    year: int
    articles: list[Post]


@dataclass(frozen=True)
class TagCount:
    tag: str
    count: int
    size: int  # 1 to 4, by count


@dataclass(frozen=True)
class ProjectCount:
    project: Project
    count: int


def _titles(articles):
    """Without the text, which lists of titles don't show."""
    return articles.defer("content", "mf2").order_by("-published_on", "-pk")


def live_articles(settings):
    """Every article a listing may show."""
    if Post.ARTICLE not in placement.visible_kinds(settings.feed_placement):
        return Post.objects.none()
    return Post.objects.live().filter(kind=Post.ARTICLE)


def start_here(settings) -> list[Post]:
    """The newest articles tagged start-here, titles only, for a new reader."""
    return list(_titles(live_articles(settings).filter(tags__tag=START_HERE_TAG)).prefetch_related("tags")[:START_HERE])


def _clean(value) -> str:
    return " ".join(value.replace("\0", "").split())[:MAX_QUERY_LENGTH].strip()  # PostgreSQL refuses NUL


def _search(articles, query):
    for word in query.split()[:MAX_WORDS]:
        articles = articles.filter(Q(title__icontains=word) | Q(content__icontains=word))
    return articles


def _by_year(articles) -> list[Year]:
    return [
        Year(year, list(group))
        for year, group in groupby(articles, key=lambda post: timezone.localtime(post.published_on).year)
    ]


def _tag_counts(articles) -> list[TagCount]:
    counts = (
        Tag.objects.filter(post__in=articles)
        .exclude(tag=START_HERE_TAG)
        .annotate(articles=Count("post"))
        .order_by("-articles", "tag")
        .values_list("tag", "articles")
    )
    most = counts[0][1] if counts else 1
    return [TagCount(tag, count, -(-count * TAG_SIZES // most)) for tag, count in counts]


def _project_counts(articles) -> list[ProjectCount]:
    projects = Project.objects.public().filter(posts__in=articles).annotate(articles=Count("posts"))
    return [ProjectCount(project, project.articles) for project in projects.order_by("-articles", "name")]


@theme_page("writing")
def archive(request):
    settings = SiteConfiguration.get_solo()
    every = live_articles(settings)
    query = _clean(request.GET.get("q", ""))
    tag = _clean(request.GET.get("tag", "")).lower()
    project = None
    articles = _search(every, query)
    if tag:
        articles = articles.filter(tags__tag=tag)
    if slug := _clean(request.GET.get("project", "")):
        # The same 404 for a private project as for one that doesn't exist.
        project = Project.objects.public().filter(slug=slug).first()
        if project is None:
            raise Http404
        articles = articles.filter(project=project)
    found = list(_titles(articles).select_related("project").prefetch_related("tags"))
    chosen = [("q", query), ("tag", tag), ("project", project.slug if project else "")]
    return render(
        request,
        TEMPLATES["writing"],
        {
            "years": _by_year(found),
            "found_count": len(found),
            "article_count": every.count(),
            "query": query,
            "selected_tag": tag,
            "selected_project": project,
            "filter_query": urlencode([(name, value) for name, value in chosen if value]),
            "tags": _tag_counts(every),
            "projects": _project_counts(every),
            "start_here": start_here(settings),
            "og_title": "Writing",
            "og_description": settings.tagline,
            "og_url": request.build_absolute_uri(request.path),
        },
    )
