import json

from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse

from blog.models import Post
from core.models import HCard, SiteConfiguration
from core.themes import get_theme

from .models import WidgetInstance


class WidgetRenderingTests(TestCase):
    def setUp(self):
        self.author = get_user_model().objects.create_user(username="author", password="password")
        config = SiteConfiguration.get_solo()
        config.active_theme = "webstead-default-2026"
        config.site_author = self.author
        config.save()

    def render_area(self, area):
        template = Template("{% load widgets %}{% render_widget_area area %}")
        return template.render(
            Context({"area": area, "active_theme": get_theme("webstead-default-2026")})
        )

    def test_page_renders_active_footer_widgets_in_order(self):
        WidgetInstance.objects.create(
            widget_type="text", area="footer", order=2, config={"content": "Second **widget**"}
        )
        WidgetInstance.objects.create(
            widget_type="text", area="footer", order=1, config={"content": "First widget"}
        )
        WidgetInstance.objects.create(
            widget_type="text", area="footer", is_active=False, config={"content": "Hidden widget"}
        )

        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Second <strong>widget</strong>", html)
        self.assertLess(html.index("First widget"), html.index("Second <strong>"))
        self.assertNotIn("Hidden widget", html)

    def test_recent_posts_and_profile_widgets_render(self):
        Post.objects.create(
            title="Hello widgets", slug="hello-widgets", content="Hi", kind=Post.ARTICLE,
            author=self.author, published_on="2026-01-01T00:00:00Z",
        )
        HCard.objects.create(user=self.author, name="Widget Author")
        WidgetInstance.objects.create(widget_type="recent_posts", area="before_content", config={"count": 3})
        WidgetInstance.objects.create(widget_type="profile", area="before_content")

        html = self.render_area("before_content")

        self.assertIn("Hello widgets", html)
        self.assertIn("Widget Author", html)

    def test_unknown_widget_type_and_undeclared_area_render_nothing(self):
        WidgetInstance.objects.create(widget_type="missing", area="footer")
        WidgetInstance.objects.create(widget_type="text", area="sidebar", config={"content": "Nope"})

        self.assertEqual(self.render_area("footer"), "")
        self.assertEqual(self.render_area("sidebar"), "")


class WidgetAdminTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="widget-admin", password="password", is_staff=True
        )
        self.client.force_login(user)
        config = SiteConfiguration.get_solo()
        config.active_theme = "webstead-default-2026"
        config.save()

    def test_add_form_offers_every_widget_type(self):
        response = self.client.get(reverse("site_admin:widget_add"))

        self.assertEqual(
            response.context["form"].fields["widget_type"].choices,
            [("text", "Text / HTML Block"), ("recent_posts", "Recent Posts"), ("profile", "Profile")],
        )

    def test_widget_can_be_added_edited_reordered_and_deleted(self):
        data = {
            "widget_type": "text", "area": "footer", "order": "0", "is_active": "on",
            "config_title": "About", "config_content": "Original",
        }
        list_url = reverse("site_admin:widget_list")
        self.assertRedirects(self.client.post(reverse("site_admin:widget_add"), data), list_url)
        widget = WidgetInstance.objects.get()
        self.assertEqual(widget.config, {"title": "About", "content": "Original"})

        edit_url = reverse("site_admin:widget_edit", args=[widget.pk])
        self.assertContains(self.client.get(edit_url), "Original")
        self.assertRedirects(self.client.post(edit_url, {**data, "config_content": "Changed"}), list_url)
        widget.refresh_from_db()
        self.assertEqual(widget.config["content"], "Changed")

        response = self.client.post(
            reverse("site_admin:widget_reorder"),
            json.dumps({"order": {str(widget.pk): 4}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        widget.refresh_from_db()
        self.assertEqual(widget.order, 4)

        self.assertRedirects(
            self.client.post(reverse("site_admin:widget_delete", args=[widget.pk])), list_url
        )
        self.assertFalse(WidgetInstance.objects.exists())
