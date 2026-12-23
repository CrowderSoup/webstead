import io
import os
import subprocess
import sys
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.template import Context, Template
from django.test import Client, TestCase, RequestFactory, TransactionTestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.templatetags.static import static
from django.utils import timezone
from django.core.files.storage import storages
from django_celery_beat.models import IntervalSchedule, PeriodicTask, PeriodicTasks

from .models import (
    Menu,
    MenuItem,
    Page,
    Redirect,
    SiteConfiguration,
    HCard,
    HCardEmail,
    HCardUrl,
)
from .tasks import purge_expired_sessions
from .test_utils import install_test_theme
from .views import server_error
from blog import placement
from blog.models import Post, Tag


class PageModelTests(TestCase):
    def test_html_renders_markdown(self):
        page = Page.objects.create(
            title="About",
            slug="about",
            content="**bold** text",
            published_on=timezone.now(),
        )

        rendered = page.html()

        self.assertIn("<strong>bold</strong>", rendered)

    def test_slug_generation_handles_duplicates(self):
        Page.objects.create(
            title="Contact",
            slug="contact",
            content="text",
            published_on=timezone.now(),
        )

        duplicate = Page(title="Contact", content="text", published_on=timezone.now())
        duplicate.save()

        self.assertEqual(duplicate.slug, "contact-2")


class MenuItemTests(TestCase):
    def test_items_are_ordered_by_weight(self):
        menu = Menu.objects.create(title="Main")
        second = MenuItem.objects.create(menu=menu, text="Second", url="/second", weight=10)
        first = MenuItem.objects.create(menu=menu, text="First", url="/first", weight=0)
        third = MenuItem.objects.create(menu=menu, text="Third", url="/third", weight=20)

        ordered_text = [item.text for item in MenuItem.objects.filter(menu=menu)]

        self.assertEqual(ordered_text, [first.text, second.text, third.text])


class RedirectMiddlewareTests(TestCase):
    def test_permanent_redirects_to_target_path(self):
        Redirect.objects.create(
            from_path="/old/",
            to_path="/new/",
            redirect_type=Redirect.PERMANENTLY,
        )

        response = self.client.get("/old/")

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/new/")

    def test_temporary_redirect_uses_307(self):
        Redirect.objects.create(
            from_path="/temp/",
            to_path="/hot/",
            redirect_type=Redirect.TEMPORARY,
        )

        response = self.client.get("/temp/")

        self.assertEqual(response.status_code, 307)
        self.assertEqual(response["Location"], "/hot/")


class RobotsTxtTests(TestCase):
    def test_returns_configured_content(self):
        settings = SiteConfiguration.get_solo()
        settings.robots_txt = "User-agent: *\nDisallow: /admin/"
        settings.save()

        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertEqual(response.content.decode(), settings.robots_txt)


class HealthzTests(TestCase):
    def test_returns_ok(self):
        response = self.client.get("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertEqual(response.content.decode(), "ok")

    @override_settings(ALLOWED_HOSTS=["crowdersoup.com"])
    def test_bypasses_allowed_hosts_validation(self):
        # Kamal-proxy health-checks a freshly deployed container directly by
        # its Docker container ID, which will never be in ALLOWED_HOSTS.
        response = self.client.get("/healthz", HTTP_HOST="ed940c7a5a56:8000")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), "ok")

    @override_settings(ALLOWED_HOSTS=["crowdersoup.com"])
    def test_disallowed_host_on_other_paths_still_returns_clean_400(self):
        # A bad Host header on any other path should still be rejected, and
        # rendering that 400 page must not itself blow up (context
        # processors/templates used to call request.build_absolute_uri()
        # unconditionally, which re-raises DisallowedHost while Django is
        # already handling one).
        response = self.client.get("/", HTTP_HOST="ed940c7a5a56:8000")

        self.assertEqual(response.status_code, 400)


class SitemapTests(TestCase):
    def test_includes_public_routes_and_excludes_admin(self):
        page = Page.objects.create(
            title="About",
            slug="about",
            content="text",
            published_on=timezone.now(),
        )
        tag = Tag.objects.create(tag="news")
        post = Post.objects.create(
            title="Hello",
            slug="hello",
            content="text",
            kind=Post.ARTICLE,
            published_on=timezone.now(),
        )
        post.tags.add(tag)
        Post.objects.create(
            title="Draft",
            slug="draft",
            content="text",
            kind=Post.ARTICLE,
            published_on=None,
        )

        response = self.client.get("/sitemap.xml")

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("application/xml"))
        self.assertIn("http://testserver/", body)
        self.assertIn(f"http://testserver{reverse('posts')}", body)
        self.assertIn(f"http://testserver{reverse('page', kwargs={'slug': page.slug})}", body)
        self.assertIn(f"http://testserver{post.get_absolute_url()}", body)
        # These redirect, or aren't for people.
        self.assertNotIn(reverse("posts_by_tag", kwargs={"tag": tag.tag}), body)
        for name in ("micropub-endpoint", "micropub-media", "webmention-endpoint", "robots_txt", "sitemap"):
            self.assertNotIn(f"<loc>http://testserver{reverse(name)}</loc>", body)
        self.assertNotIn("/admin/", body)


class HomeFeedTests(TestCase):
    def setUp(self):
        self.post = Post.objects.create(
            title="Hello",
            slug="hello",
            content="text",
            kind=Post.ARTICLE,
            published_on=timezone.now(),
        )

    def _configure(self, mode, redirect=False, **fields):
        config = SiteConfiguration.get_solo()
        config.home_feed_mode = mode
        config.home_feed_redirect = redirect
        for name, value in fields.items():
            setattr(config, name, value)
        config.save()

    def _sitemap_lists_blog(self):
        body = self.client.get("/sitemap.xml").content.decode()
        return "<loc>http://testserver/blog/</loc>" in body

    def test_defaults_to_blog_without_redirect(self):
        config = SiteConfiguration.get_solo()

        self.assertEqual(config.home_feed_mode, "blog")
        self.assertFalse(config.home_feed_redirect)

    def test_blog_mode_keeps_the_feed_at_blog(self):
        # The redirect flag does nothing on its own.
        self._configure("blog", redirect=True)

        index = self.client.get("/")
        blog = self.client.get("/blog/")

        self.assertEqual(index.context["home_feed_mode"], "blog")
        self.assertEqual(index.context["posts_index_url"], "/blog/")
        self.assertNotIn("posts", index.context)
        self.assertContains(index, self.post.get_absolute_url())
        self.assertNotContains(index, "data-filter-form")
        self.assertEqual(blog.status_code, 200)
        self.assertTrue(self._sitemap_lists_blog())

    def test_home_mode_puts_the_feed_on_the_index(self):
        self._configure("home")

        index = self.client.get("/")

        self.assertEqual(index.context["home_feed_mode"], "home")
        self.assertEqual(index.context["posts_index_url"], "/")
        self.assertEqual(list(index.context["posts"]), [self.post])
        self.assertContains(index, "data-filter-form")
        self.assertEqual(self.client.get("/blog/").status_code, 200)
        self.assertTrue(self._sitemap_lists_blog())

    def test_home_mode_with_redirect_retires_blog(self):
        self._configure("home", redirect=True)

        response = self.client.get("/blog/?tag=news")

        self.assertRedirects(response, "/?tag=news", status_code=301)
        self.assertFalse(self._sitemap_lists_blog())

    def test_theme_copies_of_the_settings_are_ignored(self):
        fields = {
            "home_feed_mode": {"type": "select", "default": "home", "choices": ["home", "blog"]},
            "home_feed_redirect": {"type": "boolean", "default": True},
        }
        page = "mode={{ home_feed_mode }} theme={{ theme.settings.home_feed_mode }}"
        install_test_theme(
            "legacy",
            metadata={"settings": {"fields": fields}},
            extra_files=[("templates/core/index.html", page)],
        )
        self._configure(
            "blog",
            active_theme="legacy",
            theme_settings={"legacy": {"home_feed_mode": "home", "home_feed_redirect": True}},
        )

        index = self.client.get("/")
        blog = self.client.get("/blog/")

        self.assertContains(index, "mode=blog theme=home")
        self.assertNotIn("posts", index.context)
        self.assertEqual(blog.status_code, 200)
        self.assertTrue(self._sitemap_lists_blog())


class PageUpdatedMigrationTests(TransactionTestCase):
    before = [("core", "0055_remove_default_feed_kinds")]
    after = [("core", "0056_page_updated_at")]

    def test_existing_pages_do_not_count_as_just_updated(self):
        executor = MigrationExecutor(connection)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(executor.loader.graph.leaf_nodes()))
        executor.migrate(self.before)
        OldPage = executor.loader.project_state(self.before).apps.get_model("core", "Page")
        published_on = timezone.now() - timedelta(days=30)
        OldPage.objects.create(title="Now", slug="now", content="", published_on=published_on)

        MigrationExecutor(connection).migrate(self.after)

        page = Page.objects.get(slug="now")
        self.assertIsNone(page.updated_at)
        self.assertEqual(page.updated, published_on)


class HomeFeedMigrationTests(TransactionTestCase):
    before = [("core", "0048_siteconfiguration_home_feed")]
    after = [("core", "0049_copy_home_feed_theme_settings")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        self.addCleanup(self._migrate_to_latest)
        executor.migrate(self.before)
        self.old_apps = executor.loader.project_state(self.before).apps

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_copies_only_valid_values_of_the_active_theme(self):
        home = {"home_feed_mode": "home", "home_feed_redirect": False}
        redirecting = {"home_feed_mode": "home", "home_feed_redirect": True}
        cases = [
            # (active_theme, theme_settings, expected mode, expected redirect)
            ("terminal", {"terminal": {**home, "prompt_user": "aaron"}}, "home", False),
            ("terminal", {"terminal": redirecting}, "home", True),
            ("terminal", {"terminal": {"home_feed_mode": "blog"}}, "blog", False),
            ("", {"webstead-default-2026": redirecting}, "home", True),
            ("azure-ink", {}, "blog", False),
            ("azure-ink", {"terminal": redirecting}, "blog", False),
            ("terminal", {"terminal": {}}, "blog", False),
            ("terminal", {"terminal": {"home_feed_mode": "sideways", "home_feed_redirect": "yes"}}, "blog", False),
            ("terminal", {"terminal": {"home_feed_mode": ["home"], "home_feed_redirect": 1}}, "blog", False),
            ("terminal", {"terminal": {"home_feed_mode": None, "home_feed_redirect": None}}, "blog", False),
            ("terminal", {"terminal": "home"}, "blog", False),
            ("terminal", {"terminal": None}, "blog", False),
            ("terminal", ["terminal"], "blog", False),
            ("terminal", "terminal", "blog", False),
        ]
        OldConfig = self.old_apps.get_model("core", "SiteConfiguration")
        OldConfig.objects.all().delete()
        for pk, (active_theme, theme_settings, _mode, _redirect) in enumerate(cases, start=1):
            OldConfig.objects.create(pk=pk, active_theme=active_theme, theme_settings=theme_settings)

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        NewConfig = executor.loader.project_state(self.after).apps.get_model("core", "SiteConfiguration")

        for pk, (active_theme, theme_settings, mode, redirect) in enumerate(cases, start=1):
            with self.subTest(active_theme=active_theme, theme_settings=theme_settings):
                config = NewConfig.objects.get(pk=pk)
                self.assertEqual((config.home_feed_mode, config.home_feed_redirect), (mode, redirect))
                self.assertEqual(config.theme_settings, theme_settings)


class FeedPlacementMigrationTests(TransactionTestCase):
    before = [("core", "0053_siteconfiguration_feed_placement")]
    after = [("core", "0054_copy_default_feed_kinds")]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_the_default_listing_stays_the_same(self):
        everything = "article,note,photo,activity,like,repost,reply,event,rsvp,checkin,bookmark"
        cases = {
            # crowdersoup.com
            "article,note,photo,event,checkin": "article,note,photo,event,checkin",
            # azurepaige.art: blank meant the old built-in list
            "": "article,note,photo,activity,event,checkin",
            " note , nope": "note",
            "nope": everything,
        }
        self.addCleanup(self._migrate_to_latest)
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        OldConfig = executor.loader.project_state(self.before).apps.get_model("core", "SiteConfiguration")
        OldConfig.objects.all().delete()
        for pk, raw in enumerate(cases, start=1):
            OldConfig.objects.create(pk=pk, default_feed_kinds=raw)

        MigrationExecutor(connection).migrate(self.after)

        for pk, (raw, listed) in enumerate(cases.items(), start=1):
            with self.subTest(raw=raw):
                stored = OldConfig.objects.get(pk=pk).feed_placement
                self.assertNotIn("release", stored)
                self.assertNotIn("hidden", stored.values())
                self.assertEqual(
                    placement.main_feed_kinds(stored), [*listed.split(","), "release"]
                )


class DeleteBeatRowsMigrationTests(TransactionTestCase):
    before = [("core", "0050_remove_siteconfiguration_microsub_unfollow_removes_entries")]
    after = [("core", "0051_delete_microsub_mastodon_beat_rows")]

    def setUp(self):
        self.addCleanup(self._migrate_to_latest)
        MigrationExecutor(connection).migrate(self.before)
        # The tables outlive the migration, so rows from here are what it sees.
        self.schedule = IntervalSchedule.objects.create(every=900, period=IntervalSchedule.SECONDS)

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _add_tasks(self, tasks):
        for name, task in tasks.items():
            PeriodicTask.objects.create(name=name, task=task, interval=self.schedule)
        long_ago = timezone.now() - timedelta(days=30)
        PeriodicTasks.objects.update_or_create(ident=1, defaults={"last_update": long_ago})
        return long_ago

    def test_deletes_polling_rows_and_tells_beat(self):
        long_ago = self._add_tasks(
            {
                "poll-microsub-feeds": "microsub.tasks.poll_microsub_feeds",
                "renamed by hand": "mastodon_integration.tasks.poll_mastodon_timeline",
                "poll-mastodon-notifications": "mastodon_integration.tasks.poll_mastodon_notifications",
                "publish-due-posts": "micropub.tasks.publish_due_posts",
            }
        )

        MigrationExecutor(connection).migrate(self.after)

        self.assertEqual(list(PeriodicTask.objects.values_list("name", flat=True)), ["publish-due-posts"])
        self.assertGreater(PeriodicTasks.last_change(), long_ago)

    def test_leaves_beat_alone_when_there_is_nothing_to_delete(self):
        long_ago = self._add_tasks({"publish-due-posts": "micropub.tasks.publish_due_posts"})

        MigrationExecutor(connection).migrate(self.after)

        self.assertEqual(PeriodicTask.objects.count(), 1)
        self.assertEqual(PeriodicTasks.last_change(), long_ago)


class MicrosubOffTests(TestCase):
    """The microsub app stays installed for its data, but nothing serves or runs it."""

    def test_endpoint_and_websub_callback_are_gone_for_every_method(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(reverse("microsub-endpoint"), "/microsub")
        for path in ["/microsub", "/microsub?action=channels", "/microsub/websub/callback/7/?token=x"]:
            for method in ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]:
                with self.subTest(path=path, method=method):
                    self.assertEqual(client.generic(method, path).status_code, 410)

    def test_homepage_and_metadata_do_not_advertise_it(self):
        response = self.client.get("/")
        self.assertNotContains(response, "microsub")
        self.assertNotIn("microsub", response.get("Link", ""))

        scopes = self.client.get(reverse("indieauth-metadata")).json()["scopes_supported"]
        self.assertFalse({"channels", "follow", "mute", "block"} & set(scopes))

    def test_nothing_is_scheduled(self):
        tasks = [entry["task"] for entry in settings.CELERY_BEAT_SCHEDULE.values()]
        self.assertFalse([task for task in tasks if task.startswith(("microsub.", "mastodon_integration."))])

    def test_tables_are_kept(self):
        tables = connection.introspection.table_names()
        self.assertIn("microsub_channel", tables)
        self.assertIn("microsub_entry", tables)


class ForgetWidgetsMigrationTests(TransactionTestCase):
    before = [("widgets", "0001_initial")]
    after = [("widgets", "0002_forget_models")]

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.after)
        super().tearDown()

    def test_the_rows_survive_the_upgrade_and_a_rollback(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        model = executor.loader.project_state(self.before).apps.get_model("widgets", "WidgetInstance")
        model.objects.all().delete()
        model.objects.create(widget_type="text", area="footer", config={"title": "Webring"})

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)

        with self.assertRaises(LookupError):
            executor.loader.project_state(self.after).apps.get_model("widgets", "WidgetInstance")
        with connection.cursor() as cursor:
            cursor.execute("SELECT widget_type, area FROM widgets_widgetinstance")
            self.assertEqual(cursor.fetchall(), [("text", "footer")])

        MigrationExecutor(connection).migrate(self.before)
        self.assertEqual(model.objects.get().config, {"title": "Webring"})
        model.objects.all().delete()


class PurgeExpiredSessionsTests(TestCase):
    def _sessions(self, prefix, count, age):
        # Higher numbers expired longer ago.
        now = timezone.now()
        Session.objects.bulk_create(
            Session(
                session_key=f"{prefix}{number}",
                session_data="",
                expire_date=now - age - timedelta(minutes=number),
            )
            for number in range(count)
        )

    def _keys(self):
        return set(Session.objects.values_list("session_key", flat=True))

    def test_deletes_every_expired_session_across_batches(self):
        self._sessions("old", 7, timedelta(days=1))
        self._sessions("live", 2, -timedelta(days=1))

        with mock.patch("core.tasks.SESSION_PURGE_BATCH_SIZE", 3):
            # Batches of 3, 3 and 1, one DELETE each.
            with self.assertNumQueries(3):
                deleted = purge_expired_sessions()

        self.assertEqual(deleted, 7)
        self.assertEqual(self._keys(), {"live0", "live1"})

    def test_stops_when_the_time_budget_runs_out(self):
        self._sessions("old", 7, timedelta(days=1))

        with (
            mock.patch("core.tasks.SESSION_PURGE_BATCH_SIZE", 3),
            mock.patch("core.tasks.SESSION_PURGE_MAX_SECONDS", 60),
            mock.patch("core.tasks.time.monotonic", side_effect=[0, 1, 61]),
        ):
            deleted = purge_expired_sessions()

        self.assertEqual(deleted, 3)
        # The oldest go first, so the next run carries on from here.
        self.assertEqual(self._keys(), {"old0", "old1", "old2", "old3"})

    def test_nothing_expired(self):
        self._sessions("live", 1, -timedelta(days=1))

        self.assertEqual(purge_expired_sessions(), 0)
        self.assertEqual(self._keys(), {"live0"})

    def test_beat_runs_it_daily(self):
        scheduled = settings.CELERY_BEAT_SCHEDULE["purge-expired-sessions"]

        self.assertEqual(scheduled["task"], purge_expired_sessions.name)
        self.assertEqual(scheduled["schedule"], 86400)


class ServerErrorHandlerTests(TestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def test_renders_without_error(self):
        SiteConfiguration.get_solo()

        request = self.factory.get("/__server_error__/")
        response = server_error(request)

        self.assertEqual(response.status_code, 500)
        self.assertIn("Server error", response.content.decode())


class HCardTests(TestCase):
    def test_can_create_empty_hcard(self):
        hcard = HCard.objects.create()

        self.assertIsNotNone(hcard.pk)

    def test_can_attach_multiple_related_values(self):
        hcard = HCard.objects.create(name="Example")
        HCardEmail.objects.create(hcard=hcard, value="one@example.com")
        HCardEmail.objects.create(hcard=hcard, value="two@example.com")
        HCardUrl.objects.create(hcard=hcard, value="https://example.com")
        HCardUrl.objects.create(hcard=hcard, value="https://example.org")

        self.assertEqual(hcard.emails.count(), 2)
        self.assertEqual(hcard.urls.count(), 2)

    def test_can_assign_and_unassign_user(self):
        user = get_user_model().objects.create_user(
            username="person",
            email="person@example.com",
            password="password",
        )
        hcard = HCard.objects.create(user=user)

        self.assertEqual(hcard.user, user)

        hcard.user = None
        hcard.save()

        hcard.refresh_from_db()
        self.assertIsNone(hcard.user)


class ThemeStaticTemplateTagTests(TestCase):
    template = "{% load theme %}{% theme_static 'css/theme.css' %}"

    def test_theme_static_uses_context_active_theme(self):
        from .theme_runtime import load_revision

        theme = load_revision(
            install_test_theme("sample", extra_files=[("static/css/theme.css", "a{}")]).published_revision
        )

        rendered = Template(self.template).render(Context({"active_theme": theme}))

        self.assertEqual(rendered, storages["themes"].url(f"{theme.static_prefix}css/theme.css"))

    def test_theme_static_falls_back_to_site_configuration(self):
        theme = install_test_theme("sample", activate=True, extra_files=[("static/css/theme.css", "a{}")])

        rendered = Template(self.template).render(Context({}))

        self.assertEqual(
            rendered, f"/media/theme-revisions/{theme.pk}/{theme.published_revision_id}/static/css/theme.css"
        )

    def test_theme_static_uses_collected_files_for_the_builtin_theme(self):
        self.assertEqual(
            Template(self.template).render(Context({})),
            static("themes/webstead-default-2026/static/css/theme.css"),
        )


class ThemePreviewTests(TestCase):
    def setUp(self):
        page = "<!doctype html><html><body><p>{marker}</p></body></html>"
        install_test_theme(
            "live",
            activate=True,
            extra_files=[("templates/core/index.html", page.format(marker="LIVE-MARKER"))],
        )
        self.draft = install_test_theme(
            "draft-theme",
            extra_files=[("templates/core/index.html", page.format(marker="PREVIEW-MARKER"))],
        ).published_revision

    def test_preview_renders_the_inactive_theme_and_not_the_admin(self):
        from core.theme_preview import make_token
        from core.theme_runtime import get_active_theme

        token = make_token(self.draft)
        live = self.client.get("/")
        preview = self.client.get("/", {"theme_preview": token})
        admin = self.client.get("/admin/login/", {"theme_preview": token})

        self.assertContains(live, "LIVE-MARKER")
        self.assertNotContains(live, "Theme preview")
        self.assertContains(preview, "PREVIEW-MARKER")
        self.assertContains(preview, "Theme preview")
        self.assertEqual(preview["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(preview["Cache-Control"], "private, no-store")
        self.assertEqual(preview["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertNotContains(admin, "PREVIEW-MARKER")
        self.assertNotContains(admin, "Theme preview")
        self.assertEqual(get_active_theme().slug, "live")
        self.assertContains(self.client.get("/"), "LIVE-MARKER")

    def test_banner_updates_a_content_length_set_earlier(self):
        from django.http import HttpResponse

        from core.theme_preview import mark_preview_response

        response = HttpResponse("<html><body><p>page</p><script src=x></script></body></html>")
        response["Content-Length"] = str(len(response.content))

        mark_preview_response(response, "draft-theme")

        self.assertIn(b"Theme preview", response.content)
        self.assertEqual(response["Content-Length"], str(len(response.content)))

    def test_bad_or_expired_token_keeps_the_live_theme(self):
        from unittest.mock import patch

        from core.theme_preview import make_token

        with patch("django.core.signing.time.time", return_value=1):
            expired = make_token(self.draft)
        expired_response = self.client.get("/", {"theme_preview": expired})
        forged = self.client.get("/", {"theme_preview": f"{self.draft.theme_id}.{self.draft.pk}"})

        self.assertContains(expired_response, "LIVE-MARKER")
        self.assertNotContains(expired_response, "PREVIEW-MARKER")
        self.assertContains(forged, "LIVE-MARKER")
        self.assertNotIn("noindex", forged.get("X-Robots-Tag", ""))

    def test_template_cache_key_includes_the_preview_theme(self):
        from django.template.engine import Engine

        from core.template_loaders import ThemeAwareCachedLoader
        from core.theme_runtime import begin_request, end_request, load_revision

        loader = ThemeAwareCachedLoader(Engine(), [])
        plain = loader.cache_key("core/index.html")
        begin_request(load_revision(self.draft))
        try:
            preview = loader.cache_key("core/index.html")
        finally:
            end_request()

        self.assertNotEqual(plain, preview)
        self.assertTrue(preview.startswith(f"{self.draft.pk}@"))


class MigrationsInSyncTests(TestCase):
    def test_no_missing_migrations(self):
        out = io.StringIO()
        try:
            call_command("makemigrations", "--check", "--dry-run", stdout=out, stderr=out)
        except SystemExit:
            self.fail(f"Models have changes without migrations:\n{out.getvalue()}")


def _addrinfo(*addresses):
    return [(None, None, None, "", (address, 0)) for address in addresses]


class OutboundURLGuardTests(TestCase):
    def test_rejects_non_http_schemes(self):
        from core.outbound import UnsafeURLError, safe_urlopen, validate_outbound_url

        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://example.com/"):
            with self.subTest(url=url), self.assertRaises(UnsafeURLError):
                validate_outbound_url(url)
        with self.assertRaises(UnsafeURLError):
            safe_urlopen("file:///etc/passwd")

    def test_rejects_private_and_special_ip_literals(self):
        from core.outbound import UnsafeURLError, validate_outbound_url

        for url in (
            "http://127.0.0.1/",
            "http://10.0.0.5:6379/",
            "http://169.254.169.254/metadata/v1/",
            "http://100.64.0.1/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://localhost/",
            "http://vtodo-redis.localhost/",
        ):
            with self.subTest(url=url), self.assertRaises(UnsafeURLError):
                validate_outbound_url(url)

    def test_rejects_hostnames_resolving_to_private_addresses(self):
        from core.outbound import UnsafeURLError, validate_outbound_url

        with mock.patch("core.outbound.socket.getaddrinfo", return_value=_addrinfo("172.18.0.4")):
            with self.assertRaises(UnsafeURLError):
                validate_outbound_url("http://vtodo-redis:6379/")
        # One private answer among public ones is still refused.
        with mock.patch(
            "core.outbound.socket.getaddrinfo", return_value=_addrinfo("93.184.215.14", "10.0.0.1")
        ):
            with self.assertRaises(UnsafeURLError):
                validate_outbound_url("https://mixed.example.org/")

    def test_rejects_credentials_in_url(self):
        from core.outbound import UnsafeURLError, validate_outbound_url

        with self.assertRaises(UnsafeURLError):
            validate_outbound_url("https://user:pass@93.184.215.14/")

    def test_allows_public_hosts(self):
        from core.outbound import validate_outbound_url

        with mock.patch("core.outbound.socket.getaddrinfo", return_value=_addrinfo("93.184.215.14")):
            self.assertEqual(validate_outbound_url("https://public.example.org/a"), "https://public.example.org/a")

    def test_safe_get_refuses_redirect_to_private_address(self):
        from core.outbound import UnsafeURLError, safe_get

        redirect = mock.Mock(status_code=302, headers={"Location": "http://169.254.169.254/metadata/v1/"})
        with mock.patch("core.outbound.socket.getaddrinfo", return_value=_addrinfo("93.184.215.14")), \
                mock.patch("core.outbound.requests.get", return_value=redirect) as mocked_get:
            with self.assertRaises(UnsafeURLError):
                safe_get("https://public.example.org/start", timeout=5)
        self.assertEqual(mocked_get.call_count, 1)
        self.assertFalse(mocked_get.call_args.kwargs["allow_redirects"])

    def test_safe_urlopen_redirect_handler_refuses_private_target(self):
        import urllib.request

        from core.outbound import UnsafeURLError, _GuardedRedirectHandler

        handler = _GuardedRedirectHandler()
        request = urllib.request.Request("https://public.example.org/start")
        with self.assertRaises(UnsafeURLError):
            handler.redirect_request(request, None, 302, "Found", {}, "http://127.0.0.1:8000/admin/")
        with self.assertRaises(UnsafeURLError):
            handler.redirect_request(request, None, 302, "Found", {}, "file:///etc/passwd")

    def test_connection_refused_when_peer_is_private(self):
        # Covers DNS rebinding: the name checked as public, the socket landed elsewhere.
        from core.outbound import UnsafeURLError, _check_peer

        sock = mock.Mock()
        sock.getpeername.return_value = ("10.0.0.7", 80)
        with self.assertRaises(UnsafeURLError):
            _check_peer(sock)
        sock.close.assert_called_once()

    def test_opener_has_no_file_or_ftp_handlers(self):
        from core.outbound import _opener

        self.assertEqual(set(_opener.handle_open), {"http", "https"})

    def test_webmention_with_private_source_is_rejected_without_fetching(self):
        from micropub.webmention import verify_webmention_source

        with mock.patch("core.outbound._opener.open") as mocked_open:
            ok, error, retry = verify_webmention_source(
                "http://169.254.169.254/metadata/v1/", "https://example.com/post/"
            )
        self.assertFalse(ok)
        self.assertFalse(retry)
        self.assertIn("public", error)
        mocked_open.assert_not_called()


class CanonicalUrlTests(TestCase):
    def test_uses_site_configuration_site_url(self):
        from blog.models import Post
        from core.canonical import build_canonical_url

        config = SiteConfiguration.get_solo()
        config.site_url = "https://example.com"
        config.save(update_fields=["site_url"])
        post = Post.objects.create(title="Hello", slug="hello", kind=Post.NOTE, content="Hi")

        canonical = build_canonical_url(post)

        self.assertEqual(canonical, "https://example.com/blog/post/hello/")

    @override_settings(SITE_BASE_URL="https://fallback.example/")
    def test_empty_site_url_falls_back_to_site_base_url(self):
        from core.canonical import build_canonical_url

        self.assertEqual(SiteConfiguration.get_solo().site_url, "")
        post = Post.objects.create(title="Hello", slug="hello", kind=Post.NOTE, content="Hi")

        self.assertEqual(build_canonical_url(post), "https://fallback.example/blog/post/hello/")


class OpenGraphImageTests(TestCase):
    def test_first_content_image_url_extracts_markdown_image_and_alt(self):
        from core.og import first_content_image_url

        content = (
            "Intro text\n\n"
            "![wren logo](https://cdn.example/wren.png)\n\n"
            "![second](https://cdn.example/second.png)\n"
        )
        self.assertEqual(
            first_content_image_url(content),
            ("https://cdn.example/wren.png", "wren logo"),
        )

    def test_first_content_image_url_skips_code_blocks_and_data_uris(self):
        from core.og import first_content_image_url

        content = (
            "```md\n![not real](https://cdn.example/code.png)\n```\n\n"
            '<img src="data:image/png;base64,AAAA" alt="inline">\n\n'
            '<img src="/media/hero.jpg" alt="Hero shot">\n'
        )
        self.assertEqual(
            first_content_image_url(content),
            ("/media/hero.jpg", "Hero shot"),
        )

    def test_first_content_image_url_empty_without_images(self):
        from core.og import first_content_image_url

        self.assertEqual(first_content_image_url("Just plain text."), ("", ""))
        self.assertEqual(first_content_image_url(""), ("", ""))

    def test_page_falls_back_to_first_inline_content_image(self):
        from django.utils import timezone

        page = Page.objects.create(
            title="Uses",
            slug="uses-og-test",
            content="My setup:\n\n![desk setup](https://cdn.example/desk.jpg)\n",
            published_on=timezone.now(),
        )
        response = self.client.get(reverse("page", kwargs={"slug": page.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["og_image"], "https://cdn.example/desk.jpg")
        self.assertEqual(response.context["og_image_alt"], "desk setup")
