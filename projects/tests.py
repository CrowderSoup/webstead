from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from . import stats
from .models import ForgeCommit, Project

UTC = dt_timezone.utc


def make_commit(project, authored_at, sha=None, **kwargs):
    sha = sha or f"{ForgeCommit.objects.count():040d}"
    return ForgeCommit.objects.create(project=project, sha=sha, authored_at=authored_at, **kwargs)


class ProjectModelTests(TestCase):
    def test_a_new_project_is_private_and_gets_a_unique_slug(self):
        first = Project.objects.create(name="vTodo")
        second = Project.objects.create(name="vTodo")
        self.assertFalse(first.is_public)
        self.assertEqual((first.slug, second.slug), ("vtodo", "vtodo-2"))
        self.assertEqual(list(Project.objects.public()), [])

    def test_the_database_allows_one_project_on_the_bench(self):
        Project.objects.create(name="A", is_on_bench=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Project.objects.create(name="B", is_on_bench=True)

    def test_put_on_bench_swaps(self):
        old = Project.objects.create(name="A", is_on_bench=True)
        new = Project.objects.create(name="B")
        self.assertEqual(new.put_on_bench(), old)
        self.assertIsNone(new.put_on_bench())
        self.assertEqual(Project.objects.on_bench(), new)
        self.assertIsNone(Project.objects.public().on_bench())
        new.take_off_bench()
        self.assertIsNone(Project.objects.on_bench())

    def test_public_related_leaves_out_private_projects(self):
        project = Project.objects.create(name="A", is_public=True)
        shown = Project.objects.create(name="B", is_public=True)
        project.related_projects.add(shown, Project.objects.create(name="Secret"))
        self.assertEqual(list(project.public_related()), [shown])

    def test_validation(self):
        for bad in (
            {"stack": "Go"},
            {"stack": [""]},
            {"color": "red"},
            {"forge": "github"},
            {"repo_name": "a/b"},
            {"forge": "github", "repo_name": "nope"},
        ):
            with self.subTest(bad), self.assertRaises(ValidationError):
                Project(name="A", **bad).full_clean()
        Project(name="A", stack=["Go"], color="#d56b30", forge="github", repo_name="a/b").full_clean()

    def test_repo_names_are_unique_per_forge_ignoring_case(self):
        Project.objects.create(name="A", forge="github", repo_name="Me/Repo")
        Project.objects.create(name="B", forge="forgejo", repo_name="me/repo")
        with self.assertRaises(ValidationError):
            Project(name="C", forge="github", repo_name="me/repo").full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Project.objects.create(name="C", forge="github", repo_name="me/repo")


class MatchRepoTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="A", forge="github", repo_name="Me/old")

    def match(self, *args):
        return Project.objects.match_repo(*args)

    def test_a_name_match_learns_the_id_and_then_follows_a_rename(self):
        self.assertEqual(self.match("github", "me/OLD", 7), self.project)
        self.assertEqual(self.match("github", "me/new", 7), self.project)
        self.project.refresh_from_db()
        self.assertEqual((self.project.repo_id, self.project.repo_name), ("7", "me/new"))

    def test_another_repo_reusing_the_name_does_not_match(self):
        self.match("github", "me/old", 7)
        self.assertIsNone(self.match("github", "me/old", 8))

    def test_other_forges_and_unknown_or_blank_repos_do_not_match(self):
        Project.objects.create(name="No repo")
        self.assertIsNone(self.match("forgejo", "me/old", 7))
        self.assertIsNone(self.match("github", "me/other"))
        self.assertIsNone(self.match("github", ""))

    def test_a_rename_onto_a_name_another_project_holds_keeps_the_old_name(self):
        self.match("github", "me/old", 7)
        Project.objects.create(name="B", forge="github", repo_name="me/new")
        self.assertEqual(self.match("github", "me/new", 7), self.project)
        self.project.refresh_from_db()
        self.assertEqual(self.project.repo_name, "me/old")


class ForgeCommitTests(TestCase):
    def test_only_the_first_line_of_the_message_is_kept(self):
        project = Project.objects.create(name="A")
        commit = make_commit(project, timezone.now(), subject="Fix it\n\nPrivate details")
        self.assertEqual(commit.subject, "Fix it")
        self.assertEqual(len(ForgeCommit.subject_line("x" * 400)), 255)
        self.assertEqual(ForgeCommit.subject_line(""), "")

    def test_a_sha_is_unique_per_project(self):
        project = Project.objects.create(name="A")
        make_commit(project, timezone.now(), sha="abc")
        make_commit(Project.objects.create(name="B"), timezone.now(), sha="abc")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_commit(project, timezone.now(), sha="abc")


@override_settings(TIME_ZONE="America/Denver")
class StatsTests(TestCase):
    def setUp(self):
        # Tuesday 2026-12-15, 20:00 in Denver; already Wednesday in UTC.
        self.now = datetime(2026, 12, 16, 3, tzinfo=UTC)
        patcher = mock.patch("django.utils.timezone.now", return_value=self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.public = Project.objects.create(name="Public", is_public=True)
        self.private = Project.objects.create(name="Private")

    def test_daily_counts_bucket_in_the_site_time_zone_and_fill_zeros(self):
        make_commit(self.public, self.now)
        make_commit(self.public, datetime(2026, 12, 15, 6, 59, tzinfo=UTC))  # still Monday in Denver
        make_commit(self.public, datetime(2026, 12, 15, 7, 0, tzinfo=UTC))  # Tuesday
        days = stats.daily_counts()[self.public.pk]
        self.assertEqual(days[-1], (date(2026, 12, 15), 2))
        self.assertEqual(days[-2], (date(2026, 12, 14), 1))
        self.assertEqual(days[0].start, date(2026, 6, 22))
        self.assertEqual(len(days), 25 * 7 + 2)
        self.assertEqual(sum(day.count for day in days), 3)

    def test_weekly_counts_start_on_monday_across_a_dst_change(self):
        make_commit(self.public, datetime(2026, 11, 2, 6, 59, tzinfo=UTC))  # Sunday 23:59 MST
        make_commit(self.public, datetime(2026, 11, 2, 7, 0, tzinfo=UTC))  # Monday 00:00
        make_commit(self.public, datetime(2026, 9, 14, 5, 59, tzinfo=UTC))  # before the 14 weeks (MDT)
        weeks = stats.weekly_counts()[self.public.pk]
        self.assertEqual(len(weeks), 14)
        self.assertEqual((weeks[0].start, weeks[-1].start), (date(2026, 9, 14), date(2026, 12, 14)))
        self.assertEqual({w.start: w.count for w in weeks if w.count}, {date(2026, 10, 26): 1, date(2026, 11, 2): 1})

    def test_private_projects_only_appear_when_asked_for(self):
        make_commit(self.private, self.now)
        both = [self.public, self.private]
        self.assertIsNone(stats.latest_commit())
        self.assertEqual(set(stats.daily_counts()), {self.public.pk})
        self.assertEqual(set(stats.weekly_counts(both)), {self.public.pk})
        self.assertEqual(stats.counts_since({self.private: self.now - timedelta(days=1)}), {})
        self.assertEqual(list(stats.commits_in_week(date(2026, 12, 15))), [])

        self.assertEqual(stats.latest_commit(include_private=True).project, self.private)
        self.assertEqual(stats.daily_counts(both, include_private=True)[self.private.pk][-1].count, 1)
        self.assertEqual(set(stats.weekly_counts(include_private=True)), {self.public.pk, self.private.pk})
        self.assertEqual(
            stats.counts_since({self.private: self.now - timedelta(days=1)}, include_private=True),
            {self.private.pk: 1},
        )
        self.assertEqual(stats.commits_in_week(date(2026, 12, 15), include_private=True).count(), 1)

    def test_latest_commit_skips_future_dates(self):
        real = make_commit(self.public, self.now - timedelta(hours=1))
        make_commit(self.public, self.now + timedelta(days=900))
        with self.assertNumQueries(1):
            self.assertEqual(stats.latest_commit().project.name, "Public")
        self.assertEqual(stats.latest_commit(), real)

    def test_counts_since_uses_each_projects_own_date(self):
        other = Project.objects.create(name="Other", is_public=True)
        quiet = Project.objects.create(name="Quiet", is_public=True)
        for project in (self.public, other):
            for days in (1, 5):
                make_commit(project, self.now - timedelta(days=days))
        with self.assertNumQueries(1):
            counts = stats.counts_since(
                {
                    self.public: self.now - timedelta(days=3),
                    other: self.now - timedelta(days=9),
                    quiet: self.now,
                }
            )
        self.assertEqual(counts, {self.public.pk: 1, other.pk: 2, quiet.pk: 0})

    def test_commits_in_week_covers_monday_to_sunday(self):
        inside = [
            make_commit(self.public, datetime(2026, 12, 14, 7, tzinfo=UTC)),
            make_commit(self.public, datetime(2026, 12, 21, 6, 59, tzinfo=UTC)),
        ]
        make_commit(self.public, datetime(2026, 12, 14, 6, 59, tzinfo=UTC))
        make_commit(self.public, datetime(2026, 12, 21, 7, tzinfo=UTC))
        self.assertEqual(list(stats.commits_in_week(date(2026, 12, 20))), inside)

    def test_a_page_of_eleven_projects_takes_four_queries(self):
        for n in range(10):
            make_commit(Project.objects.create(name=f"P{n}", is_public=True), self.now)
        with self.assertNumQueries(4):
            projects = list(Project.objects.public())
            daily = stats.daily_counts(projects)
            weekly = stats.weekly_counts(projects)
            stats.latest_commit()
        self.assertEqual((len(projects), len(daily), len(weekly)), (11, 11, 11))
