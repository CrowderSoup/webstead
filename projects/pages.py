"""What /projects/ and a project's page show. Start from a public project."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby

from django.core.paginator import Paginator
from django.db.models import Q
from django.utils import timezone

from blog import placement
from blog.models import Post
from collectors.forge.digests import MAX_SUBJECTS, NOISE
from collectors.models import CollectedPost, ForgeRelease

from . import stats
from .cards import ProjectCard
from .models import ForgeCommit, Project

HEATMAP_WEEKS = 26
HEATMAP_LEVELS = 4
TIMELINE_PAGE = 20
WRITE_UPS = 5
CHANGELOG = 20


@dataclass(frozen=True)
class Family:
    slug: str
    label: str
    cards: list[ProjectCard]


def by_family(cards) -> list[Family]:
    """In the order of the choices. Projects without a family come last."""
    labels = {**dict(Project.Family.choices), "": "Other"}
    families = [
        Family(slug or "other", label, [card for card in cards if card.project.family == slug])
        for slug, label in labels.items()
    ]
    return [family for family in families if family.cards]


@dataclass(frozen=True)
class HeatDay:
    date: date
    count: int
    level: int  # 0 without commits, else 1 to 4
    is_future: bool


@dataclass(frozen=True)
class Heatmap:
    weeks: list[list[HeatDay]]  # 26 weeks of 7 days from Monday, oldest first
    start: date
    end: date  # today
    total: int


def heatmap(project) -> Heatmap:
    counted = stats.daily_counts([project], weeks=HEATMAP_WEEKS)[project.pk]
    most = max(bucket.count for bucket in counted)
    days = [
        # Rounded up, so that a single commit always shows.
        HeatDay(bucket.start, bucket.count, -(-bucket.count * HEATMAP_LEVELS // most) if most else 0, False)
        for bucket in counted
    ]
    today = days[-1].date
    while len(days) < HEATMAP_WEEKS * 7:
        days.append(HeatDay(days[-1].date + timedelta(days=1), 0, 0, True))
    return Heatmap(
        weeks=[days[start : start + 7] for start in range(0, len(days), 7)],
        start=days[0].date,
        end=today,
        total=sum(day.count for day in days),
    )


# Timeline ------------------------------------------------------------------

RELEASES = "releases"
POSTS = "posts"
DIGESTS = "digests"
TIMELINE_FILTERS = [("", "Everything"), (RELEASES, "Releases"), (POSTS, "Write-ups"), (DIGESTS, "Digests")]


@dataclass(frozen=True)
class TimelineEntry:
    type: str  # release, post or digest
    post: Post
    date: datetime
    # Digests only. A family's digest is about more than this project, so these
    # are this project's own commits in that week.
    week: date | None = None
    commit_count: int = 0
    commits: tuple[ForgeCommit, ...] = ()  # the first 10


def timeline(project, settings, *, show="", page=None):
    """A page of TimelineEntry, newest first: posts about the project and the
    digests it is in. ``show`` is one of TIMELINE_FILTERS."""
    kinds = {
        RELEASES: {Post.RELEASE},
        DIGESTS: {Post.DIGEST},
        POSTS: set(placement.DEFAULTS) - {Post.RELEASE, Post.DIGEST},
    }.get(show, set(placement.DEFAULTS)) & set(placement.visible_kinds(settings.feed_placement))
    weeks = _digest_weeks(project)
    posts = (
        Post.objects.live()
        .filter(Q(project=project) | Q(pk__in=weeks), kind__in=kinds)
        .select_related("project", "forge_release")
        .defer("mf2")
        .order_by("-published_on", "-pk")
    )
    result = Paginator(posts, TIMELINE_PAGE).get_page(page)
    commits = _commits_by_week(project, {weeks[post.pk] for post in result if post.pk in weeks})
    result.object_list = [_entry(post, weeks.get(post.pk), commits) for post in result]
    return result


def _digest_weeks(project) -> dict[int, date]:
    """The Monday of every collected digest that has this project, by post id."""
    rows = CollectedPost.objects.filter(source=Post.DIGEST, post__isnull=False)
    return {
        post_id: date.fromisoformat(source_id.partition(":")[0])
        for post_id, source_id, data in rows.values_list("post_id", "source_id", "data")
        if project.pk in data.get("projects", [])
    }


def _commits_by_week(project, mondays) -> dict[date, list[ForgeCommit]]:
    if not mondays:
        return {}
    weeks = Q()
    for monday in mondays:
        weeks |= Q(
            authored_at__gte=stats.midnight(monday), authored_at__lt=stats.midnight(monday + timedelta(weeks=1))
        )
    commits = [
        commit
        for commit in ForgeCommit.objects.filter(weeks, project=project).order_by("authored_at", "id")
        if not NOISE.match(commit.subject)
    ]
    return {monday: list(group) for monday, group in groupby(commits, key=_monday)}


def _monday(commit) -> date:
    return stats.week_start(commit.authored_at.astimezone(timezone.get_default_timezone()).date())


def _entry(post, week, commits) -> TimelineEntry:
    type_ = post.kind if post.kind in Post.PROJECT_KINDS else "post"
    own = commits.get(week, [])
    return TimelineEntry(type_, post, post.published_on, week, len(own), tuple(own[:MAX_SUBJECTS]))


# The rest ------------------------------------------------------------------


@dataclass(frozen=True)
class ChangelogEntry:
    release: ForgeRelease  # tag, version, released_at, prerelease, url
    post: Post | None  # its notes; a plain tag has none


def changelog(project, settings) -> list[ChangelogEntry]:
    """The latest versions, tags without a release included."""
    versions = list(ForgeRelease.objects.public().filter(project=project)[:CHANGELOG])
    posts = {}
    if Post.RELEASE in placement.visible_kinds(settings.feed_placement):
        posts = (
            Post.objects.live().defer("content", "mf2").in_bulk([release.post_id for release in versions if release.post_id])
        )
    return [ChangelogEntry(release, posts.get(release.post_id)) for release in versions]


def write_ups(project, settings) -> list[Post]:
    """The latest articles about it, titles only."""
    if Post.ARTICLE not in placement.visible_kinds(settings.feed_placement):
        return []
    return list(
        Post.objects.live()
        .filter(project=project, kind=Post.ARTICLE)
        .defer("content", "mf2")
        .order_by("-published_on", "-pk")[:WRITE_UPS]
    )
