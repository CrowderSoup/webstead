"""The theme-switched pages with a template that shows everything the contract
lists: what they must never say, and how many queries they take."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from blog.models import Post, Tag
from collectors.forge.digests import write_digests
from collectors.models import CollectedPost, ForgeRelease
from files.models import Attachment, File
from goals.models import Goal, GoalItem
from projects.models import ForgeCommit, Project
from projects.stats import week_start
from strava_integration.models import StravaActivity

from .models import HCard, Page, SiteConfiguration
from .test_themes import ThemeStorageMixin
from .test_utils import install_pages_theme

BASE = """{% for name, url in theme_pages.items %}<a href="{{ url }}">{{ name }}</a>{% endfor %}
{{ live_commit.project.name }} {{ live_commit.project.get_absolute_url }} {{ live_commit.subject }}
{{ live_commit.authored_at }} {{ site_author_hcard.name }} {{ og_title }} {{ og_description }}{% block content %}{% endblock %}"""
CARD = """{{ card.url }} {{ card.project.name }} {{ card.project.summary }} {{ card.project.get_status_display }}
{{ card.project.stack|join:" " }} {{ card.version.tag }} {{ card.commits_since }} {{ card.last_push }} {{ card.write_ups }}
{% for bar in card.sparkline %}{{ bar.percent }}{% endfor %}"""
CARDS = '{% for card in project_cards %}{% include "card.html" %}{% endfor %}'
BENCH = """{% if bench %}{{ bench.project.name }} {{ bench.project.bench_blurb }} {{ bench.project.bench_target }}
{% for task in bench.snapshot.tasks %}{{ task.title }}{% endfor %}{% endif %}"""
GOALS = """{% for progress in goals %}{{ progress.goal.title }} {{ progress.summary }}
{% for item in progress.items %}{{ item.title }} {{ item.url }}{% endfor %}{% endfor %}"""
TITLES = "{{ post.title }} {{ post.get_absolute_url }} {{ post.published_on }}"
PROJECT = "{{ post.public_project.name }} {{ post.public_project.get_absolute_url }}"
POST = f"""{TITLES} {PROJECT} {{{{ post.html }}}} {{{{ post.summary }}}} {{{{ post.reading_minutes }}}} {{{{ post.via.url }}}}
{{% load author %}}{{% author_hcard_name post.author %}}{{% for tag in post.tags.all %}}{{{{ tag }}}}{{% endfor %}}
{{% for photo in post.photos %}}{{{{ photo.asset.file.url }}}}{{% endfor %}} {{{{ post.interaction.target.title }}}}
{{{{ post.interaction.target_url }}}}"""
WEEK = """{{ week.summary.distance }} {{ week.summary.longest.title }}
{% for row in week.activities %}{{ row.post.title }} {{ row.post.get_absolute_url }} {{ row.pace }}{% endfor %}
{% for photo in week.photos %}{{ photo.asset.file.url }}{% endfor %}"""


def page(content):
    return '{% extends "base.html" %}{% block content %}' + content + "{% endblock %}"


TEMPLATES = {
    "base.html": BASE,
    "card.html": CARD,
    "entry.html": POST,
    "core/index.html": page(
        BENCH + CARDS + GOALS + "{{ project_totals.commits }} {{ articles_this_year }} {{ on_foot.distance }}"
        "{{ on_foot.longest.title }}{% for post in recent_posts %}{{ post.title }}{% endfor %}"
        "{% for post in release_radar %}" + TITLES + PROJECT + "{{ post.forge_release.tag }}{% endfor %}"
        "{% for post in lately %}" + TITLES + PROJECT + "{{ post.summary }}{{ post.photos.0.asset.file.url }}{% endfor %}"
    ),
    "projects/index.html": page(
        "{% for family in families %}{{ family.label }}{% for card in family.cards %}{% include 'card.html' %}"
        "{% endfor %}{% endfor %}{{ private_count }}{{ project_totals.write_ups }}"
    ),
    "projects/detail.html": page(
        '{% include "card.html" %}{{ project.html }}{{ last_commit.subject }}{{ heatmap.total }}{{ project.bench_blurb }}' +
        "{% for entry in timeline %}{{ entry.post.title }}{{ entry.post.summary }}{{ entry.post.forge_release.tag }}"
        "{% for commit in entry.commits %}{{ commit.subject }}{{ commit.url }}{% endfor %}{% endfor %}"
        "{% for entry in changelog %}{{ entry.release.tag }}{{ entry.release.url }}{{ entry.post.get_absolute_url }}"
        "{% endfor %}{% for post in write_ups %}" + TITLES + "{% endfor %}"
        "{% for other in related_projects %}{{ other.name }}{{ other.summary }}{% endfor %}{{ unwritten.week }}"
    ),
    "blog/stream.html": page(
        "{% for group in groups %}{{ group.label }}{% for entry in group.entries %}{% if entry.week %}"
        "{% with week=entry.week %}" + WEEK + "{% endwith %}{% else %}{% with post=entry.post %}{% include 'entry.html' %}"
        "{{ post.forge_release.tag }}{% endwith %}{% endif %}{% endfor %}{% endfor %}"
        "{% for kind in kind_filters %}{{ kind.label }}{{ kind.count }}{% endfor %}"
    ),
    "blog/archive.html": page(
        "{% for year in years %}{{ year.year }}{% for post in year.articles %}" + TITLES + PROJECT +
        "{% for tag in post.tags.all %}{{ tag }}{% endfor %}{% endfor %}{% endfor %}"
        "{% for tag in tags %}{{ tag.tag }}{% endfor %}{% for item in projects %}{{ item.project.name }}{% endfor %}"
        "{% for post in start_here %}{{ post.title }}{% endfor %}"
    ),
    "core/now.html": page("{{ page.html }}{{ page.updated }}" + BENCH + GOALS),
    "core/about.html": page("{{ page.html }}{% for post in start_here %}{{ post.title }}{% endfor %}" + CARDS),
    "blog/post.html": page(
        "{% include 'entry.html' %}{{ project.name }}{{ release.tag }}{{ release.url }}{{ previous_post.title }}"
        "{{ next_post.title }}{% for post in project_write_ups %}{{ post.title }}{% endfor %}"
        "{{ project_write_up_count }}{% for entry in post.toc %}{{ entry.title }}{% endfor %}"
        "{% for reply in post_responses.replies %}{{ reply.content }}{% endfor %}"
        "{% for copy in post_responses.copies %}{{ copy.url }}{% endfor %}"
    ),
}
PAGES = ("/", "/projects/", "/projects/shed/", "/stream/?all=1", "/writing/", "/now/", "/about/", "/blog/post/article-0/")
# Without the bench, which is one or two more on / and /now/. 12 of these are what
# every page takes: settings, menus, theme, h-card, live commit, session.
BUDGET = {
    "/": 32,
    "/projects/": 18,
    "/projects/shed/": 27,
    "/stream/?all=1": 22,
    "/writing/": 18,
    "/now/": 19,
    "/about/": 21,
    "/blog/post/article-0/": 25,
}


class PublicPagesTests(ThemeStorageMixin, TestCase):
    def setUp(self):
        super().setUp()
        visits = mock.patch("analytics.tasks.record_visit.delay")
        visits.start()
        self.addCleanup(visits.stop)
        install_pages_theme(templates=TEMPLATES)
        self.now = timezone.now()
        self.owner = get_user_model().objects.create_user(username="owner", is_staff=True)
        HCard.objects.create(user=self.owner, name="Aaron")
        SiteConfiguration.objects.update(site_author=self.owner)
        for slug in ("now", "about"):
            Page.objects.create(title=slug, slug=slug, content=f"# {slug}", published_on=self.now)

    def fill(self, *, projects, posts, commits):
        """A site with something in every section, named a-0, a-1 and so on."""
        made = [
            Project.objects.create(name="Shed" if n == 0 else f"p{n}", is_public=True, family="games" if n % 2 else "")
            for n in range(projects)
        ]
        made[0].related_projects.set(made[1:3])
        made[0].put_on_bench()
        ForgeCommit.objects.bulk_create(
            ForgeCommit(
                project=made[n % projects], sha=f"{n:040d}", subject=f"c{n}", authored_at=self.now - timedelta(hours=n)
            )
            for n in range(commits)
        )
        kinds = [kind for kind, _label in Post.KIND_CHOICES]
        made_posts = Post.objects.bulk_create(
            Post(
                title=f"{kinds[n % len(kinds)]}-{n}", slug=f"{kinds[n % len(kinds)]}-{n}", content=f"# Text {n}",
                kind=kinds[n % len(kinds)], author=self.owner, project=made[n % projects] if n % 3 else made[0],
                published_on=self.now - timedelta(hours=5 * n), like_of="http://testserver/blog/post/article-0/",
            )
            for n in range(posts)
        )
        tags = [Tag.objects.create(tag=f"t{n}") for n in range(5)] + [Tag.objects.create(tag="start-here")]
        Post.tags.through.objects.bulk_create(
            Post.tags.through(post=post, tag=tags[n % 6]) for n, post in enumerate(made_posts)
        )
        asset = File.objects.create(file="a.jpg")
        for n, post in enumerate(made_posts):
            if post.kind == Post.PHOTO:
                Attachment.objects.create(content_object=post, asset=asset, role="photo")
            elif post.kind == Post.ACTIVITY:
                StravaActivity.objects.create(
                    post=post, strava_activity_id=str(n), started_at=post.published_on, distance_m=5000,
                    moving_time_s=1500, activity_type="Run",
                )
            elif post.kind == Post.RELEASE:
                ForgeRelease.objects.create(project=post.project, tag=f"v{n}", released_at=post.published_on, post=post)
            elif post.kind == Post.DIGEST:
                CollectedPost.objects.create(
                    source="digest", source_id=f"{week_start(post.published_on.date())}:{n}", post=post,
                    data={"projects": [made[0].pk]},
                )
        items = Goal.objects.create(title="Books", target=Decimal(12), year=self.now.year)
        GoalItem.objects.create(goal=items, title="A book")
        for fields in (
            {"mode": "post_kinds", "kinds": ["article"]},
            {"mode": "linked_posts", "tag": tags[0]},
            {"mode": "strava_best", "metric": "distance"},
        ):
            Goal.objects.create(title=fields["mode"], target=Decimal(5), year=self.now.year, **fields)

    @mock.patch("core.home.current_bench", mock.Mock(return_value=None))
    def test_pages_take_the_same_queries_however_much_there_is(self):
        self.fill(projects=3, posts=80, commits=60)
        small = self.count_queries()
        for model in (Project, Post, Goal, Tag, CollectedPost):
            model.objects.all().delete()
        self.fill(projects=11, posts=1300, commits=4000)
        large = self.count_queries()

        self.assertEqual(large, small)
        self.assertEqual(large, BUDGET)

    def count_queries(self):
        counts = {}
        for url in PAGES:
            self.client.get(url)  # fills caches that outlive a request
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200, url)
            counts[url] = len(queries)
        return counts

    def test_a_private_project_is_never_named(self):
        self.fill(projects=2, posts=30, commits=20)
        secret = Project.objects.create(name="Zephyr", description="Zephyr", family="games", is_public=True, bench_blurb="Zephyr")
        shed = Project.objects.get(slug="shed")
        shed.related_projects.add(secret)
        last_week = self.now - timedelta(weeks=1)
        for n in range(12):
            ForgeCommit.objects.create(
                project=secret, sha=f"f{n:039d}", subject=f"Zephyr {n}", url="https://git.example/zephyr", authored_at=last_week
            )
        ForgeCommit.objects.create(project=secret, sha="e" * 40, subject="Zephyr", authored_at=self.now)
        linked = []
        for kind in (Post.ARTICLE, Post.NOTE, Post.PHOTO, Post.ACTIVITY):
            linked.append(Post.objects.create(
                title=f"Linked {kind}", content="x", kind=kind, project=secret, published_on=self.now
            ))
        release = Post.objects.create(
            title="Zephyr v1", content="Zephyr", kind=Post.RELEASE, project=secret, published_on=self.now,
            source="github", source_id="1", source_url="https://github.com/me/zephyr",
        )
        ForgeRelease.objects.create(project=secret, tag="zephyr-1", url="https://github.com/me/zephyr", released_at=self.now, post=release)
        goal = Goal.objects.create(title="Ship", mode="linked_posts", target=Decimal(5), year=self.now.year)
        goal.posts.set([*linked, release])
        # Private from here on; its solo digest for the week was written before.
        Project.objects.filter(pk=secret.pk).update(family="")
        write_digests(week_start(last_week.date()))
        secret.refresh_from_db()
        secret.is_public = False
        secret.save()
        secret.put_on_bench()

        urls = [
            *PAGES, "/stream/", "/stream/?kind=release,digest", "/stream/?tag=t1", "/writing/?q=zephyr", "/blog/feed/",
            "/blog/feed/?all=1", "/sitemap.xml", "/projects/shed/?show=digests", "/projects/p1/", "/projects/shed/?show=releases",
            *(post.get_absolute_url() for post in linked),
        ]
        for url in urls:
            with self.subTest(url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode().lower().replace("q=zephyr", "")
                self.assertNotIn("zephyr", body)
        for url in ("/projects/{}/", "/writing/?project={}", "/blog/post/{}/"):
            responses = [self.client.get(url.format(slug)) for slug in ("zephyr", "nothing")]
            self.assertEqual([response.status_code for response in responses], [404, 404])
            self.assertEqual(*(response.content.replace(b"zephyr", b"nothing") for response in responses))
        self.assertEqual(self.client.get(release.get_absolute_url()).status_code, 404)
        self.assertIsNone(self.client.get("/").context["bench"]())

