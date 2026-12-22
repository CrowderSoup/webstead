"""Pages that the active theme switches on, and the addresses that move with them."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from blog.models import Post, Tag
from projects.models import Project

from .models import Page, Redirect, SiteConfiguration
from .test_themes import ThemeStorageMixin
from .test_utils import install_pages_theme, install_test_theme
from .theme_preview import make_token

PAGES = ("/projects/", "/projects/shed/", "/stream/", "/writing/", "/now/", "/about/")


class ThemePagesTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        Project.objects.create(name="Shed", is_public=True)
        Project.objects.create(name="Secret")
        for slug in ("now", "about", "projects", "uses"):
            Page.objects.create(title=slug, slug=slug, content=f"{slug} prose", published_on=timezone.now())
        self.post = Post.objects.create(title="Hi", slug="hi", content="x", published_on=timezone.now())

    def sitemap(self):
        return self.client.get("/sitemap.xml").content.decode().replace("http://testserver", "")

    def assertGoes(self, url, target, status=302):
        self.assertRedirects(self.client.get(url), target, status_code=status, fetch_redirect_response=False)

    def assertNothingChanged(self):
        for url in PAGES:
            if url != "/stream/":
                with self.subTest(url):
                    self.assertEqual(self.client.get(url).status_code, 404)
                    self.assertEqual(self.client.get(url.rstrip("/")).status_code, 404)
        for url in ("/blog/", "/page/now/", "/page/about/", "/page/projects/"):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertGoes("/stream/?kind=note&tag=a&page=3", "/blog/?kind=note&tag=a")
        index = self.client.get("/")
        self.assertEqual(index.context["theme_pages"], {})
        self.assertEqual(index.context["posts_index_url"], "/blog/")

    def test_a_theme_without_the_templates_changes_nothing(self):
        self.assertNothingChanged()
        install_test_theme("plain", activate=True)
        self.assertNothingChanged()
        Tag.objects.create(tag="news")
        self.assertGoes("/blog/tag/news", "/blog/?tag=news", 301)
        body = self.sitemap()
        self.assertIn("<loc>/blog/</loc>", body)
        self.assertIn("<loc>/page/now/</loc>", body)
        self.assertNotIn("/projects/shed/", body)
        SiteConfiguration.objects.update(home_feed_mode="home")
        self.assertGoes("/stream/?tag=a", "/?tag=a")

    def test_a_theme_with_the_templates_moves_everything(self):
        install_pages_theme()

        for url in PAGES:
            with self.subTest(url):
                self.assertEqual(self.client.get(url).status_code, 200)
                self.assertGoes(url.rstrip("/") + "?a=1", url + "?a=1")
        self.assertGoes("/blog/?kind=note,photo&tag=a&page=2", "/stream/?kind=note,photo&tag=a")
        for slug in ("now", "about", "projects"):
            self.assertGoes(f"/page/{slug}/", f"/{slug}/")
        self.assertEqual(self.client.get("/page/uses/").status_code, 200)
        self.assertEqual(self.client.get(self.post.get_absolute_url()).status_code, 200)
        self.assertEqual(self.client.get("/blog/feed/").status_code, 200)
        self.assertContains(self.client.get("/blog/feed/"), "<link>http://testserver/stream/</link>")
        Tag.objects.create(tag="news")
        self.assertGoes("/blog/tag/news", "/stream/?tag=news")
        body = self.sitemap()
        for url in (*PAGES, "/page/uses/", "/", "/blog/feed/"):
            self.assertIn(f"<loc>{url}</loc>", body)
        for url in ("/blog/", "/page/now/", "/page/about/", "/page/projects/", "/projects/secret/"):
            self.assertNotIn(f"<loc>{url}</loc>", body)
        self.assertEqual(
            self.client.get("/").context["theme_pages"],
            {name: f"/{name}/" for name in ("projects", "stream", "writing", "now", "about")},
        )

    def test_each_page_is_switched_by_its_own_template(self):
        install_pages_theme(without=["blog/stream.html", "projects/detail.html", "core/about.html"])

        self.assertEqual(self.client.get("/projects/").status_code, 200)
        self.assertEqual(self.client.get("/projects/shed/").status_code, 404)
        self.assertEqual(self.client.get("/blog/").status_code, 200)
        self.assertEqual(self.client.get("/page/about/").status_code, 200)
        self.assertGoes("/page/now/", "/now/")
        self.assertNotIn("/projects/shed/", self.sitemap())

    def test_a_private_project_is_as_unknown_as_any(self):
        install_pages_theme()
        private, unknown = self.client.get("/projects/secret/"), self.client.get("/projects/nothing/")
        self.assertEqual((private.status_code, unknown.status_code), (404, 404))
        self.assertEqual(private.content.replace(b"secret", b"nothing"), unknown.content)

    def test_the_stream_replaces_a_feed_on_the_homepage(self):
        SiteConfiguration.objects.update(home_feed_mode="home", home_feed_redirect=True)
        install_pages_theme()

        index = self.client.get("/")
        self.assertEqual((index.context["home_feed_mode"], index.context["posts_index_url"]), ("blog", "/stream/"))
        self.assertNotIn("posts", index.context)
        self.assertGoes("/blog/", "/stream/")

    def test_a_preview_has_its_own_pages(self):
        theme = install_pages_theme()
        SiteConfiguration.objects.update(active_theme="")
        token = {"theme_preview": make_token(theme.published_revision)}

        for url in PAGES:
            self.assertEqual(self.client.get(url, token).status_code, 200, url)
        moved = self.client.get("/blog/", token | {"kind": "note"})
        self.assertRedirects(moved, f"/stream/?kind=note&{moved['Location'].split('&')[1]}")
        self.assertRedirects(self.client.get("/page/now/", token), self.client.get("/page/now/", token)["Location"])
        self.assertNothingChanged()

        # And the other way around: previewing a theme without them.
        SiteConfiguration.objects.update(active_theme=theme.slug)
        builtin = {"theme_preview": make_token()}
        self.assertEqual(self.client.get("/now/", builtin).status_code, 404)
        self.assertContains(self.client.get("/stream/", builtin, follow=True), "Hi")

    def test_a_page_wins_from_a_redirect_at_its_address(self):
        Redirect.objects.create(from_path="/now/", to_path="/page/now/")
        Redirect.objects.create(from_path="/now", to_path="/page/now/")
        Redirect.objects.create(from_path="/projects/barn/", to_path="/projects/shed/")
        self.assertGoes("/now/", "/page/now/", 307)

        install_pages_theme()
        self.assertEqual(self.client.get("/now/").status_code, 200)
        self.assertEqual(self.client.get("/now", follow=True).redirect_chain[-1][0], "/now/")
        self.assertGoes("/projects/barn/", "/projects/shed/", 307)

    def test_the_admin_suggests_where_pages_are(self):
        self.client.force_login(get_user_model().objects.create_user(username="o", is_staff=True))
        install_pages_theme()
        urls = [item["url"] for item in self.client.get(reverse("site_admin:menu_create")).context["path_suggestions"]]
        self.assertIn("/now/", urls)
        self.assertIn("/page/uses/", urls)
        self.assertNotIn("/page/now/", urls)
        self.assertEqual(len(urls), len(set(urls)))
