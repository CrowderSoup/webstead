"""/stream/ and /writing/."""
import re
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import TestCase, override_settings

from core.models import SiteConfiguration
from core.test_themes import ThemeStorageMixin
from core.test_utils import install_pages_theme
from collectors.models import ForgeRelease
from files.models import Attachment, File
from projects.models import Project
from strava_integration.models import StravaActivity

from .models import Post, Tag

NOW = datetime(2026, 12, 22, 18, tzinfo=dt_timezone.utc)  # a Tuesday


class PagesTestCase(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        install_pages_theme()

    def post(self, title, kind=Post.NOTE, days=0.0, tags=(), **fields):
        fields.setdefault("content", "Body")
        post = Post.objects.create(title=title, kind=kind, published_on=NOW - timedelta(days=days), **fields)
        post.tags.set([Tag.objects.get_or_create(tag=tag)[0] for tag in tags])
        return post

    def run_(self, title, days, meters=5000.0, type_="Run", **fields):
        post = self.post(title, Post.ACTIVITY, days, **fields)
        StravaActivity.objects.create(
            post=post,
            strava_activity_id=str(post.pk),
            started_at=post.published_on,
            distance_m=meters,
            moving_time_s=1500,
            activity_type=type_,
        )
        return post

    def get(self, url, **query):
        response = self.client.get(url, query)
        self.assertEqual(response.status_code, 200)
        return response.context


class StreamTests(PagesTestCase):
    def titles(self, **query):
        return [entry.post.title if entry.post else "week" for entry in self.get("/stream/", **query)["entries"]]

    def test_an_empty_stream(self):
        context = self.get("/stream/", all=1)
        self.assertEqual((list(context["entries"]), context["groups"], context["kind_filters"]), ([], [], []))

    def test_the_main_feed_is_the_rss_feed(self):
        for number, (kind, _label) in enumerate(Post.KIND_CHOICES):
            self.post(kind, kind, days=number)
        for stored in ({}, {"note": "stream_only", "like": "main_feed", "photo": "hidden"}):
            SiteConfiguration.objects.update(feed_placement=stored)
            for query in ("", "?all=1", "?kind=note,like", "?kind=photo"):
                feed = self.client.get(f"/blog/feed/{query}").content.decode()
                stream = self.client.get(f"/stream/{query}").context["entries"]
                self.assertEqual(
                    [f"{pk}" for entry in stream for pk in entry.pks],
                    [
                        str(Post.objects.get(slug=slug).pk)
                        for slug in re.findall(r"<guid[^>]*>http://testserver/blog/post/([\w-]+)/<", feed)
                    ],
                    (stored, query),
                )

    def test_switch_filters_and_queries(self):
        for kind in (Post.NOTE, Post.ARTICLE, Post.LIKE, Post.DIGEST):
            self.post(kind, kind, tags=["x"])
        self.post("untagged", days=1)
        cases = (
            ({}, "main", 3, "", ""),
            ({"all": 1}, "all", 5, "all=1", "all=1"),
            ({"kind": "note"}, "main", 2, "kind=note", "kind=note"),
            ({"kind": "like,note"}, "all", 3, "kind=like,note&all=1", "kind=like,note"),
            ({"tag": "x"}, "all", 4, "tag=x&all=1", "tag=x&all=1"),
            ({"tag": "x", "kind": "note"}, "main", 1, "kind=note&tag=x", "kind=note&tag=x"),
            ({"kind": "nonsense"}, "main", 3, "", ""),
            ({"tag": "a\0b"}, "all", 0, "tag=ab&all=1", "tag=ab&all=1"),
        )
        for query, feed, count, filter_query, feed_query in cases:
            with self.subTest(query):
                context = self.get("/stream/", **query)
                self.assertEqual((context["feed"], len(context["entries"])), (feed, count))
                self.assertEqual((context["filter_query"], context["feed_filter_query"]), (filter_query, feed_query))
        self.assertEqual(
            [(item.value, item.count, item.selected, item.in_main_feed) for item in context["kind_filters"]],
            [("article", 1, False, True), ("note", 2, False, True), ("like", 1, False, False), ("digest", 1, False, False)],
        )

    @override_settings(TIME_ZONE="America/Denver")
    def test_a_week_of_activities_is_one_entry(self):
        # 18:00 UTC on Tuesday, so Monday 01:00 UTC is still Sunday in Denver.
        sunday = (NOW - datetime(2026, 12, 21, 1, tzinfo=dt_timezone.utc)).total_seconds() / 86400
        self.run_("Sunday run", sunday, 10000)
        self.run_("Hike", 3, 3000, "Hike")
        self.run_("This week", 0)
        self.post("Yoga", Post.ACTIVITY, 4, mf2={"activity": [{"properties": {"activity-type": ["Yoga"]}}]})
        self.post("Between", days=2.5)

        entries = list(self.get("/stream/", all=1)["entries"])
        self.assertEqual([entry.post and entry.post.title for entry in entries], [None, None, "Between"])
        week = entries[1].week
        self.assertEqual((week.summary.start, week.summary.end), (date(2026, 12, 14), date(2026, 12, 20)))
        self.assertEqual((week.summary.count, week.summary.distance, week.summary.unit), (3, "8.1", "mi"))
        self.assertEqual([bar.percent for bar in week.summary.bars], [0, 0, 0, 0, 0, 30, 100])
        self.assertEqual([row.post.title for row in week.activities], ["Sunday run", "Hike", "Yoga"])
        first, _hike, yoga = week.activities
        self.assertEqual((first.type, first.distance, first.pace, first.moving_time), ("run", "6.2 mi", "4:01/mi", "0:25"))
        self.assertEqual((yoga.type, yoga.distance, yoga.pace), ("yoga", "", ""))
        self.assertEqual(week.summary.longest.title, "Sunday run")

    def test_pages_never_split_or_repeat_a_week(self):
        for day in range(70):
            self.run_(f"r{day}", day + 0.1)
            self.post(f"n{day}", days=day)
        seen, number = [], 1
        while True:
            page = self.get("/stream/", all=1, page=number)["entries"]
            self.assertLessEqual(len(page), 20)
            seen += [pk for entry in page for pk in entry.pks]
            if not page.has_next():
                break
            number += 1
        self.assertEqual((len(seen), len(set(seen))), (140, 140))
        self.assertEqual(self.get("/stream/", all=1, page="x")["entries"].number, 1)
        self.assertEqual(self.get("/stream/", all=1, page=999)["entries"].number, number)

    def test_groups(self):
        for title, days in (("a", 0), ("b", 1), ("c", 2), ("d", 8), ("e", 9), ("f", 30)):
            self.post(title, days=days)
        self.assertEqual(
            [(group.label, [entry.post.title for entry in group.entries]) for group in self.get("/stream/")["groups"]],
            [("This week", ["a", "b"]), ("Last week", ["c", "d"]), ("December 2026", ["e"]), ("November 2026", ["f"])],
        )

    @mock.patch("blog.views.fetch_target_from_url")
    def test_responses_name_local_targets_and_never_fetch(self, fetch):
        target = self.post("Target", Post.ARTICLE)
        self.post("Mine", Post.LIKE, like_of=f"http://testserver{target.get_absolute_url()}")
        self.post("Theirs", Post.REPLY, in_reply_to="https://example.org/post", days=1)
        mine, theirs = [entry.post.interaction for entry in self.get("/stream/", kind="like,reply")["entries"]]
        self.assertEqual((mine["label"], mine["target"]["title"]), ("Liked", "Target"))
        self.assertEqual((theirs["target_url"], theirs["target"]), ("https://example.org/post", None))
        fetch.assert_not_called()

    def test_photos_come_in_order(self):
        post = self.post("Photo", Post.PHOTO)
        for order, name in ((2, "b.jpg"), (1, "a.jpg")):
            Attachment.objects.create(content_object=post, asset=File.objects.create(file=name), role="photo", sort_order=order)
        Attachment.objects.create(content_object=post, asset=File.objects.create(file="t.gpx"), role="gpx")
        (entry,) = self.get("/stream/")["entries"]
        self.assertEqual([photo.asset.file.name for photo in entry.post.photos], ["a.jpg", "b.jpg"])


class WritingTests(PagesTestCase):
    def titles(self, **query):
        return [post.title for year in self.get("/writing/", **query)["years"] for post in year.articles]

    def test_an_empty_archive(self):
        context = self.get("/writing/")
        for name in ("years", "tags", "projects", "start_here"):
            self.assertEqual(context[name], [], name)

    @override_settings(TIME_ZONE="America/Denver")
    def test_years_are_local(self):
        self.post("New", Post.ARTICLE)
        eve = self.post("Eve", Post.ARTICLE)
        Post.objects.filter(pk=eve.pk).update(published_on=datetime(2026, 1, 1, 3, tzinfo=dt_timezone.utc))
        self.post("A note")
        self.assertEqual(
            [(year.year, [post.title for post in year.articles]) for year in self.get("/writing/")["years"]],
            [(2026, ["New"]), (2025, ["Eve"])],
        )

    def test_search(self):
        self.post("Django tips", Post.ARTICLE, content="About 100% of the ORM")
        self.post("Hiking", Post.ARTICLE, 1, content="Outside, without django")
        self.assertEqual(self.titles(q="DJANGO"), ["Django tips", "Hiking"])
        self.assertEqual(self.titles(q="django orm"), ["Django tips"])
        self.assertEqual(self.titles(q="%"), ["Django tips"])
        self.assertEqual(self.titles(q="_"), [])
        self.assertEqual(self.titles(q="hik\0ing"), ["Hiking"])
        self.assertEqual(self.titles(q="'; DROP TABLE x --"), [])
        context = self.get("/writing/", q="  orm " + "x" * 500)
        self.assertEqual((len(context["query"]), context["found_count"], context["article_count"]), (100, 0, 2))

    def test_filters_and_sidebar(self):
        shed = Project.objects.create(name="Shed", is_public=True)
        secret = Project.objects.create(name="Secret")
        self.post("One", Post.ARTICLE, tags=["wood", "start-here"], project=shed)
        self.post("Two", Post.ARTICLE, 1, tags=["wood", "nails"], project=shed)
        self.post("Three", Post.ARTICLE, 2, project=secret)
        self.post("Draft", Post.ARTICLE, -5, tags=["unseen"], project=shed)
        self.post("Note", tags=["wood"], project=shed)

        context = self.get("/writing/")
        self.assertEqual([(tag.tag, tag.count, tag.size) for tag in context["tags"]], [("wood", 2, 4), ("nails", 1, 2)])
        self.assertEqual([(item.project, item.count) for item in context["projects"]], [(shed, 2)])
        self.assertEqual([post.title for post in context["start_here"]], ["One"])
        self.assertEqual(self.titles(tag="wood"), ["One", "Two"])
        self.assertEqual(self.titles(tag="nothing"), [])
        self.assertEqual(self.titles(project="shed", q="tw"), ["Two"])
        self.assertEqual(self.get("/writing/", project="shed", q="tw")["filter_query"], "q=tw&project=shed")
        private = self.client.get("/writing/?project=secret")
        unknown = self.client.get("/writing/?project=nothing")
        self.assertEqual((private.status_code, private.content), (404, unknown.content))

    def test_hidden_articles_stay_hidden(self):
        self.post("One", Post.ARTICLE)
        SiteConfiguration.objects.update(feed_placement={"article": "hidden"})
        self.assertEqual(self.titles(), [])


class PostPageTests(PagesTestCase):
    def page(self, post):
        response = self.client.get(post.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_neighbours_are_of_the_same_kind_and_live(self):
        old, same, new = [self.post(title, Post.ARTICLE, days) for title, days in (("a", 3), ("b", 3), ("c", 1))]
        self.post("note", days=2)
        self.post("later", Post.ARTICLE, -1)
        self.assertEqual((self.page(old)["previous_post"](), self.page(old)["next_post"]()), (None, same))
        self.assertEqual((self.page(same)["previous_post"](), self.page(same)["next_post"]()), (old, new))
        self.assertIsNone(self.page(new)["next_post"]())
        SiteConfiguration.objects.update(feed_placement={"article": "hidden"})
        self.assertIsNone(self.page(same)["previous_post"]())

    def test_project_and_release(self):
        shed = Project.objects.create(name="Shed", is_public=True)
        posts = [self.post(f"p{n}", Post.ARTICLE, n, project=shed) for n in range(5)]
        context = self.page(posts[1])
        self.assertEqual(context["project"], shed)
        self.assertEqual(context["project_write_ups"](), [posts[0], posts[2], posts[3]])
        self.assertEqual((context["project_write_up_count"](), context["release"]()), (5, None))

        post = self.post("Shed v1", Post.RELEASE, project=shed, source="github", source_url="https://github.com/me/shed")
        ForgeRelease.objects.create(project=shed, tag="v1", released_at=NOW, post=post)
        context = self.page(post)
        self.assertEqual(context["release"]().version, "1")
        self.assertEqual(post.via, {"source": "github", "label": "GitHub", "url": "https://github.com/me/shed"})

        shed.is_public = False
        shed.save()
        context = self.page(posts[1])
        self.assertIsNone(context["project"])
        self.assertEqual((context["project_write_ups"](), context["project_write_up_count"]()), ([], 0))
        self.assertEqual(Post.objects.get(pk=post.pk).via["url"], "")

    def test_reading_minutes(self):
        self.assertEqual(Post(content="").reading_minutes, 1)
        self.assertEqual(Post(content="word " * 1400).reading_minutes, 6)
