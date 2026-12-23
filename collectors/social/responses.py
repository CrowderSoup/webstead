"""Likes, reposts and replies on the owner's posts, as responses here.

Each read of a post gives everything on it, and the rows here are made to
match, so an undone like or a deleted reply goes away on the next read. When
that is depends on ``next_read``: soon after anything changes on a recent post,
within a month on any other.
"""
from dataclasses import replace
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from blog.comments import AkismetError, check_comment
from blog.models import Comment
from core.canonical import build_canonical_url
from core.models import SiteConfiguration

from . import images
from .models import SocialAuthor, SocialPost, SocialResponse
from .posts import remove_gone
from .remote import RemoteGone

MAX_READS = 20  # posts per network and run
MAX_AVATARS = 50  # per run
MAX_AVATAR_BYTES = 1024 * 1024


def next_read(link):
    """New reactions to recent posts are noticed right away by their counts.
    This is for what doesn't change those, and for older posts."""
    age = timezone.now() - link.published_on
    if age < timedelta(days=2):
        wait = timedelta(hours=6)
    elif age < timedelta(days=30):
        wait = timedelta(days=1)
    else:
        wait = timedelta(days=30)
    return timezone.now() + wait


def mark_due(links):
    links.update(next_sync_at=timezone.now())


def read_due(client, keep_alive=lambda: None):
    """Read the posts whose turn it is."""
    due = client.owns(
        SocialPost.objects.filter(
            network=client.network, gone_at=None, post__deleted=False, next_sync_at__lte=timezone.now()
        )
    )
    gone = []
    for link in due.select_related("post").order_by("next_sync_at")[:MAX_READS]:
        try:
            read(client, link)
        except RemoteGone:
            gone.append(link)
        keep_alive()
    if gone:
        remove_gone(gone)


def read(client, link):
    """Make the responses to one post match the network's."""
    reactions = client.reactions(link.remote_id)
    replies = _own_replies(link, reactions.replies)
    incoming = {}
    for kind, people in ((SocialResponse.LIKE, reactions.likes), (SocialResponse.REPOST, reactions.reposts)):
        for person in people:
            incoming[f"{kind}:{link.pk}:{person.author.remote_id}"[:512]] = (kind, person)
    for reply in replies:
        incoming[reply.remote_id[:512]] = (SocialResponse.REPLY, reply)
    existing = {
        response.remote_id: response
        for response in SocialResponse.objects.filter(network=link.network).filter(
            Q(social_post=link) | Q(remote_id__in=list(incoming))
        )
    }
    # Before the transaction, because it asks Akismet.
    verdicts = {
        reply.remote_id[:512]: _judge(link, reply)
        for reply in replies
        if _needs_verdict(existing.get(reply.remote_id[:512]), reply)
    }
    incomplete = [
        kind
        for kind, complete in (
            (SocialResponse.LIKE, reactions.all_likes),
            (SocialResponse.REPOST, reactions.all_reposts),
        )
        if not complete
    ]
    with transaction.atomic():
        for remote_id, (kind, remote) in incoming.items():
            _store(link, existing, remote_id, kind, remote, verdicts.get(remote_id))
        for remote_id, response in existing.items():
            if remote_id not in incoming and response.kind not in incomplete:
                _forget(response)
        link.counts = reactions.counts
        link.synced_at = timezone.now()
        link.next_sync_at = next_read(link)
        link.save(update_fields=["counts", "synced_at", "next_sync_at"])


def _own_replies(link, replies):
    """Public replies that belong to this post, each with its nearest public
    ancestor as parent. Branches under the owner's own collected posts belong
    to those."""
    collected = set(
        SocialPost.objects.filter(network=link.network, remote_id__in=[r.post_id for r in replies]).values_list(
            "remote_id", flat=True
        )
    )
    dropped, parents, kept = set(), {}, []
    for reply in replies:
        if reply.post_id in collected or reply.parent_id in dropped:
            dropped.add(reply.remote_id)
            continue
        parent_id = parents.get(reply.parent_id, "")
        if reply.hidden:
            parents[reply.remote_id] = parent_id
        else:
            parents[reply.remote_id] = reply.remote_id
            kept.append(replace(reply, parent_id=parent_id))
    return kept


def akismet_payload(post, *, author, url, content, date):
    """What Akismet gets about a reply. There is no IP address or email."""
    permalink = build_canonical_url(post)
    return {
        "blog": permalink.removesuffix(post.get_absolute_url()) + "/",
        "user_ip": "",
        "permalink": permalink,
        "comment_type": "reply",
        "comment_author": author,
        "comment_author_url": url,
        "comment_content": content,
        "comment_date_gmt": date.isoformat() if date else "",
    }


def _needs_verdict(response, reply):
    if response is None:
        return True
    return response.status == Comment.APPROVED and response.content != reply.content


def _judge(link, reply):
    """(status, Akismet's classification). Only a clean bill of health shows a
    reply right away; anything uncertain waits for the owner."""
    if reply.is_owner:
        return Comment.APPROVED, ""
    if not settings.AKISMET_API_KEY:
        return Comment.PENDING, ""
    try:
        result = check_comment(
            akismet_payload(
                link.post,
                author=reply.author.name,
                url=reply.author.url,
                content=reply.content,
                date=reply.published_on,
            )
        )
    except AkismetError:
        return Comment.PENDING, ""
    if result.is_spam:
        return Comment.SPAM, result.classification
    sure = result.classification == "ham" and SiteConfiguration.get_solo().show_social_replies
    return (Comment.APPROVED if sure else Comment.PENDING), result.classification


def _store(link, existing, remote_id, kind, remote, verdict):
    response = existing.get(remote_id)
    if response and response.status == Comment.DELETED:
        return
    author = _store_author(link.network, remote.author)
    values = {"post": link.post, "social_post": link, "author": author, "published_on": remote.published_on}
    if kind == SocialResponse.REPLY:
        values.update(
            is_owner=remote.is_owner,
            content=remote.content,
            url=remote.url,
            parent=existing.get(remote.parent_id[:512]) if remote.parent_id else None,
        )
        if verdict:
            values["status"], values["akismet_classification"] = verdict
    elif response is None:
        values["status"] = Comment.APPROVED
    if response is None:
        existing[remote_id] = SocialResponse.objects.create(
            network=link.network, remote_id=remote_id, kind=kind, **values
        )
        return
    changed = [name for name, value in values.items() if getattr(response, name) != value]
    if changed:
        for name in changed:
            setattr(response, name, values[name])
        response.save(update_fields=changed)


def _store_author(network, remote):
    values = {
        "name": remote.name[:255],
        "handle": remote.handle[:255],
        "url": remote.url,
        "avatar_url": remote.avatar_url,
    }
    author, created = SocialAuthor.objects.get_or_create(
        network=network, remote_id=remote.remote_id[:512], defaults=values
    )
    changed = [] if created else [name for name, value in values.items() if getattr(author, name) != value]
    if changed:
        for name in changed:
            setattr(author, name, values[name])
        author.save(update_fields=changed)
    return author


def _forget(response):
    """It's gone on the network, so it goes here. A removed one leaves an empty
    row, in case it comes back."""
    if response.status in (Comment.APPROVED, Comment.PENDING):
        response.delete()
    elif response.author_id or response.content:
        response.author, response.content, response.url = None, "", ""
        response.save(update_fields=["author", "content", "url"])


# Authors --------------------------------------------------------------------


def tidy_authors(keep_alive=lambda: None):
    """Drop people without any reactions left and copy new avatars."""
    for author in SocialAuthor.objects.filter(responses=None):
        if author.avatar:
            author.avatar.delete(save=False)
        author.delete()

    yesterday = timezone.now() - timedelta(days=1)
    wanted = SocialAuthor.objects.exclude(avatar_url="").exclude(avatar_url=F("avatar_source"))
    for author in wanted.filter(Q(avatar_tried_at=None) | Q(avatar_tried_at__lt=yesterday))[:MAX_AVATARS]:
        content = images.download(author.avatar_url, MAX_AVATAR_BYTES)
        author.avatar_tried_at = timezone.now()
        if content:
            if author.avatar:
                author.avatar.delete(save=False)
            author.avatar.save(content.name, content, save=False)
            author.avatar_source = author.avatar_url
        author.save(update_fields=["avatar", "avatar_source", "avatar_tried_at"])
        keep_alive()
