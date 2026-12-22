"""Recognize a post that the owner made in two places.

Two copies in the feed are a small nuisance; merging two different posts loses
one of them. So posts are merged only if all of this holds, and any doubt keeps
them apart:

- They were published within WINDOW of each other.
- Their words are the same, ignoring case, punctuation, links and mentions
  (which are written differently on each network), or are nearly the same and
  long enough for that to mean something.
- They hold the same numbers, and the same links if both have any.
- Both have pictures, or neither does.
- Exactly one post fits, and it has no copy from this network yet.
"""
import html
import re
from datetime import timedelta
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from django.utils.html import strip_tags

from blog.models import Post

from .models import SocialPost

WINDOW = timedelta(hours=1)
MIN_LENGTH = 40  # below this only identical words count
MIN_RATIO = 0.92

_URL = re.compile(r"https?://\S+")
_MENTION = re.compile(r"@[\w.-]+(?:@[\w.-]+)?")


def _words(text):
    text = _MENTION.sub(" ", _URL.sub(" ", text))
    return " ".join(re.findall(r"\w+", text.casefold()))


def _links(text):
    urls = (urlsplit(url.rstrip(".,;:!?)")) for url in _URL.findall(text))
    return {(url.netloc.lower().removeprefix("www."), url.path.rstrip("/")) for url in urls}


def same_post(a, b) -> bool:
    """Whether two posts from different networks say the same thing. Takes
    anything with ``text``, ``images`` and ``published_on``."""
    if abs(a.published_on - b.published_on) > WINDOW or bool(a.images) != bool(b.images):
        return False
    links = _links(a.text), _links(b.text)
    if all(links) and links[0] != links[1]:
        return False
    return _same_words(a.text, b.text)


def _same_words(a, b) -> bool:
    first, second = _words(a), _words(b)
    if not first or not second:
        return False
    return first == second or (
        min(len(first), len(second)) >= MIN_LENGTH
        and re.findall(r"\d+", first) == re.findall(r"\d+", second)
        and SequenceMatcher(None, first, second, autojunk=False).ratio() >= MIN_RATIO
    )


def find_original(remote, planned=()):
    """The imported post from another network that ``remote`` is a copy of."""
    candidates = (
        SocialPost.objects.filter(
            role__in=SocialPost.PARTS,
            published_on__range=(remote.published_on - WINDOW, remote.published_on + WINDOW),
        )
        .exclude(network=remote.network)
        .exclude(copies__network=remote.network)
        .select_related("post")
    )
    taken = {id(link.copy_of) for link in planned if link.copy_of and link.network == remote.network}
    matches = [link for link in candidates if same_post(link, remote)] + [
        link
        for link in planned
        if link.role in SocialPost.PARTS
        and link.network != remote.network
        and id(link) not in taken
        and same_post(link, remote)
    ]
    return matches[0] if len(matches) == 1 else None


def find_written_here(remote):
    """The post written on this site that ``remote`` is a copy of, if it has the
    same words as its title or text. For copies without a link back: Bridgy, for
    one, links a copied bookmark to the bookmarked page."""
    matches = [
        post
        for post in Post.objects.filter(
            source=Post.MANUAL, published_on__range=(remote.published_on - WINDOW, remote.published_on + WINDOW)
        )
        if _same_words(post.title, remote.text) or _same_words(html.unescape(strip_tags(post.html())), remote.text)
    ]
    return matches[0] if len(matches) == 1 else None
