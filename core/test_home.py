"""The homepage's sections."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.template import Context, Template
from django.test import TestCase, override_settings
from django.utils import timezone

from blog.models import Post
from collectors.bench import Bench
from collectors.models import BenchSnapshot, ForgeRelease
from goals.models import Goal
from projects.models import ForgeCommit, Project
from strava_integration.models import StravaActivity

from .home import home_context
from .models import SiteConfiguration


class HomeTests(TestCase):
    def section(self, name):
        return home_context(SiteConfiguration.get_solo())[name]()

    def post(self, title, kind=Post.NOTE, ago=1, **fields):
        return Post.objects.create(
            title=title, content="x", kind=kind, published_on=timezone.now() - timedelta(minutes=ago), **fields
        )

    def commit(self, project, days=0, **fields):
        number = ForgeCommit.objects.count()
        return ForgeCommit.objects.create(
            project=project, sha=f"{number:040d}", authored_at=timezone.now() - timedelta(days=days), **fields
        )

    def test_an_empty_site_has_empty_sections(self):
        self.assertIsNone(self.section("bench"))
        self.assertIsNone(self.section("on_foot"))
        for name in ("project_cards", "release_radar", "lately", "goals"):
            self.assertEqual(self.section(name), [], name)
        self.assertEqual(self.section("articles_this_year"), 0)
        totals = self.section("project_totals")
        self.assertEqual((totals.projects, totals.commits, totals.pushed_this_month), (0, 0, 0))
        self.assertIsNone(self.client.get("/").context["live_commit"]())

    def test_a_theme_that_shows_none_of_it_runs_none_of_it(self):
        with self.assertNumQueries(0):
            home_context(SiteConfiguration())

    def test_project_cards(self):
        project = Project.objects.create(name="Shed", is_public=True)
        quiet = Project.objects.create(name="Quiet", is_public=True, sort_order=1)
        secret = Project.objects.create(name="Secret")
        for days in (0, 0, 21, 400):
            self.commit(project, days)
        self.commit(project, days=-5)  # a wrong clock
        self.commit(secret)
        ForgeRelease.objects.create(project=project, tag="v1", released_at=timezone.now() - timedelta(days=10))
        self.post("About it", Post.ARTICLE, project=project)
        self.post("Short", project=project)

        SiteConfiguration.get_solo()
        with self.assertNumQueries(7):  # one is the site's settings
            first, second = self.section("project_cards")
        self.assertEqual((first.project, first.url), (project, "/projects/shed/"))
        self.assertEqual((first.version.tag, first.commits_since), ("v1", 3))
        self.assertEqual((first.commit_count, first.recent_commits, first.write_ups), (4, 3, 1))
        self.assertEqual(len(first.sparkline), 14)
        self.assertEqual(max(bar.percent for bar in first.sparkline), 100)
        self.assertLessEqual(first.last_push, timezone.now())
        self.assertEqual((second.project, second.version, second.last_push), (quiet, None, None))
        self.assertEqual({bar.percent for bar in second.sparkline}, {0})
        totals = self.section("project_totals")
        self.assertEqual((totals.projects, totals.commits, totals.write_ups), (2, 3, 1))

    def test_release_radar_and_lately(self):
        project = Project.objects.create(name="Shed", is_public=True)
        secret = Project.objects.create(name="Secret")
        for number in range(6):
            self.post(f"Shed v{number}", Post.RELEASE, ago=number, project=project)
        self.post("Secret v9", Post.RELEASE, project=secret)
        self.post("By hand", Post.RELEASE, ago=0)
        self.assertEqual(
            [post.title for post in self.section("release_radar")],
            ["By hand", "Shed v0", "Shed v1", "Shed v2", "Shed v3"],
        )
        for number in range(7):
            self.post(f"n{number}", Post.PHOTO if number % 2 else Post.NOTE, ago=number)
        self.post("An article", Post.ARTICLE, ago=0)
        self.assertEqual([post.title for post in self.section("lately")], [f"n{n}" for n in range(6)])

        SiteConfiguration.objects.update(feed_placement={"photo": "hidden", "release": "hidden", "article": "hidden"})
        self.assertEqual(self.section("release_radar"), [])
        self.assertEqual([post.title for post in self.section("lately")], ["n0", "n2", "n4", "n6"])
        self.assertEqual(self.section("articles_this_year"), 0)

    def test_the_bench_needs_a_public_project_or_tasks(self):
        Project.objects.create(name="Shed", is_on_bench=True, bench_blurb="Walls")
        self.assertIsNone(self.section("bench"))
        Project.objects.update(is_public=True)
        bench = self.section("bench")
        self.assertEqual((bench.project.bench_blurb, bench.snapshot), ("Walls", None))

    def test_the_bench_shows_whichever_part_there_is(self):
        template = (
            "{% if bench.project %}on {{ bench.project.name }}{% endif %}"
            "{% if bench.snapshot %}{{ bench.snapshot.done }}/{{ bench.snapshot.total }}{% endif %}"
        )
        project, tasks = Project(name="Shed"), BenchSnapshot(done=1, total=4)
        for bench, shown in (
            (None, ""), (Bench(project, None), "on Shed"), (Bench(None, tasks), "1/4"), (Bench(project, tasks), "on Shed1/4"),
        ):
            with mock.patch("core.home.current_bench", return_value=bench):
                context = home_context(SiteConfiguration.get_solo())
            self.assertEqual(Template(template).render(Context(context)), shown)

    def test_goals_are_the_active_ones(self):
        Goal.objects.create(title="Posts", mode="post_kinds", kinds=["note"], target=Decimal(2), year=timezone.now().year)
        Goal.objects.create(title="Old", target=Decimal(2), year=2020, is_active=False)
        self.post("One", ago=0)
        self.assertEqual([progress.summary for progress in self.section("goals")], ["1 / 2"])

    @override_settings(TIME_ZONE="America/Denver")
    def test_on_foot_is_this_month_in_the_sites_units(self):
        now = timezone.now()
        for number, (kind, meters) in enumerate([("Run", 10000), ("Run", 5000), ("Hike", 3000), ("Ride", 40000)]):
            StravaActivity.objects.create(
                post=self.post(f"{kind} {number}", Post.ACTIVITY, ago=0),
                strava_activity_id=str(number),
                started_at=now,
                distance_m=meters,
                moving_time_s=1800,
                activity_type=kind,
            )
        month = self.section("on_foot")
        self.assertEqual((month.count, month.distance, month.unit, month.moving_time), (3, "11.2", "mi", "1:30"))
        self.assertEqual([(kind.count, kind.label) for kind in month.types], [(2, "runs"), (1, "hike")])
        self.assertEqual((month.longest.title, month.longest.distance), ("Run 0", "6.2 mi"))
        self.assertEqual(max(bar.percent for bar in month.bars), 100)
        SiteConfiguration.objects.update(activity_units="metric")
        self.assertEqual((self.section("on_foot").distance, self.section("on_foot").unit), ("18.0", "km"))
        SiteConfiguration.objects.update(feed_placement={"activity": "hidden"})
        self.assertIsNone(self.section("on_foot"))

    def test_the_live_commit_is_public(self):
        project = Project.objects.create(name="Shed", is_public=True)
        self.commit(project, days=2, subject="Mine")
        self.commit(Project.objects.create(name="Secret"), subject="Hidden")
        self.assertEqual(self.client.get("/").context["live_commit"]().subject, "Mine")


class ReleaseOfAPrivateProjectTests(TestCase):
    def test_it_goes_out_of_sight_with_its_project(self):
        project = Project.objects.create(name="Shed", is_public=True)
        posts = [
            Post.objects.create(title=f"Shed {kind}", slug=kind, content="x", kind=kind, project=project, published_on=timezone.now())
            for kind in (Post.RELEASE, Post.DIGEST, Post.NOTE)
        ]
        self.assertEqual(Post.objects.live().count(), 3)
        project.is_public = False
        project.save()

        self.assertEqual([post.kind for post in Post.objects.live()], [Post.NOTE])
        self.assertEqual([Post.objects.get(pk=post.pk).is_live() for post in posts], [False, False, True])
        self.assertEqual(self.client.get("/blog/post/release/").status_code, 404)
        self.assertNotContains(self.client.get("/blog/feed/?all=1"), "Shed release")
        self.assertNotContains(self.client.get("/sitemap.xml"), "/release/")
