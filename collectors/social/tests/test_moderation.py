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

    def moderate(self, response, **data):
        url = reverse("site_admin:inbox_moderate", args=["social", response.pk])
        answer = self.client.post(url, data, headers={"Accept": "application/json"})
        response.refresh_from_db()
        return answer.json()

    def test_replies_are_in_the_inbox_and_likes_are_added_up(self):
        response = self.client.get(reverse("site_admin:inbox"))
        self.assertContains(response, "&lt;b&gt;First&lt;/b&gt;")
        self.assertEqual(response.context["counts"]["pending"], 1)
        self.assertEqual(response.context["interactions_pending_count"], 1)

        approved = self.client.get(reverse("site_admin:inbox"), {"status": "approved"})
        self.assertNotContains(approved, "like person")
        self.assertContains(approved, "1 like on")

    def test_search(self):
        url = reverse("site_admin:inbox")
        self.assertContains(self.client.get(url, {"q": "first"}), "reply person")
        self.assertNotContains(self.client.get(url, {"q": "zebra"}), "reply person")

    @override_settings(AKISMET_API_KEY="key")
    def test_says_when_akismet_could_not_be_told(self):
        with patch("collectors.social.moderation.submit_spam", side_effect=AkismetError) as submit:
            answer = self.moderate(self.reply, action="spam")
        submit.assert_called_once()
        self.assertEqual(answer["level"], "warning")
        self.assertEqual(self.reply.status, "spam")

    def test_a_deleted_reply_can_be_undone_but_not_approved(self):
        self.moderate(self.reply, action="spam")
        undo = self.moderate(self.reply, action="delete")["undo"]
        self.assertEqual(self.moderate(self.reply, action="approve")["level"], "error")
        self.assertEqual(self.reply.status, "deleted")
        self.moderate(self.reply, **undo["fields"])
        self.assertEqual(self.reply.status, "spam")

    def test_replies_are_not_sent_to_the_network(self):
        answer = self.moderate(self.reply, action="approve", reply="Thanks!")
        self.assertEqual(self.reply.status, "approved")
        self.assertIn("Your reply wasn't sent", answer["text"])

    def test_needs_staff(self):
        self.client.logout()
        self.client.post(reverse("site_admin:inbox_moderate", args=["social", self.reply.pk]), {"action": "approve"})
        self.reply.refresh_from_db()
        self.assertEqual(self.reply.status, "pending")
