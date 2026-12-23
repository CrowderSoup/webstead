import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from analytics.models import Visit
from core.models import HCard, HCardEmail, HCardUrl, Menu, MenuItem, Page, Redirect, SiteConfiguration

BLANK = {
    f"{prefix}-{name}": value
    for prefix in ("urls", "emails")
    for name, value in (("TOTAL_FORMS", 0), ("INITIAL_FORMS", 0), ("MIN_NUM_FORMS", 0), ("MAX_NUM_FORMS", 1000))
}
SETTINGS = {"home_feed_mode": "blog", "activity_units": "imperial", "analytics_retention_days": 90, **BLANK}


class SiteTestCase(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.url = reverse("site_admin:site_settings")

    def act(self, name, *args, **data):
        return self.client.post(reverse(f"site_admin:{name}", args=args), data, headers={"Accept": "application/json"})


class SitePageTests(SiteTestCase):
    def test_every_field_belongs_to_the_one_form(self):
        response = self.client.get(self.url)
        for name in ("site", "you"):
            for field in response.context[name]:
                self.assertRegex(response.content.decode(), rf'<[^>]*name="{field.name}"[^>]*form="site-form"')
        self.assertContains(response, 'name="urls-TOTAL_FORMS"')

    def test_saves_the_site(self):
        response = self.client.post(self.url, {
            **SETTINGS, "title": "Soup", "comments_enabled": "on", "placement_photo": "hidden",
            "placement_article": "main_feed", "robots_txt": "User-agent: *",
        })
        self.assertRedirects(response, self.url)
        config = SiteConfiguration.get_solo()
        self.assertEqual((config.title, config.comments_enabled, config.show_social_replies), ("Soup", True, False))
        self.assertEqual(config.feed_placement, {"photo": "hidden"})
        # Someone without a card doesn't get an empty one.
        self.assertFalse(HCard.objects.exists())

    def test_a_mistake_saves_nothing_and_keeps_what_was_typed(self):
        response = self.client.post(self.url, {**SETTINGS, "title": "Typed", "site_url": "nope"})
        self.assertContains(response, "Nothing was saved yet.")
        self.assertContains(response, 'value="Typed"')
        self.assertEqual(SiteConfiguration.objects.get().title, "")

    def test_saves_the_card(self):
        card = HCard.objects.create(user=self.staff, name="Ed", street_address="1 Main St")
        url = HCardUrl.objects.create(hcard=card, value="https://old.example/")
        self.client.post(self.url, {
            **SETTINGS, "name": "Edith", "locality": "Utah",
            "urls-TOTAL_FORMS": 2, "urls-INITIAL_FORMS": 1, "urls-0-id": url.pk, "urls-0-value": url.value,
            "urls-0-kind": "other", "urls-0-DELETE": "on", "urls-1-value": "me@example.com", "urls-1-kind": "email",
            "emails-TOTAL_FORMS": 1, "emails-0-value": "",
        })
        card.refresh_from_db()
        self.assertEqual((card.name, card.locality, card.uid), ("Edith", "Utah", "http://testserver/"))
        self.assertEqual(card.street_address, "1 Main St")
        self.assertEqual([url.value for url in card.urls.all()], ["me@example.com"])
        self.assertFalse(HCardEmail.objects.exists())

    def test_photos(self):
        card = HCard.objects.create(user=self.staff, name="Ed")
        card_fields = {"name": "Ed", "uid": "https://ed.example/"}
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            photos = [
                SimpleUploadedFile("a.jpg", b"a", "image/jpeg"), SimpleUploadedFile("b.jpg", b"b", "image/jpeg"),
                SimpleUploadedFile("c.html", b"c", "text/html"),
            ]
            self.client.post(self.url, {**SETTINGS, **card_fields, "photos": photos})
            first, second = card.photos.all()
            response = self.client.post(self.url, {**SETTINGS, **card_fields, "photo_main": second.pk})
            self.assertRedirects(response, self.url)
            self.assertEqual(card.primary_photo, second)
            self.client.post(self.url, {**SETTINGS, **card_fields, "photo_main": second.pk, "photo_remove": second.pk})
            self.assertEqual(list(card.photos.all()), [first])

    def test_needs_staff(self):
        self.client.logout()
        for name in ("site_settings", "redirect_list", "theme_settings", "section_list", "numbers", "bot_list"):
            self.assertEqual(self.client.get(reverse(f"site_admin:{name}")).status_code, 302)


class MenuTests(SiteTestCase):
    def names(self):
        return [item.text for item in SiteConfiguration.objects.get().main_menu.menuitem_set.order_by("weight", "pk")]

    def test_building_a_menu(self):
        for text in ("Home", "About", "Now"):
            self.assertEqual(self.act("menu_add", "main_menu", text=text, url=f"/{text}/").status_code, 200)
        items = {item.text: item for item in MenuItem.objects.all()}
        menu = items["Home"].menu
        self.act("menu_order", menu.pk, order=f"{items['Now'].pk},{items['Home'].pk}")
        self.assertEqual(self.names(), ["Now", "Home", "About"])

        self.act("menu_item_edit", items["Now"].pk, text="Lately", url="/Now/")
        undo = self.act("menu_item_remove", items["Home"].pk).json()["undo"]
        self.assertEqual(self.names(), ["Lately", "About"])
        self.client.post(undo["url"], undo["fields"])
        self.assertEqual(self.names(), ["Lately", "Home", "About"])

    def test_refuses_doubles_and_scripts(self):
        self.act("menu_add", "main_menu", text="Home", url="/")
        for url in ("/", "javascript:alert(1)", ""):
            self.assertEqual(self.act("menu_add", "main_menu", text="Again", url=url).status_code, 400)
        self.assertEqual(self.names(), ["Home"])

    def test_menus_that_are_not_shown(self):
        spare, shown = Menu.objects.create(title="Spare"), Menu.objects.create(title="Shown")
        self.act("menu_use", shown.pk, action="footer_menu")
        self.assertContains(self.client.get(self.url), "Spare")
        self.assertEqual(self.act("menu_use", shown.pk, action="delete").status_code, 400)
        self.act("menu_use", spare.pk, action="delete")
        self.assertEqual(list(Menu.objects.all()), [shown])


class RedirectTests(SiteTestCase):
    def missing(self, path, people=2, **fields):
        for number in range(people):
            Visit.objects.create(path=path, response_status_code=404, ip_address=f"10.0.0.{number}", **fields)

    def test_suggests_pages_that_moved_and_leaves_out_probes(self):
        Page.objects.create(title="About us", slug="about-us", content="x", published_on=timezone.now(), author=self.staff)
        Redirect.objects.create(from_path="/done/", to_path="/")
        for path in ("/.env", "/wp-login.php", "/phpinfo", "/old", "/page/x.php", "/done", "/page/about-us"):
            self.missing(path, people=5)
        self.missing("/about-us.html", people=4)
        self.missing("/index.xml", people=3)
        self.missing("/page/gone/")
        self.missing("/page/once/", people=1)
        self.missing("/page/crawled/", is_suspected_bot=True)
        rows = self.client.get(self.url).context["missing"]
        self.assertEqual([(row["path"], row["guess"]) for row in rows], [
            ("/about-us.html", "/page/about-us/"), ("/index.xml", "/blog/feed/"), ("/page/gone/", ""),
        ])

    def test_add_edit_remove_and_undo(self):
        data = {"from_path": "/old/", "to_path": "/", "redirect_type": "permanently"}
        self.assertEqual(self.act("redirect_list", **data).status_code, 200)
        for bad in ({"from_path": "/old/"}, {"from_path": "/admin/x"}, {"from_path": "/x/", "to_path": "/x/"}, {"to_path": "javascript:x"}):
            self.assertEqual(self.act("redirect_list", **{**data, **bad}).status_code, 400, bad)
        saved = Redirect.objects.get()
        self.act("redirect_edit", saved.pk, **{**data, "to_path": "/new/"})
        saved.refresh_from_db()
        self.assertEqual(saved.to_path, "/new/")
        undo = self.act("redirect_delete", saved.pk).json()["undo"]
        self.assertFalse(Redirect.objects.exists())
        self.client.post(undo["url"], undo["fields"])
        self.assertEqual(Redirect.objects.get().to_path, "/new/")

    def test_the_form_starts_with_the_missing_address(self):
        response = self.client.get(reverse("site_admin:redirect_list"), {"from": "/gone/"})
        self.assertContains(response, 'value="/gone/"')


class SocialReplyTests(SiteTestCase):
    @override_settings(AKISMET_API_KEY="x")
    def test_replies_wait_when_turned_off(self):
        from collectors.social import responses

        link, reply = mock.Mock(), mock.Mock(is_owner=False)
        verdict = mock.Mock(is_spam=False, classification="ham")
        for on, expected in ((True, "approved"), (False, "pending")):
            SiteConfiguration.objects.update_or_create(pk=1, defaults={"show_social_replies": on})
            with mock.patch.object(responses, "check_comment", return_value=verdict), mock.patch.object(responses, "akismet_payload"):
                self.assertEqual(responses._judge(link, reply)[0], expected)
