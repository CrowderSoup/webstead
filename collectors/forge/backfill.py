"""Reading a project's whole history through the forge API."""
from collections import Counter
from datetime import datetime

from django.db.models import Max
from django.utils import timezone

from projects.models import ForgeCommit

from ..models import ForgeRelease
from .api import ForgeAPIError, client_for
from .commits import store_commits
from .digests import last_finished_week, write_digests
from .releases import VERSION_TAG, record_release, record_tag
from .repos import collectable_project


def backfill_project(project, *, since=None, dry_run=False, progress=None, save=lambda: None) -> Counter:
    """Collect a public project's commits, releases and version tags.

    ``progress`` is a dict that says how far an interrupted run got; ``save``
    is called whenever it changes. Everything here can safely run again.
    """
    progress = {} if progress is None else progress
    client = client_for(project.forge)
    repo = client.repo(project.repo_name)
    if repo["private"]:
        if not dry_run:
            collectable_project(project.forge, repo)  # flags it for the admin
        raise ForgeAPIError("The repo is private, so nothing was collected.")
    if not dry_run:
        found = collectable_project(project.forge, repo)
        if found != project:
            raise ForgeAPIError("That name now belongs to a different repo.")
        project = found

    counts = Counter()
    if not progress.get("commits_done"):
        _commits(client, project, repo, since, dry_run, progress, save, counts)
        progress["commits_done"] = True
        save()
    _releases(client, project, repo, since, dry_run, counts)
    _tags(client, project, repo, since, dry_run, counts)
    return counts


def _commits(client, project, repo, since, dry_run, progress, save, counts):
    first_page = progress.get("page", 1)
    # A webhook may add commits while this runs; only older rows can be stale.
    newest = ForgeCommit.objects.filter(project=project).aggregate(Max("pk"))["pk__max"] or 0
    seen = set()
    pages = client.commit_pages(project.repo_name, repo["default_branch"], since=since, page=first_page)
    for number, commits in pages:
        shas = {commit["sha"] for commit in commits}
        known = ForgeCommit.objects.filter(project=project, sha__in=shas).count()
        counts["new commits"] += len(shas - seen) - known
        seen |= shas
        if not dry_run:
            store_commits(project, commits, update=True)
            # Start again at this page: new pushes shift commits to later ones.
            progress["page"] = number
            save()

    if first_page == 1 and since is None and seen:
        stale = ForgeCommit.objects.filter(project=project, pk__lte=newest).values_list("pk", "sha")
        stale = [pk for pk, sha in stale if sha not in seen]
        counts["commits no longer on the branch"] = len(stale)
        if not dry_run:
            for start in range(0, len(stale), 500):
                ForgeCommit.objects.filter(pk__in=stale[start : start + 500]).delete()


def _releases(client, project, repo, since, dry_run, counts):
    for release in client.releases(project.repo_name):
        if release["draft"] or not release["published_at"]:
            continue
        if since and datetime.fromisoformat(release["published_at"]) < since:
            continue
        if dry_run:
            known = ForgeRelease.objects.filter(project=project, release_id=release["id"]).exists()
            counts["releases already known" if known else "new releases"] += 1
        else:
            counts[f"releases {record_release(project, release, repo['url'])}"] += 1


def _tags(client, project, repo, since, dry_run, counts):
    known = {release.tag: release for release in ForgeRelease.objects.filter(project=project)}
    for tag in client.tags(project.repo_name):
        name, sha = tag["tag"], tag["sha"]
        row = known.get(name)
        if row is None and not VERSION_TAG.fullmatch(name):
            continue
        if row and row.sha == sha and row.tagged_at:
            continue
        if dry_run:
            counts["new version tags"] += row is None
            continue
        date = _commit_date(client, project, tag)
        if date and (row or not since or date >= since):
            record_tag(project, name, sha, date, repo["url"])
            counts["new version tags"] += row is None


def _commit_date(client, project, tag):
    if tag["date"]:
        return tag["date"]
    stored = ForgeCommit.objects.filter(project=project, sha=tag["sha"]).first()
    if stored:
        return stored.authored_at
    commit = client.commit(project.repo_name, tag["sha"])
    return datetime.fromisoformat(commit["authored_at"]) if commit else None


def backfill_digests(since=None) -> Counter:
    """Digests for every finished week that has commits."""
    commits = ForgeCommit.objects.public()
    if since:
        commits = commits.filter(authored_at__gte=since)
    outcomes = Counter()
    for week in commits.datetimes("authored_at", "week", tzinfo=timezone.get_default_timezone()):
        if week.date() <= last_finished_week():
            outcomes += write_digests(week.date())
    return outcomes
