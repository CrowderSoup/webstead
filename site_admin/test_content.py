from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from analytics.models import Visit
from blog import services
from blog.models import Post
from core.models import Menu, MenuItem, Page, SiteConfiguration
from files.models import Attachment, File
from indieauth.models import IndieAuthClient

JSON = {"Accept": "application/json"}
MEMORY = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class ContentTestCase(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def get(self, name, *args, **params):
        return self.client.get(reverse(f"site_admin:{name}", args=args), params)


class PostListTests(ContentTestCase):
    def post(self, title, **fields):
        fields = {"content": "x", "slug": title.lower(), "published_on": timezone.now(), **fields}
        return Post.objects.create(title=title, **fields)

    def titles(self, **params):
        return [row["post"].title for row in self.get("post_list", **params).context["rows"]]

    def test_filters(self):
        self.post("Run", kind="activity", source="strava", published_on=timezone.now() - timedelta(days=1))
        self.post("Mine")
        self.post("Draft", published_on=None)
        self.post("Later", published_on=timezone.now() + timedelta(days=1))
        self.post("Gone", deleted=True)
        self.assertEqual(self.titles(), ["Draft", "Later", "Mine", "Run"])
        self.assertEqual(self.titles(status="collected"), ["Run"])
        self.assertEqual(self.titles(status="mine"), ["Draft", "Later", "Mine"])
        self.assertEqual(self.titles(status="draft"), ["Draft"])
        self.assertEqual(self.titles(kind="activity"), ["Run"])
        self.assertEqual(self.titles(q="min"), ["Mine"])
        self.assertRedirects(self.get("post_list", status="deleted"), reverse("site_admin:trash_list"))

    def test_says_who_made_it_and_how_often_it_was_read(self):
        IndieAuthClient.objects.create(client_id="https://claude.test/", name="Claude")
        actor = services.Actor(source="mcp", client_id="https://claude.test/")
        post = services.create_post(actor, kind="note", content="x", slug="n", status="published")
        self.post("Run", source="strava")
        self.post("Mine")
        Visit.objects.create(path=post.get_absolute_url())
        Visit.objects.create(path=post.get_absolute_url(), is_suspected_bot=True)
        rows = {row["post"].slug: row for row in self.get("post_list").context["rows"]}
        self.assertEqual({slug: row["from"] for slug, row in rows.items()}, {"n": "Claude", "run": "Strava", "mine": "You"})
        self.assertEqual(rows["n"]["views"], 1)

    def test_the_trash_is_the_only_way_to_delete_for_good(self):
        post = self.post("Soup")
        url = reverse("site_admin:post_permanent_delete", args=["soup"])
        self.assertEqual(self.client.post(url, headers=JSON).status_code, 400)
        services.delete_post(services.Actor(), post)
        self.assertContains(self.get("trash_list"), "Soup")
        self.client.post(url)
        self.assertFalse(Post.objects.exists())


class PageListTests(ContentTestCase):
    def test_says_where_a_page_is_linked(self):
        config = SiteConfiguration.get_solo()
        config.main_menu, config.footer_menu = (Menu.objects.create(title=name) for name in ("Main", "Footer"))
        config.save()
        for slug in ("both", "none"):
            Page.objects.create(title=slug, slug=slug, content="x", published_on=timezone.now())
        MenuItem.objects.create(menu=config.main_menu, text="B", url="/page/both/")
        MenuItem.objects.create(menu=config.footer_menu, text="B", url="http://testserver/page/both")
        rows = {row["page"].slug: row["linked"] for row in self.get("page_list").context["rows"]}
        self.assertEqual(rows, {"both": "In the menu and In the footer", "none": ""})


@override_settings(STORAGES=MEMORY)
class MediaTests(ContentTestCase):
    def file(self, name="a.png", **fields):
        return File.objects.create(kind=File.IMAGE, file=SimpleUploadedFile(name, b"x"), owner=self.staff, **fields)

    def shown(self, **params):
        return set(self.get("file_list", **params).context["page"].object_list)

    def test_unused_leaves_out_every_kind_of_use(self):
        attached, inline, icon, unused = (self.file() for _ in range(4))
        post = Post.objects.create(title="P", slug="p", content=f"![](https://cdn.test/{inline.file.name})")
        Attachment.objects.create(content_object=post, asset=attached, role="photo")
        config = SiteConfiguration.get_solo()
        config.favicon = icon
        config.save()
        self.assertEqual(self.shown(show="unused"), {unused})
        for asset in (attached, inline, icon):
            self.client.post(reverse("site_admin:file_delete", args=[asset.pk]))
        self.assertEqual(File.objects.count(), 4)
        self.assertContains(self.get("file_edit", inline.pk), "In the text of a post")
        self.client.post(reverse("site_admin:file_delete", args=[unused.pk]))
        self.assertFalse(File.objects.filter(pk=unused.pk).exists())

    def test_describing_from_the_list(self):
        blank, described = self.file(caption="Keep me"), self.file(alt_text="Soup")
        self.assertEqual(self.shown(show="undescribed"), {blank})
        self.client.post(reverse("site_admin:file_edit", args=[blank.pk]), {"alt_text": "A bowl"}, headers=JSON)
        blank.refresh_from_db()
        self.assertEqual((blank.alt_text, blank.caption), ("A bowl", "Keep me"))
        self.assertEqual(self.shown(q="soup"), {described})

    def test_upload_several(self):
        files = [SimpleUploadedFile("a.png", b"x", "image/png"), SimpleUploadedFile("b.pdf", b"x", "application/pdf")]
        url = reverse("site_admin:file_create")
        self.assertEqual(self.client.post(url, {"files": files}, headers=JSON).json()["text"], "Uploaded 2 files.")
        self.assertEqual(set(File.objects.values_list("kind", "owner")), {("image", self.staff.pk), ("doc", self.staff.pk)})
        self.assertEqual(self.client.post(url, headers=JSON).status_code, 400)

    def test_back_goes_to_the_filtered_list_only(self):
        asset = self.file()
        self.assertContains(self.get("file_edit", asset.pk, next="/admin/files/?show=unused"), 'href="/admin/files/?show=unused"')
        self.assertNotContains(self.get("file_edit", asset.pk, next="https://evil.test/admin/files/"), "evil.test")


class ContentAccessTests(TestCase):
    def test_needs_staff(self):
        for name in ("post_list", "page_list", "file_list", "trash_list"):
            self.assertEqual(self.client.get(reverse(f"site_admin:{name}")).status_code, 302)
