from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from blog import services
from blog.models import Post
from collectors.forge.digests import NOISE, last_finished_week, write_digests
from collectors.locks import only_one
from collectors.models import CollectorState, HiddenRepo
from collectors.tasks import write_weekly_digests
from projects.models import ForgeCommit, Project

from .forge import sha

MONDAY = date(2026, 12, 14)


class DigestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.todo = Project.objects.create(name="vTodo", family="vsuite", is_public=True, sort_order=1)
        self.pages = Project.objects.create(name="vPages", family="vsuite", is_public=True, sort_order=2)
        self.solo = Project.objects.create(name="Solo", is_public=True)

    def commit(self, project, n, subject="Work", when=datetime(2026, 12, 16, tzinfo=dt_timezone.utc)):
        url = f"https://git.example.org/{n}"
        return ForgeCommit.objects.create(project=project, sha=sha(n), subject=subject, authored_at=when, url=url)

    def test_one_post_per_family_and_per_project_without_one(self):
        self.commit(self.todo, 1, "Add *boards*")
        self.commit(self.pages, 2)
        self.commit(self.solo, 3)
        self.assertEqual(write_digests(MONDAY), {"created": 2})

        family = Post.objects.get(source_id="2026-12-14:vsuite")
        self.assertEqual((family.kind, family.source, family.project), ("digest", "digest", None))
        self.assertEqual((family.title, family.slug), ("vSuite: week of December 14, 2026", "vsuite-week-of-2026-12-14"))
        self.assertEqual(family.published_on, datetime(2026, 12, 21, 7, tzinfo=dt_timezone.utc))
        self.assertIn("### vTodo\n\n1 commit\n\n- Add \\*boards\\* ([0000000](https://git.example.org/1))", family.content)
        self.assertIn("### vPages", family.content)
        self.assertEqual(Post.objects.get(source_id=f"2026-12-14:project-{self.solo.pk}").project, self.solo)

    def test_long_weeks_are_cut(self):
        for n in range(13):
            self.commit(self.solo, n, f"Change {n}")
        write_digests(MONDAY)
        content = Post.objects.get().content
        self.assertIn("13 commits", content)
        self.assertIn("Change 9 ", content)
        self.assertNotIn("Change 10 ", content)
        self.assertTrue(content.endswith("- and 3 more"))

    def test_noise(self):
        for subject in (
            "", "Merge pull request #1 from a/b", "Merge branch 'main' into x", "Merge origin/dev into x",
            "Merge a into dev: resolve conflicts", "fixup! Add", "WIP",
            "Bump django from 5.1 to 5.2", "build(deps): bump x from 1 to 2", "chore(deps): update y",
        ):
            self.assertTrue(NOISE.match(subject), subject)
        for subject in (
            "Merge sort for tags", "Merge the two lists into one", "Add a thing", "Wipe the cache", "Bump the version",
            "fix: typo",
        ):
            self.assertFalse(NOISE.match(subject), subject)
        self.commit(self.solo, 1, "Merge branch 'x'")
        self.assertFalse(write_digests(MONDAY))
        self.assertFalse(Post.objects.exists())

    def test_private_and_hidden_projects_are_left_out(self):
        self.commit(self.todo, 1)
        self.commit(self.pages, 2)
        Project.objects.filter(pk=self.pages.pk).update(is_public=False)
        self.commit(self.solo, 3)
        HiddenRepo.objects.create(project=self.solo)
        write_digests(MONDAY)
        self.assertNotIn("vPages", Post.objects.get().content)

    def make_private(self, project):
        project.is_public = False
        project.save()

    def test_a_project_that_turns_private_leaves_published_digests(self):
        self.commit(self.todo, 1)
        self.commit(self.pages, 2)
        write_digests(MONDAY)
        self.make_private(self.pages)
        post = Post.objects.live().get()
        self.assertIn("vTodo", post.content)
        self.assertNotIn("vPages", post.content)

        self.make_private(self.todo)
        self.assertFalse(Post.objects.live().exists())

    def test_nothing_left_withdraws_the_digest(self):
        self.commit(self.todo, 1)
        self.commit(self.pages, 2)
        write_digests(MONDAY)
        ForgeCommit.objects.filter(project=self.todo).delete()
        self.make_private(self.pages)
        self.assertTrue(Post.objects.get().deleted)

    def test_an_edited_digest_becomes_a_draft_once(self):
        self.commit(self.todo, 1)
        self.commit(self.pages, 2)
        write_digests(MONDAY)
        post = Post.objects.get()
        post.content += "\n\nMine"
        post.save()
        published_on = post.published_on
        self.make_private(self.pages)
        post.refresh_from_db()
        self.assertIsNone(post.published_on)
        self.assertIn("Mine", post.content)

        post.published_on = published_on
        post.save()
        self.make_private(self.pages)
        self.assertTrue(Post.objects.live().exists())
        self.make_private(self.todo)
        self.assertFalse(Post.objects.live().exists())

    def test_late_commits_refresh_it_unless_edited_or_deleted_here(self):
        self.commit(self.todo, 1)
        self.commit(self.solo, 2)
        write_digests(MONDAY)
        self.commit(self.pages, 3)
        self.assertEqual(write_digests(MONDAY), {"updated": 1, "unchanged": 1})
        family = Post.objects.get(source_id="2026-12-14:vsuite")
        self.assertIn("vPages", family.content)
        self.assertIsNone(family.project)

        services.update_post(services.Actor(), family, replace={"content": ["Mine"]})
        Post.objects.exclude(pk=family.pk).delete()
        self.commit(self.todo, 4)
        self.commit(self.solo, 5)
        write_digests(MONDAY)
        self.assertEqual(Post.objects.get().content, "Mine")

    def test_changing_family_does_not_repeat_commits(self):
        self.commit(self.solo, 1)
        write_digests(MONDAY)
        Project.objects.filter(pk=self.solo.pk).update(family="vsuite")
        self.commit(self.todo, 2)
        write_digests(MONDAY)
        self.assertNotIn("Solo", Post.objects.get(source_id="2026-12-14:vsuite").content)

    @override_settings(TIME_ZONE="America/Denver")
    def test_weeks_follow_the_sites_time_zone(self):
        self.commit(self.solo, 1, "Sunday night", datetime(2026, 12, 21, 6, 59, tzinfo=dt_timezone.utc))
        self.commit(self.solo, 2, "Monday", datetime(2026, 12, 21, 7, 0, tzinfo=dt_timezone.utc))
        write_digests(MONDAY)
        post = Post.objects.get()
        self.assertIn("Sunday night", post.content)
        self.assertNotIn("Monday", post.content)
        self.assertEqual(post.published_on, datetime(2026, 12, 21, 14, tzinfo=dt_timezone.utc))

        for now, week in (
            (datetime(2026, 12, 21, 13, 59, tzinfo=dt_timezone.utc), MONDAY - timedelta(weeks=1)),
            (datetime(2026, 12, 21, 14, 0, tzinfo=dt_timezone.utc), MONDAY),
            (datetime(2026, 12, 28, 6, 0, tzinfo=dt_timezone.utc), MONDAY),
        ):
            with mock.patch("django.utils.timezone.now", return_value=now):
                self.assertEqual(last_finished_week(), week)

    def test_the_task_does_nothing_on_a_site_without_commits(self):
        write_weekly_digests()
        self.assertFalse(CollectorState.objects.exists())

    def test_the_task_writes_last_weeks_digest_and_never_overlaps(self):
        self.commit(self.solo, 1)
        now = datetime(2026, 12, 23, 7, tzinfo=dt_timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=now):
            with only_one("forge-digests", seconds=60):
                write_weekly_digests()
                self.assertFalse(Post.objects.exists())
            write_weekly_digests()
        self.assertEqual(Post.objects.get().source_id, f"2026-12-14:project-{self.solo.pk}")
        self.assertIsNotNone(CollectorState.objects.get(name="forge-digests").last_success_at)
