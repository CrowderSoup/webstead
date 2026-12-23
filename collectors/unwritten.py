"""Busy weeks that nobody wrote about, for the owner's eyes only.

A week is busy when a public project got at least ``BUSY_COMMITS`` commits that
say something to a reader (the digests' rule). It is written about once an
article or note linked to the project is published, or scheduled, for any time
since that week began: a later post usually covers it, and writing one is what
makes the reminder go away. The owner can also skip a week, which skips the ones
before it too. Weeks older than ``LOOK_BACK_WEEKS`` are let go.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlencode

from django.db.models import Max
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from projects import stats
from projects.models import ForgeCommit, Project

from .forge.digests import NOISE
from .markdown import escape_markdown
from .models import SkippedWriteUp

BUSY_COMMITS = 8
LOOK_BACK_WEEKS = 8


@dataclass(frozen=True)
class Unwritten:
    project: Project
    week: date  # its Monday
    commit_count: int

    @property
    def draft_url(self):
        """The admin's form for a new post, filled in with the week's commits. Opening it saves nothing."""
        query = urlencode({"project": self.project.slug, "week": self.week})
        return f"{reverse('site_admin:post_create')}?{query}"


def unwritten_weeks(projects) -> list[Unwritten]:
    """The newest unwritten busy week of each public project that has one, busiest
    first. Three queries. Never show it to visitors."""
    projects = {project.pk: project for project in projects if project.is_public}
    if not projects:
        return []
    this_week = stats.week_start(stats.site_today())
    rows = ForgeCommit.objects.filter(
        project__in=projects,
        authored_at__gte=stats.midnight(this_week - timedelta(weeks=LOOK_BACK_WEEKS)),
        authored_at__lt=stats.midnight(this_week),
    ).values_list("project_id", "authored_at", "subject")
    counts = Counter(
        (pk, stats.week_start(authored_at.astimezone(timezone.get_default_timezone()).date()))
        for pk, authored_at, subject in rows
        if not NOISE.match(subject)
    )
    written = dict(
        Post.objects.filter(
            project__in=projects, kind__in=(Post.ARTICLE, Post.NOTE), deleted=False, published_on__isnull=False
        )
        .order_by()
        .values_list("project_id")
        .annotate(Max("published_on"))
    )
    skipped = dict(SkippedWriteUp.objects.filter(project__in=projects).values_list("project_id", "through"))
    newest = {}
    for (pk, week), count in sorted(counts.items(), key=lambda item: item[0][1]):
        if pk in skipped and week <= skipped[pk]:
            continue
        if count >= BUSY_COMMITS and not (pk in written and written[pk] >= stats.midnight(week)):
            newest[pk] = Unwritten(projects[pk], week, count)
    return sorted(newest.values(), key=lambda item: -item.commit_count)


def week_as_markdown(project, day: date) -> str:
    """The commit subjects of the week containing ``day`` as a list, oldest first."""
    commits = stats.commits_in_week(day, include_private=True).filter(project=project)
    return "\n".join(f"- {escape_markdown(commit.subject)}" for commit in commits if not NOISE.match(commit.subject))
