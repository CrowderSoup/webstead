from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from blog import services
from blog.models import Post
from core.models import Page
from files.models import File
from indieauth.models import IndieAuthClient
from projects.models import ForgeCommit, Project

from .write_views import text_changes

JSON = {"Accept": "application/json"}


class WriterTestCase(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.new = reverse("site_admin:post_create")

    def save(self, url=None, status=200, **data):
        response = self.client.post(url or self.new, {"kind": "article", "title": "", "content": "", **data}, headers=JSON)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def autosave(self, url=None, **data):
        return self.save(url, autosave="1", **{"slug_follows": "1", **data})


class AutosaveTests(WriterTestCase):
    def test_the_first_autosave_makes_a_draft_and_the_next_ones_change_it(self):
        first = self.autosave(title="Soup", slug="soup", content="A")
        post = Post.objects.get()
        self.assertEqual((post.title, post.published_on, post.author), ("Soup", None, self.staff))
        self.assertEqual(first["edit_url"], "/admin/posts/soup/")
        self.assertFalse(first["go"])

        second = self.autosave(first["edit_url"], title="Soup season", slug="soup-season", content="AB", version=first["version"])
        post.refresh_from_db()
        self.assertEqual((post.slug, post.content), ("soup-season", "AB"))
        self.assertEqual(second["edit_url"], "/admin/posts/soup-season/")
        # Close together, so they share an entry.
        self.assertEqual(post.revisions.count(), 1)

    def test_autosaves_far_apart_each_get_an_entry(self):
        answer = self.autosave(content="A")
        post = Post.objects.get()
        post.revisions.update(created_at=timezone.now() - timedelta(hours=1))
        self.autosave(answer["edit_url"], content="AB")
        self.assertEqual(post.revisions.first().snapshot["content"], "A")

    def test_an_address_that_follows_the_title_never_clashes(self):
        Post.objects.create(title="Soup", slug="soup", content="x")
        self.assertEqual(self.autosave(title="Soup", slug="soup")["slug"], "soup-2")
        self.assertIn("slug", self.save(title="Soup", slug="soup", content="x", status=400)["errors"])

    def test_a_note_keeps_its_address_and_hides_its_made_up_title(self):
        answer = self.autosave(kind="note", content="Hi")
        title = Post.objects.get().title
        again = self.autosave(answer["edit_url"], kind="note", content="Hi there")
        self.assertEqual(again["slug"], answer["slug"])
        self.assertEqual(Post.objects.get().title, title)
        page = self.client.get(answer["edit_url"])
        self.assertEqual(page.context["form"]["title"].value(), "")
        self.assertTrue(page.context["data"]["slugFollows"])

    def test_half_finished_is_fine_until_it_goes_out(self):
        answer = self.autosave(kind="bookmark")
        self.assertEqual(Post.objects.get().content, "")
        problem = self.save(answer["edit_url"], kind="bookmark", publishing_action="publish", status=400)
        self.assertEqual(problem["errors"], {"bookmark_of": ["Provide a URL to bookmark."]})
        self.save(answer["edit_url"], kind="bookmark", bookmark_of="https://a.test/", publishing_action="publish")
        self.assertEqual(Post.objects.get().content, "Bookmarked https://a.test/")

    def test_never_changes_what_people_can_see(self):
        post = Post.objects.create(title="T", slug="t", content="out", published_on=timezone.now())
        for deleted in (False, True):
            Post.objects.update(deleted=deleted)
            self.save(reverse("site_admin:post_edit", args=["t"]), status=409, autosave="1", content="oops")
            post.refresh_from_db()
            self.assertEqual(post.content, "out")

    def test_never_publishes_or_moves_a_scheduled_post(self):
        self.autosave(content="A", publishing_action="publish")
        self.assertIsNone(Post.objects.get().published_on)
        due = timezone.now() + timedelta(days=2, seconds=7)
        post = Post.objects.create(title="Later", slug="later", content="x", published_on=due)
        self.autosave("/admin/posts/later/", content="y", title="Later", slug="later", published_on="")
        post.refresh_from_db()
        self.assertEqual((post.published_on, post.content), (due, "y"))

    def test_does_not_write_over_someone_elses_change(self):
        first = self.autosave(content="Mine")
        post = Post.objects.get()
        services.update_post(services.Actor(source="mcp"), post, replace={"content": ["Theirs"]})
        answer = self.save(first["edit_url"], status=409, autosave="1", content="Mine again", version=first["version"])
        self.assertTrue(answer["changed"])
        post.refresh_from_db()
        self.assertEqual(post.content, "Theirs")
        self.save(first["edit_url"], content="Mine again", version=answer["version"], publishing_action="save")
        post.refresh_from_db()
        self.assertEqual(post.content, "Mine again")
        self.assertEqual(post.revisions.first().snapshot["content"], "Theirs")

    def test_a_photo_sent_twice_is_attached_once(self):
        asset = File.objects.create(kind=File.IMAGE, file="uploads/a.png", owner=self.staff)
        photo = {"uploaded_ids": asset.pk, "uploaded_positions": 0, "uploaded_alts": "Soup"}
        first = self.autosave(kind="photo", **photo)
        second = self.autosave(first["edit_url"], kind="photo", **photo)
        self.assertEqual([(p["kind"], p["alt"]) for p in second["photos"]], [("existing", "Soup")])

    def test_needs_staff(self):
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.save_status = self.client.post(self.new, {"content": "x", "autosave": "1"}, headers=JSON).status_code
        self.assertEqual(self.save_status, 403)
        self.assertFalse(Post.objects.exists())


class PublishTests(WriterTestCase):
    def test_says_where_it_went_and_loads_the_page_again(self):
        self.assertEqual(self.save(content="x", publishing_action="publish")["text"], "Published to the main feed.")
        answer = self.save(kind="like", like_of="https://a.test/", publishing_action="publish")
        self.assertIn("not the main feed", answer["text"])
        self.assertTrue(answer["go"])

    def test_saving_a_live_post_keeps_its_exact_time(self):
        out = timezone.now() - timedelta(days=1)
        post = Post.objects.create(title="T", slug="t", content="x", published_on=out)
        shown = self.client.get("/admin/posts/t/").context["form"]["published_on"].value()
        answer = self.save("/admin/posts/t/", title="T", slug="t", content="y", published_on=shown, publishing_action="save")
        post.refresh_from_db()
        self.assertEqual((post.published_on, post.content, answer["go"]), (out, "y", ""))

    def test_an_events_times_come_back(self):
        self.save(kind="event", title="Soup night", content="x", event_start="2026-12-31T19:00", publishing_action="draft")
        response = self.client.get(reverse("site_admin:post_edit", args=[Post.objects.get().slug]))
        self.assertContains(response, 'value="2026-12-31T19:00"')

    def test_the_trash_and_back(self):
        Post.objects.create(title="T", slug="t", content="x", published_on=timezone.now())
        self.client.post("/admin/posts/t/trash/")
        self.assertContains(self.client.get("/admin/posts/t/"), "Put it back")
        response = self.client.post("/admin/posts/t/trash/", {"restore": "1", "next": "/admin/posts/t/"})
        self.assertRedirects(response, "/admin/posts/t/")
        self.assertFalse(Post.objects.get().deleted)


class HistoryTests(WriterTestCase):
    def setUp(self):
        super().setUp()
        self.post = services.create_post(services.Actor(user=self.staff, source="admin"), kind="note", content="one two", slug="n")
        IndieAuthClient.objects.create(client_id="https://claude.test/", name="Claude")
        agent = services.Actor(user=self.staff, source="mcp", client_id="https://claude.test/")
        services.update_post(agent, self.post, replace={"content": ["one three"], "category": ["soup"]})

    def test_shows_who_changed_what(self):
        response = self.client.get("/admin/posts/n/history/")
        self.assertContains(response, "<b>Claude</b> edited it", html=False)
        self.assertContains(response, "<del>two</del><ins>three</ins>", html=False)
        self.assertContains(response, "<b>Tags</b> <del>none</del> <ins>soup</ins>", html=False)

    def test_an_older_change_is_compared_with_the_next_one(self):
        services.update_post(services.Actor(source="micropub"), self.post, replace={"content": ["four"]})
        change = self.post.revisions.all()[1]
        self.assertContains(self.client.get(f"/admin/posts/n/history/?change={change.pk}"), "<ins>three</ins>", html=False)

    def test_text_is_escaped(self):
        services.update_post(services.Actor(source="mcp"), self.post, replace={"content": ["<script>x</script>"]})
        self.assertNotContains(self.client.get("/admin/posts/n/history/"), "<script>x")

    def test_go_back(self):
        change = self.post.revisions.first()
        self.client.post(f"/admin/posts/n/history/{change.pk}/")
        self.post.refresh_from_db()
        self.assertEqual((self.post.content, self.post.tags.count()), ("one two", 0))
        # Only this post's own changes.
        other = Post.objects.create(title="O", slug="o", content="x")
        self.assertEqual(self.client.post(f"/admin/posts/{other.slug}/history/{change.pk}/").status_code, 404)

    def test_long_unchanged_stretches_are_cut(self):
        words = " ".join(str(n) for n in range(200))
        parts = text_changes(f"{words} old", f"{words} new")
        self.assertEqual([tag for tag, _text in parts], ["cut", "same", "gone", "new"])


class MaterialTests(WriterTestCase):
    def commits(self, **params):
        return self.client.get(reverse("site_admin:write_commits"), params)

    def test_latest_commits_when_the_week_was_quiet(self):
        project = Project.objects.create(name="Shed")
        old = timezone.now() - timedelta(days=40)
        for n, subject in enumerate(["Add a wall", "Merge branch 'x'"]):
            ForgeCommit.objects.create(project=project, sha=f"a{n}", subject=subject, authored_at=old)
        found = self.commits(project=project.pk).json()
        self.assertEqual((found["label"], [c["subject"] for c in found["commits"]]), ("Latest commits", ["Add a wall"]))
        self.assertEqual(self.commits(project=project.pk, week="9999-12-31").status_code, 200)
        self.assertEqual(self.commits(project=999).status_code, 404)

    def test_a_links_title(self):
        with patch("site_admin.write_views.fetch_target_from_url", return_value={"title": "Soup", "author_name": "Ada"}):
            found = self.client.get(reverse("site_admin:write_link"), {"url": "https://a.test/"}).json()
        self.assertEqual((found["title"], found["author"]), ("Soup", "Ada"))
        with patch("site_admin.write_views.fetch_target_from_url", return_value=None):
            self.assertEqual(self.client.get(reverse("site_admin:write_link")).json()["title"], "")

    def test_material_needs_staff(self):
        self.client.logout()
        with patch("site_admin.write_views.fetch_target_from_url") as fetch:
            self.client.get(reverse("site_admin:write_link"), {"url": "https://a.test/"})
        fetch.assert_not_called()
        self.assertEqual(self.commits(project=1).status_code, 302)


class PageWriterTests(WriterTestCase):
    def test_does_not_write_over_someone_elses_change(self):
        Page.objects.create(title="Now", slug="now", content="x", published_on=timezone.now())
        version = self.client.get("/admin/pages/now/").context["data"]["version"]
        Page.objects.update(content="Theirs")
        data = {"title": "Now", "slug": "now", "content": "Mine", "published_on": "2026-12-01T08:00"}
        self.assertTrue(self.save("/admin/pages/now/", status=409, version=version, **data)["changed"])
        self.assertEqual(Page.objects.get().content, "Theirs")
