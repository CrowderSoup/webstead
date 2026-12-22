"""Weekly digests: one post per project family for a week's commits.

A project without a family gets a digest of its own. Weeks start on Monday in
the site's time zone; a digest is dated 7:00 on the Monday after its week. The
task runs every morning, so a missed Monday is made up for, and late commits
are added to last week's digest unless it was edited or deleted here.

Only public projects are named, checked each time a digest is written, and a
project that turns private is taken out of the digests it is in. Commits
that say nothing to a reader are left out and not counted (``NOISE``).
"""
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from itertools import groupby

from django.utils import timezone
from django.utils.formats import date_format

from blog import services
from blog.models import Post
from projects.stats import commits_in_week, week_start

from ..markdown import escape_markdown, markdown_link
from ..models import CollectedPost
from ..posts import ACTOR, collect_post, withdraw_post

PUBLISH_HOUR = 7
MAX_SUBJECTS = 10

NOISE = re.compile(
    r"""
    $                                                       # no message
    | merge\ (pull\ request|branch|branches|tag|commit|remote-tracking\ branch)\b
    | merge\ \S+\ into\ \S+                                 # merge main into feature
    | (fixup|squash|amend)!                                 # meant to be squashed
    | wip[.!]*$
    | (\w+(\([^)]*\))?!?:\ )?bump\ \S+\ from\ \S+\ to\ \S+   # dependency bots
    | (chore|build|fix)\(deps(-dev)?\)!?:
    """,
    re.IGNORECASE | re.VERBOSE,
)


def publish_time(monday: date) -> datetime:
    """When the digest for the week of ``monday`` comes out."""
    return datetime.combine(monday + timedelta(weeks=1), time(PUBLISH_HOUR), tzinfo=timezone.get_default_timezone())


def last_finished_week() -> date:
    """The Monday of the newest week whose digest is due."""
    monday = week_start(timezone.localdate(timezone=timezone.get_default_timezone())) - timedelta(weeks=1)
    return monday if publish_time(monday) <= timezone.now() else monday - timedelta(weeks=1)


def write_digests(monday: date) -> Counter:
    """Create or refresh a week's digests. Returns how many had each outcome."""
    commits = [
        commit
        for commit in commits_in_week(monday).filter(project__hidden_repo=None)
        if not NOISE.match(commit.subject)
    ]
    # A project that changed family since stays in the digest it is already in.
    covered = {
        project_id: digest.source_id
        for digest in CollectedPost.objects.filter(source=Post.DIGEST, source_id__startswith=f"{monday}:")
        for project_id in digest.data.get("projects", [])
    }
    groups = {}
    for project, project_commits in groupby(commits, key=lambda commit: commit.project):
        key = f"{monday}:{project.family or f'project-{project.pk}'}"
        if covered.get(project.pk, key) == key:
            groups.setdefault(key, []).append((project, list(project_commits)))

    outcomes = Counter()
    for key, group in groups.items():
        first = group[0][0]
        name = first.get_family_display() if first.family else first.name
        outcome, _record = collect_post(
            Post.DIGEST,
            key,
            kind=Post.DIGEST,
            title=f"{name}: week of {date_format(monday, 'F j, Y')}",
            content=_content(group),
            published_on=publish_time(monday),
            project=first if len(group) == 1 else None,
            slug=f"{name} week of {monday}",
            data={"projects": [project.pk for project, _commits in group]},
        )
        outcomes[outcome] += 1
    return outcomes


def forget_private_project(project):
    """Take a project that isn't public out of the digests that name it.

    A digest is written again without it, or withdrawn if nothing is left. One
    that was edited here can't be rewritten, so it becomes a draft for the owner
    to look at. Does nothing the next time. A digest about this project alone
    stays as it is: ``PostQuerySet.live`` hides it while the project is private.
    """
    named_in = [
        digest
        for digest in CollectedPost.objects.filter(source=Post.DIGEST, post__isnull=False)
        .exclude(post__project=project)
        .select_related("post")
        if project.pk in digest.data.get("projects", [])
    ]
    for monday in {date.fromisoformat(digest.source_id.partition(":")[0]) for digest in named_in}:
        write_digests(monday)
    for digest in named_in:
        digest.refresh_from_db()
        if project.pk not in digest.data["projects"]:
            continue
        withdraw_post(Post.DIGEST, digest.source_id)
        digest.refresh_from_db()
        if not digest.post.deleted:
            services.set_status(ACTOR, digest.post, services.DRAFT)
        digest.data["projects"].remove(project.pk)
        digest.save(update_fields=["data"])


def _content(group) -> str:
    sections = []
    for project, commits in group:
        lines = [f"- {_line(commit)}" for commit in commits[:MAX_SUBJECTS]]
        if len(commits) > MAX_SUBJECTS:
            lines.append(f"- and {len(commits) - MAX_SUBJECTS} more")
        count = f"{len(commits)} commit{'' if len(commits) == 1 else 's'}"
        sections.append(f"### {escape_markdown(project.name)}\n\n{count}\n\n" + "\n".join(lines))
    return "\n\n".join(sections)


def _line(commit) -> str:
    return f"{escape_markdown(commit.subject)} ({markdown_link(commit.sha[:7], commit.url)})"
