from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from collectors.models import CollectorState, SkippedWriteUp
from collectors.unwritten import BUSY_COMMITS
from core.models import HCard
from projects.models import ForgeCommit, Project
from projects.stats import week_start

JSON = {"Accept": "application/json"}
MEMORY = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class TodayTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.url = reverse("site_admin:dashboard")

    def post(self, name, *args, **data):
        return self.client.post(reverse(f"site_admin:{name}", args=args), data, headers=JSON)

    def busy(self, project, weeks_ago):
        day = timezone.now() - timedelta(weeks=weeks_ago)
        ForgeCommit.objects.bulk_create(
            ForgeCommit(project=project, sha=f"{weeks_ago}-{n}", subject="Add soup", authored_at=day)
            for n in range(BUSY_COMMITS)
        )

    def test_opens_on_an_empty_site(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Nothing. Go make something.")
        self.assertNotContains(response, "Came in on its own")
        self.assertNotContains(response, "Everything is connected")

    def test_greets_by_name(self):
        HCard.objects.create(user=self.staff, name="Azure Paige")
        self.assertContains(self.client.get(self.url), ", Azure.")

    def test_quick_note_is_published(self):
        project = Project.objects.create(name="Soup")
        answer = self.post("quick_post", content="Hello", project="soup", action="publish").json()
        post = Post.objects.get()
        self.assertEqual((post.kind, post.content, post.project, post.author), ("note", "Hello", project, self.staff))
        self.assertTrue(post.is_live())
        self.assertEqual(answer["link"]["url"], post.get_absolute_url())

    def test_quick_note_can_be_a_draft(self):
        self.post("quick_post", content="Hello", action="draft")
        self.assertIsNone(Post.objects.get().published_on)

    @override_settings(STORAGES=MEMORY)
    def test_quick_photo_keeps_its_description(self):
        photo = SimpleUploadedFile("soup.png", b"png", content_type="image/png")
        self.post("quick_post", content="", photos=[photo], alts=["A bowl of soup"], action="publish")
        post = Post.objects.get()
        self.assertEqual(post.kind, Post.PHOTO)
        self.assertEqual([a.asset.alt_text for a in post.photo_attachments], ["A bowl of soup"])

    def test_quick_note_needs_something_and_only_takes_images(self):
        self.assertEqual(self.post("quick_post", content="  ").status_code, 400)
        script = SimpleUploadedFile("a.html", b"<script>", content_type="text/html")
        self.assertEqual(self.post("quick_post", content="x", photos=[script]).status_code, 400)
        self.assertEqual(self.post("quick_post", content="x", project="gone").status_code, 400)
        self.assertFalse(Post.objects.exists())

    def test_skipping_a_week_and_undoing_it(self):
        project = Project.objects.create(name="Soup", is_public=True)
        self.busy(project, 3)
        self.busy(project, 2)
        monday = week_start((timezone.localtime() - timedelta(weeks=2)).date())
        self.assertContains(self.client.get(self.url), "written about Soup")
        answer = self.post("skip_write_up", "soup", week=monday.isoformat()).json()
        # The older week doesn't take its place.
        self.assertNotContains(self.client.get(self.url), "written about Soup")
        self.post("skip_write_up", "soup", **answer["undo"]["fields"])
        self.assertContains(self.client.get(self.url), "written about Soup")

    def test_a_newer_busy_week_asks_again_after_a_skip(self):
        project = Project.objects.create(name="Soup", is_public=True)
        self.busy(project, 1)
        SkippedWriteUp.objects.create(project=project, through=week_start(timezone.localdate()) - timedelta(weeks=3))
        self.assertContains(self.client.get(self.url), "written about Soup")

    def test_skip_needs_a_real_date(self):
        Project.objects.create(name="Soup")
        self.assertEqual(self.post("skip_write_up", "soup", week="soon").status_code, 404)

    def test_collected_posts_show_and_can_be_removed_and_put_back(self):
        now = timezone.now()
        run = Post.objects.create(title="Run", slug="run", kind="activity", source="strava", published_on=now)
        Post.objects.create(title="By hand", slug="hand", kind="article", published_on=now)
        response = self.client.get(self.url)
        self.assertEqual([row["post"] for row in response.context["came_in"]], [run])
        answer = self.post("post_trash", "run").json()
        run.refresh_from_db()
        self.assertTrue(run.deleted)
        self.client.post(answer["undo"]["url"], answer["undo"]["fields"], headers=JSON)
        run.refresh_from_db()
        self.assertFalse(run.deleted)

    def test_a_broken_collector_needs_you(self):
        CollectorState.objects.create(name="mastodon", last_error="Timeout: slow")
        response = self.client.get(self.url)
        self.assertContains(response, "Mastodon isn't working")
        self.assertContains(response, "1 of 1 sources need a look")

    def test_actions_need_staff(self):
        Post.objects.create(title="Run", slug="run", published_on=timezone.now())
        self.client.force_login(get_user_model().objects.create_user("reader", password="x"))
        self.assertEqual(self.post("quick_post", content="x").status_code, 403)
        self.assertEqual(self.post("post_trash", "run").status_code, 403)
        self.assertEqual(Post.objects.filter(deleted=False).count(), 1)
