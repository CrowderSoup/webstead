"""Read the connected Mastodon account's own posts. Nothing is ever posted."""
from urllib.parse import urlsplit

from mastodon import MastodonError, MastodonNotFoundError, MastodonRatelimitError

from mastodon_integration.client import get_client
from mastodon_integration.models import MastodonAccount

from . import text
from .remote import BOOST, NOT_PUBLIC, REPLY, RemoteGone, RemoteImage, RemotePost, SocialError

PAGE_SIZE = 40  # Mastodon's maximum
PUBLIC = {"public", "unlisted"}
_ATTACHMENT_LINKS = {"video": "Watch the video", "gifv": "Watch the animation", "audio": "Listen to the audio"}


class MastodonClient:
    network = "mastodon"
    label = "Mastodon"

    def __init__(self, account, *, wait=False):
        self.host = urlsplit(account.app.instance_url).netloc.lower()
        self.account_id = str(account.account_id)
        self.api = get_client(account, request_timeout=20, ratelimit_method="wait" if wait else "throw")

    @classmethod
    def connected(cls, **options):
        account = MastodonAccount.get_active()
        return cls(account, **options) if account else None

    def connect(self, cursor):
        """Returns what identifies the account, so a new one starts afresh."""
        return f"{self.host}/{self.account_id}"

    def call(self, name, *args, **kwargs):
        try:
            return getattr(self.api, name)(*args, **kwargs)
        except MastodonNotFoundError:
            raise RemoteGone("Mastodon says this no longer exists.") from None
        except MastodonRatelimitError:
            raise SocialError("Mastodon's rate limit is reached.") from None
        except MastodonError as exc:
            status = next((arg for arg in exc.args if isinstance(arg, int)), "")
            raise SocialError(f"Mastodon request failed: {type(exc).__name__} {status}".strip()) from None

    def remote_id(self, status_id):
        return f"{self.host}/{status_id}"

    def owns(self, links):
        """Links to posts this connection can read."""
        return links.filter(remote_id__startswith=f"{self.host}/")

    def pages(self, *, everything=False):
        """Pages of the account's posts, newest first. ``everything`` includes
        boosts and replies to others, which are only wanted for counting."""
        filters = {} if everything else {"exclude_reblogs": True, "exclude_replies": True}
        page = self.call("account_statuses", self.account_id, limit=PAGE_SIZE, **filters)
        while page:
            yield [self.post(status) for status in page]
            page = self.call("fetch_next", page)

    def existing(self, remote_ids):
        """Which of these posts still exist, one request each."""
        found = set()
        for remote_id in remote_ids:
            try:
                self.call("status", remote_id.rsplit("/", 1)[1])
            except RemoteGone:
                continue
            found.add(remote_id)
        return found

    def post(self, status):
        remote = {
            "network": self.network,
            "remote_id": self.remote_id(status["id"]),
            "url": text.safe_url(status.get("url")),
            "published_on": status["created_at"],
        }
        if status.get("reblog"):
            return RemotePost(**remote, skip=BOOST)
        if status.get("visibility") not in PUBLIC or status.get("local_only"):
            return RemotePost(**remote, skip=NOT_PUBLIC)
        parent = status.get("in_reply_to_id")
        if parent and str(status.get("in_reply_to_account_id")) != self.account_id:
            return RemotePost(**remote, skip=REPLY)

        runs = text.html_runs(status.get("content"))
        warning = " ".join(text.clean(status.get("spoiler_text"), 500).split())
        blocks = [
            f"**Content warning:** {text.link(warning, '')}" if warning else "",
            text.markdown(text.drop_hashtag_line(runs)),
        ]
        poll = status.get("poll")
        if poll:
            blocks.append("\n".join(f"- {text.markdown([text.Run(' '.join(text.clean(option['title']).split()))])}" for option in poll["options"]))
            blocks.append(text.link("See the poll on Mastodon", remote["url"]))
        images = []
        for media in status.get("media_attachments") or []:
            kind = media.get("type")
            source = media.get("url") if kind == "image" else media.get("preview_url")
            if source and kind != "audio":
                images.append(RemoteImage(str(media["id"]), source, text.clean(media.get("description"))))
            if kind != "image":
                label = _ATTACHMENT_LINKS.get(kind, "See the attachment")
                blocks.append(text.link(f"{label} on Mastodon", remote["url"]))
        quoted = (status.get("quote") or {}).get("quoted_status")
        if quoted:
            blocks.append(f"Quoting {text.link('@' + quoted['account']['acct'], quoted.get('url'))}")

        content = "\n\n".join(block for block in blocks if block)
        words = text.plain(runs)
        return RemotePost(
            **remote,
            uri=status.get("uri") or "",
            parent_id=self.remote_id(parent) if parent else "",
            title=text.title_from(warning or words),
            content=content,
            text=words,
            tags=text.tag_slugs(tag["name"] for tag in status.get("tags") or []),
            images=images,
            points_to=text.last_link(runs),
            counts="/".join(
                str(status.get(name) or 0) for name in ("favourites_count", "reblogs_count", "replies_count")
            ),
        )
