"""Importing what was posted before the collectors were turned on."""
from .images import fetch_pending
from .models import SocialPost
from .posts import remove_gone
from .remote import RemoteGone, SocialError
from .responses import read


def backfill_posts(client, importer, *, since=None, limit=None, keep_alive=lambda: None) -> int:
    """Import the account's posts, oldest first, so that threads find their
    start. ``limit`` is how many to add; the next run goes on from there.
    Returns how many posts were looked at. A dry run also looks at boosts and
    replies to others, to be able to say how many are left out."""
    client.connect({})
    found = []
    for page in client.pages(everything=importer.dry_run):
        found += [remote for remote in page if since is None or remote.published_on >= since]
        if since and page[-1].published_on < since:
            break
        keep_alive()
    added = 0
    for remote in sorted(found, key=lambda remote: remote.published_on):
        if limit is not None and added >= limit:
            break
        added += importer.add(remote) is not None
        keep_alive()
    if not importer.dry_run:
        fetch_pending(client.network, keep_alive)
    return len(found)


def unread(client):
    """Posts whose reactions were never read, including old toots."""
    client.connect({})
    return client.owns(
        SocialPost.objects.filter(network=client.network, synced_at=None, gone_at=None, post__deleted=False)
    )


def backfill_reactions(client, *, limit=None, keep_alive=lambda: None) -> int:
    """Read the reactions to those posts. One that fails is left for the next
    run, but three in a row mean that something is wrong with the network."""
    done, failed, in_a_row = 0, [], 0
    for link in unread(client).select_related("post").order_by("-published_on")[:limit]:
        try:
            read(client, link)
            done += 1
            in_a_row = 0
        except RemoteGone:
            remove_gone([link])
        except SocialError as exc:
            failed.append(str(exc))
            in_a_row += 1
            if in_a_row == 3:
                break
        keep_alive()
    if failed:
        raise SocialError(f"Read the reactions to {done} posts, but {len(failed)} failed: {failed[-1]}")
    return done
