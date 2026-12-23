"""Comments, webmentions, and replies from Mastodon and Bluesky as one list.

Each kind keeps its own model and rules. This module gives them one shape and
one set of actions, for the inbox and for Today.
"""

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from blog import services
from blog.comments import AkismetError, submit_ham, submit_spam
from blog.models import Comment, InvalidTransition, Post
from collectors.models import SocialResponse
from collectors.social import moderation as social_moderation
from core.models import HCard
from micropub.models import Webmention

PENDING, APPROVED, REJECTED, SPAM = "pending", "approved", "rejected", "spam"
STATUSES = (PENDING, APPROVED, REJECTED, SPAM)
ACTIONS = ("approve", "reject", "spam", "delete")
# Newest of each kind to look through. Far more than anyone reads in one list.
LIMIT = 200

_MENTION_STATUS = {
    PENDING: Webmention.PENDING,
    APPROVED: Webmention.ACCEPTED,
    REJECTED: Webmention.REJECTED,
}
_MENTION_LABELS = {
    Webmention.MENTION: "linked to",
    Webmention.REPLY: "replied to",
    Webmention.LIKE: "liked",
    Webmention.REPOST: "shared",
    Webmention.BOOKMARK: "bookmarked",
}


@dataclass
class Message:
    kind: str  # "comment", "webmention" or "social"
    pk: int
    status: str  # one of STATUSES
    who: str
    label: str  # like "comment" or "Mastodon reply"
    text: str
    when: datetime
    post: Post | None
    url: str = ""  # the person's own page
    source: str = ""  # the message where it was written
    source_label: str = ""
    photo: str = ""
    email: str = ""
    note: str = ""  # something that helps decide
    reply_hint: str = ""  # what happens to a reply; empty if one can't be sent from here

    @property
    def key(self):
        return f"{self.kind}-{self.pk}"

    @property
    def initial(self):
        return next((letter for letter in self.who if letter.isalnum()), "?").upper()

    @property
    def can_spam(self):
        return self.kind != "webmention"


def waiting_count():
    return (
        Comment.objects.filter(status=Comment.PENDING).count()
        + Webmention.objects.awaiting_moderation().count()
        + SocialResponse.objects.awaiting_moderation().count()
    )


def counts():
    """How many messages have each status."""
    totals = dict.fromkeys(STATUSES, 0)
    for queryset in (Comment.objects.all(), SocialResponse.objects.replies()):
        for status, number in queryset.order_by().values_list("status").annotate(Count("pk")):
            if status in totals:
                totals[status] += number
    mentions = dict(
        Webmention.objects.filter(is_incoming=True).order_by().values_list("status").annotate(Count("pk"))
    )
    for status, mention_status in _MENTION_STATUS.items():
        totals[status] += mentions.get(mention_status, 0)
    return totals


def messages_for(status, query="", *, limit=LIMIT):
    """Messages with ``status``, newest first."""
    comments = Comment.objects.filter(status=status).select_related("post").order_by("-created_at")
    responses = SocialResponse.objects.replies().filter(status=status).select_related("post", "author")
    mentions = Webmention.objects.filter(is_incoming=True, status=_MENTION_STATUS.get(status, "")).select_related(
        "target_post"
    )
    if query:
        about = Q(post__title__icontains=query)
        comments = comments.filter(
            Q(author_name__icontains=query) | Q(author_email__icontains=query) | Q(content__icontains=query) | about
        )
        responses = responses.filter(
            Q(author__name__icontains=query) | Q(author__handle__icontains=query) | Q(content__icontains=query) | about
        )
        mentions = mentions.filter(Q(source__icontains=query) | Q(target_post__title__icontains=query))

    comments = list(comments[:limit])
    responses = list(responses.order_by("-created_at")[:limit])
    known_emails = set(
        Comment.objects.filter(
            status=Comment.APPROVED, author_email__in={c.author_email for c in comments if c.author_email}
        ).values_list("author_email", flat=True)
    )
    known_authors = set(
        SocialResponse.objects.visible().replies()
        .filter(author__in={r.author_id for r in responses if r.author_id})
        .values_list("author_id", flat=True)
    )
    found = [_from_comment(comment, comment.author_email in known_emails) for comment in comments]
    found += [_from_response(response, response.author_id in known_authors) for response in responses]
    found += [_from_mention(mention) for mention in mentions.order_by("-created_at")[:limit]]
    return sorted(found, key=lambda message: message.when, reverse=True)


def recent_reactions(limit=8):
    """Likes and reposts from Mastodon and Bluesky, added up by post, newest first."""
    rows = (
        SocialResponse.objects.visible()
        .exclude(kind=SocialResponse.REPLY)
        .select_related("post")
        .order_by("-created_at")[:LIMIT]
    )
    by_post = {}
    for row in rows:
        entry = by_post.setdefault(
            row.post_id, {"post": row.post, "likes": 0, "reposts": 0, "networks": set(), "when": row.created_at}
        )
        entry["likes" if row.kind == SocialResponse.LIKE else "reposts"] += 1
        entry["networks"].add(row.get_network_display())
    return [{**entry, "networks": " and ".join(sorted(entry["networks"]))} for entry in list(by_post.values())[:limit]]


def _from_comment(comment, known):
    notes = []
    if comment.akismet_classification == "ham":
        notes.append("The spam check says it looks fine.")
    elif comment.akismet_classification in ("spam", "discard"):
        notes.append("The spam check says it's spam.")
    if comment.status == Comment.PENDING:
        notes.append("You've approved this person before." if known else "First comment from this person.")
    return Message(
        kind="comment",
        pk=comment.pk,
        status=comment.status,
        who=comment.author_name or "Anonymous",
        label="comment",
        text=comment.content,
        when=comment.created_at,
        post=comment.post,
        url=comment.author_url,
        email=comment.author_email or "",
        note=" ".join(notes),
        reply_hint="Your reply shows under the post, as a comment from you.",
    )


def _from_response(response, known):
    author = response.author
    network = response.get_network_display()
    note = ""
    if response.status == Comment.PENDING:
        note = "You've approved this person before." if known else "First reply from this person."
    return Message(
        kind="social",
        pk=response.pk,
        status=response.status,
        who=author.name if author else "Someone",
        label=f"{network} reply",
        text=response.content,
        when=response.when,
        post=response.post,
        url=author.url if author else "",
        source=response.url,
        source_label=f"Answer on {network}",
        photo=author.avatar.url if author and author.avatar else "",
        note=note,
    )


def _from_mention(mention):
    status = next(ours for ours, theirs in _MENTION_STATUS.items() if theirs == mention.status)
    return Message(
        kind="webmention",
        pk=mention.pk,
        status=status,
        who=urlsplit(mention.source).hostname or mention.source,
        label="webmention",
        text=f"Their page {_MENTION_LABELS[mention.mention_type]} your post.",
        when=mention.created_at,
        post=mention.target_post,
        url=mention.source,
        source=mention.source,
        source_label="Read it on their site",
        note=mention.error,
        reply_hint="Your reply is posted on your site, and theirs is told about it.",
    )


def find(kind, pk):
    """The row behind a message, or None. Deleted ones can still be restored."""
    if kind == "comment":
        return Comment.objects.select_related("post").filter(pk=pk).first()
    if kind == "social":
        return SocialResponse.objects.select_related("post", "author").filter(pk=pk).first()
    if kind == "webmention":
        return Webmention.objects.select_related("target_post").filter(pk=pk, is_incoming=True).first()
    return None


def moderate(row, action, *, site_root):
    """Apply one of ACTIONS. Returns whether Akismet could be told.

    Raises InvalidTransition if the row can't take it.
    """
    if isinstance(row, SocialResponse):
        return social_moderation.moderate(row, action)[1] != "failed"
    if isinstance(row, Webmention):
        if action == "approve":
            _reopen(row)
            row.accept()
        elif action == "reject":
            _reopen(row)
            row.reject()
        else:
            raise InvalidTransition(row.status, action)
        return True
    if not row.transition_to(social_moderation.ACTIONS[action]):
        return True
    return _tell_akismet(row, action, site_root)


def restore(row, status, *, site_root):
    """Undo: put a row back to ``status``, which the usual rules may not allow."""
    if status not in STATUSES:
        raise InvalidTransition(row.status, status)
    if isinstance(row, Webmention):
        row._set_status(_MENTION_STATUS[status], "")
        return
    was_spam = row.status == Comment.SPAM
    row.status = status
    row.save(update_fields=["status"])
    if was_spam and isinstance(row, Comment):
        _tell_akismet(row, "approve", site_root)


def status_of(row):
    if isinstance(row, Webmention):
        return next(ours for ours, theirs in _MENTION_STATUS.items() if theirs == row.status)
    return row.status


def _reopen(mention):
    # accept() and reject() only take a pending mention, but someone can change their mind.
    if mention.status != Webmention.PENDING:
        mention._set_status(Webmention.PENDING, "")


def _tell_akismet(comment, action, site_root):
    submit = {"approve": submit_ham, "spam": submit_spam}.get(action)
    if not submit or not settings.AKISMET_API_KEY:
        return True
    root = site_root.rstrip("/")
    try:
        submit(
            {
                "blog": f"{root}/",
                "user_ip": comment.ip_address or "",
                "user_agent": comment.user_agent or "",
                "referrer": comment.referrer or "",
                "permalink": f"{root}{comment.post.get_absolute_url()}",
                "comment_type": "comment",
                "comment_author": comment.author_name,
                "comment_author_email": comment.author_email or "",
                "comment_author_url": comment.author_url or "",
                "comment_content": comment.content,
                "comment_date_gmt": comment.created_at.isoformat(),
            }
        )
    except AkismetError:
        return False
    return True


def reply(row, text, *, actor):
    """Answer a comment under the same post, or a webmention with a reply post."""
    if isinstance(row, Comment):
        hcard = HCard.objects.filter(user=actor.user).order_by("pk").first()
        return Comment.objects.create(
            post=row.post,
            author_name=(hcard and hcard.name) or actor.user.get_full_name() or actor.user.get_username(),
            author_url=actor.base_url,
            content=text,
            excerpt=text[:240],
            status=Comment.APPROVED,
        )
    if isinstance(row, Webmention):
        if len(row.source) > Post._meta.get_field("in_reply_to").max_length:
            raise ValueError("their page's address is too long.")
        return services.create_post(
            actor,
            kind=Post.REPLY,
            content=text,
            in_reply_to=row.source,
            status=services.PUBLISHED,
            published_on=timezone.now(),
        )
    raise ValueError("answer it on the network it came from.")
