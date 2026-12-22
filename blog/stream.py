"""/stream/: every kind of post in one chronological list.

Without parameters it is the main feed: the same posts as /blog/feed/ without
parameters. ``?all=1`` adds the stream-only kinds; ``?kind=`` and ``?tag=``
mean what they mean on /blog/, where a tag alone also lists every visible kind.

Activities are shown as one card per week. To page through that, a light query
gets the id and date of everything listed, the weeks are put together from
those, and only the entries of one page are loaded in full.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import groupby
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import render
from django.utils import timezone
from django.utils.formats import date_format

from core.models import SiteConfiguration
from core.theme_pages import TEMPLATES, get_posts_index_url, redirect_keeping, theme_page
from strava_integration import stats
from strava_integration.display import ActivitySummary, hours_minutes, pace, summarize, type_label
from strava_integration.models import StravaActivity

from . import placement
from .models import Post
from .views import attach_interactions, split_filter_values

PER_PAGE = 20


@dataclass(frozen=True)
class ActivityRow:
    post: Post
    type: str  # like "trail run"
    date: datetime
    distance: str  # like "10.6 mi"; this and the rest are empty when unknown
    moving_time: str  # h:mm
    pace: str  # like "10:33/mi"
    elevation: str  # like "312 ft"


@dataclass(frozen=True)
class ActivityWeek:
    """The activities of one week, Monday to Sunday, that match the filter."""

    summary: ActivitySummary  # with a bar for each day
    activities: list[ActivityRow]  # newest first
    photos: list  # attachments of all of them


@dataclass
class Entry:
    kind: str
    date: datetime
    pks: list[int]
    post: Post | None = None  # for every kind but activity
    week: ActivityWeek | None = None  # for activity


@dataclass(frozen=True)
class Group:
    label: str  # "This week", "Last week" or "December 2026"
    entries: list[Entry]


@dataclass(frozen=True)
class KindFilter:
    value: str
    label: str
    count: int
    selected: bool
    in_main_feed: bool


@dataclass
class Selection:
    """What the query string asks for."""

    everything: bool
    tags: list[str]
    listed: list[str]  # kinds in the list
    kinds: list[str] = field(default_factory=list)  # the ones picked by name

    @classmethod
    def of(cls, request, stored):
        requested = [kind for kind in split_filter_values(request.GET.getlist("kind")) if kind in placement.DEFAULTS]
        tags = split_filter_values(request.GET.getlist("tag"))
        everything = request.GET.get("all") == "1" or bool(tags and not requested)
        listed = placement.kinds_to_list(stored, requested, everything=everything)
        beyond_main = not set(listed) <= set(placement.main_feed_kinds(stored))
        return cls(everything or bool(requested and beyond_main), tags, listed, listed if requested else [])

    def query(self, *, for_feed=False) -> str:
        """These choices as a query string. The feed only needs all=1 without kinds."""
        params = [("kind", ",".join(self.kinds))] if self.kinds else []
        params += [("tag", ",".join(self.tags))] if self.tags else []
        if self.everything and not (for_feed and self.kinds):
            params.append(("all", "1"))
        return urlencode(params, safe=",")


def _entries(selection) -> list[Entry]:
    """Everything listed, newest first, with one entry per week of activities."""
    posts = Post.objects.live().filter(kind__in=selection.listed)
    for tag in selection.tags:
        posts = posts.filter(tags__tag=tag)
    entries, weeks = [], {}
    rows = posts.order_by("-published_on", "-pk").values_list(
        "pk", "kind", "published_on", "strava_activity__started_at"
    )
    for pk, kind, published_on, started_at in rows:
        if kind != Post.ACTIVITY:
            entries.append(Entry(kind, published_on, [pk]))
            continue
        moment = started_at or published_on
        week = weeks.setdefault(stats.week_start(stats.local_date(moment)), Entry(kind, moment, []))
        week.pks.append(pk)
        week.date = max(week.date, moment)
    return sorted([*entries, *weeks.values()], key=lambda entry: (entry.date, entry.pks[0]), reverse=True)


def _load(entries, request) -> list[Entry]:
    posts = (
        Post.objects.select_related("author", "project", "forge_release")
        .prefetch_related("author__hcards", "tags", "attachments__asset")
        .in_bulk([entry.pks[0] for entry in entries if entry.kind != Post.ACTIVITY])
    )
    attach_interactions(posts.values(), request)
    for post in posts.values():
        mf2 = post.mf2 if isinstance(post.mf2, dict) else {}
        if post.kind == Post.EVENT:
            post.event_data = mf2.get("event")
        elif post.kind == Post.CHECKIN:
            post.checkin_data = mf2.get("checkin")
        elif post.kind == Post.RSVP:
            post.rsvp_value = mf2.get("rsvp")
    activities = (
        Post.objects.select_related("strava_activity")
        .prefetch_related("attachments__asset")
        .defer("content")
        .in_bulk([pk for entry in entries if entry.kind == Post.ACTIVITY for pk in entry.pks])
    )
    units = stats.activity_units() if activities else ""
    for entry in entries:
        if entry.kind == Post.ACTIVITY:
            entry.week = _week([activities[pk] for pk in entry.pks if pk in activities], units)
        else:
            entry.post = posts.get(entry.pks[0])
    return [entry for entry in entries if entry.post or entry.week]


def _week(posts, units) -> ActivityWeek | None:
    if not posts:
        return None
    activities = sorted(map(_activity, posts), key=lambda activity: activity.started_at, reverse=True)
    monday = stats.week_start(stats.local_date(activities[0].started_at))
    days = [monday + timedelta(days=n) for n in range(7)]
    by_day = {day: [] for day in days}
    for activity in activities:
        by_day[stats.local_date(activity.started_at)].append(activity)
    return ActivityWeek(
        summary=summarize(
            stats.fill(stats.Totals(days[0], days[-1]), activities),
            units,
            [stats.fill(stats.Totals(day, day), by_day[day]) for day in days],
        ),
        activities=[
            ActivityRow(
                post=activity.post,
                type=type_label(activity.activity_type),
                date=activity.started_at,
                distance=stats.distance_display(activity.distance_m, units) if activity.distance_m else "",
                moving_time=hours_minutes(activity.moving_time_s) if activity.moving_time_s else "",
                pace=pace(activity, units),
                elevation=stats.elevation_display(activity.elevation_m, units) if activity.elevation_m else "",
            )
            for activity in activities
        ],
        photos=[photo for activity in activities for photo in activity.post.photos],
    )


def _activity(post) -> StravaActivity:
    """The post's metrics. One written by hand has none, only a type."""
    activity = getattr(post, "strava_activity", None)
    if activity is None:
        try:
            type_ = str(post.mf2["activity"][0]["properties"]["activity-type"][0])
        except (KeyError, IndexError, TypeError):
            type_ = ""
        activity = StravaActivity(post=post, activity_type=type_)
    activity.started_at = activity.started_at or post.published_on
    return activity


def _group(entries) -> list[Group]:
    this_week = stats.week_start(timezone.localdate())

    def label(entry):
        day: date = stats.local_date(entry.date)
        if day >= this_week:
            return "This week"
        if day >= this_week - timedelta(weeks=1):
            return "Last week"
        return date_format(day, "F Y")

    return [Group(name, list(group)) for name, group in groupby(entries, key=label)]


def _kind_filters(selection, stored) -> list[KindFilter]:
    """The visible kinds that the site has posts of."""
    counts = dict(Post.objects.live().order_by().values_list("kind").annotate(Count("pk")))
    main = placement.main_feed_kinds(stored)
    labels = dict(Post.KIND_CHOICES)
    return [
        KindFilter(kind, labels[kind], counts[kind], kind in selection.kinds, kind in main)
        for kind in placement.visible_kinds(stored)
        if kind in counts
    ]


def _to_posts_index(request):
    return redirect_keeping(request, get_posts_index_url(), "kind", "tag")


@theme_page("stream", otherwise=_to_posts_index)
def stream(request):
    settings = SiteConfiguration.get_solo()
    selection = Selection.of(request, settings.feed_placement)
    page = Paginator(_entries(selection), PER_PAGE).get_page(request.GET.get("page"))
    page.object_list = _load(page.object_list, request)
    return render(
        request,
        TEMPLATES["stream"],
        {
            "entries": page,
            "groups": _group(page.object_list),
            "feed": "all" if selection.everything else "main",
            "kind_filters": _kind_filters(selection, settings.feed_placement),
            "selected_kinds": selection.kinds,
            "selected_tags": selection.tags,
            "filter_query": selection.query(),
            "feed_filter_query": selection.query(for_feed=True),
            "og_title": f"{settings.title} stream" if settings.title else "Stream",
            "og_description": settings.tagline,
            "og_url": request.build_absolute_uri(request.path),
        },
    )
