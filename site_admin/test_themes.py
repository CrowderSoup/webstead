"""The themes page."""
import io
import json
import re
import zipfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from core import theme_store
from core.models import SiteConfiguration, Theme
from core.test_utils import install_test_theme

INDEX = "templates/core/index.html"
BUILTIN = "webstead-default-2026"


def page(marker):
    return f"<!doctype html><html><body><p>{marker}</p></body></html>"


class ThemePageTests(TestCase):
    def setUp(self):
        self.url = reverse("site_admin:theme_settings")
        staff = get_user_model().objects.create_user(username="editor", password="x", is_staff=True)
        self.client.force_login(staff)
        install_test_theme("live", activate=True, extra_files=[(INDEX, page("LIVE"))])
        install_test_theme("other", extra_files=[(INDEX, page("OTHER"))])

    def theme(self, slug="live"):
        return Theme.objects.get(slug=slug)

    def draft(self, slug="live", marker="DRAFT"):
        return theme_store.save_draft(self.theme(slug), {INDEX: page(marker).encode()})

    def forms(self):
        """{(action, slug, revision number or None): its fields} for every button on the page."""
        found = {}
        for form in re.findall(r"<form .*?</form>", self.client.get(self.url).content.decode(), re.S):
            fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', form))
            if "slug" in fields:
                fields["question"] = re.search(r'data-question="([^"]*)"', form)[1]
                found[(fields["action"], fields["slug"], fields.get("number"))] = fields
        return found

    def press(self, fields):
        response = self.client.post(self.url, fields)
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        return [str(message) for message in get_messages(response.wsgi_request)][-1]

    def test_the_page_offers_what_applies_to_each_theme(self):
        self.draft()
        theme_store.create_theme("fresh", "Fresh", {INDEX: page("NEW").encode(), "static/a.css": b""})

        forms = self.forms()

        self.assertEqual(
            set(forms),
            {
                ("discard", "live", None),
                ("publish", "live", None),
                ("activate", "other", None),
                ("discard", "fresh", None),
                ("activate", "fresh", None),
                ("activate", BUILTIN, None),
            },
        )
        self.assertIn("changes the live site at once", forms[("publish", "live", None)]["question"])
        self.assertIn("deletes it", forms[("discard", "fresh", None)]["question"])

    def test_publish_and_revert(self):
        self.draft(marker="TWO")
        self.assertIn("revision 2. It is live now", self.press(self.forms()[("publish", "live", None)]))
        self.assertContains(self.client.get("/"), "TWO")

        self.assertIn("published as revision 3", self.press(self.forms()[("revert", "live", "1")]))
        self.assertContains(self.client.get("/"), "LIVE")

    def test_activate_and_discard(self):
        self.draft("other")
        forms = self.forms()
        self.assertIn("doesn't change", forms[("publish", "other", None)]["question"])
        self.press(forms[("activate", "other", None)])
        self.assertContains(self.client.get("/"), "OTHER")

        self.assertIn("Discarded", self.press(self.forms()[("discard", "other", None)]))
        self.assertIsNone(self.theme("other").draft_revision)
        self.press(self.forms()[("activate", BUILTIN, None)])
        self.assertEqual(SiteConfiguration.objects.get().active_theme, BUILTIN)

    def test_a_stale_page_changes_nothing(self):
        self.draft(marker="REVIEWED")
        self.draft("other")
        stale = self.forms()
        self.draft(marker="NEWER")
        for action in ("publish", "discard"):
            self.assertIn("Nothing changed", self.press(stale[(action, "live", None)]))
        self.assertContains(self.client.get("/"), "LIVE")
        self.assertIsNotNone(self.theme().draft_revision)

        # "The live site doesn't change" was true when this page was shown.
        theme_store.activate("other")
        self.assertIn("active theme changed", self.press(stale[("publish", "other", None)]))
        self.assertContains(self.client.get("/"), "OTHER")
        for fields in ({}, {"action": "publish", "slug": "nope", "active": "other"}, {"action": "revert", "slug": "live", "active": "other", "number": "x"}):
            self.assertIn("Nothing changed", self.press(fields))

    def test_it_says_when_the_chosen_theme_is_missing(self):
        SiteConfiguration.objects.update(active_theme="gone")

        self.assertContains(self.client.get(self.url), "gone, which has nothing published")
        self.assertIn(("activate", BUILTIN, None), self.forms())

    def test_only_staff(self):
        revision = self.theme().published_revision_id
        urls = [
            self.url,
            reverse("site_admin:theme_download", args=[BUILTIN]),
            reverse("site_admin:theme_download", args=["live", revision]),
        ]
        reader = Client()
        reader.force_login(get_user_model().objects.create_user(username="reader", password="x"))
        for client in (Client(), reader):
            for url in urls:
                self.assertNotEqual(client.get(url).status_code, 200)
            client.post(self.url, {"action": "activate", "slug": BUILTIN, "active": "live"})
        self.assertEqual(SiteConfiguration.objects.get().active_theme, "live")

    # zip files

    def upload(self, files, name="theme.zip"):
        data = files
        if isinstance(files, dict):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zipped:
                for path, content in files.items():
                    zipped.writestr(path, content)
            data = buffer.getvalue()
        return self.client.post(self.url, {"action": "upload", "archive": SimpleUploadedFile(name, data)})

    def test_a_download_can_be_uploaded_again(self):
        revision = self.theme().published_revision
        url = reverse("site_admin:theme_download", args=["live", revision.pk])
        archive = self.client.get(url)
        self.assertIn('filename="live-1.zip"', archive["Content-Disposition"])

        self.assertRedirects(self.upload(archive.content), self.url)

        self.assertEqual(self.theme().draft_revision.files, revision.files)
        self.assertEqual(self.theme().published_revision, revision)
        builtin = self.client.get(reverse("site_admin:theme_download", args=[BUILTIN]))
        self.assertIn(f"{BUILTIN}/theme.json", zipfile.ZipFile(io.BytesIO(builtin.content)).namelist())
        self.assertContains(self.upload(builtin.content), "which theme it is")
        missing = reverse("site_admin:theme_download", args=["other", revision.pk])
        self.assertEqual(self.client.get(missing).status_code, 404)

    def test_a_new_theme_from_a_zip(self):
        meta = json.dumps({"slug": "zipped", "label": "Zipped"})
        files = {"x/theme.json": meta, "x/templates/a.html": "hi", "x/static/a.css": "", "x/README.md": "", "x/.git/a": ""}
        self.assertRedirects(self.upload(files | {"x/static/.DS_Store": "", "__MACOSX/x/theme.json": ""}), self.url)

        self.assertEqual(set(self.theme("zipped").draft_revision.files), {"theme.json", "templates/a.html", "static/a.css"})

    def test_bad_zips_change_nothing(self):
        meta = json.dumps({"slug": "bad", "label": "Bad"})
        good = {"theme.json": meta, "templates/a.html": "", "static/a.css": ""}
        for files, text in (
            (b"not a zip", "be read"),
            ({"a.txt": ""}, "needs a theme.json"),
            (good | {"theme.json": "[]"}, "needs a theme.json"),
            (good | {"theme.json": '{"slug": 5}'}, "slug must be"),
            (good | {"static/../../x.css": ""}, "static/../../x.css"),
            (good | {"static/run.sh": ""}, "run.sh"),
            (good | {"templates/a.html": "{% if %}"}, "compile"),
        ):
            with self.subTest(text=text):
                self.assertContains(self.upload(files), text)
        with mock.patch("core.theme_bundle.MAX_FILE_BYTES", 100):
            self.assertContains(self.upload(good | {"static/bomb.css": "a" * 100_000}), "too large")
        with mock.patch("core.theme_bundle.MAX_FILES", 2):
            self.assertContains(self.upload(good), "at most 2 files")
        self.assertContains(self.upload(good, "theme.tar"), "Only .zip")
        self.assertFalse(Theme.objects.filter(slug="bad").exists())
