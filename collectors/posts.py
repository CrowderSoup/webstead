"""Posts that collectors write.

``CollectedPost`` remembers every post a collector made, for as long as the
site exists, which gives these rules:

- Something is collected once. If its post was deleted here, also permanently,
  it doesn't come back.
- Local edits win. Once the title, text or project of a post differs from what
  the collector last wrote, later changes from the source are ignored. Putting
  the collected text back (a revert, say) makes it follow the source again.
  Tags, date, status and slug belong to the site and are never updated.
"""
import hashlib
import json

from django.db import transaction

from blog import services
from blog.models import Post

from .models import CollectedPost

ACTOR = services.Actor(source="collector")

CREATED = "created"
UPDATED = "updated"
UNCHANGED = "unchanged"
EDITED = "edited here"
DELETED = "deleted here"


def fingerprint(title, content, project_id) -> str:
    """What the collector wrote, as a hash. The admin's text box changes line
    endings, which isn't an edit."""
    lines = "\n".join(line.rstrip() for line in content.strip().splitlines())
    return hashlib.sha256(json.dumps([title.strip(), lines, project_id]).encode()).hexdigest()


def is_edited(post) -> bool:
    """Whether a post differs from what a collector last wrote. True for one
    that no collector wrote."""
    record = CollectedPost.objects.filter(post=post).first()
    return record is None or _differs(post, record)


def _differs(post, record):
    return fingerprint(post.title, post.content, post.project_id) != record.fingerprint


def collect_post(
    source,
    source_id,
    *,
    kind,
    title,
    content,
    published_on,
    source_url="",
    project=None,
    slug="",
    tags=(),
    data=None,
    actor=ACTOR,
):
    """Create or refresh the post for one thing on another service.

    Returns (outcome, CollectedPost). ``title`` is plain text and ``content``
    must already be safe Markdown. ``kind``, ``slug``, ``tags`` and the dates
    only matter for a new post.
    """
    title = title[:512]
    with transaction.atomic():
        CollectedPost.objects.get_or_create(source=source, source_id=source_id)
        # Lock it, so that two deliveries at once take turns.
        record = CollectedPost.objects.select_for_update().get(source=source, source_id=source_id)
        post = record.post
        if not record.fingerprint:
            post = services.create_post(
                actor,
                kind=kind,
                name=title,
                content=content,
                status=services.PUBLISHED,
                published_on=published_on,
                project=project,
                slug=slug,
                tags=tags,
                source=source,
                source_id=source_id,
                source_url=source_url,
            )
            record.post = post
            outcome = CREATED
        elif post is None:
            return DELETED, record
        elif post.deleted and not record.withdrawn:
            return DELETED, record
        elif _differs(post, record):
            return EDITED, record
        else:
            outcome = UNCHANGED
            if post.deleted:
                services.undelete_post(actor, post)
                outcome = UPDATED
            wanted = fingerprint(title, content, project.pk if project else None)
            if wanted != record.fingerprint:
                services.update_post(actor, post, replace={"name": [title], "content": [content]}, project=project)
                outcome = UPDATED
        record.fingerprint = fingerprint(post.title, post.content, post.project_id)
        record.withdrawn = False
        if data is not None:
            record.data = data
        record.save()
    return outcome, record


def withdraw_post(source, source_id):
    """Delete the post of something that is gone at the source, unless it was
    edited here. The delete can be undone, and the post comes back if the
    source publishes the same thing again."""
    with transaction.atomic():
        record = CollectedPost.objects.select_for_update().filter(source=source, source_id=source_id).first()
        post = record and record.post
        if not post or post.deleted:
            return
        if _differs(post, record):
            return
        services.delete_post(ACTOR, post)
        record.withdrawn = True
        record.save(update_fields=["withdrawn"])


def is_withdrawn(source, source_id) -> bool:
    return CollectedPost.objects.filter(source=source, source_id=source_id, withdrawn=True).exists()
