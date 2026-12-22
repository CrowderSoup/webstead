"""Read the connected Mastodon account's own posts. Nothing is ever posted."""
from urllib.parse import urlsplit

from mastodon import MastodonError, MastodonNotFoundError, MastodonRatelimitError

from mastodon_integration.client import get_client
from mastodon_integration.models import MastodonAccount

from . import text
from .remote import (
    BOOST,
    NOT_PUBLIC,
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

PAGE_SIZE = 40  # Mastodon's maximum
MAX_PEOPLE = 1000  # read per list of likes or boosts
MAX_REPLY = 5000  # characters
PUBLIC = {"public", "unlisted"}
_ATTACHMENT_LINKS = {"video": "Watch the video", "gifv": "Watch the animation", "audio": "Listen to the audio"}


def _counts(status):
    return "/".join(str(status.get(name) or 0) for name in ("favourites_count", "reblogs_count", "replies_count"))


class ScopeMissing(SocialError):
    pass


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

    def next_page(self, page):
        # Mastodon.py raises for a list that came without pagination links.
        return self.call("fetch_next", page) if getattr(page, "_pagination_next", None) else []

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
            page = self.next_page(page)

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
            counts=_counts(status),
        )

    # reactions

    def new_reactions(self, cursor, is_collected):
        """Ids of posts that notifications say have new reactions, among others.
        ``cursor`` moves past every notification read."""
        types = ["favourite", "reblog", "mention"]
        try:
            if "notification" not in cursor:
                latest = self.call("notifications", limit=1)
                cursor["notification"] = str(latest[0]["id"]) if latest else "0"
                return set()
            touched = set()
            # min_id gives the page right after the cursor, so none is skipped
            # however many there are.
            while page := self.call("notifications", min_id=cursor["notification"], types=types, limit=80):
                for notification in page:
                    status = notification.get("status") or {}
                    if notification["type"] != "mention":
                        touched.add(str(status.get("id")))
                    elif status.get("in_reply_to_id"):
                        parent = str(status["in_reply_to_id"])
                        # Deep in a thread, look for the post it is under.
                        touched |= {parent} if is_collected(self.remote_id(parent)) else self.ancestors(status["id"])
                newest = str(page[0]["id"])
                if newest == cursor["notification"]:
                    break
                cursor["notification"] = newest
        except SocialError as exc:
            if str(exc).endswith((" 401", " 403")):
                raise ScopeMissing(
                    "This connection may not read notifications. Reconnect Mastodon in the admin. Until then, "
                    "reactions to older posts only show up when those are read again, up to a month later."
                ) from None
            raise
        return {self.remote_id(status_id) for status_id in touched}

    def ancestors(self, status_id):
        try:
            context = self.call("status_context", status_id)
        except RemoteGone:
            return set()
        return {str(status["id"]) for status in context["ancestors"]}

    def reactions(self, remote_id):
        status_id = remote_id.rsplit("/", 1)[1]
        status = self.call("status", status_id)
        likes, all_likes = self.people("status_favourited_by", status_id, status.get("favourites_count"))
        reposts, all_reposts = self.people("status_reblogged_by", status_id, status.get("reblogs_count"))
        replies = []
        if status.get("replies_count"):
            replies = self.replies(status_id, self.call("status_context", status_id)["descendants"])
        return Reactions(_counts(status), likes, reposts, replies, all_likes, all_reposts)

    def people(self, method, status_id, count):
        people = []
        page = self.call(method, status_id) if count else []
        while page:
            people += [RemoteReaction(self.author(account)) for account in page if not account.get("suspended")]
            if len(people) >= MAX_PEOPLE:
                return people, False
            page = self.next_page(page)
        return people, True

    def replies(self, root_id, statuses):
        uris = {str(status["id"]): status["uri"] for status in statuses}
        return [
            RemoteReply(
                remote_id=status["uri"],
                post_id=self.remote_id(status["id"]),
                parent_id=uris.get(str(status.get("in_reply_to_id")), ""),
                author=self.author(status["account"]),
                is_owner=str(status["account"]["id"]) == self.account_id,
                published_on=status["created_at"],
                url=text.safe_url(status.get("url") or status["uri"]),
                content=self.reply_text(status),
                hidden=status.get("visibility") not in PUBLIC
                or bool(status.get("local_only") or status["account"].get("suspended")),
            )
            for status in statuses
        ]

    def reply_text(self, status):
        warning = " ".join(text.clean(status.get("spoiler_text"), 500).split())
        words = text.plain(text.html_runs(status.get("content")), MAX_REPLY)
        attached = "[attachment]" if status.get("media_attachments") else ""
        return "\n\n".join(part for part in (f"[{warning}]" if warning else "", words, attached) if part)

    def author(self, account):
        handle = account["acct"] if "@" in account["acct"] else f"{account['acct']}@{self.host}"
        return RemoteAuthor(
            remote_id=account.get("uri") or account["url"],
            name=text.clean_name(account.get("display_name")) or text.clean_name(handle),
            handle=f"@{text.clean_name(handle)}",
            url=text.safe_url(account.get("url")),
            avatar_url=text.safe_url(account.get("avatar_static") or account.get("avatar")),
        )
