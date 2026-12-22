"""Commit numbers for project pages and digests.

Days and weeks are in the site's time zone (``settings.TIME_ZONE``) and weeks
start on Monday. Series are zero-filled, oldest first, and end with today.

Every function covers public projects only, unless the caller passes
``include_private=True`` (the admin, an authorised agent). Pass ``projects``, an
iterable of Project, to reuse a list the page has already loaded; without it,
one extra query finds them. Each function then runs one commit query however
many projects there are.
"""
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from .models import ForgeCommit, Project


class Bucket(NamedTuple):
    start: date  # the day, or the Monday of the week
    count: int


def week_start(day: date) -> date:
    """The Monday of ``day``'s week."""
    return day - timedelta(days=day.weekday())


def latest_commit(*, include_private=False) -> ForgeCommit | None:
    """The newest commit across projects, with ``project`` loaded.

    Commits dated in the future (a wrong clock) are skipped, or one would stay
    the latest for good.
    """
    commits = ForgeCommit.objects.all() if include_private else ForgeCommit.objects.public()
    return commits.filter(authored_at__lte=timezone.now()).select_related("project").first()


def daily_counts(projects=None, *, weeks=26, include_private=False) -> dict[int, list[Bucket]]:
    """Commits per day by project id: this week so far and the ``weeks - 1`` before it."""
    today = site_today()
    first = week_start(today) - timedelta(weeks=weeks - 1)
    days = [first + timedelta(days=n) for n in range((today - first).days + 1)]
    counts = _counts_by_day(_project_ids(projects, include_private), first, today)
    return {pk: [Bucket(day, by_day.get(day, 0)) for day in days] for pk, by_day in counts.items()}


def weekly_counts(projects=None, *, weeks=14, include_private=False) -> dict[int, list[Bucket]]:
    """Commits per week by project id: this week so far and the ``weeks - 1`` before it."""
    today = site_today()
    first = week_start(today) - timedelta(weeks=weeks - 1)
    result = {}
    for pk, by_day in _counts_by_day(_project_ids(projects, include_private), first, today).items():
        totals = [0] * weeks
        for day, count in by_day.items():
            totals[(day - first).days // 7] += count
        result[pk] = [Bucket(first + timedelta(weeks=n), total) for n, total in enumerate(totals)]
    return result


def counts_since(since, *, include_private=False) -> dict[int, int]:
    """Commits after a moment, by project id: ``since`` maps Project to its datetime.

    For "12 commits since v1.2", pass each project's latest tag date.
    """
    moments = {project.pk: moment for project, moment in since.items() if include_private or project.is_public}
    if not moments:
        return {}
    newer = Q()
    for pk, moment in moments.items():
        newer |= Q(project_id=pk, authored_at__gt=moment)
    rows = ForgeCommit.objects.filter(newer).order_by().values_list("project_id").annotate(Count("id"))
    return {**dict.fromkeys(moments, 0), **dict(rows)}


def commits_in_week(day: date, *, include_private=False):
    """Commits in the week containing ``day``, for a digest: a queryset grouped by
    project, oldest first, with ``project`` loaded."""
    commits = ForgeCommit.objects.all() if include_private else ForgeCommit.objects.public()
    monday = week_start(day)
    return (
        commits.filter(authored_at__gte=midnight(monday), authored_at__lt=midnight(monday + timedelta(weeks=1)))
        .select_related("project")
        .order_by("project__sort_order", "project__name", "project_id", "authored_at", "id")
    )


def site_today() -> date:
    return timezone.localdate(timezone=timezone.get_default_timezone())


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=timezone.get_default_timezone())


def _project_ids(projects, include_private) -> list[int]:
    if projects is None:
        projects = Project.objects.all() if include_private else Project.objects.public()
    return [project.pk for project in projects if include_private or project.is_public]


def _counts_by_day(project_ids, first: date, last: date) -> dict[int, dict[date, int]]:
    counts = {pk: {} for pk in project_ids}
    if not counts:
        return counts
    rows = (
        ForgeCommit.objects.filter(
            project_id__in=project_ids,
            authored_at__gte=midnight(first),
            authored_at__lt=midnight(last + timedelta(days=1)),
        )
        .annotate(day=TruncDate("authored_at", tzinfo=timezone.get_default_timezone()))
        .order_by()
        .values_list("project_id", "day")
        .annotate(Count("id"))
    )
    for project_id, day, count in rows:
        counts[project_id][day] = count
    return counts
