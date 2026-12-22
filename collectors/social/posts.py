"""Turn the owner's posts on other networks into posts here.

The rules, in one place:

- Every imported post keeps a SocialPost row for good, so a post deleted here,
  even permanently, is never imported again.
- A thread by the owner becomes one post: replies to their own post within a
  day join it. A later one becomes its own post, so that it isn't missed.
- The same post on both networks is one post here (see crossposts.py). The copy
  only adds its link and its reactions.
- Editing the title, text, tags or kind of a collected post here makes it the
  owner's: later edits and deletions on the network no longer change it.
- A post deleted on the network within DELETE_WINDOW is (soft) deleted here
  too. An older one stays: old posts mostly disappear because of automatic
  deletion, and the copy here is the archive.
"""
import hashlib
import json
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.urls import Resolver404, resolve
from django.utils import timezone

from blog import services
from blog.models import Post
from core.canonical import build_canonical_url
from core.models import SiteConfiguration
from mastodon_integration.models import MastodonPost

from .crossposts import find_original
from .models import SocialPost, SocialResponse
from .remote import SocialError

THREAD_GAP = timedelta(hours=24)
DELETE_WINDOW = timedelta(days=14)
MAX_REMOVALS = 5  # more than this at once looks like a fault, not a decision

# Outcomes of looking at a post, besides the reasons in remote.py.
IMPORTED = "imported as a post"
JOINED = "joined to the thread it continues"
MERGED = "same as a post from the other network"
LINKED = "copy of a post on this blog, linked for its reactions"
ALREADY = "already collected"
COPY_GONE = "copy of a blog post that isn't here"
UNDER_COPY = "reply under a copy of a blog post, shown there as a reply"
NO_THREAD = "continues a thread that isn't here"
DELETED_HERE = "continues a post deleted here"


def actor_for(network):
    """The site's author. No base URL is needed: collected posts send nothing."""
    return services.Actor(user=SiteConfiguration.get_solo().site_author, source=network)


# What a post is made of -----------------------------------------------------


def compose(parts) -> dict:
    """The post that these parts (SocialPosts, oldest first) make up.

    Any picture makes it a photo post: that's the only kind whose pictures
    themes show.
    """
    first = parts[0]
    kind = Post.PHOTO if any(part.images for part in parts) else Post.NOTE
    day = timezone.localtime(first.published_on)
    return {
        "kind": kind,
        "title": first.title or f"{Post(kind=kind).get_kind_display()} from {day:%B} {day.day}, {day.year}",
        "content": "\n\n".join(part.content for part in parts if part.content),
        "tags": sorted({tag for part in parts for tag in part.tags}),
    }


def fingerprint(values) -> str:
    """Of a composed post. Ignores what saving a form does to line endings."""
    content = values["content"].replace("\r\n", "\n").strip()
    data = [values["kind"], values["title"], content, sorted(values["tags"])]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def origin_of(post):
    return post.social_posts.filter(role=SocialPost.ORIGIN).first()


def is_edited(post) -> bool:
    """Whether someone changed the post here since a collector last wrote it."""
    origin = origin_of(post)
    current = {
        "kind": post.kind,
        "title": post.title,
        "content": post.content,
        "tags": list(post.tags.values_list("tag", flat=True)),
    }
    return origin is None or origin.fingerprint != fingerprint(current)


def live_parts(post):
    return list(post.social_posts.filter(role__in=SocialPost.PARTS, gone_at=None))


def rewrite(post):
    """Write the post again from its parts. The caller checks is_edited first."""
    values = compose(live_parts(post))
    services.update_post(
        actor_for(post.source),
        post,
        replace={"name": [values["title"]], "content": [values["content"]], "category": values["tags"]},
    )
    if post.kind != values["kind"]:
        post.kind = values["kind"]
        post.save(update_fields=["kind"])
    SocialPost.objects.filter(post=post, role=SocialPost.ORIGIN).update(fingerprint=fingerprint(values))


# Importing ------------------------------------------------------------------


def adopt_toots():
    """SocialPosts for the toots of blog posts made back when Webstead posted
    to Mastodon. Copied here because those rows go when their post does.
    Unsaved, so that a dry run can use them."""
    known = set(
        SocialPost.objects.filter(network=SocialPost.MASTODON, role=SocialPost.SYNDICATED).values_list(
            "remote_id", flat=True
        )
    )
    links = []
    for toot in MastodonPost.objects.select_related("post"):
        remote_id = f"{urlsplit(toot.mastodon_url).netloc.lower()}/{toot.mastodon_id}"
        if remote_id not in known:
            links.append(
                SocialPost(
                    network=SocialPost.MASTODON,
                    remote_id=remote_id,
                    url=toot.mastodon_url,
                    role=SocialPost.SYNDICATED,
                    post=toot.post,
                    published_on=toot.published_at,
                )
            )
    return links


def blog_post_slug(url) -> str | None:
    """The slug if the URL is a post on this blog, whether or not it exists."""
    site = urlsplit(build_canonical_url(Post(slug="x")))
    parts = urlsplit(url)
    if not site.hostname or (parts.hostname or "").removeprefix("www.") != site.hostname.removeprefix("www."):
        return None
    for path in (parts.path, f"{parts.path}/"):
        try:
            match = resolve(path)
        except Resolver404:
            continue
        if match.url_name == "post":
            return match.kwargs["slug"]
    return None


class Importer:
    """Imports posts, oldest first, counting what became of each.

    A dry run makes the same decisions without writing: the rows it would have
    written are kept in ``planned``, which the lookups also search.
    """

    def __init__(self, *, dry_run=False):
        self.dry_run = dry_run
        self.counts = Counter()
        self.planned = {}
        toots = adopt_toots()
        if dry_run:
            for link in toots:
                self.plan(link)
        else:
            SocialPost.objects.bulk_create(toots, ignore_conflicts=True)

    def plan(self, link):
        self.planned[link.network, link.remote_id] = link

    def find(self, network, remote_id):
        return (
            self.planned.get((network, remote_id))
            or SocialPost.objects.select_related("post").filter(network=network, remote_id=remote_id).first()
        )

    def deleted_here(self, link):
        """The post is gone, softly or for good."""
        if (link.network, link.remote_id) in self.planned:
            return False
        return link.post is None or link.post.deleted

    def decide(self, remote):
        """(outcome, role, the SocialPost it belongs with). No role: skip it."""
        if remote.skip:
            return remote.skip, None, None
        if self.find(remote.network, remote.remote_id):
            return ALREADY, None, None
        if remote.points_to and (slug := blog_post_slug(remote.points_to)) is not None:
            post = Post.objects.filter(slug=slug).first()
            return (LINKED, SocialPost.SYNDICATED, SocialPost(post=post)) if post else (COPY_GONE, None, None)

        parent = self.find(remote.network, remote.parent_id) if remote.parent_id else None
        if remote.parent_id and parent is None:
            return NO_THREAD, None, None
        if parent and parent.role == SocialPost.SYNDICATED:
            return UNDER_COPY, None, None
        if parent and self.deleted_here(parent):
            return DELETED_HERE, SocialPost.THREAD, parent
        if original := find_original(remote, self.planned.values()):
            return MERGED, SocialPost.CROSSPOST, original
        if (
            parent
            and parent.role in SocialPost.PARTS
            and remote.published_on - parent.published_on <= THREAD_GAP
            and (parent.post is None or not is_edited(parent.post))
        ):
            return JOINED, SocialPost.THREAD, parent
        return IMPORTED, SocialPost.ORIGIN, None

    def add(self, remote):
        """Import one post if it should be. Returns its new SocialPost, if any."""
        outcome, role, other = self.decide(remote)
        link = None
        if role:
            link = SocialPost(
                network=remote.network,
                remote_id=remote.remote_id,
                url=remote.url,
                role=role,
                post=other.post if other else None,
                copy_of=other if role == SocialPost.CROSSPOST else None,
                published_on=remote.published_on,
                title=remote.title,
                content=remote.content,
                text=remote.text,
                tags=remote.tags,
                counts=remote.counts,
                next_sync_at=timezone.now(),
            )
            if role in SocialPost.PARTS:
                link.images = [_image_entry(image) for image in remote.images]
                link.images_pending = bool(link.images) and outcome != DELETED_HERE
            if self.dry_run:
                self.plan(link)
            else:
                try:
                    self.save(link, outcome, remote.uri)
                except IntegrityError:
                    outcome, link = ALREADY, None
        self.counts[outcome] += 1
        return link

    def save(self, link, outcome, uri):
        with transaction.atomic():
            if outcome == IMPORTED:
                values = compose([link])
                link.fingerprint = fingerprint(values)
                link.post = services.create_post(
                    actor_for(link.network),
                    kind=values["kind"],
                    name=values["title"],
                    content=values["content"],
                    tags=values["tags"],
                    status=services.PUBLISHED,
                    published_on=link.published_on,
                    # like the slugs of untitled posts, but from its own date
                    slug=f"{values['kind']}-{int(link.published_on.timestamp())}",
                    source=link.network,
                    source_id=link.remote_id,
                    source_url=link.url,
                )
            link.save()
            # It may have been read as a reply by the owner before.
            SocialResponse.objects.filter(network=link.network, remote_id=uri).delete()
            if outcome == JOINED:
                rewrite(link.post)


def _image_entry(image) -> dict:
    return {"key": image.key, "url": image.url, "alt": image.alt, "file": None, "tries": 0}


# Edits and deletions on the network -----------------------------------------


def refresh(link, remote) -> bool:
    """Bring an imported post up to date with an edit. True if it changed."""
    if link.role not in SocialPost.PARTS or link.post is None or link.post.deleted or remote.skip:
        return False
    old_images = {entry["key"]: entry for entry in link.images}
    unchanged = (
        link.title == remote.title
        and link.content == remote.content
        and link.tags == remote.tags
        and [(key, entry["alt"]) for key, entry in old_images.items()]
        == [(image.key, image.alt) for image in remote.images]
    )
    if unchanged or is_edited(link.post):
        return False

    from .images import remove_images, update_alt

    images = [{**old_images.get(image.key, _image_entry(image)), "alt": image.alt} for image in remote.images]
    with transaction.atomic():
        remove_images(link.post, [entry for key, entry in old_images.items() if key not in {i["key"] for i in images}])
        for image in remote.images:
            if (old := old_images.get(image.key)) and old["file"] and old["alt"] != image.alt:
                update_alt(old, image.alt)
        link.title, link.content, link.text, link.tags = remote.title, remote.content, remote.text, remote.tags
        link.images = images
        link.images_pending = any(entry["file"] is None for entry in images)
        link.save(update_fields=["title", "content", "text", "tags", "images", "images_pending"])
        rewrite(link.post)
    return True


def remove_gone(links):
    """Handle posts that the network says were deleted."""
    now = timezone.now()
    recent = [link for link in links if now - link.published_on <= DELETE_WINDOW]
    for link in links:
        if link not in recent:
            _mark_gone(link)
    if len(recent) > MAX_REMOVALS:
        raise SocialError(
            f"{len(recent)} recent posts are missing at once, so nothing was deleted here. "
            "If you deleted them on purpose, delete them here too."
        )
    for link in recent:
        with transaction.atomic():
            _mark_gone(link)
            post = link.post
            if post is None or post.deleted or link.role == SocialPost.SYNDICATED or is_edited(post):
                continue
            if not post.social_posts.exclude(role=SocialPost.SYNDICATED).filter(gone_at=None).exists():
                services.delete_post(actor_for(link.network), post)
            elif link.role in SocialPost.PARTS and live_parts(post):
                rewrite(post)


def _mark_gone(link):
    link.gone_at = timezone.now()
    link.next_sync_at = None
    link.save(update_fields=["gone_at", "next_sync_at"])
