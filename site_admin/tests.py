import json
import re
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from blog.models import Post, Tag
from core.models import (
    Page,
)
from core.test_utils import install_test_theme
from files.models import Attachment, File


class SiteAdminAccessTests(TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(
            username="reader",
            email="reader@example.com",
            password="password",
        )
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )

    def test_admin_bar_requires_staff(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("site_admin:admin_bar"))

        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:admin_bar"))

        self.assertEqual(response.status_code, 200)

    def test_dashboard_requires_staff(self):
        response = self.client.get(reverse("site_admin:dashboard"))

        self.assertRedirects(
            response,
            f"{reverse('site_admin:login')}?next={reverse('site_admin:dashboard')}",
        )

        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:dashboard"))

        self.assertEqual(response.status_code, 200)

    def test_admin_bar_hides_theme_toggle_on_site(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:admin_bar"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-admin-theme-toggle")
        self.assertNotContains(response, "Dark mode")
        self.assertNotContains(response, "Light mode")

    def test_dashboard_includes_global_toast_container(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="site-admin-toast-stack"')
        self.assertContains(response, 'id="site-admin-messages-data"')

    def test_today_shows_drafts_and_scheduled_posts(self):
        self.client.force_login(self.staff)
        draft = Post.objects.create(
            title="Unfinished thought", slug="unfinished", kind=Post.NOTE, content="Draft"
        )
        scheduled = Post.objects.create(
            title="Tomorrow's post",
            slug="tomorrow",
            kind=Post.ARTICLE,
            content="Later",
            published_on=timezone.now() + timedelta(days=1),
        )
        published = Post.objects.create(
            title="Already live",
            slug="already-live",
            kind=Post.ARTICLE,
            content="Live",
            published_on=timezone.now() - timedelta(days=1),
        )

        response = self.client.get(reverse("site_admin:dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(draft, response.context["drafts"])
        self.assertIn(scheduled, response.context["scheduled_posts"])
        self.assertNotContains(response, published.title)

    def test_post_status_filters_separate_scheduled_from_published(self):
        self.client.force_login(self.staff)
        scheduled = Post.objects.create(
            title="Future post",
            slug="future-post",
            kind=Post.ARTICLE,
            content="Later",
            published_on=timezone.now() + timedelta(days=1),
        )
        published = Post.objects.create(
            title="Live post",
            slug="live-post",
            kind=Post.ARTICLE,
            content="Now",
            published_on=timezone.now() - timedelta(days=1),
        )

        scheduled_response = self.client.get(
            reverse("site_admin:post_list"), {"status": "scheduled"}
        )
        published_response = self.client.get(
            reverse("site_admin:post_list"), {"status": "published"}
        )

        self.assertContains(scheduled_response, scheduled.title)
        self.assertNotContains(scheduled_response, published.title)
        self.assertContains(published_response, published.title)
        self.assertNotContains(published_response, scheduled.title)

    def test_post_list_all_excludes_removed_posts(self):
        self.client.force_login(self.staff)
        Post.objects.create(
            title="Visible post", slug="visible", content="Visible", kind=Post.NOTE
        )
        Post.objects.create(
            title="Removed post",
            slug="removed",
            content="Removed",
            kind=Post.NOTE,
            deleted=True,
        )

        response = self.client.get(reverse("site_admin:post_list"))

        self.assertContains(response, "Visible post")
        self.assertNotContains(response, 'href="/admin/posts/removed/')

    def test_post_bulk_actions_move_remove_and_restore(self):
        self.client.force_login(self.staff)
        post = Post.objects.create(
            title="Bulk post",
            slug="bulk-post",
            content="Bulk",
            kind=Post.NOTE,
            published_on=timezone.now(),
        )
        bulk_url = reverse("site_admin:post_bulk_action")

        response = self.client.post(
            bulk_url,
            {"post_ids": [post.id], "action": "draft", "next": "/admin/posts/?status=published"},
        )
        post.refresh_from_db()
        self.assertIsNone(post.published_on)
        self.assertEqual(response.url, "/admin/posts/?status=published")

        self.client.post(bulk_url, {"post_ids": [post.id], "action": "remove"})
        post.refresh_from_db()
        self.assertTrue(post.deleted)

        self.client.post(bulk_url, {"post_ids": [post.id], "action": "restore"})
        post.refresh_from_db()
        self.assertFalse(post.deleted)

    def test_post_bulk_action_requires_selection(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse("site_admin:post_bulk_action"), {"action": "remove"}, follow=True
        )

        self.assertContains(response, "Select at least one post.")

    def test_post_edit_back_link_preserves_list_filters(self):
        self.client.force_login(self.staff)
        post = Post.objects.create(
            title="Filtered post", slug="filtered-post", content="Body", kind=Post.NOTE
        )
        return_url = "/admin/posts/?status=draft&amp;kind=note"

        response = self.client.get(
            reverse("site_admin:post_edit", kwargs={"slug": post.slug}),
            {"next": "/admin/posts/?status=draft&kind=note"},
        )

        self.assertContains(response, f'href="{return_url}"', html=False)


class SiteAdminPageTests(TestCase):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )

    def test_a_new_page_opens_after_saving(self):
        self.client.force_login(self.staff)
        published_on = timezone.localtime(timezone.now()).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(
            reverse("site_admin:page_create"),
            {
                "title": "About",
                "content": "Hello world",
                "published_on": published_on,
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.json()["go"], "/admin/pages/about/")

        page = self.staff.page_set.first()
        self.assertIsNotNone(page)
        self.assertEqual(page.author, self.staff)

    def test_page_list_searches_content_and_has_safe_actions(self):
        self.client.force_login(self.staff)
        page = Page.objects.create(
            title="About",
            slug="about",
            content="A uniquely searchable biography",
            published_on=timezone.now(),
            author=self.staff,
        )

        response = self.client.get(
            reverse("site_admin:page_list"), {"q": "searchable biography"}
        )

        self.assertContains(response, page.title)
        self.assertContains(response, "View")

    def test_page_edit_back_link_preserves_list_search(self):
        self.client.force_login(self.staff)
        page = Page.objects.create(
            title="Contact",
            slug="contact",
            content="Contact details",
            published_on=timezone.now(),
            author=self.staff,
        )

        response = self.client.get(
            reverse("site_admin:page_edit", kwargs={"slug": page.slug}),
            {"next": "/admin/pages/?q=contact"},
        )

        self.assertContains(
            response, 'href="/admin/pages/?q=contact"', html=False
        )

    def test_page_edit_rejects_external_back_link(self):
        self.client.force_login(self.staff)
        page = Page.objects.create(
            title="Contact",
            slug="contact",
            content="Contact details",
            published_on=timezone.now(),
            author=self.staff,
        )

        response = self.client.get(
            reverse("site_admin:page_edit", kwargs={"slug": page.slug}),
            {"next": "https://example.com/steal"},
        )

        self.assertContains(
            response, f'href="{reverse("site_admin:page_list")}"', html=False
        )

    def test_page_edit_saves_uploaded_photo(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                upload = SimpleUploadedFile(
                    "photo.jpg", b"fake-image-data", content_type="image/jpeg"
                )
                asset = File.objects.create(
                    kind=File.IMAGE, file=upload, owner=self.staff
                )
                page = Page.objects.create(
                    title="Gallery Test",
                    slug="gallery-test",
                    content="Hello",
                    published_on=timezone.now(),
                    author=self.staff,
                )
                published_on = timezone.localtime(page.published_on).strftime(
                    "%Y-%m-%dT%H:%M"
                )
                response = self.client.post(
                    reverse("site_admin:page_edit", kwargs={"slug": page.slug}),
                    {
                        "title": page.title,
                        "content": page.content,
                        "published_on": published_on,
                        "uploaded_ids": [str(asset.id)],
                        "uploaded_alts": ["A nice photo"],
                        "uploaded_captions": ["Caption text"],
                        "uploaded_positions": ["0"],
                    },
                )

                self.assertEqual(response.status_code, 302)
                page.refresh_from_db()
                attachment = page.attachments.filter(role="photo").first()
                self.assertIsNotNone(attachment)
                self.assertEqual(attachment.asset, asset)

    def test_page_edit_removes_existing_photo(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                upload = SimpleUploadedFile(
                    "photo.jpg", b"fake-image-data", content_type="image/jpeg"
                )
                asset = File.objects.create(
                    kind=File.IMAGE, file=upload, owner=self.staff
                )
                page = Page.objects.create(
                    title="Remove Photo Test",
                    slug="remove-photo-test",
                    content="Hello",
                    published_on=timezone.now(),
                    author=self.staff,
                )
                attachment = Attachment.objects.create(
                    content_object=page, asset=asset, role="photo", sort_order=0
                )
                published_on = timezone.localtime(page.published_on).strftime(
                    "%Y-%m-%dT%H:%M"
                )
                response = self.client.post(
                    reverse("site_admin:page_edit", kwargs={"slug": page.slug}),
                    {
                        "title": page.title,
                        "content": page.content,
                        "published_on": published_on,
                        "existing_remove_ids": [str(asset.id)],
                    },
                )

                self.assertEqual(response.status_code, 302)
                self.assertFalse(Attachment.objects.filter(id=attachment.id).exists())

    def test_page_is_gallery_saves(self):
        self.client.force_login(self.staff)
        page = Page.objects.create(
            title="Gallery Flag Test",
            slug="gallery-flag-test",
            content="Hello",
            published_on=timezone.now(),
            author=self.staff,
        )
        published_on = timezone.localtime(page.published_on).strftime(
            "%Y-%m-%dT%H:%M"
        )
        response = self.client.post(
            reverse("site_admin:page_edit", kwargs={"slug": page.slug}),
            {
                "title": page.title,
                "content": page.content,
                "published_on": published_on,
                "is_gallery": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        page.refresh_from_db()
        self.assertTrue(page.is_gallery)

    def test_gallery_page_shows_slider_in_template(self):
        page_template = (
            "{% load author %}"
            "{% if page.is_gallery %}"
            "{% with photos=page.attachments.all %}"
            '{% include "blog/_photo_gallery.html" %}'
            "{% endwith %}"
            "{% endif %}"
        )
        gallery_template = (
            "{% for photo in photos %}"
            '<section class="photo-slider">{{ photo.asset.alt_text }}</section>'
            "{% endfor %}"
        )
        install_test_theme(
            "gallery-theme",
            activate=True,
            extra_files=[
                ("templates/core/page.html", page_template),
                ("templates/blog/_photo_gallery.html", gallery_template),
            ],
        )
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            upload = SimpleUploadedFile("photo.jpg", b"fake-image-data", content_type="image/jpeg")
            asset = File.objects.create(kind=File.IMAGE, file=upload, owner=self.staff)
            page = Page.objects.create(
                title="Slider Page",
                slug="slider-page",
                content="",
                published_on=timezone.now(),
                author=self.staff,
                is_gallery=True,
            )
            Attachment.objects.create(content_object=page, asset=asset, role="photo", sort_order=0)

            response = self.client.get(reverse("page", kwargs={"slug": page.slug}))

        self.assertContains(response, '<section class="photo-slider">')


class SiteAdminPostTests(TestCase):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )

    def test_post_edit_shows_working_preview_link_for_drafts_only(self):
        from html import unescape
        import re

        self.client.force_login(self.staff)
        draft = Post.objects.create(title="Draft", slug="draft-preview", content="secret", kind=Post.NOTE)
        live = Post.objects.create(
            title="Live",
            slug="live-preview",
            content="out",
            kind=Post.NOTE,
            published_on=timezone.now() - timezone.timedelta(hours=1),
        )

        response = self.client.get(reverse("site_admin:post_edit", kwargs={"slug": draft.slug}))
        match = re.search(r'value="([^"]+)" data-preview-url', response.content.decode())
        self.assertIsNotNone(match)
        preview_url = unescape(match.group(1))
        self.assertIn("/blog/post/draft-preview/?preview=", preview_url)

        self.client.logout()
        self.assertContains(self.client.get(preview_url), "secret")

        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:post_edit", kwargs={"slug": live.slug}))
        self.assertNotContains(response, "data-preview-url")

    def test_photo_post_requires_caption_or_photo(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.PHOTO,
                "content": "",
                "title": "",
                "slug": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertIn(
            "Add a caption or at least one photo for photo posts.",
            form.non_field_errors(),
        )
        self.assertEqual(Post.objects.count(), 0)

    def test_like_post_auto_fills_content(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.LIKE,
                "like_of": "https://example.com",
                "content": "",
                "title": "",
                "slug": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        post = Post.objects.get()
        self.assertEqual(post.content, "Liked https://example.com")
        self.assertIsNotNone(post.published_on)

    def test_post_create_queues_webmentions_on_commit(self):
        self.client.force_login(self.staff)
        with (
            mock.patch("micropub.webmention.queue_webmentions_for_post") as queue_mock,
            mock.patch("blog.services.transaction.on_commit") as on_commit_mock,
            mock.patch("micropub.webmention.send_webmentions_for_post") as send_mock,
        ):
            response = self.client.post(
                reverse("site_admin:post_create"),
                {
                    "kind": Post.NOTE,
                    "content": "Queued webmentions",
                    "title": "",
                    "slug": "",
                },
            )

            self.assertEqual(response.status_code, 302)
            on_commit_mock.assert_called_once()
            queue_mock.assert_not_called()
            send_mock.assert_not_called()

            callback = on_commit_mock.call_args.args[0]
            callback()
            queue_mock.assert_called_once()

            args = queue_mock.call_args.args
            self.assertIsInstance(args[0], Post)
            self.assertTrue(args[1].endswith(args[0].get_absolute_url()))

    def test_post_form_renders_single_in_reply_to_field(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("site_admin:post_create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="in_reply_to"', count=1)

    def test_post_composer_offers_explicit_publishing_actions(self):
        self.client.force_login(self.staff)

        response = self.client.get(reverse("site_admin:post_create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Save draft")
        self.assertContains(response, "Schedule")
        self.assertContains(response, 'value="publish"')
        self.assertNotContains(response, "Delete it for good")

    def test_new_post_composer_defaults_to_note_and_groups_more_types(self):
        self.client.force_login(self.staff)

        response = self.client.get(reverse("site_admin:post_create"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["kind"], Post.NOTE)
        self.assertContains(response, "Respond")
        self.assertContains(response, "Places &amp; events")

    def test_admin_lists_replace_generated_title_with_content_excerpt(self):
        self.client.force_login(self.staff)
        Post.objects.create(
            title="Note: 123456",
            slug="generated-note",
            kind=Post.NOTE,
            content="A useful preview of this untitled note",
        )

        response = self.client.get(reverse("site_admin:post_list"))

        self.assertContains(response, "A useful preview of this untitled note")
        self.assertNotContains(response, "Note: 123456")

    def test_post_create_can_explicitly_save_a_draft(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.NOTE,
                "content": "Still working on this",
                "title": "",
                "slug": "",
                "publishing_action": "draft",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(Post.objects.get().published_on)

    def test_post_create_can_explicitly_publish_now(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.NOTE,
                "content": "Ready to go",
                "title": "",
                "slug": "",
                "publishing_action": "publish",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(Post.objects.get().published_on)

    def test_scheduling_requires_a_publish_time(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.NOTE,
                "content": "For later",
                "title": "",
                "slug": "",
                "publishing_action": "schedule",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a date and time to schedule this post.")
        self.assertEqual(Post.objects.count(), 0)

    def test_rsvp_post_uses_in_reply_to_as_event_url(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("site_admin:post_create"),
            {
                "kind": Post.RSVP,
                "rsvp_value": "yes",
                "in_reply_to": "https://events.example.com/meetup",
                "content": "",
                "title": "",
                "slug": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        post = Post.objects.get()
        self.assertEqual(post.kind, Post.RSVP)
        self.assertEqual(post.content, "RSVP yes to https://events.example.com/meetup")


class SiteAdminFileDeleteTests(TestCase):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )

    def test_file_delete_removes_asset(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                upload = SimpleUploadedFile(
                    "asset.jpg",
                    b"fake-image-data",
                    content_type="image/jpeg",
                )
                asset = File.objects.create(
                    kind=File.IMAGE,
                    file=upload,
                    owner=self.staff,
                )

                response = self.client.post(
                    reverse("site_admin:file_delete", kwargs={"file_id": asset.id})
                )

                self.assertRedirects(response, reverse("site_admin:file_list"))
                self.assertFalse(File.objects.filter(id=asset.id).exists())

    def test_delete_post_photo_blocks_in_use_asset(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                upload = SimpleUploadedFile(
                    "post.jpg",
                    b"fake-image-data",
                    content_type="image/jpeg",
                )
                asset = File.objects.create(
                    kind=File.IMAGE,
                    file=upload,
                    owner=self.staff,
                )
                post = Post.objects.create(
                    title="Post",
                    slug="post",
                    kind=Post.ARTICLE,
                    content="Hello",
                    published_on=timezone.now(),
                )
                Attachment.objects.create(
                    content_object=post,
                    asset=asset,
                    role="photo",
                )

                response = self.client.post(
                    reverse("site_admin:post_delete_photo"),
                    {"id": asset.id},
                )

                self.assertEqual(response.status_code, 409)
                payload = json.loads(response.content.decode())
                self.assertEqual(
                    payload["error"],
                    "File is still attached to content.",
                )
                self.assertTrue(File.objects.filter(id=asset.id).exists())

    def test_post_edit_removes_attachment_without_deleting_shared_file(self):
        self.client.force_login(self.staff)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                upload = SimpleUploadedFile(
                    "post.jpg",
                    b"fake-image-data",
                    content_type="image/jpeg",
                )
                asset = File.objects.create(
                    kind=File.IMAGE,
                    file=upload,
                    owner=self.staff,
                )
                post_a = Post.objects.create(
                    title="Post A",
                    slug="post-a",
                    kind=Post.ARTICLE,
                    content="Hello A",
                    published_on=timezone.now(),
                )
                post_b = Post.objects.create(
                    title="Post B",
                    slug="post-b",
                    kind=Post.ARTICLE,
                    content="Hello B",
                    published_on=timezone.now(),
                )
                Attachment.objects.create(
                    content_object=post_a,
                    asset=asset,
                    role="photo",
                )
                Attachment.objects.create(
                    content_object=post_b,
                    asset=asset,
                    role="photo",
                )

                response = self.client.post(
                    reverse("site_admin:post_edit", kwargs={"slug": post_a.slug}),
                    {
                        "title": post_a.title,
                        "slug": post_a.slug,
                        "kind": post_a.kind,
                        "content": post_a.content,
                        "published_on": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                        "existing_remove_ids": [str(asset.id)],
                    },
                )

                self.assertEqual(response.status_code, 302)
                self.assertTrue(File.objects.filter(id=asset.id).exists())
                self.assertEqual(
                    Attachment.objects.filter(asset=asset).count(),
                    1,
                )


@mock.patch("micropub.webmention.queue_webmentions_for_post")
class SiteAdminPostRevisionTests(TestCase):
    """The admin saves posts through blog.services, so its edits leave revisions."""

    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            username="editor",
            email="editor@example.com",
            password="password",
            is_staff=True,
        )
        self.client.force_login(self.staff)
        media_root = tempfile.TemporaryDirectory()
        self.addCleanup(media_root.cleanup)
        media_override = override_settings(MEDIA_ROOT=media_root.name)
        media_override.enable()
        self.addCleanup(media_override.disable)

    def _edit(self, post, **data):
        payload = {
            "title": post.title,
            "slug": post.slug,
            "kind": post.kind,
            "content": post.content,
            **data,
        }
        return self.client.post(reverse("site_admin:post_edit", kwargs={"slug": post.slug}), payload)

    def test_create_records_admin_actor(self, _queue):
        response = self.client.post(
            reverse("site_admin:post_create"),
            {"kind": Post.NOTE, "content": "Hello", "title": "", "slug": "", "publishing_action": "draft"},
        )

        self.assertEqual(response.status_code, 302)
        revision = Post.objects.get().revisions.get()
        self.assertEqual(revision.action, "create")
        self.assertEqual(revision.actor_source, "admin")
        self.assertEqual(revision.actor_user, self.staff)
        self.assertEqual(revision.change_summary, "create in admin (draft)")

    def test_edit_records_the_state_before_the_form_changed_it(self, _queue):
        post = Post.objects.create(title="T", slug="t", kind=Post.NOTE, content="before")
        post.tags.add(Tag.objects.create(tag="old"))

        response = self._edit(post, content="after", tags="new")

        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertEqual(post.content, "after")
        revision = post.revisions.get()
        self.assertEqual(revision.action, "update")
        self.assertEqual(revision.snapshot["content"], "before")
        self.assertEqual(revision.snapshot["tags"], ["old"])
        self.assertEqual(revision.change_summary, "edit in admin")

    def test_validation_error_records_nothing(self, _queue):
        post = Post.objects.create(title="T", slug="t", kind=Post.NOTE, content="before")

        response = self._edit(post, content="")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(post.revisions.exists())

    def test_removed_photo_is_kept_and_revert_restores_it(self, _queue):
        from blog.services import Actor, revert_to

        post = Post.objects.create(title="Photo", slug="photo", kind=Post.PHOTO, content="caption")
        asset = File.objects.create(
            kind=File.IMAGE,
            file=SimpleUploadedFile("p.jpg", b"fake-image-data", content_type="image/jpeg"),
            owner=self.staff,
        )
        Attachment.objects.create(content_object=post, asset=asset, role="photo")

        response = self._edit(post, existing_remove_ids=[str(asset.id)])

        self.assertEqual(response.status_code, 302)
        self.assertFalse(post.attachments.exists())
        self.assertTrue(File.objects.filter(pk=asset.pk).exists())

        revert_to(Actor(user=self.staff, source="admin"), post, post.revisions.get())
        self.assertEqual(list(post.attachments.values_list("asset_id", flat=True)), [asset.pk])

    def test_bad_gpx_saves_nothing(self, _queue):
        post = Post.objects.create(title="Ride", slug="ride", kind=Post.NOTE, content="before")
        gpx = SimpleUploadedFile("ride.gpx", b"not xml", content_type="application/gpx+xml")

        response = self._edit(post, content="after", gpx_file=gpx)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid GPX XML.")
        post.refresh_from_db()
        self.assertEqual(post.content, "before")
        self.assertFalse(post.revisions.exists())
        self.assertFalse(File.objects.exists())

    def test_delete_and_bulk_actions_record_revisions(self, _queue):
        post = Post.objects.create(
            title="Live", slug="live", kind=Post.NOTE, content="x", published_on=timezone.now()
        )
        bulk_url = reverse("site_admin:post_bulk_action")

        self.client.post(bulk_url, {"post_ids": [post.id], "action": "draft"})
        self.client.post(bulk_url, {"post_ids": [post.id], "action": "remove"})
        self.client.post(bulk_url, {"post_ids": [post.id], "action": "restore"})
        self.client.post(reverse("site_admin:post_trash", kwargs={"slug": post.slug}))

        post.refresh_from_db()
        self.assertTrue(post.deleted)
        self.assertIsNone(post.published_on)
        self.assertEqual(
            list(post.revisions.order_by("id").values_list("action", "actor_source")),
            [("status", "admin"), ("delete", "admin"), ("undelete", "admin"), ("delete", "admin")],
        )


class SiteAdminPersonalTokenTests(TransactionTestCase):
    # The minted token is checked on the MCP thread pool, which can't see a
    # TestCase's open transaction.
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user(
            username="editor", email="editor@example.com", password="password", is_staff=True
        )
        self.client.force_login(self.staff)
        self.url = reverse("site_admin:app_list")

    def _create(self, **data):
        payload = {"name": "Claude Code", "scopes": ["read", "draft", "media"]}
        payload.update(data)
        return self.client.post(self.url, payload)

    @override_settings(MCP_ENABLED=True)
    def test_mint_shows_token_once_and_it_works_until_revoked(self):
        from indieauth.models import IndieAuthAccessToken

        response = self._create(expires_in_days="30")

        self.assertEqual(response.status_code, 200)
        raw = re.search(r'data-new-token>.*?value="([^"]+)"', response.content.decode(), re.S).group(1)
        self.assertContains(response, f'claude mcp add --transport http webstead http://testserver/mcp --header "Authorization: Bearer {raw}"')
        token = IndieAuthAccessToken.objects.get()
        self.assertTrue(token.is_personal)
        self.assertEqual((token.name, token.scope, token.user), ("Claude Code", "draft media read", self.staff))
        self.assertNotEqual(token.token_hash, raw)
        self.assertIsNotNone(token.expires_at)
        self.assertNotContains(self.client.get(self.url), raw)

        from mcp_server.tests import mcp_post

        mcp = lambda: mcp_post(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            raw_token=raw,
            headers={"MCP-Protocol-Version": "2025-11-25"},
        )
        self.assertEqual(mcp().status_code, 200)
        self.assertContains(self.client.get(self.url), "Claude Code")

        self.client.post(reverse("site_admin:token_revoke", args=[token.pk]))
        self.assertEqual(mcp().status_code, 401)

    def test_mint_requires_scopes(self):
        from indieauth.models import IndieAuthAccessToken

        response = self._create(scopes=[])

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-new-token")
        self.assertFalse(IndieAuthAccessToken.objects.exists())
