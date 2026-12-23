from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from blog.models import Post
from collectors.unwritten import BUSY_COMMITS, unwritten_weeks
from core.test_themes import ThemeStorageMixin
from core.test_utils import install_pages_theme
from projects.models import ForgeCommit, Project

from .forge import sha

NOW = datetime(2026, 12, 22, 12, tzinfo=dt_timezone.utc)  # a Tuesday
MONDAY = date(2026, 12, 14)
IN_WEEK = datetime(2026, 12, 16, 12, tzinfo=dt_timezone.utc)


class UnwrittenTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.shed = Project.objects.create(name="Shed", is_public=True)

    def commits(self, project, count, when=IN_WEEK, subject="Add *a* wall"):
        start = ForgeCommit.objects.count()
        for n in range(start, start + count):
            ForgeCommit.objects.create(project=project, sha=sha(n), subject=subject, authored_at=when)

    def weeks(self):
        return [(item.project.name, item.week, item.commit_count) for item in unwritten_weeks(Project.objects.all())]

    def post(self, when, **fields):
        return Post.objects.create(**{"title": "x", "content": "x", "kind": "note", "project": self.shed} | fields, published_on=when)

    def test_what_a_busy_week_is(self):
        self.commits(self.shed, BUSY_COMMITS - 1)
        self.commits(self.shed, 5, subject="Merge branch 'x'")
        self.commits(self.shed, BUSY_COMMITS, when=NOW)  # this week isn't over
        self.commits(self.shed, BUSY_COMMITS, when=NOW - timedelta(weeks=10))
        self.commits(Project.objects.create(name="Secret"), 20)
        self.assertEqual(self.weeks(), [])
        self.commits(self.shed, 1)
        with self.assertNumQueries(4):
            self.assertEqual(self.weeks(), [("Shed", MONDAY, BUSY_COMMITS)])

    def test_the_newest_week_and_the_busiest_project_first(self):
        barn = Project.objects.create(name="Barn", is_public=True)
        self.commits(self.shed, 30, when=IN_WEEK - timedelta(weeks=2))
        self.commits(self.shed, 8)
        self.commits(barn, 9, when=IN_WEEK - timedelta(weeks=1))
        self.assertEqual(self.weeks(), [("Barn", date(2026, 12, 7), 9), ("Shed", MONDAY, 8)])

    def test_what_counts_as_written(self):
        self.commits(self.shed, 8)
        for fields in (
            {"when": None},
            {"when": NOW, "deleted": True},
            {"when": NOW, "kind": "release"},
            {"when": NOW, "project": None},
            {"when": IN_WEEK - timedelta(days=5)},
        ):
            self.post(**fields)
            self.assertEqual(len(self.weeks()), 1, fields)
        self.post(NOW + timedelta(days=3), kind="article")
        self.assertEqual(self.weeks(), [])

    def test_only_staff_see_it(self):
        install_pages_theme(templates={"projects/detail.html": "{% if unwritten %}Unwritten{% endif %}"})
        self.commits(self.shed, 8)
        url = self.shed.get_absolute_url()
        self.assertNotContains(self.client.get(url), "Unwritten")
        users = get_user_model().objects
        self.client.force_login(users.create_user(username="reader"))
        self.assertNotContains(self.client.get(url), "Unwritten")
        self.client.force_login(users.create_user(username="owner", is_staff=True))
        self.assertContains(self.client.get(url), "Unwritten")
        self.assertContains(self.client.get("/admin/"), "Draft it")

    def test_the_draft_has_the_project_and_offers_the_weeks_commits(self):
        self.commits(self.shed, 8)
        self.commits(self.shed, 1, subject="Merge branch 'x'")
        self.commits(self.shed, 1, subject="Another week", when=NOW)
        (item,) = unwritten_weeks([self.shed])
        self.assertEqual(item.draft_url, "/admin/posts/new/?project=shed&week=2026-12-14")
        self.assertNotEqual(self.client.get(item.draft_url).status_code, 200)

        self.client.force_login(get_user_model().objects.create_user(username="owner", is_staff=True))
        response = self.client.get(item.draft_url)
        form = response.context["form"]
        self.assertEqual((form["kind"].value(), form["project"].value()), ("article", self.shed.pk))
        self.assertEqual(response.context["data"]["week"], "2026-12-14")
        found = self.client.get("/admin/write/commits/", {"project": self.shed.pk, "week": "2026-12-14"}).json()
        self.assertEqual(found["label"], "Week of Dec 14")
        self.assertEqual(found["commits"], [{"subject": "Add *a* wall", "markdown": "- Add \\*a\\* wall"}] * 8)
        self.assertContains(response, f'<option value="{self.shed.pk}" selected>')
        self.assertFalse(Post.objects.exists())

        for query in ("project=shed&week=soon", "project=shed&week=0001-01-01", "project=shed&week=9999-12-31", "project=no&week=2026-12-14", ""):
            response = self.client.get(f"/admin/posts/new/?{query}")
            self.assertEqual(response.status_code, 200, query)
            self.assertFalse(response.context["form"]["content"].value(), query)
