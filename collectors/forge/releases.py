"""Releases and version tags.

- A published release or prerelease becomes a ``release`` post. Drafts don't.
- A version tag (v1.2, 1.2.0-rc1) without a release is remembered for "latest
  version" but gets no post: it has nothing to say. Other tags are ignored.
- Events are hints. The release is read again from the forge when possible, so
  late or repeated events can't bring back old text or a deleted release.
- When a release is deleted or turned back into a draft, its post is deleted
  too (undoably), unless it was edited here. A version tag stays known.
"""
import re
from datetime import datetime
from typing import NamedTuple
from urllib.parse import quote

from django.db import transaction
from django.db.models import OuterRef, Subquery

from blog.models import Post
from projects.models import Project
from projects.stats import counts_since

from ..markdown import escape_markdown, safe_markdown
from ..models import ForgeRelease
from ..posts import collect_post, is_withdrawn, withdraw_post
from ..text import http_url
from .api import ForgeAPIError, NotFound, client_for

VERSION_TAG = re.compile(r"[vV]?\d+(?:\.\d+){1,3}(?P<suffix>(?:[-+.]?[0-9A-Za-z][0-9A-Za-z.+-]*)?)")
PRERELEASE_SUFFIX = re.compile(r"-|[._]?(?:a|b|c|rc|alpha|beta|dev|pre)\d*", re.IGNORECASE)

GONE_ACTIONS = {"deleted", "unpublished"}


class Version(NamedTuple):
    release: ForgeRelease
    commits_since: int  # on the default branch, after the tagged commit


def latest_versions(projects=None, *, prereleases=True, include_private=False) -> dict[int, Version]:
    """The newest version of each project, by project id; ones without a version
    are left out. Two queries, or three without ``projects`` given.

    "Newest" goes by date, so a late fix to an old series counts as the latest.
    Public projects only, unless ``include_private``.
    """
    releases = ForgeRelease.objects.all() if include_private else ForgeRelease.objects.public()
    if projects is not None:
        releases = releases.filter(project__in=[project.pk for project in projects])
    if not prereleases:
        releases = releases.filter(prerelease=False)
    newest = releases.filter(project=OuterRef("project")).order_by("-released_at", "-id").values("pk")[:1]
    latest = list(releases.filter(pk=Subquery(newest)).select_related("project"))
    counts = counts_since(
        {release.project: release.tagged_at or release.released_at for release in latest},
        include_private=include_private,
    )
    return {release.project_id: Version(release, counts[release.project_id]) for release in latest}


def collect_release_event(project, event):
    """Handle a release webhook (``webhook.reduce_event``)."""
    release, gone = event["release"], event["gone"]
    try:
        current = client_for(project.forge).release(project.repo_name, release["id"])
    except NotFound:
        # Deleted, unless the forge is only slow to show a new release.
        known = ForgeRelease.objects.filter(project=project, tag=release["tag"]).first()
        source_id = known.source_id if known and known.source_id else _source_id(project, release["tag"])
        gone = gone or is_withdrawn(project.forge, source_id)
    except ForgeAPIError:
        pass  # go by the event
    else:
        if current:
            release, gone = current, current["draft"]
    if gone:
        remove_release(project, release)
    elif not release["draft"]:
        record_release(project, release, event["repo"]["url"])


def record_release(project, release, repo_url="") -> str | None:
    """Store a release (``api.release_data``) and write its post. Returns the
    outcome of ``collect_post``, or None if the release can't be used."""
    if release["draft"] or not release["published_at"]:
        return None
    with transaction.atomic():
        row = _locked_row(project, release)
        row.tag = release["tag"]
        row.release_id = release["id"]
        row.prerelease = release["prerelease"]
        row.url = release["url"] or _tag_url(repo_url, release["tag"])
        row.released_at = datetime.fromisoformat(release["published_at"])
        if not row.source_id:
            row.source_id = _source_id(project, row.tag)
            taken = ForgeRelease.objects.filter(project=project, source_id=row.source_id).exclude(pk=row.pk)
            if taken.exists():  # by a release that has since moved to another tag
                row.source_id = f"{row.source_id}#{row.release_id}"[-255:]
        outcome, record = collect_post(
            project.forge,
            row.source_id,
            kind=Post.RELEASE,
            title=f"{project.name} {row.tag}",
            content=_notes(project, release),
            published_on=row.released_at,
            source_url=row.url,
            project=project,
            slug=f"{project.slug} {row.tag}".replace(".", "-"),
        )
        row.post = record.post
        row.save()
    return outcome


def remove_release(project, release):
    with transaction.atomic():
        Project.objects.select_for_update().get(pk=project.pk)
        row = ForgeRelease.objects.filter(project=project, release_id=release["id"]).first()
        if row is None:
            return
        withdraw_post(project.forge, row.source_id)
        if VERSION_TAG.fullmatch(row.tag):
            row.release_id = ""
            row.save(update_fields=["release_id"])
        else:
            row.delete()


def record_tag(project, tag, sha, date, repo_url=""):
    """Remember a tag. ``date`` is the tagged commit's."""
    version = VERSION_TAG.fullmatch(tag)
    with transaction.atomic():
        Project.objects.select_for_update().get(pk=project.pk)
        row = ForgeRelease.objects.filter(project=project, tag=tag).first()
        if row is None:
            if not version:
                return
            row = ForgeRelease(project=project, tag=tag, url=_tag_url(repo_url, tag))
        row.sha = sha
        row.tagged_at = date
        if not row.release_id:
            row.released_at = date
            row.prerelease = bool(version and PRERELEASE_SUFFIX.match(version["suffix"]))
        row.save()


def remove_tag(project, tag):
    """Forget a deleted tag. A release has its own event."""
    ForgeRelease.objects.filter(project=project, tag=tag, release_id="").delete()


def _locked_row(project, release):
    """The row for a release: by its id, which survives a changed tag, or by tag."""
    Project.objects.select_for_update().get(pk=project.pk)
    rows = ForgeRelease.objects.filter(project=project)
    row = rows.filter(release_id=release["id"]).first()
    same_tag = rows.filter(tag=release["tag"]).first()
    if row is None:
        return same_tag or ForgeRelease(project=project)
    if same_tag and same_tag.pk != row.pk:
        # It moved to a tag we knew on its own; there is one version per tag.
        row.sha, row.tagged_at = same_tag.sha, same_tag.tagged_at
        same_tag.delete()
    return row


def _source_id(project, tag):
    """The repo's id and the tag, so one version has one post even if the
    release is deleted and made again, or the project is."""
    return f"{project.repo_id or project.repo_name}:{tag}"[:255]


def _notes(project, release):
    notes = safe_markdown(release["body"])
    name = release["name"]
    # Most releases are named after the tag, which the title has already.
    if name and name.lower().removeprefix(project.name.lower()).strip(" v") != release["tag"].lower().lstrip("v"):
        notes = f"**{escape_markdown(name)}**\n\n{notes}".strip()
    return notes or f"Released {escape_markdown(release['tag'])}."


def _tag_url(repo_url, tag):
    return http_url(f"{repo_url}/releases/tag/{quote(tag)}") if repo_url else ""
