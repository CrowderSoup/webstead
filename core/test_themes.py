"""The theme store, how it renders, and the import of older themes."""
import io
import json
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db import connection
from django.template import TemplateDoesNotExist, engines
from django.template.engine import Engine
from django.test import SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import override_settings
from django.utils import timezone

from . import theme_bundle, theme_runtime, theme_storage, theme_store
from .management.commands.bootstrap_storage import _bucket_policy
from .models import SiteConfiguration, Theme, ThemeInstall, ThemeRevision
from .template_loaders import ThemeAwareCachedLoader
from .test_utils import build_test_theme, install_test_theme, theme_files
from .theme_preview import make_token, preview_path


def page(marker):
    return f"<!doctype html><html><body><p>{marker}</p></body></html>"


INDEX = "templates/core/index.html"


class ThemeStorageMixin:
    """Keep theme files in a temporary directory, and start with nothing remembered."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        backend = {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": directory.name},
        }
        override = override_settings(STORAGES={**settings.STORAGES, "themes": backend})
        override.enable()
        self.addCleanup(override.disable)
        self.restart()

    def restart(self):
        """What a new process with an empty cache knows."""
        theme_runtime.forget_loaded()
        cache.clear()

    def stored(self, revision=None):
        base = self.root / theme_storage.ROOT
        if revision is not None:
            base = base / str(revision.theme_id) / str(revision.pk)
        return sorted(path.relative_to(base).as_posix() for path in base.rglob("*") if path.is_file())

    def outage(self):
        return mock.patch.object(FileSystemStorage, "open", side_effect=OSError("storage is down"))


class ThemeStoreTests(ThemeStorageMixin, TestCase):
    def test_a_theme_made_for_widgets_still_works(self):
        source = '{% load static author widgets %}<p>[{% render_widget_area "footer" %}]</p>'
        install_test_theme(
            "older",
            activate=True,
            extra_files=[(INDEX, source)],
            metadata={"widget_areas": [{"slug": "footer", "label": "Footer"}]},
        )

        self.assertContains(self.client.get("/"), "<p>[]</p>", html=True)

    def test_a_patch_makes_a_new_revision_and_leaves_the_published_one(self):
        theme = install_test_theme("sample", extra_files=[("static/css/a.css", "a{}")])
        published = theme.published_revision

        draft = theme_store.save_draft(
            theme, {"static/css/b.css": b"b{}"}, delete=["static/style.css"], note="Add b"
        )

        theme.refresh_from_db()
        self.assertEqual(theme.published_revision, published)
        self.assertEqual(theme.draft_revision, draft)
        self.assertIsNone(draft.number)
        self.assertEqual(
            self.stored(draft), ["static/css/a.css", "static/css/b.css", "templates/base.html", "theme.json"]
        )
        self.assertEqual(self.stored(draft), sorted(draft.files))
        self.assertIn("static/style.css", self.stored(published))
        self.assertEqual(theme_store.read_file(draft, "static/css/a.css"), b"a{}")
        self.assertEqual(draft.files["static/css/b.css"]["content_type"], "text/css; charset=utf-8")
        self.assertEqual(draft.files["static/css/b.css"]["size"], 3)

    def test_replace_drops_everything_else(self):
        theme = install_test_theme("sample", extra_files=[("static/css/a.css", "a{}")])

        draft = theme_store.save_draft(theme, theme_files("sample"), mode="replace")

        self.assertEqual(self.stored(draft), ["static/style.css", "templates/base.html", "theme.json"])

    def test_a_superseded_draft_is_deleted_and_the_published_revision_is_not(self):
        theme = install_test_theme("sample")
        first = theme_store.save_draft(theme, {"static/style.css": b"1"})

        with self.captureOnCommitCallbacks(execute=True):
            second = theme_store.save_draft(theme, {"static/style.css": b"2"})

        self.assertFalse(ThemeRevision.objects.filter(pk=first.pk).exists())
        self.assertEqual(self.stored(first), [])
        self.assertTrue(self.stored(second))
        self.assertTrue(self.stored(theme.published_revision))

    def test_publish_numbers_the_draft_without_writing_files(self):
        theme = install_test_theme("sample", metadata={"label": "Old"})
        draft = theme_store.save_draft(theme, {"theme.json": b'{"label": "New"}'})

        with (
            mock.patch.object(theme_storage, "write_files") as write,
            mock.patch.object(theme_storage, "copy_files") as copy,
        ):
            published = theme_store.publish_draft(theme, note="Rename", expected_draft=draft.pk)

        theme.refresh_from_db()
        write.assert_not_called()
        copy.assert_not_called()
        self.assertEqual(published.pk, draft.pk)
        self.assertEqual((published.number, published.note), (2, "Rename"))
        self.assertIsNotNone(published.published_at)
        self.assertEqual(theme.published_revision_id, draft.pk)
        self.assertIsNone(theme.draft_revision)
        self.assertEqual(theme.label, "New")
        with self.assertRaises(theme_store.ThemeNotFound):
            theme_store.publish_draft(theme)

    def test_publish_refuses_a_draft_that_was_not_reviewed(self):
        theme = install_test_theme("sample")
        reviewed = theme_store.save_draft(theme, {"static/style.css": b"1"})
        theme_store.save_draft(theme, {"static/style.css": b"2"})

        with self.assertRaises(theme_store.ThemeConflict):
            theme_store.publish_draft(theme, expected_draft=reviewed.pk)

        self.assertEqual(Theme.objects.get().published_revision.number, 1)

    def test_revert_publishes_the_old_contents_as_a_new_revision(self):
        theme = install_test_theme("sample", extra_files=[("static/style.css", "one")])
        first = theme.published_revision
        theme_store.save_draft(theme, {"static/style.css": b"two"})
        theme_store.publish_draft(theme)
        draft = theme_store.save_draft(theme, {"static/style.css": b"three"})

        reverted = theme_store.revert(theme, 1)

        theme.refresh_from_db()
        self.assertEqual(reverted.number, 3)
        self.assertEqual(theme.published_revision, reverted)
        self.assertEqual(theme.draft_revision, draft)
        self.assertEqual(reverted.files, first.files)
        self.assertEqual(theme_store.read_file(reverted, "static/style.css"), b"one")
        self.assertEqual(reverted.note, "Revert to revision 1")
        self.assertEqual(sorted(theme.revisions.exclude(number=None).values_list("number", flat=True)), [1, 2, 3])
        with self.assertRaises(theme_store.ThemeNotFound):
            theme_store.revert(theme, 9)
        with self.assertRaises(theme_store.ThemeConflict):
            theme_store.revert(theme, 3)

    def test_discarding_the_only_draft_frees_the_slug(self):
        theme = theme_store.create_theme("sample", "Sample", theme_files("sample"))
        draft = theme.draft_revision

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(theme_store.discard_draft(theme))
            self.assertFalse(theme_store.discard_draft(theme))

        self.assertEqual(self.stored(draft), [])
        self.assertFalse(Theme.objects.installed().exists())
        theme_store.create_theme("sample", "Sample", theme_files("sample"))

    def test_create_writes_theme_json_and_refuses_taken_and_bad_slugs(self):
        files = {"templates/base.html": b"x", "static/a.css": b""}
        theme = theme_store.create_theme("sample", "My Sample", files)

        self.assertEqual(theme.draft_revision.metadata["label"], "My Sample")
        self.assertIsNone(theme.published_revision)
        for slug, error in (
            ("sample", theme_store.ThemeConflict),
            ("webstead-default-2026", theme_store.ThemeConflict),
            ("../up", theme_store.ThemeInvalid),
            ("Sample", theme_store.ThemeInvalid),
        ):
            with self.subTest(slug=slug), self.assertRaises(error):
                theme_store.create_theme(slug, "Again", files)

    def test_deleting_a_theme_takes_its_revisions_but_a_used_revision_is_protected(self):
        from django.db.models import RestrictedError

        theme = install_test_theme("sample")
        theme_store.save_draft(theme, {"static/style.css": b"2"})
        with self.assertRaises(RestrictedError):
            theme.published_revision.delete()

        Theme.objects.get().delete()

        self.assertFalse(ThemeRevision.objects.exists())

    def test_a_write_that_fails_partway_changes_nothing_and_cleans_up(self):
        theme = install_test_theme("sample", activate=True, extra_files=[(INDEX, page("LIVE"))])
        before = self.stored()
        save = FileSystemStorage.save
        calls = []

        def flaky(storage, name, content, **kwargs):
            calls.append(name)
            if len(calls) > 2:
                raise OSError("disk full")
            return save(storage, name, content, **kwargs)

        changes = {f"static/{n}.css": b"x" for n in range(6)} | {INDEX: page("NEW").encode()}
        with mock.patch.object(FileSystemStorage, "save", flaky):
            with self.assertRaisesMessage(theme_store.ThemeStorageError, "nothing changed"):
                theme_store.save_draft(theme, changes)

        theme.refresh_from_db()
        self.assertIsNone(theme.draft_revision)
        self.assertEqual(self.stored(), before)
        self.assertEqual(ThemeRevision.objects.count(), 1)
        self.assertContains(self.client.get("/"), "LIVE")

    def test_files_that_could_not_be_deleted_are_retried_later(self):
        theme = install_test_theme("sample")
        first = theme_store.save_draft(theme, {"static/style.css": b"1"})
        with (
            mock.patch.object(FileSystemStorage, "delete", side_effect=OSError("down")),
            self.assertLogs("core.theme_store", "WARNING"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            theme_store.discard_draft(theme)
        self.assertTrue(self.stored(first))

        ThemeRevision.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(hours=2))
        with self.captureOnCommitCallbacks(execute=True):
            theme_store.save_draft(theme, {"static/style.css": b"2"})

        self.assertEqual(self.stored(first), [])
        self.assertFalse(ThemeRevision.objects.filter(pk=first.pk).exists())

    def _interleave(self, other):
        """Run ``other`` once, after a save has read its base but before it finishes."""
        write = theme_store._write_revision
        pending = [other]

        def wrapped(*args, **kwargs):
            if pending:
                pending.pop()()
            return write(*args, **kwargs)

        return mock.patch.object(theme_store, "_write_revision", wrapped)

    def test_overlapping_patches_both_survive(self):
        theme = install_test_theme("sample")

        with self._interleave(lambda: theme_store.save_draft(theme, {"static/a.css": b"a"})):
            draft = theme_store.save_draft(theme, {"static/b.css": b"b"})

        self.assertIn("static/a.css", draft.files)
        self.assertIn("static/b.css", draft.files)
        self.assertEqual(self.stored(draft), sorted(draft.files))

    def test_expected_base_refuses_an_overlapping_change(self):
        theme = install_test_theme("sample")
        base = theme.published_revision_id

        with self._interleave(lambda: theme_store.save_draft(theme, {"static/a.css": b"a"})):
            with self.assertRaises(theme_store.ThemeConflict):
                theme_store.save_draft(theme, {"static/b.css": b"b"}, expected_base=base)
        with self.assertRaises(theme_store.ThemeConflict):
            theme_store.save_draft(theme, {"static/b.css": b"b"}, expected_base=base)

        theme.refresh_from_db()
        self.assertIn("static/a.css", theme.draft_revision.files)
        self.assertNotIn("static/b.css", theme.draft_revision.files)

    def test_a_patch_during_a_publish_keeps_both(self):
        theme = install_test_theme("sample")
        theme_store.save_draft(theme, {"static/a.css": b"a"})

        with self._interleave(lambda: theme_store.publish_draft(theme)):
            draft = theme_store.save_draft(theme, {"static/b.css": b"b"})

        theme.refresh_from_db()
        self.assertEqual(theme.published_revision.number, 2)
        self.assertNotIn("static/b.css", theme.published_revision.files)
        self.assertEqual(theme.draft_revision, draft)
        self.assertIn("static/a.css", draft.files)


@skipUnlessDBFeature("has_select_for_update")
class ThemeStoreThreadTests(ThemeStorageMixin, TransactionTestCase):
    def _together(self, *functions):
        barrier = threading.Barrier(len(functions))
        errors = []

        def run(function):
            try:
                barrier.wait()
                function()
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(function,)) for function in functions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return errors

    def test_concurrent_patches_and_a_publish_lose_nothing(self):
        theme = install_test_theme("sample")
        theme_store.save_draft(theme, {"static/0.css": b"0"})

        errors = self._together(
            lambda: theme_store.save_draft(theme, {"static/1.css": b"1"}),
            lambda: theme_store.save_draft(theme, {"static/2.css": b"2"}),
            lambda: theme_store.publish_draft(theme),
        )

        # A publish that raced with a save refuses rather than publish something else.
        self.assertTrue(all(isinstance(exc, theme_store.ThemeConflict) for exc in errors), errors)
        theme.refresh_from_db()
        latest = theme.draft_revision or theme.published_revision
        self.assertLessEqual({"static/0.css", "static/1.css", "static/2.css"}, set(latest.files))
        self.assertEqual(self.stored(latest), sorted(latest.files))
        numbers = list(theme.revisions.exclude(number=None).values_list("number", flat=True))
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_two_imports_at_once_make_one_revision(self):
        files = theme_files("sample")

        errors = self._together(*[lambda: theme_store.import_theme("sample", files)] * 2)

        self.assertEqual(errors, [])
        revision = ThemeRevision.objects.get()
        self.assertEqual(revision.number, 1)
        self.assertEqual(self.stored(), [f"{revision.theme_id}/{revision.pk}/{p}" for p in sorted(files)])


class ThemeValidationTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.theme = install_test_theme("sample")

    def refused(self, changes, **kwargs):
        with self.assertRaises(theme_store.ThemeInvalid) as caught:
            theme_store.save_draft(self.theme, changes, **kwargs)
        self.theme.refresh_from_db()
        self.assertIsNone(self.theme.draft_revision)
        return {issue.code for issue in caught.exception.issues}, str(caught.exception)

    def test_unsafe_and_misplaced_paths(self):
        for path, code in (
            ("../other/templates/base.html", "unsafe_path"),
            ("templates/../../x.html", "unsafe_path"),
            ("/etc/passwd", "unsafe_path"),
            ("templates\\x.html", "unsafe_path"),
            ("templates//x.html", "unsafe_path"),
            ("static/a\x00.css", "unsafe_path"),
            ("static/.htaccess.css", "hidden_path"),
            ("node_modules/x.js", "path_location"),
            ("static/run.sh", "suffix"),
            ("templates/logo.png", "suffix"),
            ("static/" + "a" * 200 + ".css", "path_too_long"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.refused({path: b""})[0], {code})
        self.assertIn("path_conflict", self.refused({"static/style.css/a.css": b""})[0])

    def test_limits(self):
        with mock.patch.object(theme_bundle, "MAX_FILE_BYTES", 10):
            self.assertIn("static/big.css is 11 bytes", self.refused({"static/big.css": b"x" * 11})[1])
        with mock.patch.object(theme_bundle, "MAX_TEMPLATE_BYTES", 200):
            self.assertIn("file_too_large", self.refused({"templates/big.html": b"x" * 201})[0])
        with mock.patch.object(theme_bundle, "MAX_FILES", 3):
            self.assertIn("too_many_files", self.refused({"static/one-more.css": b""})[0])
        with mock.patch.object(theme_bundle, "MAX_TOTAL_BYTES", 20):
            self.assertIn("theme_too_large", self.refused({"static/a.css": b"x"})[0])

    def test_theme_json(self):
        for content, text in (
            (b"{", "line 1"),
            (b"[]", "JSON object"),
            (b'{"label": "x", "version": 1}', "version must be a string"),
            (b'{"label": "x", "slug": "other"}', "'other'"),
            (b'{"label": "a\\u0000"}', "NUL"),
            (b'{"label": "x", "n": NaN}', "theme.json can't be used"),
        ):
            with self.subTest(content=content):
                self.assertIn(text, self.refused({"theme.json": content})[1])

    def test_a_syntax_error_names_the_file_line_and_tag(self):
        codes, message = self.refused({"templates/blog/post.html": b"ok\n{% if x %}\n{% nonsense %}{% endif %}"})

        self.assertEqual(codes, {"template_syntax"})
        self.assertIn("templates/blog/post.html line 3", message)
        self.assertIn("nonsense", message)

    def test_every_problem_is_reported_at_once(self):
        message = self.refused({"templates/a.html": b"{% if %}", "templates/b.html": b"{{ x|nope }}"})[1]

        self.assertIn("templates/a.html", message)
        self.assertIn("templates/b.html", message)

    def test_extends_and_includes_are_checked_against_the_merged_theme(self):
        self.assertIn("missing_template", self.refused({"templates/a.html": b"{% include 'no.html' %}"})[0])
        self.assertIn("missing_parent", self.refused({"templates/a.html": b"{% extends 'a.html' %}"})[0])

        theme_store.save_draft(
            self.theme,
            {
                "templates/part.html": b"part",
                "templates/a.html": b"{% extends 'base.html' %}{% block x %}{% include 'part.html' %}{% endblock %}",
                "templates/b.html": b"{% include 'core/svg/email.svg' %}{% include unknown %}",
            },
        )
        with self.assertRaisesMessage(theme_store.ThemeInvalid, "templates/a.html includes 'part.html'"):
            theme_store.save_draft(self.theme, {}, delete=["templates/part.html"])

    def test_blocked_libraries(self):
        for source in (
            b"{% load debug %}",
            b"{% load static log %}",
            b"{% load get_admin_log from log %}",
            # The first tag never closes on its line, so Django only sees the second.
            b"{% load static from static\n{% load log %}",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.refused({"templates/x.txt": source})[0], {"blocked_library"})

    def test_deleting_a_missing_file_and_bad_arguments(self):
        with self.assertRaisesMessage(theme_store.ThemeNotFound, "static/none.css"):
            theme_store.save_draft(self.theme, {}, delete=["static/none.css"])
        self.assertIn(
            "changed_and_deleted",
            self.refused({"static/style.css": b""}, delete=["static/style.css"])[0],
        )
        self.assertIn("missing_static", self.refused({}, delete=["static/style.css"])[0])
        with self.assertRaises(ValueError):
            theme_store.save_draft(self.theme, {}, mode="merge")
        with self.assertRaises(theme_store.ThemeNotFound):
            theme_store.read_file(self.theme.published_revision, "../../secret")

    def test_the_builtin_theme_passes_the_same_checks(self):
        root = theme_runtime.builtin_root() / "webstead-default-2026"
        files = {
            path.relative_to(root).as_posix(): path.read_bytes()
            for folder in ("templates", "static")
            for path in (root / folder).rglob("*")
            if path.is_file()
        } | {"theme.json": (root / "theme.json").read_bytes()}

        theme_store.create_theme("copy", "Copy", files)


class ThemeRenderingTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.theme = install_test_theme("live", activate=True, extra_files=[(INDEX, page("ONE"))])

    def publish(self, marker):
        theme_store.save_draft(self.theme, {INDEX: page(marker).encode()})
        return theme_store.publish_draft(self.theme)

    def test_unknown_and_unpublished_themes_use_the_builtin_one(self):
        theme_store.create_theme("draft-only", "Draft", theme_files("draft-only", extra_files=[(INDEX, "DRAFT")]))
        for slug in ("", "missing", "draft-only", "webstead-default-2026"):
            with self.subTest(slug=slug):
                SiteConfiguration.objects.update(active_theme=slug)
                response = self.client.get("/")
                self.assertEqual(response.context["theme"]["slug"], "webstead-default-2026")
                self.assertContains(response, "/static/themes/webstead-default-2026/static/css/theme.css")

    def test_a_page_the_theme_leaves_out_comes_from_the_builtin_theme(self):
        """Its consent screen, sign-in page and feed items have no copy among the app templates."""
        from blog.models import Post

        Post.objects.create(title="Hi", slug="hi", content="FEED-BODY", kind="note", published_on=timezone.now())
        theme_store.save_draft(self.theme, {"templates/base.html": b"MINE {% block content %}{% endblock %}"})
        theme_store.publish_draft(self.theme)

        self.assertContains(self.client.get("/blog/feed/"), "FEED-BODY")
        self.assertContains(self.client.get("/indieauth/login"), "MINE")
        self.assertContains(self.client.get("/indieauth/authorize"), "MINE", status_code=400)

    def test_a_warm_request_reads_no_storage_and_resolves_the_theme_once(self):
        self.client.get("/")
        for forget in (lambda: None, theme_runtime.forget_loaded):
            forget()
            with (
                mock.patch.object(theme_storage, "_storage", side_effect=AssertionError("storage call")),
                mock.patch.object(
                    theme_runtime, "_live_revision", wraps=theme_runtime._live_revision
                ) as resolve,
            ):
                self.assertContains(self.client.get("/"), "ONE")
            self.assertEqual(resolve.call_count, 1)
        with self.assertNumQueries(1):
            theme_runtime.get_active_theme()

    def test_a_cold_cache_reads_from_storage(self):
        self.restart()

        self.assertContains(self.client.get("/"), "ONE")

    def test_a_damaged_cache_entry_is_ignored(self):
        self.restart()
        cache.set(theme_runtime._cache_key(self.theme.published_revision_id), '{"templates/base.html": "BAD"}')

        self.assertContains(self.client.get("/"), "ONE")

    def test_an_outage_on_a_cold_cache_uses_the_builtin_theme_for_everything(self):
        self.restart()
        with self.outage() as opened, self.assertLogs("core.theme_runtime", "ERROR"):
            response = self.client.get("/")
            tries = opened.call_count
            again = self.client.get("/blog/")
            missing = self.client.get("/nope/")

            self.assertEqual(opened.call_count, tries)  # no retry for a while
        for result, status in ((response, 200), (again, 200), (missing, 404)):
            self.assertContains(
                result, "/static/themes/webstead-default-2026/static/css/theme.css", status_code=status
            )
            self.assertNotContains(result, theme_storage.ROOT, status_code=status)
        self.assertEqual(response.context["theme"]["slug"], "webstead-default-2026")
        self.assertEqual(theme_runtime.configured_theme().slug, "live")

        with mock.patch.object(theme_runtime.time, "monotonic", return_value=1e12):
            self.assertContains(self.client.get("/"), "ONE")

    def test_an_outage_does_not_affect_a_warm_process_or_a_cache_failure_a_cold_one(self):
        self.client.get("/")
        with self.outage():
            self.assertContains(self.client.get("/"), "ONE")

        theme_runtime.forget_loaded()
        with (
            mock.patch.object(theme_runtime.cache, "get", side_effect=OSError("redis is down")),
            mock.patch.object(theme_runtime.cache, "set", side_effect=OSError("redis is down")),
            self.assertLogs("core.theme_runtime", "WARNING"),
        ):
            self.assertIn(INDEX, theme_runtime.get_active_theme().templates)

    def _worker(self):
        engine = Engine(
            loaders=[
                (
                    "core.template_loaders.ThemeAwareCachedLoader",
                    [
                        "core.template_loaders.ThemeTemplateLoader",
                        "django.template.loaders.app_directories.Loader",
                    ],
                )
            ]
        )
        return engine.template_loaders[0]

    def test_two_workers_see_a_publish_on_their_next_request(self):
        workers = [self._worker(), self._worker()]
        for worker in workers:
            self.assertIn("ONE", worker.get_template("core/index.html").source)
            self.assertIs(worker.get_template("core/index.html"), worker.get_template("core/index.html"))

        self.publish("TWO")

        for worker in workers:
            self.assertIn("TWO", worker.get_template("core/index.html").source)

    def test_one_request_keeps_one_theme(self):
        theme_runtime.begin_request()
        try:
            before = theme_runtime.get_active_theme()
            self.publish("TWO")
            self.assertIs(theme_runtime.get_active_theme(), before)
        finally:
            theme_runtime.end_request()
        self.assertIsNot(theme_runtime.get_active_theme(), before)

    def test_old_revisions_leave_memory(self):
        worker = self._worker()
        for number in range(10):
            self.publish(f"N{number}")
            worker.get_template("core/index.html")
            with self.assertRaises(TemplateDoesNotExist):
                worker.get_template("nope.html")

        keys = {key.split(":", 1)[0] for key in worker.get_template_cache}
        self.assertEqual(len(keys), ThemeAwareCachedLoader.max_themes)
        self.assertLessEqual(len(theme_runtime._loaded), theme_runtime.MAX_LOADED)
        self.assertIn("N9", worker.get_template("core/index.html").source)

    def test_a_preview_shows_one_revision_to_one_request(self):
        draft = theme_store.save_draft(self.theme, {INDEX: page("DRAFT").encode()})

        preview = self.client.get(preview_path(draft))
        live = self.client.get("/")

        self.assertContains(preview, "DRAFT")
        self.assertContains(preview, "Theme preview")
        self.assertContains(live, "ONE")
        self.assertNotIn("X-Robots-Tag", live)

    async def test_previews_stay_in_their_request_under_asgi(self):
        from asgiref.sync import sync_to_async

        draft = await sync_to_async(theme_store.save_draft)(self.theme, {INDEX: page("DRAFT").encode()})

        preview = await self.async_client.get(preview_path(draft))
        live = await self.async_client.get("/")

        self.assertContains(preview, "DRAFT")
        self.assertContains(preview, "Theme preview")
        self.assertContains(live, "ONE")
        self.assertIsNone(theme_runtime._request.get())

    def test_a_preview_of_a_replaced_draft_shows_the_live_theme(self):
        draft = theme_store.save_draft(self.theme, {INDEX: page("DRAFT").encode()})
        link = preview_path(draft)
        with self.captureOnCommitCallbacks(execute=True):
            theme_store.save_draft(self.theme, {INDEX: page("NEWER").encode()})

        response = self.client.get(link)

        self.assertContains(response, "ONE")
        self.assertNotIn("X-Robots-Tag", response)

    def test_the_builtin_theme_can_be_previewed(self):
        response = self.client.get("/", {"theme_preview": make_token()})

        self.assertNotContains(response, "ONE")
        self.assertContains(response, "Theme preview")

    def test_static_urls(self):
        theme = theme_runtime.get_active_theme()
        prefix = f"/media/theme-revisions/{self.theme.pk}/{self.theme.published_revision_id}/static/"

        self.assertEqual(theme.static_url("style.css"), f"{prefix}style.css")
        self.assertEqual(theme.static_url("/style.css"), f"{prefix}style.css")
        self.assertEqual(theme.static_url(f"{theme.static_prefix}style.css"), f"{prefix}style.css")
        self.assertEqual(theme.static_url("missing.css"), f"{prefix}missing.css")
        self.assertEqual(theme.static_url("../templates/base.html"), prefix)
        self.assertEqual(theme.static_url(""), prefix)


class ThemeS3StorageTests(SimpleTestCase):
    def setUp(self):
        self.storage = theme_storage.ThemeS3Storage(
            access_key="a",
            secret_key="b",
            bucket_name="bucket",
            region_name="sfo3",
            custom_domain="cdn.example.com",
            querystring_auth=False,
            default_acl="public-read",
            object_parameters={"CacheControl": "max-age=86400"},
        )
        self.storage.client = mock.Mock()

    def test_static_files_are_public_and_cached_for_good(self):
        self.storage.write_bytes("theme-revisions/1/2/static/css/x.css", b"x")

        self.storage.client.put_object.assert_called_once_with(
            Bucket="bucket",
            Key="theme-revisions/1/2/static/css/x.css",
            Body=b"x",
            ACL="public-read",
            CacheControl="public, max-age=31536000, immutable",
            ContentType="text/css; charset=utf-8",
        )
        self.assertEqual(
            self.storage.url("theme-revisions/1/2/static/css/x.css"),
            "https://cdn.example.com/theme-revisions/1/2/static/css/x.css",
        )

    def test_everything_else_is_private(self):
        for path in ("templates/base.html", "theme.json", "templates/static/x.html", "static"):
            with self.subTest(path=path):
                self.storage.write_bytes(f"theme-revisions/1/2/{path}", b"x")
                self.assertEqual(self.storage.client.put_object.call_args.kwargs["ACL"], "private")

    def test_copies_set_the_acl_again(self):
        self.storage.copy_object(
            "theme-revisions/1/2/templates/base.html", "theme-revisions/1/3/templates/base.html"
        )

        sent = self.storage.client.copy_object.call_args.kwargs
        self.assertEqual(sent["ACL"], "private")
        self.assertEqual(sent["MetadataDirective"], "REPLACE")
        self.assertEqual(sent["CopySource"]["Key"], "theme-revisions/1/2/templates/base.html")
        self.assertEqual(sent["Key"], "theme-revisions/1/3/templates/base.html")

    def test_timeouts_are_short(self):
        self.assertLessEqual(self.storage.client_config.connect_timeout, 3)
        self.assertLessEqual(self.storage.client_config.read_timeout, 10)

    def test_the_bucket_policy_leaves_theme_sources_out(self):
        statement = _bucket_policy("bucket")["Statement"][0]

        self.assertNotIn("Resource", statement)
        self.assertEqual(
            statement["NotResource"],
            [
                "arn:aws:s3:::bucket/theme-revisions/*/templates/*",
                "arn:aws:s3:::bucket/theme-revisions/*/theme.json",
            ],
        )


class ThemeImportTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.legacy = tempfile.TemporaryDirectory()
        self.disk = tempfile.TemporaryDirectory()
        self.addCleanup(self.legacy.cleanup)
        self.addCleanup(self.disk.cleanup)
        override = override_settings(THEMES_ROOT=self.disk.name)
        override.enable()
        self.addCleanup(override.disable)
        patch = mock.patch(
            "core.management.commands.theme_import.get_theme_storage",
            return_value=FileSystemStorage(location=self.legacy.name),
        )
        patch.start()
        self.addCleanup(patch.stop)

    def legacy_theme(self, slug, *, root=None, install=True, **kwargs):
        path = build_test_theme(slug, root or Path(self.legacy.name) / "themes", **kwargs)
        if install:
            ThemeInstall.objects.create(slug=slug, source_type=ThemeInstall.SOURCE_STORAGE)
        return path

    def activate(self, slug):
        config = SiteConfiguration.get_solo()
        config.active_theme = slug
        config.save()

    def run_import(self):
        out = io.StringIO()
        call_command("theme_import", stdout=out, stderr=out)
        return out.getvalue()

    def snapshot(self):
        root = Path(self.legacy.name)
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def test_imports_theme_files_once_and_leaves_the_old_ones(self):
        self.legacy_theme(
            "ink",
            extra_files=[
                (INDEX, page("IMPORTED")),
                ("README.md", "docs"),
                (".git/config", "secret"),
                ("node_modules/x/index.js", "x"),
                ("static/.DS_Store", "x"),
            ],
        )
        self.activate("ink")
        before = self.snapshot()

        output = self.run_import()
        response = self.client.get("/")
        revision = ThemeRevision.objects.get()
        self.run_import()

        self.assertEqual(ThemeRevision.objects.get(), revision)
        self.assertEqual((revision.number, revision.theme.slug), (1, "ink"))
        self.assertEqual(
            sorted(revision.files), ["static/style.css", "templates/base.html", INDEX, "theme.json"]
        )
        self.assertIn("left out hidden file static/.DS_Store", output)
        self.assertEqual(self.snapshot(), before)
        self.assertContains(response, "IMPORTED")

    def test_saved_settings_become_constants_that_render_the_same(self):
        fields = {
            "accent": {"type": "color", "default": "#000000"},
            "kept": {"type": "color", "default": "#123456"},
            "user": {"type": "string", "default": "guest", "label": "Usér"},
            "blank": {"type": "string", "default": "x"},
            "cursor": {"type": "boolean", "default": True},
            "width": {"type": "number", "default": 3},
            "layout": {"type": "select", "choices": ["wide", "narrow"], "default": "wide"},
            "odd": {"type": "number", "default": 1},
            "no_default": {"type": "string"},
            "unset": {"type": "string"},
            "cleared": {"type": "string", "default": "x"},
        }
        saved = {
            "accent": "#4ade80",
            "user": 'a "quoted" <é>',
            "blank": "",
            "cursor": False,
            "width": 0.0,
            "layout": "narrow",
            "odd": "not a number",
            "no_default": "now set",
            "cleared": None,
            "not_a_field": "ignored",
        }
        source = (
            "{% for name, value in theme.settings.items|dictsort:0 %}{{ name }}={{ value }};{% endfor %}"
            "{{ theme.settings.accent|default:'none' }} {{ theme.settings.blank|default:'fallback' }}"
            "{% if theme.settings.cursor %}CURSOR{% endif %}[{{ theme.settings.unset }}]"
        )
        # How templates got their settings when they were saved in the database.
        before = {
            name: saved[name] if name in saved else definition["default"]
            for name, definition in fields.items()
            if name in saved or "default" in definition
        }
        expected = engines["django"].from_string(source).render({"theme": {"settings": before}})
        self.legacy_theme("ink", metadata={"settings": {"fields": fields}}, extra_files=[(INDEX, source)])
        self.legacy_theme("plain", metadata={"settings": {"fields": fields}})
        self.activate("ink")
        SiteConfiguration.objects.update(theme_settings={"ink": saved, "webstead-default-2026": {"radius_sm": "1px"}})

        output = self.run_import()

        self.assertEqual(self.client.get("/").content.decode(), expected)
        self.assertIn("accent=#4ade80", expected)
        revision = Theme.objects.get(slug="ink").published_revision
        self.assertEqual(revision.metadata["settings"]["fields"]["user"]["label"], "Usér")
        self.assertNotIn("not_a_field", revision.metadata["settings"]["fields"])
        self.assertEqual(json.loads(theme_store.read_file(revision, "theme.json")), revision.metadata)
        # No saved values: theme.json is copied byte for byte.
        plain = Theme.objects.get(slug="plain").published_revision
        original = (Path(self.legacy.name) / "themes/plain/theme.json").read_bytes()
        self.assertEqual(theme_store.read_file(plain, "theme.json"), original)
        self.assertIn("webstead-default-2026 no longer apply", output)

    def test_settings_that_are_not_declared_properly_do_not_stop_an_import(self):
        for number, declared in enumerate((None, [], {"fields": []}, {"fields": {"a": "x"}}, {})):
            slug = f"odd-{number}"
            self.legacy_theme(slug, metadata={"settings": declared})
            self.activate(slug)
            SiteConfiguration.objects.update(theme_settings={slug: {"a": 1}})
            with self.subTest(declared=declared):
                self.run_import()
                self.assertEqual(theme_runtime.get_active_theme().slug, slug)
                self.assertEqual(theme_runtime.get_active_theme().settings, {})

    def test_falls_back_to_disk_and_needs_no_install_record_for_the_active_theme(self):
        self.legacy_theme("ink", root=self.disk.name, install=False)
        self.activate("ink")

        self.run_import()

        self.assertEqual(Theme.objects.get().published_revision.number, 1)

    def test_an_interrupted_import_is_finished_next_time(self):
        self.legacy_theme("ink")
        with mock.patch.object(theme_storage, "write_files", side_effect=OSError("down")):
            with self.assertLogs("core.management.commands.theme_import", "ERROR"):
                self.run_import()
        self.assertFalse(Theme.objects.installed().exists())

        self.run_import()

        self.assertEqual(Theme.objects.get().published_revision.number, 1)

    def test_one_bad_theme_does_not_stop_the_others_and_a_bad_active_one_is_loud(self):
        self.legacy_theme("aaa", extra_files=[("templates/base.html", "{% broken %}")])
        self.legacy_theme("zzz")
        ThemeInstall.objects.create(slug="gone", source_type=ThemeInstall.SOURCE_GIT)
        self.activate("aaa")

        with self.assertLogs("core.management.commands.theme_import", "ERROR") as logs:
            output = self.run_import()

        self.assertEqual([theme.slug for theme in Theme.objects.installed()], ["zzz"])
        self.assertIn("THE ACTIVE THEME 'aaa' WAS NOT IMPORTED", output)
        self.assertIn("CRITICAL", "".join(logs.output))
        self.assertIn("'gone' was not imported", output)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_a_read_failure_does_not_publish_part_of_a_theme(self):
        self.legacy_theme("ink")
        with self.outage(), self.assertLogs("core.management.commands.theme_import", "ERROR"):
            self.run_import()

        self.assertFalse(ThemeRevision.objects.exists())

    def test_size_is_strict_and_other_problems_are_warnings(self):
        self.legacy_theme(
            "odd",
            metadata={"version": 3, "slug": "other"},
            extra_files=[("templates/blog/x.html", "{% nope %}"), ("static/font.ttf", "x")],
        )
        self.legacy_theme("big", extra_files=[("static/big.css", "x" * 50)])
        with (
            mock.patch.object(theme_bundle, "MAX_FILE_BYTES", 40),
            self.assertLogs("core.management.commands.theme_import", "WARNING"),
        ):
            output = self.run_import()

        theme = Theme.objects.installed().get()
        self.assertEqual(theme.slug, "odd")
        for text in ("static/font.ttf", "templates/blog/x.html line 1", "version must be", "'other'"):
            self.assertIn(text, output)
        self.assertIn("static/big.css is 50 bytes", output)

    def test_startup_imports_after_migrating_unless_told_not_to(self):
        calls = []
        with mock.patch(
            "core.management.commands.startup.call_command", side_effect=lambda name, *a, **k: calls.append(name)
        ):
            call_command("startup", stdout=io.StringIO())
            with mock.patch.dict("os.environ", {"THEME_IMPORT": "false"}):
                call_command("startup", stdout=io.StringIO())

        self.assertEqual(calls[:4], ["migrate", "bootstrap_storage", "theme_import", "collectstatic"])
        self.assertNotIn("theme_import", calls[4:])

    def test_saving_site_settings_keeps_an_active_theme_that_was_not_imported(self):
        self.activate("ink")
        self.client.force_login(
            get_user_model().objects.create_user(username="staff", password="x", is_staff=True)
        )

        response = self.client.get("/admin/site/")
        data = {name: value for name, value in response.context["site"].initial.items() if value is not None}
        for prefix in ("urls", "emails"):
            data |= {f"{prefix}-TOTAL_FORMS": 0, f"{prefix}-INITIAL_FORMS": 0}
        response = self.client.post("/admin/site/", data | {"title": "Renamed"})

        self.assertEqual(response.status_code, 302, response.context and response.context["site"].errors)
        config = SiteConfiguration.objects.get()
        self.assertEqual((config.title, config.active_theme), ("Renamed", "ink"))
