from datetime import timedelta

from django.utils import timezone

from blog.models import Comment, Post
from blog.responses import MAX_DEPTH, responses_for, social_responses_for
from collectors.models import SocialAuthor, SocialPost, SocialResponse
from micropub.models import Webmention

from .base import SocialTestCase


class DisplayTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.start_time = timezone.now() - timedelta(days=1)
        self.post = Post.objects.create(title="A post", slug="a-post", content="x", published_on=self.start_time)
        self.link = self.copy("bluesky", "at://x/1")
        self.number = 0

    def copy(self, network, remote_id, **fields):
        return SocialPost.objects.create(
            network=network, remote_id=remote_id, url=f"https://{network}.example/1", post=self.post,
            published_on=self.start_time, **{"role": "syndicated", **fields},
        )

    def respond(self, kind="reply", name="", status=Comment.APPROVED, **fields):
        self.number += 1
        name = name or f"P{self.number}"
        author, _ = SocialAuthor.objects.get_or_create(
            network="bluesky", remote_id=name, name=name, handle=f"@{name}", url="https://bsky.example/p"
        )
        return SocialResponse.objects.create(
            post=self.post, social_post=self.link, network="bluesky", remote_id=str(self.number), kind=kind,
            author=author, status=status, published_on=self.start_time + timedelta(minutes=self.number), **fields,
        )

    def names(self, responses):
        return [(r.author_name, self.names(r.replies)) if r.replies else r.author_name for r in responses]

    def test_everything_in_one_list(self):
        self.respond("like", "Ann")
        self.respond("repost", "Ben")
        first = self.respond(name="Cat")
        self.respond(name="Dan", parent=first)
        Comment.objects.create(post=self.post, author_name="Eve", content="Hi", status=Comment.APPROVED)
        Comment.objects.create(post=self.post, author_name="Mallory", content="Hi", status=Comment.PENDING)
        for source, mention_type in (
            ("https://site.example/like", Webmention.LIKE),
            ("https://brid.gy/like/bluesky/did:x/1/2", Webmention.LIKE),
            ("https://brid.gy/like/flickr/x/1/2", Webmention.LIKE),
        ):
            Webmention.objects.create(
                source=source, target="x", target_post=self.post, mention_type=mention_type,
                status=Webmention.ACCEPTED, is_incoming=True,
            )
        with self.assertNumQueries(4):  # however many responses there are
            result = responses_for(self.post)
        self.assertEqual(self.names(result.likes), ["Ann", "site.example", "brid.gy"])
        self.assertEqual(self.names(result.reposts), ["Ben"])
        self.assertEqual(self.names(result.replies), [("Cat", ["Dan"]), "Eve"])
        self.assertEqual((result.reply_count, result.total), (3, 7))

    def test_only_approved_ones_and_replies_to_hidden_ones_move_up(self):
        spam = self.respond(name="Spam", status=Comment.SPAM)
        self.respond(name="Ann", parent=spam)
        self.respond("like", "Ben", status=Comment.DELETED)
        result = social_responses_for(self.post)
        self.assertEqual((self.names(result.replies), result.likes), (["Ann"], []))

    def test_deep_threads_are_flattened(self):
        parent = None
        for _ in range(200):
            parent = self.respond(parent=parent)
        result = social_responses_for(self.post)
        depth, level = 0, result.replies
        while level:
            depth, level = depth + 1, level[0].replies
        self.assertEqual((depth, result.reply_count), (MAX_DEPTH, 200))
        self.assertEqual(self.client.get(self.post.get_absolute_url()).status_code, 200)

    def test_copies(self):
        self.copy("bluesky", "at://x/2")
        self.copy("mastodon", "h/1", gone_at=timezone.now())
        self.assertEqual([copy.label for copy in social_responses_for(self.post).copies], ["Bluesky"])

    def test_post_page(self):
        self.respond("like", "<i>Ann</i>")
        self.respond(content="<script>x</script>\nSee https://a.example/x")
        self.respond(content="Hidden", status=Comment.PENDING)
        page = self.client.get(self.post.get_absolute_url())
        self.assertContains(page, "&lt;i&gt;Ann&lt;/i&gt;")
        self.assertContains(page, "&lt;script&gt;x&lt;/script&gt;<br>See")
        self.assertContains(page, 'href="https://a.example/x" rel="nofollow"')
        self.assertContains(page, "/static/img/default-avatar.svg")
        self.assertContains(page, "Also on")
        self.assertNotContains(page, "Hidden")

    def test_nothing_to_show(self):
        self.link.delete()
        self.assertNotContains(self.client.get(self.post.get_absolute_url()), "social-responses")
