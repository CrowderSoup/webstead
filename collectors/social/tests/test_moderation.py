from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from blog.comments import AkismetError
from blog.models import Comment, Post
from collectors.models import SocialAuthor, SocialPost, SocialResponse

from .base import SocialTestCase


class InboxTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.post = Post.objects.create(title="A post", slug="a-post", content="x", published_on=timezone.now())
        self.link = SocialPost.objects.create(
            network="mastodon", remote_id="h/1", role="syndicated", post=self.post, published_on=timezone.now()
        )
        self.reply = self.respond("reply", content="<b>First</b>")
        self.like = self.respond("like", status=Comment.APPROVED)

    def respond(self, kind, **fields):
        author, _ = SocialAuthor.objects.get_or_create(
            network="mastodon", remote_id=kind, name=f"{kind} person", handle="@x@y.example", url="https://y.example/@x"
        )
        return SocialResponse.objects.create(
            post=self.post, social_post=self.link, network="mastodon", remote_id=kind, kind=kind, author=author, **fields
        )

    def test_replies_are_in_the_inbox_and_likes_only_on_request(self):
        response = self.client.get(reverse("site_admin:interactions"))
        self.assertContains(response, "&lt;b&gt;First&lt;/b&gt;")
        self.assertEqual(response.context["status_counts"]["pending"], 1)
        self.assertEqual(response.context["interactions_pending_count"], 1)

        everything = self.client.get(reverse("site_admin:interactions"), {"status": "all"})
        self.assertNotContains(everything, "like person")
        likes = self.client.get(reverse("site_admin:interactions"), {"status": "approved", "type": "reaction"})
        self.assertContains(likes, "like person")
        self.assertNotContains(likes, "reply person")

    def test_type_and_search_filters(self):
        url = reverse("site_admin:interactions")
        self.assertNotContains(self.client.get(url, {"type": "comment"}), "reply person")
        self.assertContains(self.client.get(url, {"type": "social", "q": "first"}), "reply person")
        self.assertNotContains(self.client.get(url, {"q": "zebra"}), "reply person")

    @override_settings(AKISMET_API_KEY="key")
    def test_bulk_actions_tell_akismet_about_replies_only(self):
        with patch("collectors.social.moderation.submit_spam", side_effect=AkismetError) as submit:
            response = self.client.post(
                reverse("site_admin:interaction_bulk_action"),
                {"interaction_ids": [f"social:{self.reply.pk}", f"social:{self.like.pk}"], "action": "spam"},
                follow=True,
            )
        submit.assert_called_once()
        self.assertContains(response, "Akismet could not be notified about 1 response(s)")
        self.assertEqual(set(SocialResponse.objects.values_list("status", flat=True)), {"spam"})

    def test_detail_page_and_removal_for_good(self):
        detail = reverse("site_admin:social_response_detail", kwargs={"response_id": self.reply.pk})
        moderate = reverse("site_admin:social_response_moderate", kwargs={"response_id": self.reply.pk})
        self.assertContains(self.client.get(detail), 'value="approve"')
        self.client.post(moderate, {"action": "approve"})
        self.reply.refresh_from_db()
        self.assertEqual(self.reply.status, "approved")
        self.client.post(moderate, {"action": "delete"})
        self.client.post(moderate, {"action": "approve"})
        self.reply.refresh_from_db()
        self.assertEqual(self.reply.status, "deleted")
        self.assertNotContains(self.client.get(detail), 'name="action"')

    def test_needs_staff(self):
        self.client.logout()
        moderate = reverse("site_admin:social_response_moderate", kwargs={"response_id": self.reply.pk})
        self.client.post(moderate, {"action": "approve"})
        self.client.get(reverse("site_admin:social_response_detail", kwargs={"response_id": self.reply.pk}))
        self.reply.refresh_from_db()
        self.assertEqual(self.reply.status, "pending")
