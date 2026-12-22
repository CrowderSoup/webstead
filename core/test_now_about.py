"""/now/ and /about/, and when a page was updated."""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from blog.models import Post, Tag
from goals.models import Goal
from projects.models import Project

from .models import Page
from .test_themes import ThemeStorageMixin
from .test_utils import install_pages_theme


class NowAboutTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        install_pages_theme()

    def test_they_work_without_their_page(self):
        for url, title in (("/now/", "Now"), ("/about/", "About")):
            context = self.client.get(url).context
            self.assertEqual((context["page"], context["og_title"]), (None, title))
        self.assertEqual((context["start_here"](), context["project_cards"]()), ([], []))

    def test_now(self):
        published = timezone.now() - timedelta(days=90)
        page = Page.objects.create(title="Now", slug="now", content="*Running*", published_on=published)
        Project.objects.create(name="Shed", is_public=True, is_on_bench=True)
        Goal.objects.create(title="Books", target=Decimal(12), year=2026)

        context = self.client.get("/now/").context
        self.assertEqual((context["page"], context["og_url"]), (page, "http://testserver/now/"))
        self.assertEqual(context["page"].updated, page.updated_at)
        self.assertEqual(context["bench"]().project.name, "Shed")
        self.assertEqual([progress.goal.title for progress in context["goals"]()], ["Books"])
        Page.objects.update(updated_at=None)
        self.assertEqual(self.client.get("/now/").context["page"].updated, published)

    def test_about(self):
        page = Page.objects.create(title="Me", slug="about", content="Hi", published_on=timezone.now())
        Project.objects.create(name="Shed", is_public=True)
        post = Post.objects.create(title="Best", content="x", published_on=timezone.now())
        post.tags.add(Tag.objects.create(tag="start-here"))

        context = self.client.get("/about/").context
        self.assertEqual((context["page"], context["og_title"]), (page, "Me"))
        self.assertEqual(context["start_here"](), [post])
        self.assertEqual([card.project.name for card in context["project_cards"]()], ["Shed"])
