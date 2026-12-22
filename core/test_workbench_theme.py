"""The crowdersoup.com theme in examples/themes/workbench renders every page,
with a full site and with an empty one, and says nothing it shouldn't."""
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db import connection
from django.template import engines
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver
from django.utils import timezone

from blog.models import Comment, Post, Tag
from collectors.forge.digests import write_digests
from collectors.models import BenchSnapshot, ForgeRelease
from files.models import Attachment, File
from goals.models import Goal, GoalItem
from indieauth.models import IndieAuthClient
from micropub.models import Webmention
from projects.models import ForgeCommit, Project
from projects.stats import week_start
from strava_integration.models import StravaActivity

from . import theme_store
from .models import HCard, HCardUrl, Page, SiteConfiguration
from .test_themes import ThemeStorageMixin
from .views import server_error

SOURCE = Path(settings.BASE_DIR) / "examples/themes/workbench"
MISSING = "MISSING-VARIABLE(%s)"
HOSTILE = "<script>alert(1)</script>"
PAGES = ("/", "/projects/", "/stream/", "/stream/?all=1", "/writing/", "/now/", "/about/")
AUTHORIZE = {
    "response_type": "code",
    "client_id": "https://app.example/",
    "redirect_uri": "https://app.example/cb",
    "me": "http://testserver/",
    "state": "the-state",
    "code_challenge": "the-challenge",
    "code_challenge_method": "S256",
    "scope": "create",
}


def bundle():
    return {
        path.relative_to(SOURCE).as_posix(): path.read_bytes() for path in SOURCE.rglob("*") if path.is_file()
    }


class WorkbenchThemeTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        for target, value in (
            ("analytics.tasks.record_visit.delay", None),
            ("blog.views.fetch_target_from_url", None),
            ("blog.views.comments_configured", True),
        ):
            patch = mock.patch(target, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        # create_theme and publish_draft refuse a bundle with any issue.
        theme = theme_store.create_theme("workbench", "Workbench", bundle())
        theme_store.publish_draft(theme)
        SiteConfiguration.get_solo()
        SiteConfiguration.objects.update(active_theme="workbench", title="Soup", comments_enabled=True)
        invalid = mock.patch.object(engines["django"].engine, "string_if_invalid", MISSING)
        invalid.start()
        self.addCleanup(invalid.stop)
        self.now = timezone.now()

    def get(self, url, status=200, client=None):
        response = (client or self.client).get(url)
        self.assertEqual(response.status_code, status, url)
        return self.checked(response, url)

    def checked(self, response, name):
        body = response.content.decode()
        found = body.partition("MISSING-VARIABLE")
        self.assertFalse(found[1], f"{name}: {found[0][-200:]}{found[1]}{found[2][:80]}")
        self.assertIn('class="site-footer"', body, name)
        return body

    def post(self, title, kind=Post.ARTICLE, **fields):
        fields = {"content": "Some *text*.", "published_on": self.now - timedelta(hours=1), "slug": title.lower(), **fields}
        return Post.objects.create(title=title, kind=kind, **fields)

    def fill(self):
        self.owner = get_user_model().objects.create_user(username="owner", password="x", is_staff=True)
        card = HCard.objects.create(
            user=self.owner, name="Aaron", nickname="Soup", note="Likes *soup*.", locality="Millcreek", region="UT"
        )
        HCardUrl.objects.create(hcard=card, kind="mastodon", value="https://social.example/@soup")
        SiteConfiguration.objects.update(site_author=self.owner)
        Page.objects.create(title="Now", slug="now", content="Living well.", published_on=self.now)
        Page.objects.create(title="About", slug="about", content="I build *things*.", published_on=self.now)
        Page.objects.create(title="Uses", slug="uses", content="A desk.", published_on=self.now)

        self.shed = Project.objects.create(
            name="Shed", is_public=True, family="games", description="A shed.", color="#112233", stack=["wood"],
            bench_blurb="New roof", bench_target="v2", repo_url="https://git.example/shed", featured=True,
        )
        self.todo = Project.objects.create(name="Todo", is_public=True, status="retired")
        self.secret = Project.objects.create(name="Zephyr", description="Zephyr", bench_blurb="Zephyr")
        self.shed.related_projects.add(self.todo, self.secret)
        self.shed.put_on_bench()
        last_week = week_start(timezone.localdate()) - timedelta(weeks=1)
        for n in range(12):
            ForgeCommit.objects.create(
                project=self.shed, sha=f"{n:040d}", subject=f"Saw {n} {HOSTILE}", authored_at=self.now - timedelta(days=n)
            )
            ForgeCommit.objects.create(
                project=self.secret, sha=f"f{n:039d}", subject="Zephyr", authored_at=self.now - timedelta(days=n)
            )
        write_digests(last_week)
        self.digest = Post.objects.get(kind=Post.DIGEST)

        tag = Tag.objects.create(tag="start-here")
        article = self.post("Article", project=self.shed, content="## One & only\n\ntext\n\n## Two\n\ntext")
        article.tags.add(tag)
        self.post("Older", project=self.shed, published_on=self.now - timedelta(days=400)).tags.add(tag)
        self.post("Hidden-link", project=self.secret)
        asset = File.objects.create(file="a.jpg", alt_text="A cat")
        for kind in (Post.NOTE, Post.PHOTO):
            post = self.post(kind.title(), kind, content="Fish & chips")
            Attachment.objects.create(content_object=post, asset=asset, role="photo")
        self.post("Toot", Post.NOTE, source="mastodon", source_id="1", source_url="https://social.example/1")
        target = {"content": "Yes"}
        self.post("Like", Post.LIKE, like_of="https://other.example/a", **target)
        self.post("Repost", Post.REPOST, repost_of="https://other.example/a", **target)
        self.post("Reply", Post.REPLY, in_reply_to="https://other.example/a", **target)
        self.post("Bookmark", Post.BOOKMARK, bookmark_of="https://other.example/a", **target)
        self.post("Rsvp", Post.RSVP, in_reply_to="https://other.example/a", mf2={"rsvp": "yes"}, **target)
        self.post("Event", Post.EVENT, mf2={"event": {
            "start": "2026-01-02T18:00:00Z", "end": "2026-01-02T20:00:00Z", "location": "Here", "url": "javascript:alert(1)",
        }}, content="R&D night")
        self.post("Checkin", Post.CHECKIN, mf2={"checkin": {"latitude": 40.5, "longitude": -111.5}})
        run = self.post("Activity", Post.ACTIVITY, mf2={"activity": [{"properties": {
            "name": ["Run"], "activity-type": ["Run"], "track": ["https://cdn.example/a.gpx"], "x-distance": ["5000"],
        }}]})
        StravaActivity.objects.create(
            post=run, strava_activity_id="1", started_at=self.now, distance_m=5000, moving_time_s=1500, activity_type="Run"
        )
        release = self.post("Release", Post.RELEASE, project=self.shed, source="github", source_id="2")
        ForgeRelease.objects.create(project=self.shed, tag="v1.0", released_at=self.now, post=release)
        ForgeRelease.objects.create(project=self.shed, tag="v0.9", released_at=self.now - timedelta(days=9))

        year = self.now.year
        books = Goal.objects.create(title="Books", target=Decimal(12), year=year, note="Slowly")
        for n in range(6):
            GoalItem.objects.create(goal=books, title=f"Book {n}", creator="Someone")
        Goal.objects.create(title="Posts", mode="post_kinds", kinds=["article"], target=Decimal("100"), year=year)
        Goal.objects.create(title="Hikes", mode="linked_posts", tag=tag, target=Decimal("2.5"), year=year)
        Goal.objects.create(title="Far", mode="strava_best", metric="distance", target=Decimal(21000), year=year)
        self.snapshot = BenchSnapshot.objects.create(
            pk=1, tasks=[{"title": "Paint", "state": state} for state in ("done", "doing", "todo")], done=1, total=3,
            synced_at=self.now,
        )
        return article

    def test_every_page_of_an_empty_site(self):
        for url in PAGES:
            with self.subTest(url):
                body = self.get(url)
                self.assertEqual(body.count("<h1"), 1)
        self.assertIn("Fresh sawdust", self.get("/"))
        for name in ("On the bench", "The shop", "Release radar", "On foot", "goals"):
            self.assertNotIn(name, self.get("/"))
        project = Project.objects.create(name="Bare", is_public=True)
        self.assertNotIn("Versions", self.get(project.get_absolute_url()))
        for kind, _label in Post.KIND_CHOICES:
            with self.subTest(kind):
                post = self.post(kind, kind, content="")
                if kind == Post.RELEASE:
                    ForgeRelease.objects.create(project=project, tag="", released_at=self.now, post=post)
                self.get(post.get_absolute_url())
        self.get("/stream/?all=1")

    def test_every_page_of_a_full_site(self):
        self.fill()
        expected = {
            "/": ("On the bench", "Shed", "New roof", "Paint", "The shop", "Release radar", "v1.0", "On foot", "Books", "6/12"),
            "/projects/": ("Mostly cozy.", "+ 1 more", 'data-family="other"', "A shed."),
            "/projects/shed/": ("New roof", "v2", 'class="heat"', "Versions", "Related projects", "12 commits"),
            "/projects/shed/?show=releases": ("v1.0",),
            "/projects/shed/?show=digests": ("week of",),
            "/stream/": ("Fish &amp; chips", "This week", 'class="u-photo"'),
            "/stream/?all=1": ("on foot", "u-like-of", "u-repost-of", "u-bookmark-of", "u-in-reply-to", "week of"),
            "/stream/?tag=start-here": ("Tagged #start-here",),
            "/stream/?kind=like": ("u-like-of",),
            "/stream/?kind=event": ("R&amp;D night",),
            "/writing/": ("Start here", "Older", str(self.now.year), "By project"),
            "/writing/?q=nothing-like-it": ("Nothing matches.",),
            "/writing/?project=shed": ("about Shed",),
            "/now/": ("Living well.", "Books", "Book 5", "+ 2 more", "New roof"),
            "/about/": ("Aaron", "Likes <em>soup</em>", "I build", "Start here", "Shed", 'rel="me"'),
            "/page/uses/": ("A desk.", "Aaron"),
        }
        for url, texts in expected.items():
            with self.subTest(url):
                body = self.get(url)
                for text in texts:
                    self.assertIn(text, body)
                self.assertEqual(body.count("<h1"), 1)

    def test_every_post_kind(self):
        self.fill()
        expected = {
            "article": ("On this page", "One &amp; only", "Part of Shed", "Also on Shed", 'class="p-name"', "Leave a comment"),
            "note": ("u-photo", "A cat"), "toot": ("via Mastodon", "u-syndication"), "photo": ("u-photo", ">Photo</h1>"),
            "like": ("u-like-of",), "repost": ("u-repost-of",), "reply": ("u-in-reply-to",), "bookmark": ("u-bookmark-of",),
            "rsvp": ("u-in-reply-to", 'class="p-rsvp" value="yes"', "RSVP yes to"),
            "event": ("h-event", "dt-start", "p-location"), "checkin": ("data-checkin-map", 'data-lat="40.5"', "leaflet"),
            "activity": ("data-gpx-url", "activity_map.js", 'class="p-x-distance" value="5000"', "entry-activity"),
            "release": ("v1.0", "Part of Shed"),
            self.digest.slug: ("Saw 7",),
        }
        self.assertGreaterEqual(len(expected), len(Post.KIND_CHOICES))
        for slug, texts in expected.items():
            with self.subTest(slug):
                body = self.get(f"/blog/post/{slug}/")
                for text in (*texts, "dt-published", "e-content", "u-uid", "Aaron"):
                    self.assertIn(text, body)
                self.assertEqual(body.count("<h1"), 1)
        note = self.get("/blog/post/note/")
        self.assertNotRegex(note, r"<h1[^>]*p-name")
        self.assertNotIn('href="javascript:', self.get("/blog/post/event/"))

    def test_an_activity_shows_each_number_once(self):
        track = {"track": ["https://cdn.example/a.gpx"]}
        full = {"distance_m": 17059, "moving_time_s": 6960, "elevation_m": 95.1, "activity_type": "Run"}
        run = ("10.6 mi", "1:56", "10:57/mi", "312 ft")
        cases = (
            # name, properties, stored, shown, worked out from the track
            ("both", track, full, run, ("elevation-loss", "max-speed")),
            ("no-track", {}, full, run, ()),
            ("ride", {}, {**full, "activity_type": "Ride"}, ("10.6 mi", "1:56", "312 ft"), ()),
            ("time-only", track, {"moving_time_s": 6960}, ("1:56",),
             ("elevation-gain", "elevation-loss", "distance", "avg-moving-speed", "max-speed")),
            ("track-only", track, None, (),
             ("elevation-gain", "elevation-loss", "distance", "moving-time", "avg-moving-speed", "max-speed")),
            ("unknown", {}, {"activity_type": "Yoga"}, (), ()),
            ("by-hand", {}, None, (), ()),
        )
        for name, properties, stored, shown, worked_out in cases:
            with self.subTest(name):
                post = self.post(name, Post.ACTIVITY, mf2={"activity": [{"properties": properties}]})
                if stored is not None:
                    StravaActivity.objects.create(post=post, strava_activity_id=name, **stored)
                body = self.get(f"/blog/post/{name}/")
                self.assertEqual(tuple(re.findall(r"<dd>([^<]+)</dd>", body)), shown)
                self.assertEqual(tuple(re.findall(r'data-stat="([\w-]+)"', body)), worked_out)
                self.assertEqual("data-activity-stats" in body, bool(shown or worked_out))
                self.assertEqual('data-units="imperial"' in body, bool(properties))
        SiteConfiguration.objects.update(activity_units="metric")
        body = self.get("/blog/post/both/")
        for text in ("17.1 km", "6:48/km", "95 m", 'data-units="metric"'):
            self.assertIn(text, body)

    def test_error_and_sign_in_pages(self):
        self.get("/nope/", 404)
        self.get("/indieauth/login")
        self.checked(self.client.get("/indieauth/authorize"), "indieauth/error.html")
        request = RequestFactory().get("/")
        request.user = get_user_model()(username="x")
        request.session = {}
        for status, error in ((403, PermissionDenied()), (400, SuspiciousOperation())):
            self.checked(get_resolver().resolve_error_handler(status)(request, exception=error), status)
        self.checked(server_error(request), 500)

    @override_settings(MCP_ENABLED=True)
    def test_the_consent_page_has_every_field(self):
        client = Client()
        client.force_login(get_user_model().objects.create_user(username="owner", password="x", is_staff=True))
        IndieAuthClient.objects.create(
            client_id="https://app.example/", name=f"App {HOSTILE}", redirect_uris=["https://app.example/cb"],
            last_fetched_at=self.now,
        )
        url = "/indieauth/authorize"
        for extra, fields in (({}, ()), ({"resource": "http://testserver/mcp", "scope": "read draft"}, ("scope_choice", "scope_choice_present"))):
            with self.subTest(extra):
                response = client.get(url, {**AUTHORIZE, **extra})
                self.assertEqual(response.status_code, 200)
                body = self.checked(response, url)
                for name in (*AUTHORIZE, "remember", "decision", "csrfmiddlewaretoken", *fields):
                    if name != "response_type":
                        self.assertIn(f'name="{name}"', body)
                for value in ("approve", "deny", "the-state", "the-challenge", "S256"):
                    self.assertIn(f'value="{value}"', body)
                self.assertNotIn(HOSTILE, body)

    def test_a_private_project_is_never_named(self):
        self.fill()
        self.secret.put_on_bench()
        for url in (*PAGES, "/projects/shed/", "/blog/post/hidden-link/", "/blog/post/article/", self.digest.get_absolute_url()):
            with self.subTest(url):
                self.assertNotIn("zephyr", self.get(url).lower())

    def test_text_from_outside_is_escaped(self):
        article = self.fill()
        Comment.objects.create(
            post=article, author_name=HOSTILE, content=HOSTILE, status=Comment.APPROVED, author_url="javascript:alert(1)"
        )
        Webmention.objects.create(
            source="https://evil.example/", target="http://testserver/blog/post/article/", target_post=article,
            mention_type=Webmention.REPLY, status=Webmention.ACCEPTED, is_incoming=True,
        )
        reply = {
            "author_name": HOSTILE, "author_url": "javascript:alert(2)", "author_photo": "javascript:alert(3)",
            "summary_excerpt": HOSTILE, "original_url": "javascript:alert(4)", "title": HOSTILE,
        }
        with mock.patch("blog.views.fetch_target_from_url", return_value=reply):
            bodies = [self.get(url) for url in ("/blog/post/article/", "/blog/post/like/")]
        bodies += [self.get(url) for url in ("/projects/shed/", "/projects/shed/?show=digests", self.digest.get_absolute_url(), "/stream/?all=1")]
        for body in bodies:
            self.assertNotIn(HOSTILE, body)
            self.assertNotIn('="javascript:', body)
        self.assertIn("&lt;script&gt;", bodies[0])

    def test_the_bench_has_four_cases(self):
        def shown():
            body = self.get("/")
            return "On the bench" in body, "New roof" in body, "Paint" in body

        self.fill()
        self.assertEqual(shown(), (True, True, True))
        self.shed.take_off_bench()
        self.assertEqual(shown()[1:], (False, True))
        BenchSnapshot.objects.all().delete()
        self.assertNotIn('class="card bench', self.get("/"))
        self.shed.put_on_bench()
        self.assertEqual(shown(), (True, True, False))

    def test_queries_do_not_grow_with_the_site(self):
        self.fill()
        self.add_more("a")
        before = self.count_queries()
        self.add_more("b")
        self.assertEqual(self.count_queries(), before)

    def add_more(self, prefix):
        for n in range(8):
            project = Project.objects.create(name=f"{prefix}{n}", is_public=True, family="games", featured=True)
            ForgeCommit.objects.create(project=project, sha=f"{prefix}{n:039d}", subject="x", authored_at=self.now)
            for kind in (Post.ARTICLE, Post.NOTE, Post.PHOTO, Post.LIKE):
                post = self.post(f"{kind}-{prefix}{n}", kind, project=project)
                post.tags.add(Tag.objects.create(tag=f"{kind}{prefix}{n}"))
            release = self.post(f"release-{prefix}{n}", Post.RELEASE, project=project)
            ForgeRelease.objects.create(project=project, tag="v1", released_at=self.now, post=release)

    def count_queries(self):
        counts = {}
        for url in (*PAGES, "/projects/shed/"):
            self.client.get(url)  # fills caches that outlive a request
            with CaptureQueriesContext(connection) as queries:
                self.client.get(url)
            counts[url] = len(queries)
        return counts
