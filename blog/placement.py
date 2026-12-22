"""Where each kind of post is listed.

``main_feed`` kinds make up the default listing and RSS feed. ``stream_only``
kinds show when someone asks for them (a kind or tag filter, ``?all=1``).
``hidden`` kinds never show in a listing or feed; their own URLs still work.

``SiteConfiguration.feed_placement`` stores a site's choices as {kind:
placement}. A kind it doesn't mention takes the default from here.
"""
from django.core.exceptions import ValidationError

from .models import Post

MAIN_FEED = "main_feed"
STREAM_ONLY = "stream_only"
HIDDEN = "hidden"
PLACEMENT_CHOICES = [
    (MAIN_FEED, "Main feed"),
    (STREAM_ONLY, "Stream only"),
    (HIDDEN, "Hidden"),
]
PLACEMENTS = [value for value, _label in PLACEMENT_CHOICES]

_MAIN_FEED_KINDS = {Post.ARTICLE, Post.NOTE, Post.PHOTO, Post.RELEASE}
DEFAULTS = {kind: MAIN_FEED if kind in _MAIN_FEED_KINDS else STREAM_ONLY for kind, _label in Post.KIND_CHOICES}


def resolve(stored) -> dict[str, str]:
    """Every kind's placement, in KIND_CHOICES order. Skips stored values it doesn't know."""
    stored = stored if isinstance(stored, dict) else {}
    return {
        kind: stored[kind] if stored.get(kind) in PLACEMENTS else default for kind, default in DEFAULTS.items()
    }


def validate(stored) -> None:
    if not isinstance(stored, dict):
        raise ValidationError("Feed placement must map post kinds to placements.")
    for kind, placement in stored.items():
        if kind not in DEFAULTS:
            raise ValidationError(f"Unknown post kind: {kind}. Valid kinds: {', '.join(DEFAULTS)}.")
        if placement not in PLACEMENTS:
            raise ValidationError(f"Placement for {kind} must be one of: {', '.join(PLACEMENTS)}.")


def merge(stored, changes) -> dict[str, str]:
    """``stored`` with ``changes`` applied, recording only kinds whose placement
    changes, so the rest keep following the defaults."""
    current = resolve(stored)
    kept = {kind: placement for kind, placement in current.items() if kind in (stored or {})}
    return {**kept, **{kind: placement for kind, placement in changes.items() if placement != current.get(kind)}}


def main_feed_kinds(stored) -> list[str]:
    return [kind for kind, placement in resolve(stored).items() if placement == MAIN_FEED]


def kinds_to_list(stored, requested, *, everything=False) -> list[str]:
    """The kinds in a listing or feed: the requested ones that aren't hidden,
    else every visible kind or the main feed. Kinds that don't exist are ignored."""
    requested = [kind for kind in requested if kind in DEFAULTS]
    if requested:
        return [kind for kind in requested if kind in visible_kinds(stored)]
    return visible_kinds(stored) if everything else main_feed_kinds(stored)


def visible_kinds(stored) -> list[str]:
    """Every kind a listing or feed may show when asked."""
    return [kind for kind, placement in resolve(stored).items() if placement != HIDDEN]
