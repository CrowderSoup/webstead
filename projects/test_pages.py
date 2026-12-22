"""/projects/ and a project's page."""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from blog.models import Post
from collectors.forge.digests import write_digests
from collectors.models import ForgeRelease
from core.models import SiteConfiguration
from core.test_themes import ThemeStorageMixin
from core.test_utils import install_pages_theme

from . import pages
from .models import ForgeCommit, Project

NOW = datetime(2026, 12, 22, 12, tzinfo=dt_timezone.utc)  # a Tuesday
DENVER = override_settings(TIME_ZONE="America/Denver")


def commit(project, when, subject="Work"):
    number = ForgeCommit.objects.count()
    return ForgeCommit.objects.create(project=project, sha=f"{number:040d}", authored_at=when, subject=subject)


def post(title, project=None, kind=Post.ARTICLE, when=NOW - timedelta(days=1), **fields):
    return Post.objects.create(title=title, content="Body", kind=kind, project=project, published_on=when, **fields)


class ProjectPagesTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        install_pages_theme()
        self.shed = Project.objects.create(name="Shed", family="games", is_public=True, description="A *big* R&D shed.")
        self.todo = Project.objects.create(name="vTodo", family="vsuite", is_public=True, featured=True)
        self.misc = Project.objects.create(name="Misc", is_public=True)
        self.secret = Project.objects.create(name="Secret", family="games")

    def page(self, project=None, **query):
        response = self.client.get((project or self.shed).get_absolute_url(), query)
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_the_index_groups_by_family(self):
        context = self.client.get("/projects/").context
        self.assertEqual(
            [(family.label, [card.project.name for card in family.cards]) for family in context["families"]],
            [("vSuite", ["vTodo"]), ("Games", ["Shed"]), ("Other", ["Misc"])],
        )
        self.assertEqual([card.project for card in context["featured"]], [self.todo])
        self.assertEqual((context["private_count"], context["project_totals"].projects), (1, 3))

    def test_a_project_without_anything(self):
        context = self.page()
        self.assertEqual(context["og_description"], "A big R&D shed.")
        self.assertEqual((context["card"].version, context["last_commit"], context["bench"]), (None, None, None))
        for name in ("timeline", "changelog", "write_ups", "related_projects"):
            self.assertFalse(context[name], name)
        self.assertEqual(context["heatmap"].total, 0)

    @DENVER
    def test_heatmap(self):
        commit(self.shed, datetime(2026, 12, 22, 5, tzinfo=dt_timezone.utc))  # still Monday in Denver
        for _ in range(8):
            commit(self.shed, datetime(2026, 12, 20, 18, tzinfo=dt_timezone.utc))
        heat = self.page()["heatmap"]
        self.assertEqual([len(week) for week in heat.weeks], [7] * 26)
        self.assertEqual((heat.start, heat.end, heat.total), (date(2026, 6, 29), date(2026, 12, 22), 9))
        sunday, monday = heat.weeks[-2][-1], heat.weeks[-1][0]
        self.assertEqual((sunday.count, sunday.level), (8, 4))
        self.assertEqual((monday.count, monday.level), (1, 1))
        self.assertEqual([day.is_future for day in heat.weeks[-1]], [False, False, True, True, True, True, True])

    def test_timeline_has_posts_releases_and_the_digests_it_is_in(self):
        Project.objects.filter(pk=self.misc.pk).update(family="games")
        commit(self.shed, datetime(2026, 12, 16, tzinfo=dt_timezone.utc), "Add a roof")
        commit(self.shed, datetime(2026, 12, 16, tzinfo=dt_timezone.utc), "Merge branch 'x'")
        commit(self.misc, datetime(2026, 12, 16, tzinfo=dt_timezone.utc), "Not the shed")
        write_digests(date(2026, 12, 14))
        release = post("Shed v1", self.shed, Post.RELEASE, NOW - timedelta(days=5))
        post("About the shed", self.shed, when=NOW - timedelta(days=9))
        post("Draft", self.shed, when=None)
        post("Someone else's", self.todo)

        entries = list(self.page()["timeline"])
        self.assertEqual([entry.type for entry in entries], ["digest", "release", "post"])
        digest = entries[0]
        self.assertEqual((digest.week, digest.commit_count), (date(2026, 12, 14), 1))
        self.assertEqual([commit.subject for commit in digest.commits], ["Add a roof"])

        for show, titles in (("releases", ["Shed v1"]), ("posts", ["About the shed"]), ("digests", [digest.post.title])):
            context = self.page(show=show)
            self.assertEqual([entry.post.title for entry in context["timeline"]], titles)
            self.assertEqual(context["timeline_show"], show)
        self.assertEqual(self.page(show="nonsense")["timeline"].paginator.count, 3)
        SiteConfiguration.objects.update(feed_placement={"release": "hidden"})
        self.assertNotIn(release, [entry.post for entry in self.page()["timeline"]])

    def test_timeline_pages(self):
        for number in range(pages.TIMELINE_PAGE + 1):
            post(f"p{number}", self.shed, Post.NOTE, NOW - timedelta(hours=number))
        self.assertEqual(len(self.page()["timeline"]), pages.TIMELINE_PAGE)
        self.assertEqual([entry.post.title for entry in self.page(page=2)["timeline"]], ["p20"])
        self.assertEqual(self.page(page="x")["timeline"].number, 1)

    def test_changelog_links_only_live_notes(self):
        notes, hidden = post("Shed v2", self.shed, Post.RELEASE), post("Shed v1", self.shed, Post.RELEASE, deleted=True)
        for days, (tag, linked) in enumerate((("v3-rc1", None), ("v2", notes), ("v1", hidden))):
            ForgeRelease.objects.create(
                project=self.shed, tag=tag, post=linked, released_at=NOW - timedelta(days=days), prerelease="-" in tag
            )
        self.assertEqual(
            [(entry.release.tag, entry.post) for entry in self.page()["changelog"]],
            [("v3-rc1", None), ("v2", notes), ("v1", None)],
        )

    def test_related_and_bench(self):
        self.shed.related_projects.add(self.todo, self.secret)
        self.shed.put_on_bench()
        context = self.page()
        self.assertEqual(list(context["related_projects"]), [self.todo])
        self.assertEqual(context["bench"].project, self.shed)
        self.assertIsNone(self.page(self.todo)["bench"])
