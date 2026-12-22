"""Public projects with the numbers a card or a page header shows.

``cards_for`` runs five queries however many projects there are.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.db.models import Count, Max, Q
from django.utils import timezone

from blog.models import Post
from collectors.forge.releases import latest_versions
from collectors.models import ForgeRelease

from . import stats
from .models import ForgeCommit, Project

SPARKLINE_WEEKS = 14
RECENT_WEEKS = 26


@dataclass(frozen=True)
class Bar:
    start: date  # the Monday
    count: int
    percent: int  # of the project's busiest week here


@dataclass(frozen=True)
class ProjectCard:
    project: Project
    version: ForgeRelease | None  # the newest: tag, version, released_at, prerelease, url
    commits_since: int  # that version; 0 without one
    sparkline: list[Bar]  # 14 weeks, oldest first
    last_push: datetime | None  # date of the newest commit
    commit_count: int  # all that were collected
    recent_commits: int  # in the last 26 weeks
    write_ups: int  # live articles about it

    @property
    def url(self):
        return self.project.get_absolute_url()


@dataclass(frozen=True)
class ProjectTotals:
    projects: int
    commits: int  # since ``since``
    since: date  # a Monday, 26 weeks of history
    pushed_this_month: int
    write_ups: int


def _first_recent_day() -> date:
    return stats.week_start(stats.site_today()) - timedelta(weeks=RECENT_WEEKS - 1)


def cards_for(projects) -> list[ProjectCard]:
    """A card for each project that is public, in the same order."""
    projects = [project for project in projects if project.is_public]
    if not projects:
        return []
    weekly = stats.weekly_counts(projects, weeks=SPARKLINE_WEEKS)
    versions = latest_versions(projects)
    commits = {
        row["project_id"]: row
        for row in ForgeCommit.objects.filter(project__in=projects, authored_at__lte=timezone.now())
        .order_by()
        .values("project_id")
        .annotate(
            total=Count("id"),
            recent=Count("id", filter=Q(authored_at__gte=stats.midnight(_first_recent_day()))),
            last=Max("authored_at"),
        )
    }
    write_ups = dict(
        Post.objects.live()
        .filter(kind=Post.ARTICLE, project__in=projects)
        .order_by()
        .values_list("project_id")
        .annotate(Count("id"))
    )
    cards = []
    for project in projects:
        version = versions.get(project.pk)
        numbers = commits.get(project.pk, {})
        cards.append(
            ProjectCard(
                project=project,
                version=version.release if version else None,
                commits_since=version.commits_since if version else 0,
                sparkline=_bars(weekly[project.pk]),
                last_push=numbers.get("last"),
                commit_count=numbers.get("total", 0),
                recent_commits=numbers.get("recent", 0),
                write_ups=write_ups.get(project.pk, 0),
            )
        )
    return cards


def public_cards() -> list[ProjectCard]:
    return cards_for(Project.objects.public())


def totals(cards) -> ProjectTotals:
    today = stats.site_today()
    pushes = [timezone.localtime(card.last_push).date() for card in cards if card.last_push]
    return ProjectTotals(
        projects=len(cards),
        commits=sum(card.recent_commits for card in cards),
        since=_first_recent_day(),
        pushed_this_month=sum((day.year, day.month) == (today.year, today.month) for day in pushes),
        write_ups=sum(card.write_ups for card in cards),
    )


def _bars(buckets) -> list[Bar]:
    most = max((bucket.count for bucket in buckets), default=0) or 1
    return [Bar(bucket.start, bucket.count, bucket.count * 100 // most) for bucket in buckets]
