import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Optional
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.template import Context, Template
from django.test import Client, TestCase, RequestFactory, TransactionTestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.templatetags.static import static
from django.utils import timezone
from django.core.files.storage import FileSystemStorage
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
    ThemeInstall,
)
from .apps import CoreConfig, _reset_startup_state
from .theme_sync import reconcile_installed_themes
from .tasks import purge_expired_sessions
from .themes import (
    ThemeUploadError,
    get_theme,
    ingest_theme_archive,
    install_theme_from_git,
    resolve_theme_settings,
    theme_storage_healthcheck,
    theme_exists_in_storage,
    update_theme_from_git,
)
from .theme_validation import validate_theme_dir
from .test_utils import build_test_theme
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
        self.assertIn(f"http://testserver{reverse('posts_by_tag', kwargs={'tag': tag.tag})}", body)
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
        with tempfile.TemporaryDirectory() as root, override_settings(THEMES_ROOT=root):
            build_test_theme(
                "legacy",
                root,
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
    before = [("core", "0060_siteconfiguration_feed_placement")]
    after = [("core", "0061_copy_default_feed_kinds")]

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

    def test_incoming_webmention_creates_no_entry(self):
        from micropub.models import Webmention
        from microsub.models import Channel, Entry

        self.assertTrue(Channel.objects.filter(uid="notifications").exists())
        Webmention.objects.create(
            source="https://source.example/post",
            target="http://testserver/blog/post/hello/",
            status=Webmention.ACCEPTED,
            is_incoming=True,
        )

        self.assertFalse(Entry.objects.exists())

    def test_startup_does_not_import_the_signal_receivers(self):
        code = "import django, sys; django.setup(); sys.exit('microsub.signals' in sys.modules)"
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "THEME_STARTUP_SYNC_ENABLED": "False",
        }
        result = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR, env=env)
        self.assertEqual(result.returncode, 0)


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


class _SyncThread:
    """Runs the thread target synchronously so tests don't have timing issues."""

    def __init__(self, target=None, daemon=None, name=None):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class ThemeStartupReconcileTests(TestCase):
    def setUp(self):
        super().setUp()
        _reset_startup_state()

    def test_ready_reconciles_themes_from_installed_records(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            slug = "sample"
            build_test_theme(slug, Path(storage_root) / "themes")
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_STORAGE)

            with override_settings(
                THEMES_ROOT=themes_root,
                THEME_STORAGE_PREFIX="themes",
                THEMES_STARTUP_RECONCILE=True,
            ), mock.patch("core.themes.get_theme_storage", return_value=storage), \
                    mock.patch("core.apps._in_management_cmd", return_value=False):
                with self.assertLogs("core.apps", level="INFO") as logs:
                    CoreConfig("core", importlib.import_module("core")).ready()

            local_theme_dir = Path(themes_root) / slug
            self.assertTrue((local_theme_dir / "theme.json").exists())
            self.assertTrue((local_theme_dir / "templates" / "base.html").exists())
            record = ThemeInstall.objects.get(slug=slug)
            self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_SUCCESS)
            self.assertIn("Reconciled 1 theme(s) on startup", "\n".join(logs.output))

    def test_ready_logs_warning_when_reconcile_unavailable(self):
        with override_settings(THEMES_STARTUP_RECONCILE=True):
            with mock.patch("core.apps.reconcile_installed_themes", side_effect=Exception("boom")), \
                    mock.patch("core.apps._in_management_cmd", return_value=False):
                with self.assertLogs("core.apps", level="WARNING") as logs:
                    CoreConfig("core", importlib.import_module("core")).ready()

        self.assertIn("Skipping theme reconciliation on startup", "\n".join(logs.output))


class ThemeReconciliationTests(TestCase):
    def test_restores_missing_local_from_storage(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            slug = "sample"
            build_test_theme(slug, Path(storage_root) / "themes")
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_STORAGE)

            with override_settings(
                THEMES_ROOT=themes_root,
                THEME_STORAGE_PREFIX="themes",
            ), mock.patch("core.themes.get_theme_storage", return_value=storage):
                results = reconcile_installed_themes()

            record = ThemeInstall.objects.get(slug=slug)
            local_theme_dir = Path(themes_root) / slug
            self.assertTrue((local_theme_dir / "theme.json").exists())
            self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_SUCCESS)
            self.assertTrue(any(result.restored for result in results))

    def test_warns_when_storage_missing_and_upload_disabled(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            slug = "sample"
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_UPLOAD)
            build_test_theme(slug, Path(themes_root))

            with override_settings(
                THEMES_ROOT=themes_root,
                THEME_STORAGE_PREFIX="themes",
                THEMES_STARTUP_UPLOAD_MISSING=False,
            ), mock.patch("core.themes.get_theme_storage", return_value=storage):
                with self.assertLogs("core.theme_sync", level="WARNING") as logs:
                    results = reconcile_installed_themes()

            record = ThemeInstall.objects.get(slug=slug)
            self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_FAILED)
            self.assertIn('detail="missing in storage"', "\n".join(logs.output).lower())
            self.assertEqual(record.last_sync_error, "missing in storage")
            self.assertFalse(any(result.restored for result in results))

    def test_rehydrates_missing_git_theme(self):
        with tempfile.TemporaryDirectory() as themes_root:
            slug = "sample"
            install = ThemeInstall.objects.create(
                slug=slug,
                source_type=ThemeInstall.SOURCE_GIT,
                source_url="https://example.com/themes.git",
                source_ref="main",
            )

            def _fake_rehydrate(target_install, *, base_dir=None):
                build_test_theme(target_install.slug, base_dir or themes_root)
                return True

            with override_settings(THEMES_ROOT=themes_root):
                with mock.patch("core.theme_sync.rehydrate_theme_from_git", side_effect=_fake_rehydrate) as rehydrate:
                    results = reconcile_installed_themes()

            install.refresh_from_db()
            rehydrate.assert_called_once()
            self.assertEqual(install.last_sync_status, ThemeInstall.STATUS_SUCCESS)
            self.assertTrue(any(result.restored for result in results))
            self.assertTrue((Path(themes_root) / slug / "theme.json").exists())

    def test_storage_unavailable_sets_failure_status(self):
        with tempfile.TemporaryDirectory() as themes_root:
            slug = "sample"
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_UPLOAD)
            build_test_theme(slug, Path(themes_root))

            with override_settings(THEMES_ROOT=themes_root):
                with mock.patch("core.theme_sync.theme_exists_in_storage", side_effect=Exception("boom")):
                    with self.assertLogs("core.theme_sync", level="WARNING") as logs:
                        reconcile_installed_themes()

            record = ThemeInstall.objects.get(slug=slug)
            self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_FAILED)
            self.assertIn('detail="storage unavailable"', "\n".join(logs.output).lower())
            self.assertEqual(record.last_sync_error, "storage unavailable")

    def test_dry_run_reports_without_writing(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            slug = "sample"
            build_test_theme(slug, Path(storage_root) / "themes")
            install = ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_STORAGE)

            with override_settings(
                THEMES_ROOT=themes_root,
                THEME_STORAGE_PREFIX="themes",
            ), mock.patch("core.themes.get_theme_storage", return_value=storage):
                results = reconcile_installed_themes(dry_run=True)

            install.refresh_from_db()
            self.assertEqual(install.last_sync_status, "")
            self.assertFalse((Path(themes_root) / slug / "theme.json").exists())
            self.assertEqual(results[0].action, "downloaded")


class ThemeReconcileCommandTests(TestCase):
    def test_strict_mode_raises_on_failure(self):
        with tempfile.TemporaryDirectory() as themes_root:
            slug = "sample"
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_UPLOAD)
            build_test_theme(slug, Path(themes_root))

            with override_settings(THEMES_ROOT=themes_root):
                with mock.patch("core.theme_sync.theme_exists_in_storage", return_value=False):
                    with self.assertLogs("core.theme_sync", level="WARNING"):
                        with self.assertRaises(CommandError):
                            call_command(
                                "theme_reconcile",
                                "--strict",
                                verbosity=0,
                                stdout=io.StringIO(),
                                stderr=io.StringIO(),
                            )


class ThemeListCommandTests(TestCase):
    def test_list_command_outputs_text(self):
        ThemeInstall.objects.create(
            slug="alpha",
            source_type=ThemeInstall.SOURCE_UPLOAD,
            last_sync_status=ThemeInstall.STATUS_SUCCESS,
        )

        out = io.StringIO()
        call_command("theme_list", stdout=out)
        output = out.getvalue()

        self.assertIn("SLUG", output)
        self.assertIn("alpha", output)
        self.assertIn("upload", output)

    def test_list_command_outputs_json(self):
        ThemeInstall.objects.create(
            slug="beta",
            source_type=ThemeInstall.SOURCE_GIT,
            source_url="https://user:pass@example.com/themes.git?token=secret",
            source_ref="main",
            last_sync_status=ThemeInstall.STATUS_FAILED,
        )

        out = io.StringIO()
        call_command("theme_list", "--json", stdout=out)
        payload = json.loads(out.getvalue())

        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["slug"], "beta")
        self.assertEqual(payload[0]["source_ref"], "main")
        self.assertEqual(payload[0]["source_url"], "https://example.com/themes.git")

    def test_list_command_filters_by_slug(self):
        ThemeInstall.objects.create(slug="alpha", source_type=ThemeInstall.SOURCE_UPLOAD)
        ThemeInstall.objects.create(slug="beta", source_type=ThemeInstall.SOURCE_UPLOAD)

        out = io.StringIO()
        call_command("theme_list", "--slug", "beta", stdout=out)
        output = out.getvalue()

        self.assertIn("beta", output)
        self.assertNotIn("alpha", output)


class ThemeStorageTests(TestCase):
    def test_theme_exists_in_storage_handles_missing_key_error(self):
        class MissingKeyError(Exception):
            def __init__(self, message="NoSuchKey"):
                super().__init__(message)
                self.response = {"Error": {"Code": "NoSuchKey"}}

        class FakeStorage:
            def listdir(self, prefix):
                raise MissingKeyError("An error occurred (NoSuchKey) when calling the ListObjects operation: None")

        with mock.patch("core.themes.get_theme_storage", return_value=FakeStorage()):
            exists = theme_exists_in_storage("sample")

        self.assertFalse(exists)


class ThemeStorageHealthcheckTests(TestCase):
    def test_healthcheck_success_read_only(self):
        with tempfile.TemporaryDirectory() as storage_root:
            storage = FileSystemStorage(location=storage_root)
            (Path(storage_root) / "themes").mkdir(parents=True, exist_ok=True)
            with override_settings(THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    result = theme_storage_healthcheck()

        self.assertTrue(result["ok"])
        self.assertTrue(result["read_ok"])
        self.assertFalse(result["write_test"])
        self.assertEqual(result["errors"], [])

    def test_healthcheck_success_with_write_test(self):
        with tempfile.TemporaryDirectory() as storage_root:
            storage = FileSystemStorage(location=storage_root)
            (Path(storage_root) / "themes").mkdir(parents=True, exist_ok=True)
            with override_settings(THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    result = theme_storage_healthcheck(write_test=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["write_ok"])

    def test_healthcheck_auth_failure(self):
        class AuthError(Exception):
            def __init__(self, message="AccessDenied"):
                super().__init__(message)
                self.response = {"Error": {"Code": "AccessDenied"}}

        class FakeStorage:
            def listdir(self, prefix):
                raise AuthError("Access denied")

        with mock.patch("core.themes.get_theme_storage", return_value=FakeStorage()):
            result = theme_storage_healthcheck()

        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["type"], "auth")

    def test_healthcheck_missing_bucket(self):
        class MissingBucketError(Exception):
            def __init__(self, message="NoSuchBucket"):
                super().__init__(message)
                self.response = {"Error": {"Code": "NoSuchBucket"}}

        class FakeStorage:
            def listdir(self, prefix):
                raise MissingBucketError("Bucket does not exist")

        with mock.patch("core.themes.get_theme_storage", return_value=FakeStorage()):
            result = theme_storage_healthcheck()

        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["type"], "missing_bucket")

    def test_healthcheck_network_failure(self):
        class FakeStorage:
            def listdir(self, prefix):
                raise ConnectionError("Connection timed out")

        with mock.patch("core.themes.get_theme_storage", return_value=FakeStorage()):
            result = theme_storage_healthcheck()

        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["type"], "network")


class ThemeValidationTests(TestCase):
    def _build_theme_dir(
        self,
        root: Path,
        *,
        slug: str = "sample",
        include_templates: bool = True,
        include_static: bool = True,
        metadata: Optional[dict] = None,
    ) -> Path:
        theme_dir = root / slug
        theme_dir.mkdir(parents=True, exist_ok=True)
        if include_templates:
            (theme_dir / "templates").mkdir(parents=True, exist_ok=True)
        if include_static:
            (theme_dir / "static").mkdir(parents=True, exist_ok=True)
        payload = metadata or {"slug": slug, "label": "Sample", "version": "1.0"}
        (theme_dir / "theme.json").write_text(json.dumps(payload))
        return theme_dir

    def test_validate_theme_dir_passes_valid_theme(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            theme_dir = build_test_theme("sample", tmp_dir)

            result = validate_theme_dir(theme_dir)

        self.assertTrue(result.is_valid)
        self.assertEqual(result.slug, "sample")
        self.assertEqual(result.metadata.get("version"), "1.0")

    def test_validate_theme_dir_flags_missing_files_and_slug_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            metadata = {"slug": "other", "label": "Broken", "version": 2}
            theme_dir = self._build_theme_dir(
                Path(tmp_dir),
                slug="folder-slug",
                include_templates=False,
                include_static=False,
                metadata=metadata,
            )

            result = validate_theme_dir(theme_dir, expected_slug="expected-slug")

        codes = {issue.code for issue in result.errors}
        self.assertFalse(result.is_valid)
        self.assertIn("missing_templates", codes)
        self.assertIn("missing_static", codes)
        self.assertIn("slug_mismatch_directory", codes)
        self.assertIn("slug_mismatch_expected", codes)
        self.assertIn("invalid_version", codes)

    def test_validate_theme_dir_requires_theme_json(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            theme_dir = Path(tmp_dir) / "no-meta"
            theme_dir.mkdir()

            result = validate_theme_dir(theme_dir)

        codes = {issue.code for issue in result.errors}
        self.assertFalse(result.is_valid)
        self.assertIn("missing_meta", codes)
        self.assertIn("missing_templates", codes)
        self.assertIn("missing_static", codes)

    def test_validate_theme_dir_uses_expected_slug_when_metadata_slug_missing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            theme_dir = self._build_theme_dir(
                Path(tmp_dir),
                slug="tmp6j1c8bag",
                metadata={"label": "Sample", "version": "1.0"},
            )

            result = validate_theme_dir(theme_dir, expected_slug="webstead-default-2026")

        self.assertTrue(result.is_valid)
        self.assertEqual(result.slug, "webstead-default-2026")

    def test_validate_theme_dir_flags_invalid_settings(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            metadata = {"slug": "sample", "label": "Sample", "settings": ["bad"]}
            theme_dir = self._build_theme_dir(Path(tmp_dir), metadata=metadata)

            result = validate_theme_dir(theme_dir)

        codes = {issue.code for issue in result.errors}
        self.assertFalse(result.is_valid)
        self.assertIn("invalid_settings", codes)
        self.assertNotIn("invalid_settings_fields", codes)

    def test_validate_theme_dir_flags_invalid_settings_fields(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            metadata = {"slug": "sample", "label": "Sample", "settings": {"fields": []}}
            theme_dir = self._build_theme_dir(Path(tmp_dir), metadata=metadata)

            result = validate_theme_dir(theme_dir)

        codes = {issue.code for issue in result.errors}
        self.assertFalse(result.is_valid)
        self.assertIn("invalid_settings_fields", codes)

    def test_fixture_theme_is_valid(self):
        fixture_dir = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "themes" / "example"

        result = validate_theme_dir(fixture_dir)

        self.assertTrue(result.is_valid)

    def test_resolve_theme_settings_merges_defaults(self):
        schema = {
            "fields": {
                "accent": {"type": "color", "default": "#111111"},
                "layout": {"type": "string", "default": "wide"},
            }
        }
        stored = {"layout": "narrow"}

        resolved = resolve_theme_settings(schema, stored)

        self.assertEqual(resolved, {"accent": "#111111", "layout": "narrow"})


class ThemeTestHelperTests(TestCase):
    def test_build_test_theme_creates_minimal_structure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            theme_dir = build_test_theme(
                "sample",
                tmp_dir,
                extra_files=[("templates/post.html", "<article></article>")],
            )

            result = validate_theme_dir(theme_dir)
            metadata = json.loads((theme_dir / "theme.json").read_text())

            self.assertTrue(result.is_valid)
            self.assertEqual(metadata["slug"], "sample")
            self.assertTrue((theme_dir / "templates" / "post.html").exists())


class ThemeInstallTests(TestCase):
    def _theme_archive(self, *, slug: str = "sample", version: str = "1.0") -> SimpleUploadedFile:
        buffer = io.BytesIO()
        metadata = {"label": "Sample"}
        if slug:
            metadata["slug"] = slug
        if version:
            metadata["version"] = version
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("theme.json", json.dumps(metadata))
            archive.writestr("templates/base.html", "hello")
            archive.writestr("static/style.css", "body{}")
        buffer.seek(0)
        return SimpleUploadedFile("theme.zip", buffer.read(), content_type="application/zip")

    def _git_env(self):
        env = os.environ.copy()
        env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        return env

    def _git(self, repo_dir: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._git_env(),
        )
        return result.stdout.strip()

    def _init_theme_repo(self, repo_dir: Path, slug: str, *, version: str) -> Path:
        theme_dir = build_test_theme(slug, repo_dir, metadata={"version": version})
        self._git(repo_dir, "init")
        self._git(repo_dir, "add", ".")
        self._git(repo_dir, "commit", "-m", f"init {version}")
        return theme_dir

    def test_upload_rejects_invalid_theme(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("theme.json", json.dumps({"slug": "broken", "label": "Broken"}))
            buffer.seek(0)
            upload = SimpleUploadedFile("broken.zip", buffer.read(), content_type="application/zip")

            with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    with self.assertRaises(ThemeUploadError) as exc:
                        ingest_theme_archive(upload)

        message = str(exc.exception)
        self.assertIn("templates/", message)
        self.assertIn("static/", message)
        self.assertFalse((Path(themes_root) / "broken").exists())

    def test_upload_creates_theme_install_record(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            upload = self._theme_archive()

            with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    theme = ingest_theme_archive(upload)

        record = ThemeInstall.objects.get(slug="sample")

        self.assertEqual(record.source_type, ThemeInstall.SOURCE_UPLOAD)
        self.assertEqual(record.version, "1.0")
        self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_SUCCESS)
        self.assertEqual(record.last_sync_error, "")
        self.assertIsNotNone(record.last_synced_at)
        self.assertEqual(theme.slug, record.slug)

    def test_upload_updates_existing_install_record(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            previous = ThemeInstall.objects.create(
                slug="sample",
                source_type=ThemeInstall.SOURCE_GIT,
                source_url="https://example.com/themes.git",
                source_ref="main",
                version="0.1",
                checksum="abc123",
                last_synced_at=timezone.now() - timedelta(days=1),
                last_sync_status=ThemeInstall.STATUS_FAILED,
            )
            installed_at = previous.installed_at
            upload = self._theme_archive(version="2.0")

            with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    ingest_theme_archive(upload)

        previous.refresh_from_db()

        self.assertEqual(previous.installed_at, installed_at)
        self.assertEqual(previous.source_type, ThemeInstall.SOURCE_UPLOAD)
        self.assertEqual(previous.source_url, "")
        self.assertEqual(previous.source_ref, "")
        self.assertEqual(previous.version, "2.0")
        self.assertEqual(previous.checksum, "")
        self.assertEqual(previous.last_sync_status, ThemeInstall.STATUS_SUCCESS)
        self.assertGreater(previous.last_synced_at, installed_at)

    def test_install_theme_from_git_creates_install_record(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            with tempfile.TemporaryDirectory() as repo_root:
                repo_dir = Path(repo_root)
                self._init_theme_repo(repo_dir, "sample", version="1.0")
                expected_commit = self._git(repo_dir, "rev-parse", "HEAD")

                with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                    with mock.patch("core.themes.get_theme_storage", return_value=storage):
                        theme = install_theme_from_git(str(repo_dir), "sample")

        record = ThemeInstall.objects.get(slug="sample")

        self.assertEqual(record.source_type, ThemeInstall.SOURCE_GIT)
        self.assertEqual(record.source_url, str(repo_dir))
        self.assertEqual(record.version, "1.0")
        self.assertEqual(record.last_synced_commit, expected_commit)
        self.assertEqual(record.last_sync_status, ThemeInstall.STATUS_SUCCESS)
        self.assertEqual(record.last_sync_error, "")
        self.assertIsNotNone(record.last_synced_at)
        self.assertEqual(theme.slug, record.slug)

    def test_install_theme_from_git_checks_out_ref(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            with tempfile.TemporaryDirectory() as repo_root:
                repo_dir = Path(repo_root)
                theme_dir = self._init_theme_repo(repo_dir, "sample", version="1.0")
                base_meta = json.loads((theme_dir / "theme.json").read_text())
                base_meta["version"] = "2.0"
                (theme_dir / "theme.json").write_text(json.dumps(base_meta))
                self._git(repo_dir, "add", "sample/theme.json")
                self._git(repo_dir, "commit", "-m", "bump version")
                first_commit = self._git(repo_dir, "rev-parse", "HEAD~1")

                with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                    with mock.patch("core.themes.get_theme_storage", return_value=storage):
                        theme = install_theme_from_git(str(repo_dir), "sample", ref=first_commit)

        self.assertEqual(theme.version, "1.0")

    def test_install_theme_from_git_rejects_invalid_repo(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            with tempfile.TemporaryDirectory() as repo_root:
                repo_dir = Path(repo_root)
                repo_dir.mkdir(parents=True, exist_ok=True)
                self._git(repo_dir, "init")
                (repo_dir / "README.md").write_text("no theme here")
                self._git(repo_dir, "add", "README.md")
                self._git(repo_dir, "commit", "-m", "docs")

                with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                    with mock.patch("core.themes.get_theme_storage", return_value=storage):
                        with self.assertRaises(ThemeUploadError):
                            install_theme_from_git(str(repo_dir), "sample")

        self.assertFalse((Path(themes_root) / "sample").exists())
        self.assertFalse(ThemeInstall.objects.filter(slug="sample").exists())

    def test_update_theme_from_git_updates_commit(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            with tempfile.TemporaryDirectory() as repo_root:
                repo_dir = Path(repo_root)
                theme_dir = self._init_theme_repo(repo_dir, "sample", version="1.0")
                first_commit = self._git(repo_dir, "rev-parse", "HEAD")
                default_branch = self._git(repo_dir, "symbolic-ref", "--short", "HEAD")
                self._git(repo_dir, "tag", "v1")
                meta = json.loads((theme_dir / "theme.json").read_text())
                meta["version"] = "2.0"
                (theme_dir / "theme.json").write_text(json.dumps(meta))
                self._git(repo_dir, "add", "sample/theme.json")
                self._git(repo_dir, "commit", "-m", "bump version")
                second_commit = self._git(repo_dir, "rev-parse", "HEAD")

                with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                    with mock.patch("core.themes.get_theme_storage", return_value=storage):
                        install_theme_from_git(str(repo_dir), "sample", ref="v1")
                        install = ThemeInstall.objects.get(slug="sample")
                        self.assertEqual(install.last_synced_commit, first_commit)
                        result = update_theme_from_git(install, ref=default_branch)
                        record = ThemeInstall.objects.get(slug="sample")
                        theme_meta = json.loads(
                            (Path(themes_root) / "sample" / "theme.json").read_text()
                        )

                        self.assertTrue(result.updated)
                        self.assertEqual(record.last_synced_commit, second_commit)
                        self.assertEqual(theme_meta["version"], "2.0")
                        self.assertEqual(record.last_sync_error, "")

    def test_theme_update_command_updates_git_theme(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            with tempfile.TemporaryDirectory() as repo_root:
                repo_dir = Path(repo_root)
                theme_dir = self._init_theme_repo(repo_dir, "sample", version="1.0")
                first_commit = self._git(repo_dir, "rev-parse", "HEAD")
                default_branch = self._git(repo_dir, "symbolic-ref", "--short", "HEAD")
                self._git(repo_dir, "tag", "v1")
                meta = json.loads((theme_dir / "theme.json").read_text())
                meta["version"] = "2.0"
                (theme_dir / "theme.json").write_text(json.dumps(meta))
                self._git(repo_dir, "add", "sample/theme.json")
                self._git(repo_dir, "commit", "-m", "bump version")
                second_commit = self._git(repo_dir, "rev-parse", "HEAD")

                with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                    with mock.patch("core.themes.get_theme_storage", return_value=storage):
                        install_theme_from_git(str(repo_dir), "sample", ref="v1")
                        install = ThemeInstall.objects.get(slug="sample")
                        self.assertEqual(install.last_synced_commit, first_commit)
                        out = io.StringIO()
                        call_command(
                            "theme_update",
                            "--slug",
                            "sample",
                            "--ref",
                            default_branch,
                            stdout=out,
                        )
                        install.refresh_from_db()

                        self.assertEqual(install.last_synced_commit, second_commit)
                        self.assertEqual(install.last_sync_error, "")
                        self.assertIn("Updated:", out.getvalue())

    def test_upload_emits_structured_log(self):
        with tempfile.TemporaryDirectory() as storage_root, tempfile.TemporaryDirectory() as themes_root:
            storage = FileSystemStorage(location=storage_root)
            upload = self._theme_archive()

            with override_settings(THEMES_ROOT=themes_root, THEME_STORAGE_PREFIX="themes"):
                with mock.patch("core.themes.get_theme_storage", return_value=storage):
                    with self.assertLogs("core.themes", level="INFO") as logs:
                        ingest_theme_archive(upload)

        output = "\n".join(logs.output)
        self.assertIn('operation="install"', output)
        self.assertIn('source_type="upload"', output)
        self.assertIn('status="success"', output)
        self.assertIn('theme_slug="sample"', output)

    def test_update_theme_from_git_persists_error_and_logs_failure(self):
        install = ThemeInstall.objects.create(
            slug="sample",
            source_type=ThemeInstall.SOURCE_GIT,
            source_url="https://example.com/themes.git",
        )

        with mock.patch("core.themes._run_git", side_effect=ThemeUploadError("boom")):
            with self.assertLogs("core.themes", level="WARNING") as logs:
                with self.assertRaises(ThemeUploadError):
                    update_theme_from_git(install)

        install.refresh_from_db()
        self.assertEqual(install.last_sync_status, ThemeInstall.STATUS_FAILED)
        self.assertIn("boom", install.last_sync_error)
        output = "\n".join(logs.output)
        self.assertIn('operation="update"', output)
        self.assertIn('status="failed"', output)

    def test_expected_slugs_returns_sorted_list(self):
        ThemeInstall.objects.create(slug="beta", source_type=ThemeInstall.SOURCE_UPLOAD)
        ThemeInstall.objects.create(slug="alpha", source_type=ThemeInstall.SOURCE_UPLOAD)

        self.assertEqual(ThemeInstall.objects.expected_slugs(), ["alpha", "beta"])


class ThemeStaticTemplateTagTests(TestCase):
    def test_theme_static_uses_context_active_theme(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            build_test_theme("sample", tmp_dir)
            with override_settings(THEMES_ROOT=tmp_dir):
                theme = get_theme("sample", base_dir=tmp_dir)
                template = Template("{% load theme %}{% theme_static 'css/theme.css' %}")

                rendered = template.render(Context({"active_theme": theme}))

        self.assertEqual(rendered, static("themes/sample/static/css/theme.css"))

    def test_theme_static_falls_back_to_site_configuration(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            build_test_theme("sample", tmp_dir)
            with override_settings(THEMES_ROOT=tmp_dir):
                settings = SiteConfiguration.get_solo()
                settings.active_theme = "sample"
                settings.save()
                template = Template("{% load theme %}{% theme_static 'css/theme.css' %}")

                rendered = template.render(Context({}))

        self.assertEqual(rendered, static("themes/sample/static/css/theme.css"))


class ThemePreviewTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(THEMES_ROOT=self.tmp.name)
        override.enable()
        self.addCleanup(override.disable)
        page = "<!doctype html><html><body><p>{marker}</p></body></html>"
        build_test_theme(
            "live",
            self.tmp.name,
            extra_files=[("templates/core/index.html", page.format(marker="LIVE-MARKER"))],
        )
        build_test_theme(
            "draft-theme",
            self.tmp.name,
            extra_files=[("templates/core/index.html", page.format(marker="PREVIEW-MARKER"))],
        )
        config = SiteConfiguration.get_solo()
        config.active_theme = "live"
        config.save()

    def test_preview_renders_the_inactive_theme_and_not_the_admin(self):
        from core.theme_preview import current_preview_slug, make_token

        token = make_token("draft-theme")
        live = self.client.get("/")
        preview = self.client.get("/", {"theme_preview": token})
        admin = self.client.get("/admin/login/", {"theme_preview": token})

        self.assertContains(live, "LIVE-MARKER")
        self.assertNotContains(live, "Theme preview")
        self.assertContains(preview, "PREVIEW-MARKER")
        self.assertContains(preview, "Theme preview")
        self.assertEqual(preview["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(preview["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertNotContains(admin, "PREVIEW-MARKER")
        self.assertNotContains(admin, "Theme preview")
        self.assertIsNone(current_preview_slug())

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
            expired = make_token("draft-theme")
        expired_response = self.client.get("/", {"theme_preview": expired})
        forged = self.client.get("/", {"theme_preview": "draft-theme"})

        self.assertContains(expired_response, "LIVE-MARKER")
        self.assertNotContains(expired_response, "PREVIEW-MARKER")
        self.assertContains(forged, "LIVE-MARKER")
        self.assertNotIn("noindex", forged.get("X-Robots-Tag", ""))

    def test_template_cache_key_includes_the_preview_theme(self):
        from django.template.engine import Engine

        from core.template_loaders import ThemeAwareCachedLoader
        from core.theme_preview import reset_preview_slug, set_preview_slug

        loader = ThemeAwareCachedLoader(Engine(), [])
        plain = loader.cache_key("core/index.html")
        token = set_preview_slug("other-theme")
        try:
            preview = loader.cache_key("core/index.html")
        finally:
            reset_preview_slug(token)

        self.assertNotEqual(plain, preview)
        self.assertTrue(preview.startswith("other-theme:"))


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
