from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from analytics.models import UserAgentBotRule, UserAgentFalsePositive, UserAgentIgnore, Visit
from blog.models import Post
from core.models import SiteConfiguration
from site_admin.test_site import SiteTestCase


class NumbersTests(SiteTestCase):
    def visit(self, path="/", *, days=0, times=1, **fields):
        for _ in range(times):
            visit = Visit.objects.create(path=path, **{"response_status_code": 200, **fields})
            Visit.objects.filter(pk=visit.pk).update(started_at=timezone.now() - timedelta(days=days))

    def report(self, **params):
        return self.client.get(reverse("site_admin:numbers"), params).context["report"]

    def rows(self, report, key):
        return [(row["label"], row["count"]) for row in report[key]]

    def test_counts_pages_that_people_read(self):
        Post.objects.create(title="Soup", slug="soup", content="x", published_on=timezone.now(), author=self.staff)
        self.visit("/blog/post/soup/", times=2)
        self.visit("/blog/post/soup", referrer="https://t.co/abc")
        self.visit("/", referrer="http://testserver/blog/")
        self.visit("/page/gone/", response_status_code=404)
        self.visit("/", is_suspected_bot=True)
        for path in ("/blog/feed/", "/robots.txt", "/blog/post/soup/comment/", "/indieauth/login"):
            self.visit(path)
        report = self.report()
        self.assertEqual((report["total"], report["bots"]), (4, 1))
        self.assertEqual(self.rows(report, "pages"), [("Soup", 3), ("Home", 1)])
        self.assertEqual(self.rows(report, "sources"), [("Directly", 2), ("X", 1)])

    def test_groups_where_people_came_from(self):
        for referrer in ("https://www.google.com/search?q=x", "www.google.com", "https://duckduckgo.com/", "http://[bad", "https://news.example.com/a"):
            self.visit(referrer=referrer)
        self.assertEqual(self.rows(self.report(), "sources"), [("Search", 3), ("news.example.com", 1)])

    def test_compares_with_the_days_before_only_when_they_are_kept(self):
        self.visit(times=3)
        self.visit(days=10, times=2)
        self.assertIsNone(self.report(days=7)["change"])
        self.visit(days=20)
        self.assertEqual(self.report(days=7)["change"], 50)

    def test_the_longest_choice_is_what_is_kept(self):
        def choices():
            return [label for _days, label in self.client.get(reverse("site_admin:numbers")).context["choices"]]

        self.assertEqual(choices(), ["7 days", "30 days", "90 days"])
        SiteConfiguration.objects.update(analytics_retention_days=0)
        self.assertEqual(choices(), ["7 days", "30 days", "Year"])
        self.assertEqual(len(self.report(days=365)["bars"]), 53)

    def test_points_out_a_day_that_stands_out(self):
        self.visit("/", days=3, times=25)
        peak = self.report()["peak"]
        self.assertEqual((peak["count"], peak["page"]), (25, "Home"))

    def test_a_page_that_crashed_is_a_problem(self):
        self.visit("/blog/feed/", response_status_code=500)
        self.visit("/old/", days=3, response_status_code=500)
        response = self.client.get(reverse("site_admin:connections"))
        self.assertEqual([row["path"] for row in response.context["broken_pages"]], ["/blog/feed/"])


class BotTests(SiteTestCase):
    url = property(lambda self: reverse("site_admin:bot_list"), lambda self, value: None)

    def agents(self, **params):
        return [row["user_agent"] for row in self.client.get(self.url, params).context["page"]]

    def test_the_rule(self):
        self.assertContains(self.client.get(self.url), "gptbot")
        data = {"enabled": "on", "pattern": "(?i)crawler"}
        response = self.client.post(self.url, {**data, "action": "try", "try": "BigCrawler/1"})
        self.assertTrue(response.context["result"])
        self.assertFalse(UserAgentBotRule.objects.exists())
        self.assertRedirects(self.client.post(self.url, data), self.url)
        self.assertEqual(UserAgentBotRule.get_current().pattern, "(?i)crawler")
        self.assertContains(self.client.post(self.url, {**data, "pattern": "("}), "valid regular expression")

    def test_actions(self):
        UserAgentBotRule.objects.create(enabled=True, pattern="Bot")
        for agent, bot in (("GoodBot", True), ("BadBot", True), ("Firefox", False)):
            Visit.objects.create(path="/", user_agent=agent, is_suspected_bot=bot)
        self.assertEqual(self.agents(), ["BadBot", "GoodBot"])
        self.assertEqual(self.agents(show="counted"), ["Firefox"])
        self.assertEqual(self.agents(q="good"), ["GoodBot"])

        def act(action, *agents):
            self.client.post(reverse("site_admin:bot_action"), {"action": action, "user_agent": agents})

        act("trust", "GoodBot")
        self.assertEqual(self.agents(show="trusted"), ["GoodBot"])
        self.assertIn("GoodBot", self.agents(show="counted"))
        act("untrust", "GoodBot")
        self.assertFalse(UserAgentFalsePositive.objects.exists())
        self.assertIn("GoodBot", self.agents())
        act("ignore", "BadBot", "Firefox")
        self.assertEqual(Visit.objects.count(), 1)
        self.assertEqual(set(self.agents(show="ignored")), {"BadBot", "Firefox"})
        self.assertEqual(self.client.get(reverse("site_admin:ignored_export")).content, b"BadBot\nFirefox")
        act("unignore", "BadBot", "Firefox")
        self.assertFalse(UserAgentIgnore.objects.exists())
