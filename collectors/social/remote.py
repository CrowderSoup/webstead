"""What the network clients hand over, in one shape for every network."""
from dataclasses import dataclass, field
from datetime import datetime


class SocialError(Exception):
    """A request failed. The message is shown in the admin, so it says what
    went wrong without URLs, tokens or response bodies."""


class RemoteGone(SocialError):
    """The network says the post no longer exists."""


# Why a post isn't imported. Clients decide the first three.
BOOST = "boost or repost"
REPLY = "reply to someone else"
NOT_PUBLIC = "not public"


@dataclass(frozen=True)
class RemoteImage:
    key: str  # stays the same while the image does
    url: str
    alt: str = ""


@dataclass(frozen=True)
class RemotePost:
    network: str
    remote_id: str
    url: str
    published_on: datetime
    skip: str = ""  # a reason from above
    uri: str = ""  # the id the same post has among replies
    parent_id: str = ""  # the post of the owner's that this one continues
    title: str = ""
    content: str = ""  # Markdown
    text: str = ""  # plain, for comparing
    tags: list = field(default_factory=list)
    images: list = field(default_factory=list)
    points_to: str = ""  # the link it ends with, or its link card's
    counts: str = ""  # likes, reposts and replies, to see when they change


@dataclass(frozen=True)
class RemoteAuthor:
    remote_id: str
    name: str
    handle: str
    url: str
    avatar_url: str = ""


@dataclass(frozen=True)
class RemoteReaction:
    """A like or repost."""

    author: RemoteAuthor
    published_on: datetime | None = None


@dataclass(frozen=True)
class RemoteReply:
    remote_id: str
    post_id: str  # the id it would have as one of the owner's own posts
    parent_id: str  # "" for a direct reply
    author: RemoteAuthor
    is_owner: bool
    published_on: datetime
    url: str = ""
    content: str = ""  # plain text
    hidden: bool = False  # not public; only here to hold a thread together


@dataclass(frozen=True)
class Reactions:
    """Everything there is on one post right now. ``all_likes`` is false if
    there were too many to read, when nobody can be said to be missing."""

    counts: str
    likes: list
    reposts: list
    replies: list  # parents come before their replies
    all_likes: bool = True
    all_reposts: bool = True
