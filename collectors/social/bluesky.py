"""Read a Bluesky account's own posts through the public API, without a login."""
import json
import time
from datetime import timezone as dt_timezone

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.outbound import UnsafeURLError, safe_get

from . import text
from .remote import (
    BOOST,
    REPLY,
    Reactions,
    RemoteAuthor,
    RemoteGone,
    RemoteImage,
    RemotePost,
    RemoteReaction,
    RemoteReply,
    SocialError,
)

API = "https://public.api.bsky.app/xrpc/"
WEB = "https://bsky.app/profile/"
PAGE_SIZE = 50
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_WAIT = 300  # seconds, for a rate limit to reset

MAX_PEOPLE = 1000  # read per list of likes or reposts
MAX_REPLY = 5000  # characters

# On a person: asks not to be shown to people without an account. On either:
# Bluesky's moderators took it down or found it to be spam.
_HIDING_LABELS = {"!no-unauthenticated", "!hide", "!takedown", "!suspend", "!warn", "spam"}

# Labels people put on their own posts, in words.
_SELF_LABELS = {
    "porn": "adult content",
    "sexual": "sexually suggestive",
    "nudity": "nudity",
    "graphic-media": "graphic media",
}


def _get(method, params, *, wait=False):
    for attempt in range(3):
        try:
            with safe_get(API + method, params=params, timeout=(5, 20), stream=True) as response:
                body = b""
                for chunk in response.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise SocialError("Bluesky sent an oversized response.")
                status, headers = response.status_code, response.headers
        except (requests.RequestException, UnsafeURLError) as exc:
            raise SocialError(f"Bluesky request failed: {type(exc).__name__}") from None
        if status == 429 and wait and attempt < 2:
            reset = headers.get("ratelimit-reset", "")
            delay = int(reset) - time.time() if reset.isdigit() else 60
            time.sleep(min(max(delay, 1), MAX_WAIT))
            continue
        break
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if status == 200:
        return data
    if status == 429:
        raise SocialError("Bluesky's rate limit is reached.")
    if status == 400 and data.get("error") == "NotFound":
        raise RemoteGone("Bluesky says this no longer exists.")
    raise SocialError(f"Bluesky request failed: {status}")


def _date(value):
    """An aware datetime. Clients write createdAt, so it can be anything."""
    try:
        parsed = parse_datetime(str(value or ""))
    except ValueError:
        return None
    if parsed and timezone.is_naive(parsed):
        return parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def facet_runs(record) -> list[text.Run]:
    """The post's text split at its facets, whose offsets count UTF-8 bytes."""
    data = str(record.get("text") or "").encode("utf-8", "replace")
    spans = []
    for facet in record.get("facets") or []:
        index = facet.get("index") or {}
        start, end = index.get("byteStart"), index.get("byteEnd")
        if not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(data)):
            continue
        for feature in facet.get("features") or []:
            kind = str(feature.get("$type")).rpartition("#")[2]
            if kind == "link" and (url := text.safe_url(feature.get("uri"))):
                spans.append((start, end, url, False))
            elif kind == "mention" and feature.get("did"):
                spans.append((start, end, text.safe_url(f"{WEB}{feature['did']}"), True))
            else:
                continue
            break
    runs, position = [], 0
    for start, end, url, is_mention in sorted(spans):
        if start < position:
            continue  # overlaps the one before
        try:
            before, inside = data[position:start].decode(), data[start:end].decode()
        except UnicodeDecodeError:
            continue  # points into the middle of a character
        runs += [text.Run(text.clean(before)), text.Run(text.clean(inside), url, is_mention)]
        position = end
    runs.append(text.Run(text.clean(data[position:].decode("utf-8", "replace"))))
    return text.tidy(runs)


def _is_hidden(*subjects):
    return any(label.get("val") in _HIDING_LABELS for subject in subjects for label in subject.get("labels") or [])


def _counts(post):
    return "/".join(str(post.get(name) or 0) for name in ("likeCount", "repostCount", "replyCount"))


def _hashtags(record):
    for facet in record.get("facets") or []:
        for feature in facet.get("features") or []:
            if str(feature.get("$type")).endswith("#tag"):
                yield feature.get("tag") or ""
    yield from record.get("tags") or []


def web_url(uri) -> str:
    """A post's page. By DID, so that it survives a change of handle."""
    did, _, rest = uri.removeprefix("at://").partition("/")
    return f"{WEB}{did}/post/{rest.rpartition('/')[2]}"


class BlueskyClient:
    network = "bluesky"
    label = "Bluesky"

    def __init__(self, handle, *, wait=False):
        self.handle = handle
        self.wait = wait
        self.did = ""

    @classmethod
    def connected(cls, **options):
        handle = settings.BLUESKY_HANDLE.strip().removeprefix("@").lower()
        return cls(handle, **options) if handle else None

    def get(self, method, **params):
        return _get(method, params, wait=self.wait)

    def connect(self, cursor):
        """Finds the account behind the handle. It is remembered with the
        handle, so changing handles on Bluesky needs no change here."""
        if self.handle.startswith("did:"):
            self.did = self.handle
        elif cursor.get("handle") == self.handle and cursor.get("did"):
            self.did = cursor["did"]
        else:
            self.did = self.get("com.atproto.identity.resolveHandle", handle=self.handle)["did"]
        cursor.update(handle=self.handle, did=self.did)
        return self.did

    def owns(self, links):
        """Links to posts this connection can read."""
        return links.filter(remote_id__startswith=f"at://{self.did}/")

    def pages(self, *, everything=False):
        """Pages of the account's posts, newest first. Reposts are always among
        them. ``everything`` adds replies to others, only wanted for counting."""
        params = {
            "actor": self.did,
            "limit": PAGE_SIZE,
            "filter": "posts_with_replies" if everything else "posts_and_author_threads",
            "includePins": "false",
        }
        while True:
            data = self.get("app.bsky.feed.getAuthorFeed", **params)
            page = [self.post(item) for item in data.get("feed") or []]
            if page:
                yield page
            if not page or not data.get("cursor"):
                return
            params["cursor"] = data["cursor"]

    def existing(self, remote_ids):
        """Which of these posts still exist, 25 per request."""
        found = set()
        for start in range(0, len(remote_ids), 25):
            data = self.get("app.bsky.feed.getPosts", uris=remote_ids[start : start + 25])
            found.update(post["uri"] for post in data["posts"])
        return found

    def post(self, item):
        post, record = item["post"], item["post"].get("record") or {}
        uri = post["uri"]
        seen = _date(post.get("indexedAt")) or timezone.now()
        # Never later than when Bluesky first saw it, or it would be scheduled.
        remote = {
            "network": self.network,
            "remote_id": uri,
            "uri": uri,
            "url": web_url(uri),
            "published_on": min(_date(record.get("createdAt")) or seen, seen),
        }
        if item.get("reason"):
            remote["published_on"] = _date(item["reason"].get("indexedAt")) or seen
            return RemotePost(**remote, skip=BOOST)
        reply = record.get("reply") or {}
        parent = (reply.get("parent") or {}).get("uri", "")
        root = (reply.get("root") or {}).get("uri", "")
        mine = f"at://{self.did}/"
        if parent and not (parent.startswith(mine) and root.startswith(mine)):
            return RemotePost(**remote, skip=REPLY)

        runs = facet_runs(record)
        labels = [label.get("val") for label in (record.get("labels") or {}).get("values") or []]
        warning = ", ".join(_SELF_LABELS[label] for label in labels if label in _SELF_LABELS)
        images, extra, card = self.embeds(post.get("embed") or {}, record.get("embed") or {}, remote["url"])
        words = text.plain(runs)
        if card and card not in {run.url for run in runs}:
            title = ((post["embed"].get("media") or post["embed"]).get("external") or {}).get("title")
            extra.insert(0, text.link(title or card, card))
        blocks = [
            f"**Content warning:** {warning}" if warning else "",
            text.markdown(text.drop_hashtag_line(runs)),
            *extra,
        ]
        return RemotePost(
            **remote,
            parent_id=parent,
            title=text.title_from(words),
            content="\n\n".join(block for block in blocks if block),
            text=words,
            tags=text.tag_slugs(_hashtags(record)),
            images=images,
            points_to=card or text.last_link(runs),
            counts=_counts(post),
        )

    # reactions

    def reactions(self, remote_id):
        thread = self.get("app.bsky.feed.getPostThread", uri=remote_id, depth=100, parentHeight=0)
        root = thread["thread"]
        if "post" not in root:
            raise RemoteGone("Bluesky says this no longer exists.")
        likes, all_likes = self.people("getLikes", "likes", remote_id, root["post"].get("likeCount"))
        reposts, all_reposts = self.people("getRepostedBy", "repostedBy", remote_id, root["post"].get("repostCount"))
        gate = (thread.get("threadgate") or {}).get("record") or {}
        return Reactions(
            _counts(root["post"]),
            likes,
            reposts,
            self.replies(root, set(gate.get("hiddenReplies") or [])),
            all_likes,
            all_reposts,
        )

    def people(self, method, key, uri, count):
        people, params = [], {"uri": uri, "limit": 100}
        while count:
            data = self.get(f"app.bsky.feed.{method}", **params)
            for item in data.get(key) or []:
                actor = item.get("actor") or item
                if not _is_hidden(actor):
                    people.append(RemoteReaction(self.author(actor), _date(item.get("createdAt")) if "actor" in item else None))
            if not data.get("cursor") or not data.get(key):
                break
            if len(people) >= MAX_PEOPLE:
                return people, False
            params["cursor"] = data["cursor"]
        return people, True

    def replies(self, root, hidden_by_owner):
        replies = []
        pending = [(node, "") for node in root.get("replies") or []]
        while pending:
            node, parent_id = pending.pop(0)
            post = node.get("post")
            if not post:
                continue  # deleted or blocked, and Bluesky doesn't say what's below it
            seen = _date(post.get("indexedAt")) or timezone.now()
            replies.append(
                RemoteReply(
                    remote_id=post["uri"],
                    post_id=post["uri"],
                    parent_id=parent_id,
                    author=self.author(post["author"]),
                    is_owner=post["author"]["did"] == self.did,
                    published_on=min(_date(post["record"].get("createdAt")) or seen, seen),
                    url=web_url(post["uri"]),
                    content=self.reply_text(post),
                    hidden=post["uri"] in hidden_by_owner or _is_hidden(post, post["author"]),
                )
            )
            pending += [(child, post["uri"]) for child in node.get("replies") or []]
        return replies

    def reply_text(self, post):
        words = text.plain(facet_runs(post["record"]), MAX_REPLY)
        return "\n\n".join(part for part in (words, "[attachment]" if post.get("embed") else "") if part)

    def author(self, actor):
        return RemoteAuthor(
            remote_id=actor["did"],
            name=text.clean_name(actor.get("displayName")) or text.clean_name(actor["handle"]),
            handle=f"@{text.clean_name(actor['handle'])}",
            url=f"{WEB}{actor['did']}",
            avatar_url=text.safe_url((actor.get("avatar") or "").replace("/img/avatar/", "/img/avatar_thumbnail/")),
        )

    def embeds(self, view, record, url):
        """(images, Markdown blocks, link card URL) for what a post embeds.

        ``view`` is Bluesky's rendering of it, ``record`` what the post holds.
        """
        kind = str(view.get("$type")).removesuffix("#view").rpartition(".")[2]
        if kind == "recordWithMedia":
            images, blocks, card = self.embeds(view.get("media") or {}, record.get("media") or {}, url)
            return images, blocks + _quote((view.get("record") or {}).get("record") or {}), card
        if kind == "record":
            return [], _quote(view.get("record") or {}), ""
        if kind == "images":
            blobs = [((image.get("image") or {}).get("ref") or {}).get("$link") for image in record.get("images") or []]
            return (
                [
                    RemoteImage(blob or image["fullsize"], image["fullsize"], text.clean(image.get("alt")))
                    for image, blob in zip(view.get("images") or [], blobs + [None] * 10)
                ],
                [],
                "",
            )
        if kind == "external":
            return [], [], text.safe_url((view.get("external") or {}).get("uri"))
        if kind == "video":
            thumbnail = view.get("thumbnail")
            images = [RemoteImage(view.get("cid") or thumbnail, thumbnail, text.clean(view.get("alt")))] if thumbnail else []
            return images, [text.link("Watch the video on Bluesky", url)], ""
        return [], [text.link("See the attachment on Bluesky", url)] if kind != "None" else [], ""


def _quote(quoted):
    """A link to a quoted post. Its text stays on Bluesky, where its author can
    still change their mind. Nothing if it's deleted, blocked or detached."""
    author = (quoted.get("author") or {}).get("handle")
    uri = quoted.get("uri") or ""
    if "/app.bsky.feed.post/" in uri and author:
        return [f"Quoting {text.link('@' + author, web_url(uri))}"]
    name = quoted.get("displayName") or (quoted.get("record") or {}).get("name") or quoted.get("name")
    creator = (quoted.get("creator") or {}).get("did")
    collection, _, key = uri.removeprefix("at://").partition("/")[2].partition("/")
    pages = {
        "app.bsky.feed.generator": f"{WEB}{creator}/feed/{key}",
        "app.bsky.graph.list": f"{WEB}{creator}/lists/{key}",
        "app.bsky.graph.starterpack": f"https://bsky.app/starter-pack/{creator}/{key}",
    }
    return [text.link(name, pages[collection])] if name and creator and collection in pages else []
