"""The contract that theme authors read must match what pages really get."""
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.test.signals import template_rendered
from django.urls import get_resolver, reverse
from django.utils import timezone

from blog.models import Post
from indieauth.models import IndieAuthClient
from projects.models import Project

from . import theme_bundle, theme_store
from .models import Page, SiteConfiguration
from .test_themes import ThemeStorageMixin
from .test_utils import install_pages_theme
from .theme_contract import EVERY_PAGE, PAGES, contract
from .theme_pages import TEMPLATES
from .theme_validation import theme_metadata_issues
from .views import server_error


class ThemeContractTests(ThemeStorageMixin, TestCase):
    def contexts(self, act):
        """{template name: variables it was given} for the first template of each name that act() renders."""
        seen = {}

        def record(sender, template, context, **kwargs):
            variables = set(context.flatten()) - {"True", "False", "None"}
            seen.setdefault(template.name, variables)

        template_rendered.connect(record)
        try:
            act()
        finally:
            template_rendered.disconnect(record)
        return seen

    def check(self, name, act, extra=()):
        given = self.contexts(act)[name]
        page = PAGES[name]
        expected = set(page["context"]) | set(extra)
        if page.get("every_page_context", True):
            expected |= set(EVERY_PAGE)
        self.assertEqual(given, expected, name)
        self.checked.add(name)

    def test_every_page_gets_the_listed_variables(self):
        self.checked = set()
        now = timezone.now()
        Page.objects.create(title="About", slug="about", content="x", published_on=now)
        for kind, _label in Post.KIND_CHOICES:
            Post.objects.create(title=kind, slug=kind, content="x", kind=kind, published_on=now)
        client = Client(raise_request_exception=False)

        self.check("core/index.html", lambda: client.get("/"))
        SiteConfiguration.objects.update(home_feed_mode="home")
        listing = PAGES["core/index.html"]["context_when_home_feed_mode_is_home"]
        self.check("core/index.html", lambda: client.get("/"), listing)
        self.check("core/page.html", lambda: client.get("/page/about/"))
        self.check("blog/posts.html", lambda: client.get("/blog/"))
        for kind, _label in Post.KIND_CHOICES:
            with self.subTest(kind=kind):
                self.check("blog/post.html", lambda: client.get(f"/blog/post/{kind}/"))
        self.check("blog/feed_item.html", lambda: client.get("/blog/feed/"))
        self.check("404.html", lambda: client.get("/nope/"))
        self.check("indieauth/error.html", lambda: client.get("/indieauth/authorize"))
        self.check("micropub/indieauth_login.html", lambda: client.get("/indieauth/login"))
        for status, error in ((403, PermissionDenied()), (400, SuspiciousOperation())):
            handler = get_resolver().resolve_error_handler(status)
            self.check(f"{status}.html", lambda: handler(self.request(), exception=error))
        self.check("500.html", lambda: server_error(self.request()))
        self.check("indieauth/authorize.html", self.authorize)
        Project.objects.create(name="Shed", is_public=True)
        install_pages_theme()
        for name, page in PAGES.items():
            if url := page.get("only_with_this_template"):
                self.check(name, lambda: client.get(url.replace("<slug>", "shed")))
        self.assertEqual(self.checked, set(PAGES))

    def request(self):
        request = RequestFactory().get("/")
        request.user = get_user_model()(username="x")
        request.session = {}
        return request

    def authorize(self):
        user = get_user_model().objects.create_user(username="owner", password="x", is_staff=True)
        client = Client()
        client.force_login(user)
        IndieAuthClient.objects.create(
            client_id="https://app.example/",
            name="App",
            redirect_uris=["https://app.example/cb"],
            last_fetched_at=timezone.now(),
        )
        return client.get("/indieauth/authorize", self.authorize_query)

    authorize_query = {
        "response_type": "code",
        "client_id": "https://app.example/",
        "redirect_uri": "https://app.example/cb",
        "me": "http://testserver/",
        "state": "s",
        "code_challenge": "c",
        "code_challenge_method": "S256",
        "scope": "create",
    }

    def test_it_says_what_the_validator_enforces(self):
        found = contract()

        self.assertEqual(found["files"]["limits"]["bytes_per_template"], theme_bundle.MAX_TEMPLATE_BYTES)
        self.assertEqual(set(found["template_tags"]["loadable"]), theme_bundle.ALLOWED_TEMPLATE_LIBRARIES)
        self.assertFalse(theme_bundle.RETIRED_TEMPLATE_LIBRARIES & set(found["template_tags"]["loadable"]))
        # A theme with only what it calls required is accepted, and one without any of them isn't.
        self.assertEqual(len(found["files"]["required"]), 3)
        minimal = {"theme.json": b'{"label": "x"}', "templates/a.html": b"", "static/a.css": b""}
        theme_store.create_theme("minimal", "x", minimal)
        for path in minimal:
            with self.assertRaises(theme_store.ThemeInvalid):
                theme_store.create_theme("less", "x", {k: v for k, v in minimal.items() if k != path} | (
                    {"theme.json": b"{}"} if path == "theme.json" else {}
                ))

    def test_url_names_and_templates_exist(self):
        found = contract()

        for name, arguments in found["url_names"]["names"].items():
            reverse(name, kwargs={argument: 1 for argument in arguments})
        for name in re.findall(r"site_admin:\w+", found["url_names"]["admin"]):
            reverse(name)
        available = {*found["templates"]["in_the_site"], *found["templates"]["in_the_builtin_theme"]}
        switched_on = {name for name, page in PAGES.items() if "only_with_this_template" in page}
        self.assertEqual(switched_on, set(TEMPLATES.values()))
        self.assertFalse(switched_on & available)
        self.assertLessEqual(set(PAGES) - switched_on, available)


class ThemeJsonTests(SimpleTestCase):
    def test_what_is_refused(self):
        for metadata, code in (
            ({"version": "1"}, "missing_label"),
            ({"version": 2}, "invalid_version"),
            ({"settings": ["bad"]}, "invalid_settings"),
            ({"settings": {"fields": []}}, "invalid_settings_fields"),
            ({"settings": {"fields": {"a": 1}}}, "invalid_settings_field"),
            ({"settings": {"fields": {"a": {"type": "font"}}}}, "invalid_settings_field"),
            ({"settings": {"fields": {"a": {"type": "select", "choices": "x"}}}}, "invalid_settings_field"),
        ):
            with self.subTest(metadata=metadata):
                if code != "missing_label":
                    metadata = {"label": "x"} | metadata
                self.assertEqual([issue.code for issue in theme_metadata_issues(metadata)], [code])
        self.assertEqual(theme_metadata_issues({"name": "x", "version": "1", "settings": {"fields": {"a": {}}}}), [])
