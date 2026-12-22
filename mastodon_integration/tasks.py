"""
Mastodon Celery tasks.

poll_mastodon_timeline()            — scheduled every 15 min
poll_mastodon_notifications()       — scheduled every 15 min
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.db import IntegrityError
from django.utils import timezone

from core.canonical import build_canonical_url

from ._utils import _get
from .subscriptions import ensure_managed_subscription

logger = logging.getLogger(__name__)


def _timeline_content_status(status):
    reblog = _get(status, "reblog")
    return reblog if reblog else status


def _should_store_timeline_status(status, account) -> bool:
    from .models import MastodonAccount

    # Boosts/reposts are excluded by default — only original posts are wanted
    # in the Microsub timeline channel unless explicitly opted in.
    if _get(status, "reblog") and not account.timeline_include_reblogs:
        return False

    reply_filter = account.timeline_reply_filter or MastodonAccount.TIMELINE_REPLIES_ALL
    if reply_filter == MastodonAccount.TIMELINE_REPLIES_ALL:
        return True

    content_status = _timeline_content_status(status)
    in_reply_to_id = _get(content_status, "in_reply_to_id")
    if not in_reply_to_id:
        return True

    if reply_filter == MastodonAccount.TIMELINE_REPLIES_HIDE:
        return False

    if reply_filter == MastodonAccount.TIMELINE_REPLIES_SELF_THREADS:
        author = _get(content_status, "account")
        author_id = str(_get(author, "id") or "")
        reply_to_account_id = str(_get(content_status, "in_reply_to_account_id") or "")
        return bool(author_id and reply_to_account_id and author_id == reply_to_account_id)

    return True


@shared_task(ignore_result=True)
def poll_mastodon_timeline():
    """
    Fetch the Mastodon home timeline since the last seen status ID and write
    new statuses as microsub.Entry objects into the configured timeline channel.

    Scheduled every 15 minutes by Celery Beat.
    """
    from django.db import close_old_connections
    close_old_connections()

    from .models import MastodonAccount
    account = MastodonAccount.get_active()
    if not account:
        logger.debug("poll_mastodon_timeline: no active account")
        return

    channel = account.timeline_channel
    if not channel:
        logger.debug("poll_mastodon_timeline: no timeline channel configured")
        return
    subscription = ensure_managed_subscription(account, "timeline")
    if not subscription:
        logger.debug("poll_mastodon_timeline: no managed timeline feed available")
        return

    from .client import get_client, status_to_jf2
    from microsub.views import _store_entries
    client = get_client(account)

    fetch_kwargs = {"limit": 40}
    if account.last_timeline_id:
        fetch_kwargs["since_id"] = account.last_timeline_id

    try:
        statuses = client.timeline_home(**fetch_kwargs)
    except Exception as exc:
        logger.exception("poll_mastodon_timeline: fetch failed: %s", exc)
        return

    if not statuses:
        logger.debug("poll_mastodon_timeline: no new statuses")
        return

    created_count = 0
    latest_id = account.last_timeline_id

    for status in reversed(statuses):  # oldest-first so we process in order
        status_id = str(_get(status, "id") or "")
        if not status_id:
            continue

        created_at = _get(status, "created_at")
        account_obj = _get(status, "account")
        author_url = str(_get(account_obj, "url") or "")

        uid = f"mastodon:status:{status_id}"
        jf2 = status_to_jf2(status)

        if not _should_store_timeline_status(status, account):
            if not latest_id or status_id > latest_id:
                latest_id = status_id
            continue

        jf2["_uid"] = uid
        if author_url:
            source = jf2.get("_source")
            if not isinstance(source, dict):
                source = {}
            source["url"] = source.get("url") or author_url
            jf2["_source"] = source

        try:
            created_count += _store_entries(channel, subscription, [jf2])
        except IntegrityError:
            pass
        except Exception as exc:
            logger.warning(
                "poll_mastodon_timeline: failed to create entry %s: %s", uid, exc
            )
            continue

        # Track the highest status ID seen (IDs are snowflakes — string comparison works)
        if not latest_id or status_id > latest_id:
            latest_id = status_id

    if latest_id != account.last_timeline_id:
        account.last_timeline_id = latest_id
        account.save(update_fields=["last_timeline_id"])

    logger.info("poll_mastodon_timeline: created %d new entries in channel '%s'", created_count, channel.name)
    close_old_connections()


def _find_groupable_entry(channel, target_key: str, status_url: str, *, window_hours: int = 24):
    """
    Return the most recent notifications-channel Entry whose `data[target_key]`
    matches `status_url` and was published within the last `window_hours`, or
    None. Lets repeated favourites/reblogs on the same status fold into one
    entry (data["_count"]) instead of flooding the channel with one row per
    notification.
    """
    from microsub.models import Entry

    # JSONField's `contains` lookup only works on PostgreSQL/MariaDB, not
    # SQLite -- and notification volume in a 24h window is small, so filter
    # candidates in Python rather than depending on a DB-specific lookup.
    # like-of/repost-of are normalized to single-item lists by
    # microsub.utils.normalize_entry_data (both are ARRAY_PROPERTIES).
    cutoff = timezone.now() - timedelta(hours=window_hours)
    candidates = Entry.objects.filter(channel=channel, published__gte=cutoff).order_by("-published")
    for entry in candidates:
        if isinstance(entry.data, dict) and entry.data.get(target_key) == [status_url]:
            return entry
    return None


def _increment_notification_count(entry) -> None:
    entry.data["_count"] = int(entry.data.get("_count", 1)) + 1
    entry.save(update_fields=["data"])


@shared_task(ignore_result=True)
def poll_mastodon_notifications():
    """
    Fetch Mastodon notifications since the last seen notification ID.

    - favourites / reblogs on Webstead posts → incoming webmentions
    - mentions / replies                      → microsub entries in notifications channel
    - follows                                 → microsub entries in notifications channel
    - all notifications                       → microsub entries in notifications channel
                                                (if notifications channel configured)

    Scheduled every 15 minutes by Celery Beat.
    """
    from django.db import close_old_connections
    from micropub.models import Webmention
    close_old_connections()

    from .models import MastodonAccount, MastodonPost
    account = MastodonAccount.get_active()
    if not account:
        logger.debug("poll_mastodon_notifications: no active account")
        return

    from .client import get_client, status_to_jf2, strip_html
    from microsub.views import _store_entries
    client = get_client(account)

    fetch_kwargs = {"limit": 40}
    if account.last_notification_id:
        fetch_kwargs["since_id"] = account.last_notification_id

    try:
        notifications = client.notifications(**fetch_kwargs)
    except Exception as exc:
        logger.exception("poll_mastodon_notifications: fetch failed: %s", exc)
        return

    if not notifications:
        logger.debug("poll_mastodon_notifications: no new notifications")
        return

    notifications_channel = account.notifications_channel
    subscription = ensure_managed_subscription(account, "notifications") if notifications_channel else None
    webmention_count = 0
    entry_count = 0
    grouped_count = 0
    latest_id = account.last_notification_id

    for notif in reversed(notifications):  # oldest-first
        notif_id = str(_get(notif, "id") or "")
        if not notif_id:
            continue

        notif_type = _get(notif, "type") or ""  # favourite, reblog, mention, follow, poll, etc.
        notif_account = _get(notif, "account")  # the person who acted
        notif_status = _get(notif, "status")    # the status involved (if any)
        created_at = _get(notif, "created_at")

        actor_url = str(_get(notif_account, "url") or "")
        actor_name = str(_get(notif_account, "display_name") or _get(notif_account, "username") or "")
        actor_avatar = str(_get(notif_account, "avatar") or "")

        # Track latest notification ID
        if not latest_id or notif_id > latest_id:
            latest_id = notif_id

        # --- Webmentions for favourites / reblogs of our posts ---
        if notif_type in ("favourite", "reblog") and notif_status:
            status_url = str(_get(notif_status, "url") or _get(notif_status, "uri") or "")
            status_id = str(_get(notif_status, "id") or "")

            # Find the local post that was syndicated to this toot
            local_post = None
            try:
                mp = MastodonPost.objects.filter(mastodon_id=status_id).select_related("post").first()
                if mp and mp.post and not mp.post.deleted:
                    local_post = mp.post
            except Exception:
                pass

            if local_post:
                canonical_url = build_canonical_url(local_post)
                mention_type = Webmention.LIKE if notif_type == "favourite" else Webmention.REPOST
                # Source: actor's profile URL (for likes) or their boost URL (for reblogs)
                source_url = actor_url
                if notif_type == "reblog":
                    reblog_url = str(_get(notif_status, "url") or "")
                    # For reblogs, the notif_status IS the boost — find the actor's version
                    # Prefer the reblogging account's status URI if available
                    source_url = reblog_url or actor_url

                try:
                    _, created = Webmention.objects.get_or_create(
                        source=source_url,
                        target=canonical_url,
                        defaults={
                            "mention_type": mention_type,
                            "status": Webmention.ACCEPTED,
                            "target_post": local_post,
                            "is_incoming": True,
                            "error": "",
                        },
                    )
                    if created:
                        webmention_count += 1
                        logger.debug(
                            "poll_mastodon_notifications: %s webmention %s → %s",
                            mention_type, source_url, canonical_url,
                        )
                except Exception as exc:
                    logger.warning(
                        "poll_mastodon_notifications: webmention creation failed for notif %s: %s",
                        notif_id, exc,
                    )

        # --- Microsub entries for all notification types ---
        if notifications_channel and subscription:
            if notif_type in ("favourite", "reblog") and notif_status:
                status_url = str(_get(notif_status, "url") or _get(notif_status, "uri") or "")
                target_key = "like-of" if notif_type == "favourite" else "repost-of"
                grouped = (
                    _find_groupable_entry(notifications_channel, target_key, status_url)
                    if status_url
                    else None
                )
                if grouped is not None:
                    _increment_notification_count(grouped)
                    grouped_count += 1
                    continue

            uid = f"mastodon:notification:{notif_id}"
            jf2 = _notification_to_jf2(
                notif_type=notif_type,
                notif_account=notif_account,
                notif_status=notif_status,
                actor_url=actor_url,
                actor_name=actor_name,
                actor_avatar=actor_avatar,
                created_at=created_at,
                status_to_jf2_fn=status_to_jf2,
                strip_html_fn=strip_html,
            )
            jf2["_uid"] = uid
            if actor_url:
                source = jf2.get("_source")
                if not isinstance(source, dict):
                    source = {}
                source["url"] = source.get("url") or actor_url
                jf2["_source"] = source

            try:
                entry_count += _store_entries(notifications_channel, subscription, [jf2])
            except IntegrityError:
                pass
            except Exception as exc:
                logger.warning(
                    "poll_mastodon_notifications: entry creation failed for notif %s: %s",
                    notif_id, exc,
                )

    if latest_id != account.last_notification_id:
        account.last_notification_id = latest_id
        account.save(update_fields=["last_notification_id"])

    logger.info(
        "poll_mastodon_notifications: %d webmentions, %d microsub entries, %d grouped into existing entries",
        webmention_count, entry_count, grouped_count,
    )
    close_old_connections()


def _notification_to_jf2(
    *,
    notif_type: str,
    notif_account,
    notif_status,
    actor_url: str,
    actor_name: str,
    actor_avatar: str,
    created_at,
    status_to_jf2_fn,
    strip_html_fn,
) -> dict:
    """
    Convert a Mastodon notification to a JF2 dict for microsub.Entry.data.

    Notification types handled:
      mention / reply   → entry with content of the mentioning status
      favourite         → like-of pointing at the favourited status URL
      reblog            → repost-of pointing at the original status URL
      follow            → follow notification entry
      poll              → poll-ended entry
      other             → generic entry
    """
    author = {
        "type": "card",
        "name": actor_name,
        "url": actor_url,
        "photo": actor_avatar,
    }

    if notif_type in ("mention",) and notif_status:
        # Full JF2 entry from the status
        jf2 = status_to_jf2_fn(notif_status)
        jf2["_notification_type"] = notif_type
        return jf2

    if notif_type == "favourite" and notif_status:
        status_url = str(_get(notif_status, "url") or _get(notif_status, "uri") or "")
        return {
            "type": "entry",
            "_notification_type": "favourite",
            "like-of": status_url,
            "author": author,
            "published": created_at.isoformat() if created_at else None,
            "url": actor_url,
            "content": {"text": f"{actor_name} favourited your post", "html": ""},
        }

    if notif_type == "reblog" and notif_status:
        # The notif_status for a reblog IS the boost; find original URL
        reblog_content = _get(notif_status, "reblog")
        original_url = str(
            _get(reblog_content, "url") if reblog_content else _get(notif_status, "url") or ""
        )
        return {
            "type": "entry",
            "_notification_type": "reblog",
            "repost-of": original_url,
            "author": author,
            "published": created_at.isoformat() if created_at else None,
            "url": actor_url,
            "content": {"text": f"{actor_name} boosted your post", "html": ""},
        }

    if notif_type == "follow":
        return {
            "type": "entry",
            "_notification_type": "follow",
            "author": author,
            "published": created_at.isoformat() if created_at else None,
            "url": actor_url,
            "content": {"text": f"{actor_name} followed you", "html": ""},
        }

    if notif_type == "poll" and notif_status:
        status_url = str(_get(notif_status, "url") or _get(notif_status, "uri") or "")
        content_html = str(_get(notif_status, "content") or "")
        return {
            "type": "entry",
            "_notification_type": "poll",
            "url": status_url,
            "author": author,
            "published": created_at.isoformat() if created_at else None,
            "content": {
                "html": content_html,
                "text": strip_html_fn(content_html),
            },
        }

    # Generic fallback
    content_html = ""
    url = actor_url
    if notif_status:
        content_html = str(_get(notif_status, "content") or "")
        url = str(_get(notif_status, "url") or actor_url)

    return {
        "type": "entry",
        "_notification_type": notif_type,
        "url": url,
        "author": author,
        "published": created_at.isoformat() if created_at else None,
        "content": {
            "html": content_html,
            "text": strip_html_fn(content_html) if content_html else "",
        },
    }
