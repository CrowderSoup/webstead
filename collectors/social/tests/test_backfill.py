from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.utils import timezone

from blog.models import Post
from collectors.locks import only_one
from collectors.models import CollectedPost, SocialPost, SocialResponse
from collectors.social.collect import LOCK
from collectors.social.remote import SocialError
from mastodon_integration.models import MastodonPost

from .base import DID, HOST, SocialTestCase, at_uri

DAY = 24 * 60


class BackfillTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_mastodon()
        self.connect_bluesky()

    def run_command(self, *args):
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("backfill_social", *args, stdout=out)
        return out.getvalue()

    def fill(self):
        self.mastodon.add(1, "<p>Same on both</p>", minutes_ago=400 * DAY)
        self.mastodon.reply(2, 1, html="<p>And more</p>", minutes_ago=400 * DAY - 5)
        self.mastodon.add(3, "<p>Quiet</p>", minutes_ago=90 * DAY, visibility="private")
        self.mastodon.like(1, "ann")
        self.bluesky.add("1", "Same on both", minutes_ago=400 * DAY - 2)
        self.bluesky.add("2", "Only here", minutes_ago=50 * DAY)
        other = self.bluesky.add("9", did="did:plc:bob", minutes_ago=51 * DAY)
        self.bluesky.add("3", "Reply", reply_to=other["uri"], minutes_ago=50 * DAY)

    def test_dry_run_predicts_the_real_run_and_saves_nothing(self):
        self.fill()
        output = self.run_command("--dry-run")
        for line in (
            "1 imported as a post", "1 joined to the thread it continues", "1 same as a post from the other network",
            "1 not public", "1 reply to someone else", "Reactions would be read for 2 posts", "Nothing was saved",
        ):
            self.assertIn(line, output)
        self.assertEqual((Post.objects.count(), SocialPost.objects.count(), CollectedPost.objects.count()), (0, 0, 0))

        self.run_command()
        self.assertEqual(Post.objects.count(), 2)
        self.assertEqual(SocialResponse.objects.get().kind, "like")
        self.assertFalse(SocialPost.objects.filter(synced_at=None).exists())
        post = Post.objects.earliest("published_on")
        self.assertEqual((timezone.now() - post.published_on).days, 400)
        self.assertEqual(post.content, "Same on both\n\nAnd more")
        self.webmentions.assert_not_called()

    def test_running_again_adds_nothing_and_reads_nothing(self):
        self.fill()
        self.run_command()
        before = SocialPost.objects.count()
        self.mastodon.requests.clear()
        output = self.run_command()
        self.assertIn("already collected", output)
        self.assertEqual(SocialPost.objects.count(), before)
        self.assertEqual(set(self.mastodon.requests), {"statuses"})

    def test_deleted_posts_do_not_come_back(self):
        self.fill()
        self.run_command()
        Post.objects.all().delete()
        self.run_command()
        self.assertFalse(Post.objects.exists())

    def test_network_since_and_limit(self):
        self.fill()
        since = f"{timezone.now() - timedelta(days=100):%Y-%m-%d}"
        self.run_command("--network", "bluesky", "--since", since)
        self.assertEqual(Post.objects.get().source_id, at_uri("2", DID))
        self.run_command("--network", "mastodon", "--limit", "1")
        self.assertEqual(SocialPost.objects.filter(network="mastodon").get().remote_id, f"{HOST}/1")
        self.run_command("--network", "mastodon", "--limit", "1")
        self.assertEqual(SocialPost.objects.filter(network="mastodon").count(), 2)

    def test_reactions_to_old_toots_of_blog_posts(self):
        post = Post.objects.create(title="Old", slug="old", content="x")
        MastodonPost.objects.create(post=post, mastodon_id="5", mastodon_url=f"https://{HOST}/@alice/5")
        self.mastodon.add(5, minutes_ago=500 * DAY)
        self.mastodon.like(5, "ann")
        self.assertIn("Reactions would be read for 1 posts", self.run_command("--dry-run", "--network", "mastodon"))
        self.run_command()
        self.assertEqual(SocialResponse.objects.get().post, post)

    def test_stops_on_trouble_and_continues_later(self):
        for number in range(5):
            self.bluesky.add(str(number), f"Post {number}", minutes_ago=number * DAY)
        with (
            patch.object(self.bluesky, "getPostThread", side_effect=SocialError("Bluesky request failed: 500")) as get,
            self.assertRaisesRegex(CommandError, "3 failed: Bluesky request failed: 500"),
        ):
            self.run_command("--network", "bluesky")
        self.assertEqual(get.call_count, 3)
        self.assertIn("Read the reactions to 5 posts", self.run_command("--network", "bluesky"))

    def test_does_not_run_alongside_the_collector(self):
        with only_one(**LOCK), self.assertRaisesRegex(CommandError, "Try again"):
            self.run_command()

    def test_bad_arguments(self):
        for args in (["--since", "soon"], ["--limit", "0"]):
            with self.subTest(args), self.assertRaises(CommandError):
                self.run_command(*args)
