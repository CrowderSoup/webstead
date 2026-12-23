from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.test import SimpleTestCase
from django.utils import timezone

from blog import services
from blog.models import Post
from collectors.models import CollectedPost, CollectorState, SocialPost
from collectors.social import images
from collectors.social.tasks import collect_social
from mastodon_integration.models import MastodonPost
from micropub.tasks import publish_due_posts

from .base import HOST, PNG, FakeMastodon, SocialTestCase


class MastodonPostTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_mastodon()

    def only_post(self):
        return Post.objects.get()

    def test_note_is_published_with_its_own_date_and_source(self):
        status = self.mastodon.add(1, "<p>Hello #Cats</p>", minutes_ago=90, tags=[{"name": "Cats"}])

        self.assertTrue(self.poll())

        post = self.only_post()
        self.assertEqual((post.kind, post.title, post.content), ("note", "Hello #Cats", "Hello #Cats"))
        self.assertEqual(post.published_on, status["created_at"])
        self.assertEqual((post.source, post.source_id), ("mastodon", f"{HOST}/1"))
        self.assertEqual(post.source_url, f"https://{HOST}/@alice/1")
        self.assertEqual(post.slug, f"note-{int(status['created_at'].timestamp())}")
        self.assertEqual(post.author, self.owner)
        self.assertEqual([tag.tag for tag in post.tags.all()], ["cats"])
        self.assertTrue(post.is_live())

    def test_sends_no_webmentions_now_or_later(self):
        self.mastodon.add(1, '<p><a href="https://other.example/post">other.example</a></p>')
        self.poll()
        post = self.only_post()
        self.assertIsNotNone(post.went_live_at)
        with self.captureOnCommitCallbacks(execute=True):
            services.update_post(services.Actor(user=self.owner), post, replace={"content": ["https://b.example"]})
        publish_due_posts()

        self.webmentions.assert_not_called()

    def test_polling_again_adds_nothing(self):
        self.mastodon.add(1)
        self.poll()
        self.poll()
        self.assertEqual(Post.objects.count(), 1)

    def test_first_run_imports_nothing_old(self):
        CollectorState.objects.all().delete()
        self.mastodon.add(1, minutes_ago=5)
        self.poll()
        self.assertFalse(Post.objects.exists())
        self.mastodon.add(2)
        self.poll()
        self.assertEqual(self.only_post().source_id, f"{HOST}/2")

    def test_skips_boosts_replies_to_others_and_private_posts(self):
        self.mastodon.add(1, reblog={"id": "99"})
        self.mastodon.add(2, in_reply_to_id="98", in_reply_to_account_id="77")
        self.mastodon.add(3, visibility="private")
        self.mastodon.add(4, visibility="direct")
        self.mastodon.reply(5, 2)  # the owner again, in someone else's thread
        self.mastodon.add(6, "<p>Quiet</p>", visibility="unlisted")
        self.poll()
        self.assertEqual(self.only_post().content, "Quiet")

    def test_deleted_here_never_comes_back(self):
        self.mastodon.add(1)
        self.mastodon.add(2)
        self.poll()
        soft, hard = Post.objects.order_by("source_id")
        for post in (soft, hard):
            services.delete_post(services.Actor(user=self.owner), post)
        self.client.force_login(self.owner)
        self.client.post(reverse("site_admin:post_permanent_delete", kwargs={"slug": hard.slug}))
        self.mastodon.statuses["1"]["content"] = "<p>Edited</p>"
        self.mastodon.statuses["2"]["content"] = "<p>Edited</p>"
        self.mastodon.reply(3, 2)

        self.assertTrue(self.poll())

        soft.refresh_from_db()
        self.assertEqual((soft.deleted, soft.content), (True, "Hello"))
        self.assertEqual(Post.objects.count(), 1)

    # threads

    def test_thread_becomes_one_post(self):
        self.mastodon.add(1, "<p>One</p>", minutes_ago=30, tags=[{"name": "a"}])
        self.mastodon.reply(2, 1, html="<p>Two</p>", minutes_ago=20, tags=[{"name": "b"}])
        self.poll()
        self.assertEqual(self.only_post().content, "One\n\nTwo")

        self.mastodon.reply(3, 2, html="<p>Three</p>")
        self.poll()

        post = self.only_post()
        self.assertEqual((post.title, post.content), ("One", "One\n\nTwo\n\nThree"))
        self.assertEqual(sorted(tag.tag for tag in post.tags.all()), ["a", "b"])

    def test_late_addition_to_a_thread_is_its_own_post(self):
        self.mastodon.add(1, "<p>One</p>", minutes_ago=26 * 60)
        self.mastodon.reply(2, 1, html="<p>Two</p>")
        self.poll()
        self.assertEqual(sorted(Post.objects.values_list("content", flat=True)), ["One", "Two"])

    def test_addition_to_a_post_edited_here_is_its_own_post(self):
        self.mastodon.add(1, "<p>One</p>", minutes_ago=10)
        self.poll()
        Post.objects.update(content="Mine now")
        self.mastodon.reply(2, 1, html="<p>Two</p>")
        self.poll()
        self.assertEqual(sorted(Post.objects.values_list("content", flat=True)), ["Mine now", "Two"])

    # edits and deletions on Mastodon

    def test_edit_updates_the_post_and_can_be_undone(self):
        self.mastodon.add(1)
        self.poll()
        self.mastodon.statuses["1"]["content"] = "<p>Hello again</p>"
        self.poll()
        post = self.only_post()
        self.assertEqual((post.title, post.content), ("Hello again", "Hello again"))
        self.assertEqual(post.revisions.first().snapshot["content"], "Hello")
        self.webmentions.assert_not_called()

    def test_local_edits_win(self):
        for change in ({"content": ["Mine"]}, {"name": ["Mine"]}):
            with self.subTest(change):
                for model in (SocialPost, CollectedPost, Post):
                    model.objects.all().delete()
                self.mastodon.add(1)
                self.poll()
                post = self.only_post()
                services.update_post(services.Actor(user=self.owner), post, replace=change)
                before = (post.title, post.content)
                self.mastodon.statuses["1"]["content"] = "<p>Theirs</p>"
                self.poll()
                del self.mastodon.statuses["1"]
                self.poll()
                post.refresh_from_db()
                self.assertEqual((post.title, post.content, post.deleted), (*before, False))

    def test_tags_are_the_owners_but_new_ones_are_added(self):
        self.mastodon.add(1, tags=[{"name": "a"}, {"name": "b"}])
        self.poll()
        services.update_post(services.Actor(), self.only_post(), replace={"category": ["a", "mine"]})
        self.mastodon.statuses["1"].update(content="<p>New</p>", tags=[{"name": "a"}, {"name": "b"}, {"name": "c"}])
        self.poll()
        post = self.only_post()
        self.assertEqual(post.content, "New")
        self.assertEqual(sorted(tag.tag for tag in post.tags.all()), ["a", "c", "mine"])

    def test_changed_line_endings_are_not_a_local_edit(self):
        self.mastodon.add(1, "<p>a</p><p>b</p>")
        self.poll()
        Post.objects.update(content="a\r\n\r\nb\r\n")
        self.mastodon.statuses["1"]["content"] = "<p>c</p>"
        self.poll()
        self.assertEqual(self.only_post().content, "c")

    def test_recent_deletion_is_followed_and_can_be_undone(self):
        self.mastodon.add(1)
        self.mastodon.add(2, minutes_ago=60)
        self.poll()
        del self.mastodon.statuses["1"]
        self.poll()
        post = Post.objects.get(source_id=f"{HOST}/1")
        self.assertTrue(post.deleted)
        self.assertFalse(Post.objects.get(source_id=f"{HOST}/2").deleted)

        services.undelete_post(services.Actor(user=self.owner), post)
        self.poll()
        post.refresh_from_db()
        self.assertFalse(post.deleted)

    def test_old_deletion_keeps_the_post(self):
        self.mastodon.add(1)
        self.mastodon.add(2, minutes_ago=60 * 24 * 30)
        self.poll()
        SocialPost.objects.update(published_on=timezone.now() - timedelta(days=20))
        del self.mastodon.statuses["1"]
        self.poll()
        self.assertFalse(self.only_post().deleted)
        self.assertIsNotNone(SocialPost.objects.get().gone_at)

    def test_missing_from_the_list_but_still_there_is_kept(self):
        self.mastodon.add(1)
        self.mastodon.add(2, minutes_ago=60)
        self.poll()
        with patch.object(FakeMastodon, "account_statuses", lambda *a, **k: [self.mastodon.statuses["2"]]):
            self.poll()
        self.assertFalse(Post.objects.filter(deleted=True).exists())

    def test_many_deletions_at_once_change_nothing(self):
        self.mastodon.add(100, minutes_ago=60)
        for number in range(6):
            self.mastodon.add(number)
        self.poll()
        for number in range(6):
            del self.mastodon.statuses[str(number)]
        self.failing_poll()
        self.assertFalse(Post.objects.filter(deleted=True).exists())
        self.assertIn("nothing was deleted", CollectorState.objects.get(name="mastodon").last_error)

    def test_deleting_part_of_a_thread_drops_that_part(self):
        self.mastodon.add(1, "<p>One</p>", minutes_ago=2)
        self.mastodon.reply(2, 1, html="<p>Two</p>")
        self.mastodon.add(3, minutes_ago=60)
        self.poll()
        del self.mastodon.statuses["2"]
        self.poll()
        self.assertEqual(Post.objects.get(source_id=f"{HOST}/1").content, "One")

    # what's in a toot

    def test_images_make_a_photo_post(self):
        long_alt = "word " * 100
        self.mastodon.add(
            1,
            "",
            media_attachments=[
                {"id": "7", "type": "image", "url": "https://files.example/7.png", "description": "A cat"},
                {"id": "8", "type": "image", "url": "https://files.example/8.png", "description": long_alt},
            ],
        )
        self.poll()
        self.poll()

        post = self.only_post()
        self.assertEqual((post.kind, post.content), ("photo", ""))
        self.assertTrue(post.title.startswith("Photo from "))
        cat, wordy = [attachment.asset for attachment in post.photo_attachments]
        self.assertEqual((cat.alt_text, cat.caption, cat.owner), ("A cat", "", self.owner))
        self.assertEqual(len(wordy.alt_text), 255)
        self.assertEqual(wordy.caption, long_alt)
        self.assertEqual(self.download.call_count, 2)

    def test_failed_image_is_tried_again_a_few_times(self):
        self.download.side_effect = None
        self.download.return_value = None
        media = [{"id": "7", "type": "image", "url": "https://files.example/7.png", "description": ""}]
        self.mastodon.add(1, media_attachments=media)
        with self.assertLogs("collectors.social.images", "WARNING"):
            for _ in range(images.MAX_TRIES + 2):
                self.poll()
        self.assertEqual(self.download.call_count, images.MAX_TRIES)
        post = self.only_post()
        self.assertEqual((post.content, post.attachments.count()), ("Hello", 0))

    def test_edited_images(self):
        first = {"id": "7", "type": "image", "url": "https://files.example/7.png", "description": "Old"}
        second = {"id": "8", "type": "image", "url": "https://files.example/8.png", "description": ""}
        status = self.mastodon.add(1, media_attachments=[first])
        self.poll()
        status["media_attachments"] = [{**first, "description": "New"}, second]
        self.poll()
        self.assertEqual([a.asset.alt_text for a in self.only_post().photo_attachments], ["New", ""])
        status["media_attachments"] = []
        self.poll()
        post = self.only_post()
        self.assertEqual((post.kind, post.attachments.count()), ("note", 0))

    def test_content_warning_poll_video_audio_quote_and_emoji(self):
        self.mastodon.add(
            1,
            "<p>Look :blobcat:</p>",
            spoiler_text="Spiders *big*",
            poll={"options": [{"title": "# Yes"}, {"title": "No"}]},
            media_attachments=[
                {"id": "1", "type": "video", "url": "https://f.example/v.mp4", "preview_url": "https://f.example/v.png",
                 "description": "A video"},
                {"id": "2", "type": "audio", "url": "https://f.example/a.mp3", "preview_url": "https://f.example/a.png"},
            ],
            quote={"state": "accepted", "quoted_status": {"url": "https://q.example/@bob/5", "account": {"acct": "bob@q.example"}}},
        )
        self.poll()
        post = self.only_post()
        here = f"https://{HOST}/@alice/1"
        self.assertEqual(post.title, "Spiders *big*")
        self.assertEqual(
            post.content.split("\n\n"),
            [
                "**Content warning:** Spiders \\*big\\*",
                "Look :blobcat:",
                "- \\# Yes\n- No",
                f"[See the poll on Mastodon]({here})",
                f"[Watch the video on Mastodon]({here})",
                f"[Listen to the audio on Mastodon]({here})",
                "Quoting [@bob@q.example](https://q.example/@bob/5)",
            ],
        )
        self.assertEqual(self.download.call_args.args[0], "https://f.example/v.png")

    # toots Webstead made itself

    def test_toots_of_blog_posts_are_not_imported_even_after_the_post_is_gone(self):
        kept = Post.objects.create(title="Kept", slug="kept", content="x")
        gone = Post.objects.create(title="Gone", slug="gone", content="x")
        MastodonPost.objects.create(post=kept, mastodon_id="1", mastodon_url=f"https://{HOST}/@alice/1")
        MastodonPost.objects.create(post=gone, mastodon_id="2", mastodon_url=f"https://{HOST}/@alice/2")
        self.poll()
        gone.delete()
        self.assertFalse(MastodonPost.objects.filter(mastodon_id="2").exists())
        self.mastodon.add(1)
        self.mastodon.add(2)
        self.mastodon.reply(3, 1)
        self.poll()
        self.assertEqual(self.only_post(), kept)

    def test_toot_that_ends_with_a_blog_post_is_linked_or_skipped(self):
        post = Post.objects.create(title="Here", slug="here", content="x")
        toot = '<p>Title</p><p><a href="https://blog.example/blog/post/{}/">blog.example</a></p>'
        self.mastodon.add(1, toot.format("here"))
        self.mastodon.add(2, toot.format("long-gone"))
        self.mastodon.add(3, toot.format("here").replace("</p>", "</p><p>is why I like cats</p>"))
        self.poll()
        self.assertEqual(SocialPost.objects.get(role="syndicated").post, post)
        self.assertEqual(Post.objects.exclude(pk=post.pk).get().source_id, f"{HOST}/3")

    # running

    def test_one_bad_post_does_not_hold_up_the_others(self):
        self.mastodon.add(1, "<p>Bad</p>", minutes_ago=5)
        self.mastodon.add(2, "<p>Good</p>")
        real = services.create_post
        before = CollectorState.objects.get(name="mastodon").cursor

        def create(*args, **kwargs):
            if kwargs["content"] == "Bad":
                raise ValueError("no")
            return real(*args, **kwargs)

        with patch("blog.services.create_post", create):
            self.failing_poll()
        self.assertEqual(self.only_post().content, "Good")
        self.assertEqual(CollectorState.objects.get(name="mastodon").cursor, before)
        self.poll()
        self.assertEqual(Post.objects.count(), 2)

    def test_task_does_nothing_while_another_run_holds_the_lock(self):
        from collectors.locks import only_one
        from collectors.social.collect import LOCK

        self.mastodon.add(1)
        with only_one(**LOCK):
            collect_social()
            self.assertFalse(Post.objects.exists())
        collect_social()
        self.assertEqual(Post.objects.count(), 1)

    def test_errors_do_not_repeat_what_the_server_said(self):
        from mastodon import MastodonUnauthorizedError

        error = MastodonUnauthorizedError("Mastodon API returned error", 401, "Unauthorized", "token secret-token")
        with patch.object(FakeMastodon, "account_statuses", side_effect=error):
            self.failing_poll()
        self.assertEqual(
            CollectorState.objects.get(name="mastodon").last_error,
            "SocialError: Mastodon request failed: MastodonUnauthorizedError 401",
        )


class NothingConnectedTests(SocialTestCase):
    def test_does_and_records_nothing(self):
        collect_social()
        self.assertFalse(CollectorState.objects.exists())


class DownloadTests(SimpleTestCase):
    def fetch(self, data, max_bytes=100):
        with patch("collectors.social.images.safe_urlopen") as opened:
            opened.return_value.__enter__.return_value.read.side_effect = lambda size: data[:size]
            return images.download("https://files.example/x.svg", max_bytes)

    def test_goes_by_content_not_name(self):
        self.assertEqual(self.fetch(PNG).name, "image.png")
        self.assertIsNone(self.fetch(b"<svg onload='alert(1)'/>"))

    def test_too_large(self):
        self.assertIsNone(self.fetch(PNG + b"0" * 100))

    def test_private_address(self):
        self.assertIsNone(images.download("http://127.0.0.1/x.png"))
