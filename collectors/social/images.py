"""Copy pictures from other networks into the media library.

micropub's photo helper isn't used: it reads any amount of any type, and after
its retries it falls back to showing the picture from the remote server.
"""
import logging
import urllib.error

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.text import Truncator

from blog.models import Post
from core.outbound import safe_urlopen
from files.models import Attachment, File

from .models import SocialPost

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_TRIES = 5
MAX_ALT = File._meta.get_field("alt_text").max_length


def image_extension(data) -> str:
    """From the file's own first bytes, since the name and the Content-Type are
    the remote server's word. SVG isn't here because it can hold scripts."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    return ""


def download(url, max_bytes=MAX_IMAGE_BYTES) -> ContentFile | None:
    """The image at a URL, or None if it can't be had."""
    try:
        with safe_urlopen(url, timeout=15) as response:
            data = response.read(max_bytes + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    extension = image_extension(data)
    return ContentFile(data, name=f"image{extension}") if extension and len(data) <= max_bytes else None


def _describe(asset, alt):
    """Alt text is short here. A longer one is kept whole as the caption."""
    asset.alt_text = Truncator(alt).chars(MAX_ALT, truncate="…")
    asset.caption = alt if len(alt) > MAX_ALT else ""


def update_alt(entry, alt):
    """Follow a changed description, unless it was changed here."""
    asset = File.objects.filter(pk=entry["file"]).first()
    before = File()
    _describe(before, entry["alt"])
    if asset and (asset.alt_text, asset.caption) == (before.alt_text, before.caption):
        _describe(asset, alt)
        asset.save(update_fields=["alt_text", "caption"])


def fetch_images(link):
    """Download the images a post is still missing and attach them. A failed
    one is tried again on later runs, up to MAX_TRIES."""
    for index, entry in enumerate(link.images):
        if entry["file"] is None and entry["tries"] < MAX_TRIES:
            entry["tries"] += 1
            content = download(entry["url"])
            if content is None:
                if entry["tries"] == MAX_TRIES:
                    logger.warning("Giving up on an image of %s", link)
                continue
            asset = File(kind=File.IMAGE, owner_id=link.post.author_id)
            _describe(asset, entry["alt"])
            asset.file.save(content.name, content, save=False)
            part = link.post.social_posts.filter(
                role__in=SocialPost.PARTS, published_on__lt=link.published_on
            ).count()
            with transaction.atomic():
                asset.save()
                Attachment.objects.create(
                    content_object=link.post, asset=asset, role="photo", sort_order=part * 100 + index
                )
                entry["file"] = asset.pk
                link.save(update_fields=["images"])
    link.images_pending = any(entry["file"] is None and entry["tries"] < MAX_TRIES for entry in link.images)
    link.save(update_fields=["images", "images_pending"])


def fetch_pending(network, keep_alive=lambda: None):
    for link in SocialPost.objects.filter(
        network=network, images_pending=True, post__deleted=False
    ).select_related("post"):
        fetch_images(link)
        keep_alive()


def remove_images(post: Post, entries):
    """Detach images dropped by an edit. The files stay in the media library."""
    post.attachments.filter(asset_id__in=[entry["file"] for entry in entries if entry["file"]]).delete()
