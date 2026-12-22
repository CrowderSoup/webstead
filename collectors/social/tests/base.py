from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone as django_timezone
from mastodon import MastodonNotFoundError

from collectors.models import CollectorState
from collectors.social.bluesky import BlueskyClient
from collectors.social.collect import poll_posts, run_step
from collectors.social.mastodon import MastodonClient
from core.models import SiteConfiguration
from mastodon_integration.models import MastodonAccount, MastodonApp

HOST = "social.example"
DID = "did:plc:alice"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


class FakeMastodon:
    """Stands in for Mastodon.py. Lists are newest first, one page each."""

    def __init__(self):
        self.statuses = {}
        self.requests = []

    def add(self, id, html="<p>Hello</p>", *, minutes_ago=0, **fields):
        self.statuses[str(id)] = {
            "id": str(id),
            "uri": f"https://{HOST}/users/alice/statuses/{id}",
            "url": f"https://{HOST}/@alice/{id}",
            "created_at": django_timezone.now() - timedelta(minutes=minutes_ago),
            "content": html,
            "visibility": "public",
            "account": {"id": "10", "acct": "alice", "username": "alice", "url": f"https://{HOST}/@alice"},
            "in_reply_to_id": None,
            "in_reply_to_account_id": None,
            **fields,
        }
        return self.statuses[str(id)]

    def reply(self, id, parent, **fields):
        return self.add(id, in_reply_to_id=str(parent), in_reply_to_account_id="10", **fields)

    def account_statuses(self, account_id, limit, **filters):
        self.requests.append("statuses")
        return sorted(
            (s for s in self.statuses.values() if s["account"]["id"] == account_id),
            key=lambda s: s["created_at"],
            reverse=True,
        )

    def fetch_next(self, page):
        return None

    def status(self, id):
        self.requests.append("status")
        if str(id) not in self.statuses:
            raise MastodonNotFoundError("Mastodon API returned error", 404, "Not Found", "Record not found")
        return self.statuses[str(id)]


def at_uri(key, did=DID):
    return f"at://{did}/app.bsky.feed.post/{key}"


class FakeBluesky:
    """Stands in for the public API."""

    def __init__(self):
        self.posts = {}
        self.reposts = []
        self.requests = []

    def add(self, key, words="Hello", *, minutes_ago=0, did=DID, view=None, reply_to=None, root=None, **record):
        when = (django_timezone.now() - timedelta(minutes=minutes_ago)).isoformat()
        record = {"text": words, "createdAt": when, **record}
        if reply_to:
            record["reply"] = {"parent": {"uri": reply_to}, "root": {"uri": root or reply_to}}
        post = {
            "uri": at_uri(key, did),
            "author": {"did": did, "handle": "alice.example" if did == DID else f"{did[-3:]}.example"},
            "record": record,
            "indexedAt": when,
            "likeCount": 0,
            "repostCount": 0,
            "replyCount": 0,
        }
        if view:
            post["embed"] = view
        self.posts[post["uri"]] = post
        return post

    def __call__(self, method, params, wait=False):
        method = method.rpartition(".")[2]
        self.requests.append(method)
        return getattr(self, method)(**params)

    def resolveHandle(self, handle):
        assert handle == "alice.example"
        return {"did": DID}

    def getAuthorFeed(self, actor, **params):
        mine = [{"post": post} for post in self.posts.values() if post["author"]["did"] == actor]
        items = sorted(self.reposts + mine, key=lambda i: (i.get("reason") or i["post"])["indexedAt"], reverse=True)
        return {"feed": items}

    def getPosts(self, uris):
        return {"posts": [self.posts[uri] for uri in uris if uri in self.posts]}


@override_settings(SITE_BASE_URL="https://blog.example", AKISMET_API_KEY="")
class SocialTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = get_user_model().objects.create_user(username="alice", password="pw", is_staff=True)
        site = SiteConfiguration.get_solo()
        site.site_author = self.owner
        site.save()
        self.download = self.patch("collectors.social.images.download")
        self.download.side_effect = lambda url, *args: ContentFile(PNG, name="image.png")
        # Nothing a collector does may reach other sites.
        self.webmentions = self.patch("micropub.tasks.dispatch_webmentions.delay")

    def patch(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def connect_mastodon(self):
        app = MastodonApp.objects.create(instance_url=f"https://{HOST}", client_id="id", client_secret="secret")
        MastodonAccount.objects.create(app=app, access_token="token", account_id="10", username=f"alice@{HOST}")
        self.mastodon = FakeMastodon()
        self.patch("collectors.social.mastodon.get_client", return_value=self.mastodon)
        self.start("mastodon", f"{HOST}/10")

    def connect_bluesky(self):
        self.enterContext(override_settings(BLUESKY_HANDLE="@Alice.example"))
        self.bluesky = FakeBluesky()
        self.patch("collectors.social.bluesky._get", self.bluesky)
        self.start("bluesky", DID)

    def poll_bluesky(self):
        return self.poll(BlueskyClient)

    def start(self, network, account):
        """As if the collector had first run two days ago."""
        since = django_timezone.now() - timedelta(days=2)
        CollectorState.objects.create(name=network, cursor={"account": account, "since": since.isoformat()})

    def poll(self, client_class=MastodonClient):
        client = client_class.connected()
        with self.captureOnCommitCallbacks(execute=True):
            return run_step(client.network, lambda state: poll_posts(client, state))


    def failing_poll(self, *args):
        with self.assertLogs("collectors.social.collect", "WARNING"):
            self.assertFalse(self.poll(*args))


def at(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)
