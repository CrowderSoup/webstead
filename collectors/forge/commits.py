"""Storing the commits on a project's default branch."""
from datetime import datetime

from django.conf import settings

from projects.models import ForgeCommit

from .api import client_for

# GitHub puts at most this many commits in one push event.
GITHUB_MAX_COMMITS = 2048


def store_commits(project, commits, *, update=False):
    """Add commits (``api.commit_data`` dicts), skipping ones already stored.

    ``update`` also corrects stored ones. Only the API is trusted for that:
    a webhook doesn't always say which of a commit's dates it sends.
    """
    rows = [
        ForgeCommit(
            project=project,
            sha=commit["sha"],
            subject=commit["subject"],
            authored_at=datetime.fromisoformat(commit["authored_at"]),
            url=commit["url"],
        )
        for commit in {commit["sha"]: commit for commit in commits}.values()
    ]
    if update:
        options = {
            "update_conflicts": True,
            "unique_fields": ["project", "sha"],
            "update_fields": ["subject", "authored_at", "url"],
        }
    else:
        options = {"ignore_conflicts": True}
    ForgeCommit.objects.bulk_create(rows, batch_size=500, **options)


def collect_push(project, push):
    """Store a push to the default branch.

    The commits in the event are stored first, so an unreachable API costs only
    what the event left out. Raises ForgeAPIError if something is missing.
    """
    store_commits(project, push["commits"])

    name, before, after = project.repo_name, push["before"], push["after"]
    if push["total"] is None:
        incomplete = len(push["commits"]) >= GITHUB_MAX_COMMITS
    else:
        incomplete = len(push["commits"]) < push["total"]
    if incomplete:
        client = client_for(project.forge)
        if before:
            store_commits(project, client.compare(name, before, after), update=True)
        else:
            for _page, commits in client.commit_pages(name, after):
                store_commits(project, commits, update=True)

    forced = push["forced"]
    if forced is None:  # Forgejo doesn't say; ask if we can.
        forced = bool(settings.FORGEJO_URL)
    if forced and before:
        # Compared with the branch as it is now, not with this push, so an old
        # event delivered again can't remove commits that have come back.
        dropped = client_for(project.forge).compare(name, project.default_branch, before)
        shas = [commit["sha"] for commit in dropped]
        for start in range(0, len(shas), 500):
            ForgeCommit.objects.filter(project=project, sha__in=shas[start : start + 500]).delete()
