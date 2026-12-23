from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from blog.comments import AkismetError
from blog.models import Comment, Post
from micropub.models import Webmention

JSON = {"Accept": "application/json"}


class InboxTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("editor", password="x", is_staff=True, first_name="Ed")
        self.client.force_login(self.staff)
        self.post = Post.objects.create(title="Soup", slug="soup", content="x", published_on=timezone.now())
        self.comment = Comment.objects.create(
            post=self.post, author_name="Ada", author_email="ada@example.com", content="A thoughtful response"
        )
        self.mention = Webmention.objects.create(
            source="https://source.example/note", target="https://testserver/blog/post/soup/", target_post=self.post
        )

    def act(self, row, **data):
        kind = "comment" if isinstance(row, Comment) else "webmention"
        answer = self.client.post(reverse("site_admin:inbox_moderate", args=[kind, row.pk]), data, headers=JSON)
        row.refresh_from_db()
        return answer.json()

    def test_shows_what_is_waiting_from_everywhere(self):
        Webmention.objects.create(source="https://testserver/a/", target="https://elsewhere.example/", is_incoming=False)
        response = self.client.get(reverse("site_admin:inbox"))
        self.assertContains(response, "Ada")
        self.assertContains(response, "source.example")
        self.assertNotContains(response, "elsewhere.example")
        self.assertEqual(response.context["counts"]["pending"], 2)

    def test_says_whether_the_person_is_known(self):
        self.assertContains(self.client.get(reverse("site_admin:inbox")), "First comment from this person.")
        Comment.objects.create(
            post=self.post, author_name="Ada", author_email="ada@example.com", content="Older", status="approved"
        )
        self.assertContains(self.client.get(reverse("site_admin:inbox")), "approved this person before.")

    def test_approve_and_undo(self):
        for row, approved in ((self.comment, "approved"), (self.mention, "accepted")):
            with self.subTest(row=row):
                answer = self.act(row, action="approve")
                self.assertEqual(row.status, approved)
                self.act(row, **answer["undo"]["fields"])
                self.assertEqual(row.status, "pending")
                self.assertEqual(answer["waiting"], 1)

    def test_a_decision_on_a_webmention_can_change(self):
        self.act(self.mention, action="reject")
        self.act(self.mention, action="approve")
        self.assertEqual(self.mention.status, "accepted")

    def test_webmentions_cannot_be_spam(self):
        self.assertEqual(self.act(self.mention, action="spam")["level"], "error")
        self.assertEqual(self.mention.status, "pending")

    @override_settings(AKISMET_API_KEY="key")
    def test_the_spam_filter_hears_about_spam_and_about_undoing_it(self):
        with patch("site_admin.inbox.submit_spam") as spam, patch("site_admin.inbox.submit_ham") as ham:
            answer = self.act(self.comment, action="spam")
            spam.assert_called_once()
            self.assertEqual(spam.call_args.args[0]["permalink"], "http://testserver/blog/post/soup/")
            self.act(self.comment, **answer["undo"]["fields"])
            ham.assert_called_once()
        with patch("site_admin.inbox.submit_ham", side_effect=AkismetError):
            self.assertEqual(self.act(self.comment, action="approve")["level"], "warning")
        self.assertEqual(self.comment.status, "approved")

    def test_reply_to_a_comment_goes_under_the_post(self):
        answer = self.act(self.comment, action="approve", reply="Thanks, Ada")
        reply = Comment.objects.get(content="Thanks, Ada")
        self.assertEqual((reply.post, reply.status, reply.author_name), (self.post, "approved", "Ed"))
        self.assertNotIn("undo", answer)

    def test_reply_to_a_webmention_is_a_post(self):
        self.act(self.mention, action="approve", reply="Nice")
        post = Post.objects.get(kind=Post.REPLY)
        self.assertEqual((post.in_reply_to, post.content), (self.mention.source, "Nice"))
        self.assertTrue(post.is_live())

    def test_a_reply_only_goes_out_with_an_approval(self):
        self.act(self.comment, action="spam", reply="Thanks")
        self.assertEqual(Comment.objects.count(), 1)

    def test_works_without_scripts(self):
        url = reverse("site_admin:inbox_moderate", args=["comment", self.comment.pk])
        response = self.client.post(url, {"action": "approve", "next": "/admin/inbox/?q=a"}, follow=True)
        self.assertEqual(response.redirect_chain[0][0], "/admin/inbox/?q=a")
        self.assertContains(response, "On your site now.")
        response = self.client.post(url, {"action": "reject", "next": "https://evil.example/"})
        self.assertEqual(response.url, reverse("site_admin:inbox"))

    def test_odd_requests(self):
        self.assertEqual(self.act(self.comment, action="nonsense")["level"], "error")
        self.assertEqual(self.act(self.comment, action="restore", status="nonsense")["level"], "error")
        missing = reverse("site_admin:inbox_moderate", args=["comment", 999])
        self.assertEqual(self.client.post(missing, {"action": "approve"}).status_code, 404)
        unknown = reverse("site_admin:inbox_moderate", args=["fax", 1])
        self.assertEqual(self.client.post(unknown, {"action": "approve"}).status_code, 404)

    def test_needs_staff(self):
        self.client.logout()
        self.client.post(reverse("site_admin:inbox_moderate", args=["comment", self.comment.pk]), {"action": "approve"})
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.status, "pending")
