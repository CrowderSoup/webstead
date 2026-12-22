"""One run of the social collectors."""
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from django.core.cache import cache
from django.utils import timezone

from collectors.models import CollectorState

from . import responses
from .bluesky import BlueskyClient
from .images import fetch_pending
from .mastodon import MastodonClient
from .models import SocialPost
from .posts import Importer, refresh, remove_gone
from .remote import SocialError

logger = logging.getLogger(__name__)

CLIENTS = [MastodonClient, BlueskyClient]
LOCK = "collectors.social.lock"
LOCK_SECONDS = 15 * 60
OVERLAP = timedelta(hours=1)  # looked at again, for posts that show up late
MAX_PAGES = 25


@contextmanager
def exclusive():
    """Let one run at a time in: yields a function that keeps the lock alive,
    or None if another run holds it. The lock lapses if a run dies."""
    token = uuid.uuid4().hex
    if not cache.add(LOCK, token, LOCK_SECONDS):
        yield None
        return
    try:
        yield lambda: cache.touch(LOCK, LOCK_SECONDS)
    finally:
        if cache.get(LOCK) == token:
            cache.delete(LOCK)


def connected(**options):
    return [client for client in (cls.connected(**options) for cls in CLIENTS) if client]


def poll_posts(client, state, keep_alive=lambda: None):
    """Import new posts and follow edits and deletions of the latest ones.

    The first run only notes the time. Older posts are for backfill_social,
    whose dry run the owner can look at first.
    """
    started = timezone.now()
    account = client.connect(state.cursor)
    if state.cursor.get("account") != account:
        state.cursor.update(account=account, since=started.isoformat())
    since = datetime.fromisoformat(state.cursor["since"])

    importer = Importer()
    latest, new = None, []
    for number, page in enumerate(client.pages(), start=1):
        latest = page if latest is None else latest
        new += [remote for remote in page if remote.published_on >= since]
        if not page or page[-1].published_on < since or number == MAX_PAGES:
            break
        keep_alive()

    failed = []

    def attempt(work, remote):
        # One bad post mustn't hold up the rest. The run still fails, so the
        # cursor stays put and the post is tried again.
        try:
            work()
        except Exception as exc:
            logger.exception("Could not collect %s %s", remote.network, remote.remote_id)
            failed.append(type(exc).__name__)

    known = {
        link.remote_id: link
        for link in SocialPost.objects.filter(
            network=client.network, remote_id__in=[remote.remote_id for remote in latest or []]
        ).select_related("post")
    }
    for remote in latest or []:
        if (link := known.get(remote.remote_id)) and not remote.skip:
            attempt(lambda: refresh(link, remote), remote)
            # synced_at is empty on old toots until backfill_social has read them
            if link.synced_at and link.counts != remote.counts:
                responses.mark_due(SocialPost.objects.filter(pk=link.pk))
    for remote in sorted(new, key=lambda remote: remote.published_on):
        attempt(lambda: importer.add(remote), remote)
        keep_alive()
    fetch_pending(client.network, keep_alive)

    if latest:
        remove_gone(find_missing(client, latest))
    if failed:
        raise SocialError(f"{len(failed)} post(s) could not be collected: {', '.join(sorted(set(failed)))}")
    state.cursor["since"] = max(since, started - OVERLAP).isoformat()


def find_missing(client, page):
    """Collected posts that should be on this page but aren't, once the network
    confirms that each is gone."""
    links = {
        link.remote_id: link
        for link in client.owns(SocialPost.objects.filter(network=client.network, gone_at=None))
        .filter(published_on__gt=min(remote.published_on for remote in page))
        .exclude(remote_id__in=[remote.remote_id for remote in page])
        .select_related("post")
    }
    existing = client.existing(list(links)) if links else set()
    return [link for remote_id, link in links.items() if remote_id not in existing]


def read_notifications(client, state):
    account = client.connect(state.cursor)
    if state.cursor.get("account") != account:
        state.cursor = {"account": account}
    links = SocialPost.objects.filter(network=client.network, gone_at=None)
    touched = client.new_reactions(state.cursor, lambda remote_id: links.filter(remote_id=remote_id).exists())
    responses.mark_due(links.filter(remote_id__in=touched))


def run_step(name, step) -> bool:
    """Run one step under its CollectorState. A failure is recorded there and
    doesn't stop the others."""
    try:
        with CollectorState.run(name) as state:
            step(state)
    except SocialError as exc:
        logger.warning("Collector %s failed: %s", name, exc)
        return False
    except Exception:
        logger.exception("Collector %s failed", name)
        return False
    return True


def collect(keep_alive=lambda: None):
    for client in connected():
        run_step(client.network, lambda state: poll_posts(client, state, keep_alive))
        if hasattr(client, "new_reactions"):
            run_step(f"{client.network}-notifications", lambda state: read_notifications(client, state))
        run_step(f"{client.network}-reactions", lambda state: responses.read_due(client, keep_alive))
    responses.tidy_authors(keep_alive)
