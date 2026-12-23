from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from core.models import Page, SiteConfiguration
from projects.models import Project
from site_admin.navigation import PLACES, navigation


class NavigationTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="password", is_staff=True)
        self.client.force_login(self.staff)

    def place_keys(self, url_name=""):
        return [place.key for place in navigation(url_name)["places"]]

    def test_every_tab_opens_and_marks_itself_current(self):
        config = SiteConfiguration.get_solo()
        config.developer_tools_enabled = True
        config.save()
        for place in PLACES:
            for tab in place.tabs:
                with self.subTest(place=place.key, tab=tab.label):
                    response = self.client.get(tab.url)
                    self.assertEqual(response.status_code, 200)
                    nav = response.context["nav"]
                    self.assertEqual((nav["current"], nav["tab"]), (place, tab))

    def test_developer_tabs_need_developer_tools(self):
        labels = [tab.label for place in navigation()["places"] for tab in place.tabs]
        self.assertIn("Agent activity", labels)
        self.assertNotIn("Errors", labels)

    def test_no_url_name_belongs_to_two_tabs(self):
        names = [name for place in PLACES for tab in place.tabs for name in (tab.url_name, *tab.also)]
        self.assertEqual(len(names), len(set(names)))

    def test_every_listed_url_name_exists(self):
        from site_admin.urls import urlpatterns

        known = {pattern.name for pattern in urlpatterns}
        self.assertEqual({n for p in PLACES for t in p.tabs for n in (t.url_name, *t.also)} - known, set())

    def test_unused_sections_are_hidden_but_offered(self):
        self.assertNotIn("projects", self.place_keys())
        self.assertNotIn("goals", self.place_keys())
        response = self.client.get(reverse("site_admin:dashboard"))
        self.assertContains(response, "Add a section")
        self.assertIn(
            {"label": "Projects", "url": reverse("site_admin:section_list"), "hint": "turn on"},
            [dict(item) for item in _destinations(response)],
        )

    def test_a_section_shows_once_it_is_used(self):
        Project.objects.create(name="Webstead")
        self.assertIn("projects", self.place_keys())
        self.assertNotIn("goals", self.place_keys())

    def test_turning_a_section_on_opens_it(self):
        url = reverse("site_admin:section_list")
        response = self.client.post(url, {"section": "goals", "on": "1"})
        self.assertRedirects(response, reverse("site_admin:goal_list"))
        self.assertIn("goals", self.place_keys())
        self.assertIn("projects", [section.key for section in navigation()["hidden"]])

    def test_turning_a_section_off_hides_it_even_when_used_and_deletes_nothing(self):
        Project.objects.create(name="Webstead")
        self.client.post(reverse("site_admin:section_list"), {"section": "projects", "on": "0"})
        self.assertNotIn("projects", self.place_keys())
        self.assertTrue(Project.objects.filter(name="Webstead").exists())
        # Its pages still work, and show where you are.
        self.assertContains(self.client.get(reverse("site_admin:project_list")), 'aria-current="page"')

    def test_nothing_to_add_when_everything_is_on(self):
        config = SiteConfiguration.get_solo()
        config.admin_sections = {"projects": True, "goals": True}
        config.save()
        self.assertNotContains(self.client.get(reverse("site_admin:dashboard")), "Add a section")

    def test_unknown_section_is_not_found(self):
        response = self.client.post(reverse("site_admin:section_list"), {"section": "nope", "on": "1"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(SiteConfiguration.get_solo().admin_sections, {})

    def test_sections_and_find_need_staff(self):
        reader = get_user_model().objects.create_user("reader", password="password")
        self.client.force_login(reader)
        for name in ("section_list", "find"):
            self.assertEqual(self.client.get(reverse(f"site_admin:{name}")).status_code, 403)
        self.client.post(reverse("site_admin:section_list"), {"section": "goals", "on": "1"})
        self.assertEqual(SiteConfiguration.get_solo().admin_sections, {})


class FindTests(TestCase):
    def setUp(self):
        staff = get_user_model().objects.create_user("editor", password="password", is_staff=True)
        self.client.force_login(staff)

    def find(self, query):
        return self.client.get(reverse("site_admin:find"), {"q": query}).json()["results"]

    def test_finds_posts_pages_and_projects(self):
        Post.objects.create(title="Soup season", slug="soup-season", kind=Post.ARTICLE, published_on=timezone.now())
        Page.objects.create(title="Soup recipes", slug="soup", content="", published_on=timezone.now())
        Project.objects.create(name="Soup timer")
        self.assertEqual(
            [(item["label"], item["hint"]) for item in self.find("soup")],
            [("Soup recipes", "page"), ("Soup timer", "project"), ("Soup season", "article")],
        )

    def test_titles_come_before_text(self):
        now = timezone.now()
        Post.objects.create(title="Lunch", slug="lunch", kind=Post.ARTICLE, content="soup", published_on=now)
        Post.objects.create(title="Soup", slug="soup", kind=Post.ARTICLE, content="", published_on=None)
        self.assertEqual([item["label"] for item in self.find("soup")], ["Soup", "Lunch"])

    def test_leaves_out_deleted_posts_and_short_queries(self):
        Post.objects.create(title="Soup", slug="soup", kind=Post.ARTICLE, deleted=True)
        self.assertEqual(self.find("soup"), [])
        self.assertEqual(self.find("s"), [])


def _destinations(response):
    from site_admin.navigation import destinations

    return destinations(response.context["nav"])
