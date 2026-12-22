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
