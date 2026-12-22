"""Every response to a post in one shape, wherever it came from.

For templates: ``post_responses`` on a post page holds webmentions, comments and
responses from Mastodon and Bluesky together; ``social_responses`` only the
latter. Both are looked up when a template first uses them.

    {% for like in post_responses.likes %} ... {% endfor %}
    {% for reply in post_responses.replies %} ... reply.replies ... {% endfor %}
"""
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

MAX_DEPTH = 5  # replies below this are shown at this level

WEBMENTION = "webmention"
COMMENT = "comment"


@dataclass
class Response:
    """One like, repost or reply. All text is plain and needs escaping."""

    source: str  # "webmention", "comment", "mastodon" or "bluesky"
    author_name: str
    date: datetime
    author_handle: str = ""
    author_url: str = ""
    author_photo: str = ""  # empty if there is none
    url: str = ""  # the response itself, empty for likes and for comments made here
    content: str = ""
    is_owner: bool = False  # written by this site's owner
    replies: list["Response"] = field(default_factory=list)


@dataclass
class Copy:
    """The same post on another network."""

    network: str
    label: str
    url: str


@dataclass
class Responses:
    likes: list[Response] = field(default_factory=list)
    reposts: list[Response] = field(default_factory=list)
    replies: list[Response] = field(default_factory=list)  # a tree, oldest first
    reply_count: int = 0  # of the whole tree
    copies: list[Copy] = field(default_factory=list)

    @property
    def total(self):
        return len(self.likes) + len(self.reposts) + self.reply_count


def social_responses_for(post) -> Responses:
    """Approved responses from other networks. Two queries."""
    result = Responses(copies=_copies(post.social_posts.all()))
    _add_social(result, post)
    return _sorted(result)


def responses_for(post, webmentions=None) -> Responses:
    """Approved responses from everywhere. ``webmentions`` is what
    ``_webmentions_for_post`` returned, if that was called already."""
    from .models import Comment
    from .views import _webmentions_for_post

    links = list(post.social_posts.all())
    networks = {link.network for link in links}
    result = Responses(copies=_copies(links))
    _add_social(result, post)

    replies, likes, reposts = webmentions or _webmentions_for_post(post)
    for mentions, target in ((likes, result.likes), (reposts, result.reposts)):
        for mention in mentions:
            if not _is_relayed(mention.source, networks):
                target.append(
                    Response(
                        source=WEBMENTION,
                        author_name=urlsplit(mention.source).hostname or mention.source,
                        author_url=mention.source,
                        url=mention.source,
                        date=mention.created_at,
                    )
                )
    for reply in replies:
        if not _is_relayed(reply["source"], networks):
            result.replies.append(
                Response(
                    source=WEBMENTION,
                    author_name=reply["author_name"],
                    author_url=reply["author_url"],
                    author_photo=reply["author_photo"],
                    url=reply["source"],
                    content=reply["excerpt"],
                    date=reply["created_at"],
                )
            )
            result.reply_count += 1
    for comment in Comment.objects.filter(post=post, status=Comment.APPROVED):
        result.replies.append(
            Response(
                source=COMMENT,
                author_name=comment.author_name or "Anonymous",
                author_url=comment.author_url or "",
                content=comment.content,
                date=comment.created_at,
            )
        )
        result.reply_count += 1
    return _sorted(result)


def _copies(links):
    copies = {}
    for link in links:
        if link.url and link.gone_at is None and link.role != link.THREAD:
            copies.setdefault(link.network, Copy(link.network, link.get_network_display(), link.url))
    return list(copies.values())


def _is_relayed(source, networks):
    """Bridgy sends reactions from social networks as webmentions. They are
    skipped for a network whose reactions this site reads itself."""
    parts = urlsplit(source)
    return parts.hostname in ("brid.gy", "www.brid.gy") and any(f"/{name}/" in parts.path for name in networks)


def _add_social(result, post):
    rows = {row.pk: row for row in post.social_responses.visible().select_related("author")}
    shown = {pk: _from_social(row) for pk, row in rows.items() if row.author}
    children = {}
    for pk, response in shown.items():
        row = rows[pk]
        if row.kind == row.LIKE:
            result.likes.append(response)
        elif row.kind == row.REPOST:
            result.reposts.append(response)
        else:
            result.reply_count += 1
            parent = row.parent_id if row.parent_id in shown else None
            children.setdefault(parent, []).append(pk)

    # From the top down. A reply whose parent isn't shown is at the top.
    level, depth = [(pk, None) for pk in children.get(None, [])], 1
    while level:
        below = []
        for pk, parent in level:
            (parent.replies if parent else result.replies).append(shown[pk])
            home = shown[pk] if depth < MAX_DEPTH else parent
            below += [(child, home) for child in children.get(pk, [])]
        level, depth = below, depth + 1


def _from_social(row):
    author = row.author
    return Response(
        source=row.network,
        author_name=author.name,
        author_handle=author.handle,
        author_url=author.url,
        author_photo=author.avatar.url if author.avatar else "",
        url=row.url,
        content=row.content,
        date=row.when,
        is_owner=row.is_owner,
    )


def _sorted(result):
    def by_date(responses):
        responses.sort(key=lambda response: response.date)
        for response in responses:
            by_date(response.replies)

    for responses in (result.likes, result.reposts, result.replies):
        by_date(responses)
    return result
