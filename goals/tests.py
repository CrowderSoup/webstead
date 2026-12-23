from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from blog.models import Post, Tag
from core.models import SiteConfiguration
from mcp_server.tests import McpTestCase
from strava_integration.models import StravaActivity

from .models import Goal, GoalItem
from .progress import progress_for

HALF_MARATHON_M = Decimal("21082.354")  # 13.1 mi


def _utc(*args):
    return datetime(*args, tzinfo=dt_timezone.utc)


def _post(title, published_on, *, kind=Post.ARTICLE, tags=(), **fields):
    post = Post.objects.create(title=title, content="x", kind=kind, published_on=published_on, **fields)
    post.tags.set([Tag.objects.get_or_create(tag=tag)[0] for tag in tags])
    return post


def _run(strava_id, started_at, distance_m, *, activity_type="Run", **fields):
    return StravaActivity.objects.create(
        post=_post(f"Activity {strava_id}", started_at, kind=Post.ACTIVITY, **fields),
        strava_activity_id=str(strava_id),
        started_at=started_at,
        distance_m=distance_m,
        activity_type=activity_type,
    )


def _goal(title, mode, target, **fields):
    if "starts_on" not in fields:
        fields.setdefault("year", 2025)
    return Goal.objects.create(title=title, mode=mode, target=Decimal(target), **fields)


def _titles(progress):
    return [item.title for item in progress.items]


class ProgressTests(TestCase):
    def test_linked_posts_count_tagged_and_picked_posts_once(self):
        tag = Tag.objects.create(tag="hike")
        _post("Tagged", _utc(2025, 5, 1), tags=["hike", "utah"])
        both = _post("Both", _utc(2025, 6, 1), tags=["hike"])
        picked = _post("Picked last year", _utc(2024, 12, 31))
        _post("Tagged last year", _utc(2024, 12, 31), tags=["hike"])
        _post("Other tag", _utc(2025, 5, 1), tags=["utah"])
        _post("Tagged draft", None, tags=["hike"])
        deleted = _post("Picked and deleted", _utc(2025, 5, 1), deleted=True)
        goal = _goal("40 hikes", Goal.LINKED_POSTS, 40, unit="hikes", tag=tag)
        goal.posts.set([both, picked, deleted])

        progress = goal.progress()

        self.assertEqual(_titles(progress), ["Both", "Tagged", "Picked last year"])
        self.assertEqual((progress.current, progress.target, progress.unit), (3, 40, "hikes"))
        self.assertEqual(progress.summary, "3 / 40 hikes")
        self.assertEqual((progress.raw_percent, progress.percent), (7.5, 7))

    def test_linked_posts_without_a_tag_or_posts(self):
        _post("Untagged", _utc(2025, 5, 1))
        self.assertEqual(_goal("Nothing", Goal.LINKED_POSTS, 5).progress().current, 0)

    def test_post_kinds_counts_live_posts_in_the_period(self):
        first = _post("First", _utc(2025, 1, 1))
        _post("Last", _utc(2025, 12, 31, 23, 59))
        _post("A note", _utc(2025, 5, 1), kind=Post.NOTE)
        _post("Before", _utc(2024, 12, 31, 23, 59))
        _post("After", _utc(2026, 1, 1))
        _post("Deleted", _utc(2025, 5, 1), deleted=True)
        _post("Scheduled", _utc(2025, 11, 1))

        goal = _goal("40 blog posts", Goal.POST_KINDS, 40, kinds=[Post.ARTICLE])
        spring = _goal(
            "Spring", Goal.POST_KINDS, 1, kinds=[Post.NOTE], starts_on=date(2025, 5, 1), ends_on=date(2025, 5, 1)
        )

        self.assertEqual(_titles(goal.progress()), ["Last", "Scheduled", "First"])
        self.assertEqual(goal.progress().items[-1].url, first.get_absolute_url())
        self.assertTrue(spring.progress().is_complete)
        with patch("django.utils.timezone.now", return_value=_utc(2025, 10, 1)):
            self.assertEqual(_titles(goal.progress()), ["First"])

    @override_settings(TIME_ZONE="America/Denver")
    def test_the_year_is_in_the_sites_time_zone(self):
        _post("New Year's Eve", _utc(2026, 1, 1, 5))
        _post("Last year", _utc(2025, 1, 1, 5))

        progress = _goal("Posts", Goal.POST_KINDS, 1, kinds=[Post.ARTICLE]).progress()

        self.assertEqual([(item.title, item.date) for item in progress.items], [("New Year's Eve", date(2025, 12, 31))])

    def test_items_count_whatever_their_date(self):
        goal = _goal("2 books", Goal.ITEMS, 2, unit="books")
        GoalItem.objects.create(goal=goal, title="Undated")
        GoalItem.objects.create(goal=goal, title="Old", creator="Le Guin", date=date(2024, 12, 30))
        GoalItem.objects.create(goal=goal, title="New", date=date(2025, 2, 1), url="https://example.com/new")

        progress = goal.progress()

        self.assertEqual(_titles(progress), ["New", "Old", "Undated"])
        self.assertEqual(progress.items[1].creator, "Le Guin")
        self.assertEqual((progress.raw_percent, progress.percent, progress.is_complete), (150, 100, True))

    def test_strava_best_uses_the_sites_units(self):
        _run(1, _utc(2025, 3, 1), 5000.0)
        best = _run(2, _utc(2025, 4, 1), 17059.0)
        _run(3, _utc(2025, 5, 1), 50000.0, activity_type="Ride")
        _run(4, _utc(2024, 5, 1), 21000.0)
        _run(5, _utc(2025, 5, 1), 21000.0, deleted=True)
        _run(6, _utc(2025, 5, 1), None)
        _post("Activity without a Strava row", _utc(2025, 5, 1), kind=Post.ACTIVITY)
        goal = _goal(
            "Half as a long run", Goal.STRAVA_BEST, HALF_MARATHON_M, metric=Goal.DISTANCE, activity_types=["Run"]
        )

        progress = goal.progress()

        self.assertEqual(progress.summary, "10.6 / 13.1 mi")
        self.assertEqual((progress.current, progress.target, progress.unit), (Decimal("10.60"), Decimal("13.10"), "mi"))
        self.assertEqual(progress.percent, 80)
        [item] = progress.items
        self.assertEqual((item.id, item.url, item.detail), (best.post_id, best.post.get_absolute_url(), "10.6 mi"))

        SiteConfiguration.objects.update_or_create(pk=1, defaults={"activity_units": "metric"})
        progress = goal.progress()
        self.assertEqual(progress.summary, "17.1 / 21.1 km")
        self.assertEqual(progress.percent, 80)

    def test_strava_best_time_elevation_and_nothing_yet(self):
        _run(1, _utc(2025, 3, 1), 5000.0)
        StravaActivity.objects.update(moving_time_s=5400, elevation_m=304.8)

        time = _goal("2 hours", Goal.STRAVA_BEST, 7200, metric=Goal.MOVING_TIME).progress()
        climb = _goal("1000 ft", Goal.STRAVA_BEST, Decimal("304.8"), metric=Goal.ELEVATION).progress()
        ride = _goal("Ride", Goal.STRAVA_BEST, 1000, metric=Goal.DISTANCE, activity_types=["Ride"]).progress()

        self.assertEqual((time.summary, time.current), ("1:30:00 / 2:00:00", 90))
        self.assertEqual((climb.summary, climb.is_complete), ("1,000 / 1,000 ft", True))
        self.assertEqual((ride.current, ride.percent, ride.items), (0, 0, []))

    def test_query_count_does_not_grow_with_goals_or_items(self):
        SiteConfiguration.get_solo()
        tags = [Tag.objects.create(tag=name) for name in ("hike", "run")]
        for day in range(1, 6):
            _post(f"Hike {day}", _utc(2025, 1, day), tags=["hike", "run"])
            _run(day, _utc(2025, 2, day), 1000.0 * day)

        def add_goals(suffix):
            linked = _goal(f"Linked {suffix}", Goal.LINKED_POSTS, 5, tag=tags[suffix % 2])
            linked.posts.set(Post.objects.all()[:3])
            _goal(f"Kinds {suffix}", Goal.POST_KINDS, 5, kinds=[Post.ARTICLE, Post.ACTIVITY])
            items = _goal(f"Items {suffix}", Goal.ITEMS, 5)
            GoalItem.objects.bulk_create(GoalItem(goal=items, title=f"Book {n}") for n in range(3))
            _goal(f"Best {suffix}", Goal.STRAVA_BEST, 5000, metric=Goal.DISTANCE)

        def read():
            return [[item.url for item in progress.items] for progress in progress_for(Goal.objects.active())]

        add_goals(0)
        # Goals, items, picked, tagged, kinds, activities, site configuration.
        with self.assertNumQueries(7):
            read()
        for suffix in range(1, 4):
            add_goals(suffix)
        with self.assertNumQueries(7):
            rows = read()
        self.assertEqual(len(rows), 16)
        self.assertTrue(all(rows))

    def test_no_goals_need_only_the_goal_query(self):
        with self.assertNumQueries(1):
            self.assertEqual(progress_for(Goal.objects.active()), [])


class GoalModelTests(TestCase):
    def test_slugs_are_unique(self):
        self.assertEqual([_goal("Read", Goal.ITEMS, 1).slug, _goal("Read", Goal.ITEMS, 1).slug], ["read", "read-2"])

    def test_the_database_wants_a_year_or_both_dates(self):
        day = date(2025, 1, 1)
        for fields in (
            {"year": None},
            {"starts_on": day, "ends_on": None},
            {"starts_on": None, "ends_on": day},
            {"starts_on": day, "ends_on": date(2024, 12, 31)},
            {"year": 2025, "starts_on": day, "ends_on": day},
        ):
            with self.subTest(fields=fields), self.assertRaises(IntegrityError), transaction.atomic():
                _goal("Bad", Goal.ITEMS, 1, **fields)

    def test_deleting_the_tag_keeps_the_goal(self):
        tag = Tag.objects.create(tag="hike")
        goal = _goal("Hikes", Goal.LINKED_POSTS, 1, tag=tag)
        tag.delete()
        goal.refresh_from_db()
        self.assertEqual(goal.progress().current, 0)


class GoalAdminTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username="editor", password="pw", is_staff=True)
        self.client.force_login(user)

    def _data(self, *, items=(), initial=0, **fields):
        data = {
            "title": "Read", "slug": "", "note": "", "mode": "items", "target": "12", "unit": "books", "year": "2025",
            "starts_on": "", "ends_on": "", "tag_text": "", "posts_text": "", "metric": "", "activity_types": "",
            "order": "0", "is_active": "on", "items-TOTAL_FORMS": str(len(items)), "items-INITIAL_FORMS": str(initial),
            **fields,
        }
        for index, item in enumerate(items):
            data.update({f"items-{index}-{key}": value for key, value in item.items()})
        return data

    def test_needs_staff(self):
        goal = _goal("Read", Goal.ITEMS, 1)
        self.client.force_login(get_user_model().objects.create_user(username="reader", password="pw"))
        urls = [
            reverse("site_admin:goal_list"),
            reverse("site_admin:goal_create"),
            reverse("site_admin:goal_edit", args=[goal.pk]),
            reverse("site_admin:goal_delete", args=[goal.pk]),
        ]
        for url in urls:
            self.assertEqual(self.client.post(url).status_code, 405 if url == urls[0] else 403)
        self.assertEqual(self.client.get(urls[0]).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(urls[0]).status_code, 302)
        self.assertTrue(Goal.objects.exists())

    def test_create_edit_and_delete_with_items(self):
        blank = {"title": "", "creator": "", "date": "", "url": ""}
        response = self.client.post(
            reverse("site_admin:goal_create"),
            self._data(items=[{**blank, "title": "Piranesi", "creator": "Susanna Clarke", "date": "2025-02-01"}, blank]),
        )
        goal = Goal.objects.get()
        edit_url = reverse("site_admin:goal_edit", args=[goal.pk])
        self.assertRedirects(response, edit_url)
        item = goal.items.get()
        self.assertEqual((goal.slug, item.title, item.date), ("read", "Piranesi", date(2025, 2, 1)))
        self.assertContains(self.client.get(edit_url), "Susanna Clarke")
        self.assertContains(self.client.get(reverse("site_admin:goal_list")), '1<small class="wb-mono"> /12')

        existing = {"id": item.pk, "title": "Piranesi", "DELETE": "on"}
        self.client.post(edit_url, self._data(items=[existing, {**blank, "title": "Dune"}], initial=1, slug="read"))
        self.assertEqual([i.title for i in goal.items.all()], ["Dune"])

        self.client.post(reverse("site_admin:goal_delete", args=[goal.pk]))
        self.assertFalse(Goal.objects.exists())

    def test_strava_target_is_typed_in_site_units_and_stored_in_meters(self):
        fields = {"mode": "strava_best", "target": "13.1", "metric": "distance", "activity_types": "run, TrailRun"}
        self.client.post(reverse("site_admin:goal_create"), self._data(**fields))
        goal = Goal.objects.get()
        self.assertEqual((goal.target, goal.activity_types), (HALF_MARATHON_M, ["Run", "TrailRun"]))

        # A target that doesn't survive rounding is left alone when it isn't edited.
        Goal.objects.update(target=21097)
        edit_url = reverse("site_admin:goal_edit", args=[goal.pk])
        self.assertContains(self.client.get(edit_url), 'value="13.11"')
        self.client.post(edit_url, self._data(**{**fields, "target": "13.11", "title": "Half"}))
        goal.refresh_from_db()
        self.assertEqual((goal.title, goal.target), ("Half", 21097))

    def test_linked_posts_take_a_tag_and_urls_or_slugs(self):
        first, second = _post("One", _utc(2025, 1, 1)), _post("Two", _utc(2025, 1, 2))
        self.client.post(
            reverse("site_admin:goal_create"),
            self._data(
                mode="linked_posts", tag_text="Day Hike",
                posts_text=f"{first.slug}\nhttps://example.com{second.get_absolute_url()}",
            ),
        )
        goal = Goal.objects.get()
        self.assertEqual(goal.tag.tag, "day-hike")
        self.assertCountEqual(goal.posts.all(), [first, second])

    def test_invalid_goals_are_refused(self):
        cases = [
            ({"mode": "post_kinds"}, "Pick at least one kind"),
            ({"mode": "strava_best"}, "Pick what to measure"),
            ({"mode": "strava_best", "metric": "distance", "activity_types": "Jog"}, "Jog isn&#x27;t a Strava sport type"),
            ({"year": ""}, "Set a year, or a start date"),
            ({"starts_on": "2025-01-01", "ends_on": "2025-02-01"}, "Set a year, or a start date"),
            ({"mode": "linked_posts", "posts_text": "nope"}, "No post found for: nope"),
            ({"target": "0"}, "greater than or equal to"),
        ]
        for fields, message in cases:
            with self.subTest(fields=fields):
                response = self.client.post(reverse("site_admin:goal_create"), self._data(**fields))
                self.assertContains(response, message)
        self.assertFalse(Goal.objects.exists())


class GoalActionTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(username="editor", password="pw", is_staff=True))
        self.today = timezone.localdate()

    def act(self, name, goal, **data):
        url = reverse(f"site_admin:{name}", args=[goal.pk])
        return self.client.post(url, data, headers={"Accept": "application/json"})

    def test_log_and_undo(self):
        goal = _goal("Read", Goal.ITEMS, 12)
        answer = self.act("goal_log", goal, title="Dune", creator="Frank Herbert").json()
        self.assertEqual(answer["text"], "Logged. That's 1 of 12.")
        self.assertEqual(goal.items.get().date, self.today)
        self.client.post(answer["undo"]["url"], answer["undo"]["fields"])
        self.assertFalse(goal.items.exists())
        self.assertEqual(self.act("goal_log", goal, title=" ").status_code, 400)

    def test_a_post_that_might_count_is_offered_until_answered(self):
        goal = _goal("40 hikes", Goal.LINKED_POSTS, 40, year=self.today.year, unit="hikes")
        now = timezone.now()
        hike, other = _post("Solstice hike", now), _post("Hike to nowhere", now)
        _post("Soup", now)
        _post("Old hike", now - timedelta(days=400))

        def offered():
            cards = self.client.get(reverse("site_admin:goal_list")).context["cards"]
            return {post.title for post in cards[0]["might_count"]}

        self.assertEqual(offered(), {"Solstice hike", "Hike to nowhere"})
        self.act("goal_count", goal, post=hike.pk, answer="yes")
        answer = self.act("goal_count", goal, post=other.pk, answer="no").json()
        self.assertEqual(offered(), set())
        self.assertEqual(list(goal.posts.all()), [hike])
        self.client.post(answer["undo"]["url"], answer["undo"]["fields"])
        self.assertEqual(offered(), {"Hike to nowhere"})

    def test_starting_a_year_copies_goals_and_the_site_waits_for_january(self):
        url = reverse("site_admin:goal_start_year")
        old = _goal("Read in 2026", Goal.ITEMS, 12, year=2026)
        old.items.create(title="Dune")
        _goal("Dropped", Goal.ITEMS, 1, year=2026, is_active=False)

        def on(*day):
            return mock.patch("django.utils.timezone.now", return_value=_utc(*day))

        def showing():
            return [goal.title for goal in Goal.objects.current()]

        with on(2026, 6, 1):
            self.client.post(url)
            self.assertEqual(Goal.objects.count(), 2)
        with on(2026, 12, 22):
            for _ in range(2):  # the second does nothing
                self.client.post(url)
            new = Goal.objects.get(year=2027)
            self.assertEqual((new.title, new.target, new.items.count()), ("Read in 2027", 12, 0))
            self.assertEqual(showing(), ["Read in 2026"])
        with on(2027, 1, 2):
            self.assertEqual(showing(), ["Read in 2027"])


class GoalMcpTests(McpTestCase):
    scopes = ("read", "site")

    def _confirm(self, name, arguments):
        plan = self.ok(name, arguments)
        self.assertIn("Nothing changed yet", plan["message"])
        return self.ok(name, {**arguments, "confirm_token": plan["confirm_token"]})

    def test_upsert_add_list_and_remove(self):
        arguments = {"slug": "books", "title": "12 books", "mode": "items", "target": 12, "unit": "books", "year": 2025}
        self.ok("upsert_goal", arguments)
        self.assertFalse(Goal.objects.exists())
        self._confirm("upsert_goal", arguments)
        self.assertIn("Nothing would change", self.ok("upsert_goal", arguments)["message"])

        added = self.ok("add_goal_item", {"goal": "books", "title": "Dune", "creator": "Frank Herbert", "date": "2025-03-01"})
        [goal] = self.ok("list_goals")["goals"]
        self.assertEqual((goal["current"], goal["target"], goal["percent"]), (1, 12, 8.3))
        self.assertEqual(goal["progress"], "1 / 12 books")
        self.assertEqual(
            goal["items"],
            [{"id": added["item_id"], "title": "Dune", "url": "", "date": "2025-03-01", "creator": "Frank Herbert"}],
        )

        self._confirm("remove_goal_item", {"goal": "books", "item_id": added["item_id"]})
        self.assertFalse(GoalItem.objects.exists())

        self._confirm("upsert_goal", {"slug": "books", "is_active": False})
        self.assertEqual(self.ok("list_goals")["goals"], [])
        self.assertEqual(len(self.ok("list_goals", {"include_inactive": True})["goals"]), 1)

    def test_strava_goals_use_site_units(self):
        arguments = {
            "slug": "half", "title": "Half", "mode": "strava_best", "metric": "distance",
            "activity_types": ["Run"], "target": 13.1, "starts_on": "2025-01-01", "ends_on": "2025-06-30",
        }
        created = self._confirm("upsert_goal", arguments)
        self.assertEqual(created["goal"]["progress"], "0.0 / 13.1 mi")
        goal = Goal.objects.get()
        self.assertEqual((goal.target, goal.year, goal.end), (HALF_MARATHON_M, None, date(2025, 6, 30)))

        self.assertIn("Nothing would change", self.ok("upsert_goal", arguments)["message"])
        self.assertIn("Pass target too", self.error("upsert_goal", {"slug": "half", "metric": "elevation"}))
        self._confirm("upsert_goal", {"slug": "half", "year": 2025})
        goal.refresh_from_db()
        self.assertEqual((goal.year, goal.starts_on, goal.target), (2025, None, HALF_MARATHON_M))

    def test_linked_posts_goal(self):
        post = _post("Hike", _utc(2025, 1, 1))
        self._confirm(
            "upsert_goal",
            {"slug": "hikes", "title": "Hikes", "mode": "linked_posts", "target": 40, "year": 2025,
             "tag": "Hike", "posts": [post.slug]},
        )
        goal = Goal.objects.get()
        self.assertEqual((goal.tag.tag, list(goal.posts.all())), ("hike", [post]))

    def test_errors(self):
        self.assertIn("mode, target required", self.error("upsert_goal", {"slug": "x", "title": "X"}))
        base = {"slug": "x", "title": "X", "target": 1}
        self.assertIn("at least one kind", self.error("upsert_goal", {**base, "mode": "post_kinds"}))
        self.assertIn("No post found", self.error("upsert_goal", {**base, "mode": "linked_posts", "posts": ["nope"]}))
        self.assertIn("Set a year", self.error("upsert_goal", {**base, "mode": "items", "starts_on": "2025-01-01"}))
        self.assertIn("ISO date", self.error("upsert_goal", {**base, "mode": "items", "starts_on": "May"}))
        self.assertIn("No goal", self.error("add_goal_item", {"goal": "x", "title": "Y"}))
        _goal("Posts", Goal.POST_KINDS, 1, kinds=[Post.ARTICLE])
        self.assertIn("not by items", self.error("add_goal_item", {"goal": "posts", "title": "Y"}))
        self.assertIn("has no item", self.error("remove_goal_item", {"goal": "posts", "item_id": 1}))

    def test_writes_need_the_site_scope(self):
        _, raw = self.mint(["read"])
        self.assertEqual(self.ok("list_goals", raw_token=raw)["goals"], [])
        self.assertIn("`site` scope", self.error("add_goal_item", {"goal": "x", "title": "Y"}, raw_token=raw))
