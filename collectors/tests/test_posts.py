from datetime import datetime, timezone as dt_timezone
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from blog import services
from blog.models import Post
from collectors import posts
from micropub.tasks import publish_due_posts
from projects.models import Project

DATE = datetime(2024, 3, 1, tzinfo=dt_timezone.utc)


class CollectPostTests(TestCase):
    def collect(self, content="Text", **changes):
        options = {"kind": Post.RELEASE, "title": "App v1", "published_on": DATE, **changes}
        return posts.collect_post(Post.GITHUB, "7:v1", content=content, **options)[0]

    def test_creates_once_then_follows_the_source(self):
        self.assertEqual(self.collect(), posts.CREATED)
        self.assertEqual(self.collect(), posts.UNCHANGED)
        self.assertEqual(self.collect("New text"), posts.UPDATED)
        post = Post.objects.get()
        self.assertEqual((post.content, post.published_on, post.source_id), ("New text", DATE, "7:v1"))

    def test_deleted_posts_stay_deleted(self):
        self.collect()
        services.delete_post(services.Actor(), Post.objects.get())
        self.assertEqual(self.collect("New"), posts.DELETED)
        self.assertTrue(Post.objects.get().deleted)

        Post.objects.get().delete()
        self.assertEqual(self.collect("New"), posts.DELETED)
        self.assertFalse(Post.objects.exists())

    def test_local_edits_win_until_they_are_undone(self):
        self.collect()
        post = Post.objects.get()
        services.update_post(services.Actor(), post, replace={"content": ["Mine"]})
        self.assertEqual(self.collect("New"), posts.EDITED)
        self.assertEqual(Post.objects.get().content, "Mine")

        services.update_post(services.Actor(), post, replace={"content": ["Text"]})
        self.assertEqual(self.collect("New"), posts.UPDATED)

    def test_moving_it_to_another_project_is_an_edit(self):
        self.collect()
        services.update_post(services.Actor(), Post.objects.get(), project=Project.objects.create(name="B"))
        self.assertEqual(self.collect("New"), posts.EDITED)

    def test_saving_without_changes_or_tagging_is_not_an_edit(self):
        self.collect("One\nTwo")
        post = Post.objects.get()
        services.update_post(services.Actor(), post, replace={"content": ["One\r\nTwo\r\n"], "category": ["x"]})
        self.assertEqual(self.collect("New"), posts.UPDATED)
        self.assertEqual(post.tags.count(), 1)

    def test_withdrawn_posts_can_come_back(self):
        self.collect()
        posts.withdraw_post(Post.GITHUB, "7:v1")
        self.assertTrue(Post.objects.get().deleted)
        self.assertEqual(self.collect(), posts.UPDATED)
        self.assertFalse(Post.objects.get().deleted)

    def test_edited_posts_are_not_withdrawn(self):
        self.collect()
        services.update_post(services.Actor(), Post.objects.get(), replace={"content": ["Mine"]})
        posts.withdraw_post(Post.GITHUB, "7:v1")
        self.assertFalse(Post.objects.get().deleted)

    def test_sends_no_webmentions(self):
        with mock.patch("micropub.tasks.dispatch_webmentions.delay") as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                self.collect("See https://other.example.org/")
                self.collect("See https://another.example.org/")
            publish_due_posts()
            with self.captureOnCommitCallbacks(execute=True):
                services.update_post(services.Actor(), Post.objects.get(), replace={"content": ["https://mine.example.org/"]})
            dispatch.assert_not_called()
            self.assertIsNotNone(Post.objects.get().went_live_at)
            with self.captureOnCommitCallbacks(execute=True):
                services.create_post(services.Actor(), kind=Post.NOTE, content="Mine", status="published", published_on=timezone.now())
            dispatch.assert_called_once()
