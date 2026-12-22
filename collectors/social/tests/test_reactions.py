from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from mastodon import Mastodon, MastodonAPIError

from blog.comments import AkismetError, AkismetResult, check_comment
from blog.models import Comment, Post
from collectors.models import CollectorState, SocialAuthor, SocialPost, SocialResponse
from collectors.social.mastodon import MastodonClient
from mastodon_integration.models import MastodonPost

from .base import DID, HOST, SocialTestCase, at_uri


def later():
    """Make every post due, as time passing would."""
    SocialPost.objects.update(next_sync_at=timezone.now())


def verdict(is_spam=False, classification="ham"):
    return AkismetResult(is_spam=is_spam, classification=classification, submit_hash="", score=None)


class MastodonReactionTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_mastodon()
        self.mastodon.add(1, minutes_ago=60)

    def responses(self, **filters):
        return SocialResponse.objects.filter(**filters)

    def use_akismet(self, **kwargs):
        self.enterContext(override_settings(AKISMET_API_KEY="key"))
        return self.patch("collectors.social.responses.check_comment", **kwargs)

    def test_likes_boosts_and_replies(self):
        self.mastodon.like(1, "ann")
        self.mastodon.like(1, "ben", "reblogs")
        self.mastodon.respond(2, 1, html='<p>See <a href="https://a.example/x">this</a><script>x</script></p>')
        self.collect()

        post = Post.objects.get()
        like, repost, reply = (self.responses(kind=kind).get() for kind in ("like", "repost", "reply"))
        self.assertEqual({like.post, repost.post, reply.post}, {post})
        self.assertEqual((like.author.name, like.author.handle), ("Ann", "@ann@far.example"))
        self.assertEqual((like.status, repost.status, reply.status), ("approved", "approved", "pending"))
        self.assertEqual((reply.content, reply.url), ("See this (https://a.example/x)", "https://far.example/@bob/2"))
        self.assertTrue(like.author.avatar.name.startswith("uploads/avatars/"))

    def test_reading_again_changes_nothing(self):
        self.mastodon.like(1, "ann")
        self.mastodon.respond(2, 1)
        self.collect()
        before = list(self.responses().values())
        later()
        self.collect()
        self.assertEqual(list(self.responses().values()), before)
        self.assertEqual(self.download.call_count, 2)  # one avatar each, once

    def test_reactions_to_old_toots_of_blog_posts(self):
        post = Post.objects.create(title="Old", slug="old", content="x")
        MastodonPost.objects.create(post=post, mastodon_id="5", mastodon_url=f"https://{HOST}/@alice/5")
        self.mastodon.add(5, minutes_ago=60 * 24 * 300)
        self.collect()  # starts the notification cursor
        self.mastodon.like(5, "ann")
        self.mastodon.notify(1, "favourite", 5)
        self.collect()
        self.assertEqual(self.responses().get().post, post)

    def test_every_notification_is_read(self):
        for number in range(100, 190):
            self.mastodon.add(number, minutes_ago=60 * 24 * 40)
        SocialPost.objects.bulk_create(
            SocialPost(
                network="mastodon", remote_id=f"{HOST}/{number}", role="syndicated", published_on=timezone.now(),
                post=Post.objects.create(title="x", slug=f"x{number}", content="x"),
            )
            for number in range(100, 190)
        )
        self.collect()
        self.mastodon.page_size = 40
        for number in range(100, 190):
            self.mastodon.notify(number, "favourite", number)
        with patch("collectors.social.responses.MAX_READS", 0):
            self.collect()
        self.assertEqual(SocialPost.objects.filter(next_sync_at__lte=timezone.now(), role="syndicated").count(), 90)
        self.assertEqual(CollectorState.objects.get(name="mastodon-notifications").cursor["notification"], "189")

    def test_notification_of_a_deep_reply_finds_the_post(self):
        self.collect()
        self.mastodon.respond(2, 1)
        self.mastodon.respond(3, 2, "cat")
        self.mastodon.statuses["1"]["replies_count"] = 0  # so that only the notification tells
        self.mastodon.notify(1, "mention", 3)
        CollectorState.objects.filter(name="mastodon-notifications").update(
            cursor={"account": f"{HOST}/10", "notification": "0"}
        )
        self.collect()
        self.assertLessEqual(self.mastodon.requests.count("context"), 2)
        self.assertGreater(SocialPost.objects.get().synced_at, timezone.now() - timedelta(minutes=1))

    def test_missing_scope_is_explained_and_the_rest_goes_on(self):
        self.mastodon.like(1, "ann")
        error = MastodonAPIError("Mastodon API returned error", 403, "Forbidden", "outside the authorized scopes")
        with (
            patch.object(self.mastodon, "notifications", side_effect=error),
            self.assertLogs("collectors.social.collect", "WARNING"),
        ):
            self.collect()
        self.assertEqual(self.responses().count(), 1)
        self.assertIn("Reconnect Mastodon", CollectorState.objects.get(name="mastodon-notifications").last_error)
        self.assertEqual(CollectorState.objects.get(name="mastodon-reactions").last_error, "")

    # who is shown

    def test_private_replies_are_never_stored(self):
        self.mastodon.respond(2, 1, html="<p>Secret</p>", visibility="private")
        self.mastodon.respond(3, 1, html="<p>Secret</p>", visibility="direct")
        self.mastodon.respond(4, 2, "cat", html="<p>Public below it</p>")
        self.mastodon.respond(5, 1, "dan", html="<p>Quiet</p>", visibility="unlisted")
        self.collect()
        self.assertEqual(
            set(self.responses().values_list("content", "parent")), {("Public below it", None), ("Quiet", None)}
        )

    def test_threads_and_the_owners_replies(self):
        toot = self.mastodon.respond(2, 1)
        self.mastodon.reply(3, 2, html="<p>Thanks</p>")
        self.mastodon.statuses["3"]["in_reply_to_account_id"] = toot["account"]["id"]
        self.mastodon.respond(4, 3, "cat")
        akismet = self.use_akismet(return_value=verdict())
        self.collect()
        owner = self.responses().get(content="Thanks")
        bob, cat = (self.responses().get(author__name=name) for name in ("Bob", "Cat"))
        self.assertEqual((bob.parent, owner.parent, cat.parent), (None, bob, owner))
        self.assertEqual((owner.is_owner, bob.is_owner, owner.status), (True, False, "approved"))
        self.assertEqual(akismet.call_count, 2)

    def test_the_owners_thread_is_not_also_a_reply(self):
        self.mastodon.reply(2, 1, html="<p>More</p>", minutes_ago=30)
        self.mastodon.respond(3, 2)
        self.mastodon.statuses["1"]["replies_count"] = 1
        self.collect()
        self.assertEqual(self.responses().get().author.name, "Bob")
        self.assertEqual(self.responses().get().social_post.remote_id, f"{HOST}/2")

    # Akismet

    def test_akismet_decides_and_doubt_waits(self):
        for number, (result, status) in enumerate(
            (
                (verdict(), "approved"),
                (verdict(True, "spam"), "spam"),
                (verdict(classification="error"), "pending"),
                (AkismetError("down"), "pending"),
            ),
            start=2,
        ):
            with self.subTest(status):
                akismet = self.use_akismet(side_effect=[result])
                self.mastodon.respond(number, 1, html=f"<p>{number}</p>")
                self.collect()
                self.assertEqual(self.responses().get(content=str(number)).status, status)
                self.assertEqual(akismet.call_args.args[0]["blog"], "https://blog.example/")

    def test_edited_reply_is_checked_again(self):
        akismet = self.use_akismet(side_effect=[verdict(), verdict(True, "spam")])
        self.mastodon.respond(2, 1)
        self.collect()
        later()
        self.collect()
        self.assertEqual(akismet.call_count, 1)
        self.mastodon.statuses["2"]["content"] = "<p>Buy pills</p>"
        later()
        self.collect()
        reply = self.responses().get()
        self.assertEqual((reply.content, reply.status), ("Buy pills", "spam"))

    def test_akismet_errors_are_not_mistaken_for_ham(self):
        with override_settings(AKISMET_API_KEY="key"), patch("blog.comments.requests.post") as post:
            post.return_value = MagicMock(status_code=200, text="invalid", headers={})
            self.assertEqual(check_comment({}).classification, "error")

    # going away

    def test_undone_like_and_deleted_reply_go(self):
        self.mastodon.like(1, "ann")
        self.mastodon.respond(2, 1)
        self.collect()
        self.mastodon.people.clear()
        del self.mastodon.statuses["2"]
        self.mastodon.statuses["1"].update(favourites_count=0, replies_count=0)
        self.collect()  # the counts changed, so it is read right away
        self.assertFalse(self.responses().exists())
        self.assertFalse(SocialAuthor.objects.exists())

    def test_removed_responses_stay_removed(self):
        self.mastodon.like(1, "ann")
        self.mastodon.respond(2, 1)
        self.collect()
        for response in self.responses():
            response.transition_to(Comment.DELETED)
        self.mastodon.statuses["2"]["content"] = "<p>Edited</p>"
        later()
        self.collect()
        self.assertEqual(set(self.responses().values_list("status", flat=True)), {"deleted"})

        # gone there and back again: nothing personal is kept meanwhile
        people, reply = dict(self.mastodon.people), self.mastodon.statuses.pop("2")
        self.mastodon.people.clear()
        later()
        self.collect()
        self.assertEqual(set(self.responses().values_list("content", "author", "url")), {("", None, "")})
        self.mastodon.people, self.mastodon.statuses["2"] = people, reply
        later()
        self.collect()
        self.assertEqual(set(self.responses().values_list("status", flat=True)), {"deleted"})

    def test_too_many_likes_to_read_removes_nobody(self):
        self.mastodon.like(1, "ann")
        self.collect()
        self.mastodon.people["favourites", "1"] = [self.mastodon.person("ben")]
        later()
        with patch("collectors.social.mastodon.MAX_PEOPLE", 1):
            self.collect()
        self.assertEqual(self.responses(kind="like").count(), 2)

    def test_failed_read_removes_nothing(self):
        self.mastodon.like(1, "ann")
        self.collect()
        later()
        with (
            patch.object(self.mastodon, "status_favourited_by", side_effect=MastodonAPIError("x", 500)),
            self.assertLogs("collectors.social.collect", "WARNING"),
        ):
            self.collect()
        self.assertEqual(self.responses().count(), 1)

    def test_deleted_post_is_not_read_again(self):
        self.collect()
        Post.objects.get().delete()
        self.mastodon.like(1, "ann")
        later()
        self.collect()
        self.assertFalse(self.responses().exists())

    # volume

    def test_quiet_run_makes_two_requests(self):
        self.collect()
        self.mastodon.requests.clear()
        self.collect()
        self.assertEqual(self.mastodon.requests, ["statuses", "notifications"])

    def test_older_posts_are_read_less_often(self):
        self.collect()
        now, link = timezone.now(), SocialPost.objects.get()
        for age, wait in ((1, timedelta(hours=6)), (10, timedelta(days=1)), (100, timedelta(days=30))):
            SocialPost.objects.update(published_on=now - timedelta(days=age), next_sync_at=now)
            self.collect()
            link.refresh_from_db()
            self.assertAlmostEqual(link.next_sync_at, timezone.now() + wait, delta=timedelta(minutes=1))


class MastodonLibraryTests(SimpleTestCase):
    def test_lists_of_people_are_read_past_the_first_page(self):
        """Mastodon.py types this list as not paginatable, but it is."""

        def response(data, link=""):
            headers = {"Link": link} if link else {}
            return MagicMock(ok=True, status_code=200, headers=headers, json=lambda: data)

        def person(id):
            return {"id": id, "username": id, "acct": id, "display_name": "", "url": f"https://a.example/@{id}"}

        session = MagicMock()
        session.request.side_effect = [
            response([person("1")], f'<https://{HOST}/api/v1/statuses/5/favourited_by?max_id=9>; rel="next"'),
            response([person("2")]),
        ]
        client = MastodonClient.__new__(MastodonClient)
        client.host = HOST
        client.api = Mastodon(api_base_url=f"https://{HOST}", access_token="t", session=session)
        people, complete = client.people("status_favourited_by", "5", 2)
        self.assertEqual([person.author.handle for person in people], [f"@1@{HOST}", f"@2@{HOST}"])
        self.assertTrue(complete)


class BlueskyReactionTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_bluesky()
        self.bluesky.add("1", minutes_ago=60)

    def test_likes_and_threaded_replies(self):
        self.bluesky.like("1", "ann", displayName="Ann", avatar="https://cdn.example/img/avatar/plain/x")
        reply = self.bluesky.respond("2", at_uri("1"))
        self.bluesky.add("3", "Thanks", reply_to=reply["uri"], root=at_uri("1"))
        self.collect()
        like = SocialResponse.objects.get(kind="like")
        self.assertEqual(like.author.avatar_url, "https://cdn.example/img/avatar_thumbnail/plain/x")
        self.assertEqual(like.published_on.year, 2026)
        owner = SocialResponse.objects.get(is_owner=True)
        self.assertEqual((owner.content, owner.parent.author.handle), ("Thanks", "@bob.example"))

    def test_people_who_ask_not_to_be_shown_logged_out_are_not(self):
        hidden = [{"val": "!no-unauthenticated"}]
        self.bluesky.like("1", "ann", labels=hidden)
        self.bluesky.respond("2", at_uri("1"))["author"]["labels"] = hidden
        self.collect()
        self.assertFalse(SocialResponse.objects.exists())

    def test_replies_the_owner_hid_on_bluesky(self):
        reply = self.bluesky.respond("2", at_uri("1"))
        self.bluesky.threadgate = {"threadgate": {"record": {"hiddenReplies": [reply["uri"]]}}}
        self.collect()
        self.assertFalse(SocialResponse.objects.exists())

    def test_deleted_reply_goes_when_seen(self):
        reply = self.bluesky.respond("2", at_uri("1"))
        self.collect()
        self.assertTrue(SocialResponse.objects.exists())
        del self.bluesky.posts[reply["uri"]]
        self.bluesky.posts[at_uri("1")]["replyCount"] = 0
        self.collect()
        self.assertFalse(SocialResponse.objects.exists())

    def test_quiet_run_makes_one_request(self):
        self.collect()
        self.bluesky.requests.clear()
        self.collect()
        self.assertEqual(self.bluesky.requests, ["getAuthorFeed"])
        self.assertEqual(SocialPost.objects.get().remote_id, f"at://{DID}/app.bsky.feed.post/1")
