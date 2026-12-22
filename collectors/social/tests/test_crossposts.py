from datetime import timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils import timezone

from blog import services
from blog.models import Post
from collectors.models import SocialPost
from collectors.social.crossposts import same_post

from .base import HOST, SocialTestCase, at_uri

LONG = "Spent the whole afternoon fixing the fence and now everything hurts"


class SamePostTests(SimpleTestCase):
    def same(self, a, b, images=((), ())):
        now = timezone.now()
        return same_post(*(SimpleNamespace(text=t, images=i, published_on=now) for t, i in zip((a, b), images)))

    def test_same(self):
        for a, b in (
            ("Good morning!", "good morning"),
            ("Hi @bob@social.example", "Hi @bob.bsky.social"),
            ("Read https://www.a.example/x/ now", "Read https://a.example/x now"),
            ("Read https://a.example/x now", "Read now"),  # the other has it as a link card
            (LONG, LONG.replace("everything", "everthing")),
        ):
            with self.subTest(a):
                self.assertTrue(self.same(a, b))

    def test_doubtful(self):
        for a, b in (
            ("", ""),
            ("https://a.example", "https://a.example"),
            ("Good morning", "Good evening"),
            (f"{LONG} day 4", f"{LONG} day 5"),
            (f"{LONG} https://a.example/1", f"{LONG} https://a.example/2"),
            (LONG, LONG + ", but it was worth it"),
        ):
            with self.subTest(a):
                self.assertFalse(self.same(a, b))
        self.assertFalse(self.same(LONG, LONG, images=([1], [])))


class CrossPostTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_mastodon()
        self.connect_bluesky()

    def poll_both(self):
        self.assertTrue(self.poll())
        self.assertTrue(self.poll_bluesky())

    def test_one_post_that_knows_both_copies(self):
        self.mastodon.add(1, f"<p>{LONG}</p>", minutes_ago=20)
        self.bluesky.add("1", LONG, minutes_ago=10)
        self.poll_both()
        self.poll_both()
        post = Post.objects.get()
        self.assertEqual(post.source, "mastodon")
        copy = post.social_posts.get(network="bluesky")
        self.assertEqual((copy.role, copy.copy_of.remote_id), ("crosspost", f"{HOST}/1"))

    def test_works_in_either_order(self):
        self.bluesky.add("1", LONG)
        self.poll_both()
        self.mastodon.add(1, f"<p>{LONG}</p>")
        self.poll_both()
        self.assertEqual(Post.objects.get().source, "bluesky")

    def test_too_far_apart(self):
        self.mastodon.add(1, f"<p>{LONG}</p>", minutes_ago=100)
        self.bluesky.add("1", LONG)
        self.poll_both()
        self.assertEqual(Post.objects.count(), 2)

    def test_same_words_twice_on_one_network_are_ambiguous(self):
        self.mastodon.add(1, "<p>Testing</p>", minutes_ago=5)
        self.mastodon.add(2, "<p>Testing</p>", minutes_ago=4)
        self.bluesky.add("1", "Testing")
        self.poll_both()
        self.assertEqual(Post.objects.count(), 3)

    def test_second_copy_of_a_deleted_post_does_not_bring_it_back(self):
        for permanently in (False, True):
            with self.subTest(permanently=permanently):
                words = f"{LONG} {permanently}"
                self.mastodon.add(int(permanently), f"<p>{words}</p>")
                self.poll()
                post = Post.objects.get(deleted=False)
                post.delete() if permanently else services.delete_post(services.Actor(), post)
                self.bluesky.add(str(permanently), words)
                self.poll_both()
                self.assertFalse(Post.objects.filter(deleted=False).exists())

    def test_threads_merge_part_by_part(self):
        for number, words in enumerate((LONG, "And then the gate fell off"), start=1):
            fields = {"in_reply_to_id": "1", "in_reply_to_account_id": "10"} if number == 2 else {}
            self.mastodon.add(number, f"<p>{words}</p>", minutes_ago=10 - number, **fields)
            self.bluesky.add(str(number), words, minutes_ago=9 - number, reply_to=at_uri("1") if number == 2 else None)
        self.poll_both()
        post = Post.objects.get()
        self.assertEqual(post.content, f"{LONG}\n\nAnd then the gate fell off")
        self.assertEqual(SocialPost.objects.filter(role="crosspost").count(), 2)

    def test_deleting_one_copy_keeps_the_post_and_both_deletes_it(self):
        self.mastodon.add(1, f"<p>{LONG}</p>")
        self.mastodon.add(2, minutes_ago=600)
        self.bluesky.add("1", LONG)
        self.bluesky.add("2", "Something else entirely", minutes_ago=600)
        self.poll_both()
        post = Post.objects.get(source_id=f"{HOST}/1")
        del self.mastodon.statuses["1"]
        self.poll_both()
        post.refresh_from_db()
        self.assertEqual((post.deleted, post.content), (False, LONG))
        del self.bluesky.posts[at_uri("1")]
        self.poll_both()
        post.refresh_from_db()
        self.assertTrue(post.deleted)


class CopiesOfBlogPostsTests(SocialTestCase):
    """Copies that something else, like Bridgy, made without linking back."""

    def setUp(self):
        super().setUp()
        self.connect_bluesky()

    def write(self, title, content="", **fields):
        return services.create_post(
            services.Actor(), kind=fields.pop("kind", "note"), name=title, content=content, status=services.PUBLISHED,
            slug=title.lower().replace(" ", "-"), **fields,
        )

    def test_bookmark_and_note(self):
        bookmark = self.write("Garth", "See this", kind="bookmark", bookmark_of="https://garth.example/")
        note = self.write("Note 1", "Just *made* [banana bread](https://a.example) & more #food")
        self.bluesky.add("1", "Garth (https://garth.example/)")
        self.bluesky.add("2", "Just made banana bread & more #food")
        self.poll_bluesky()
        self.assertEqual(Post.objects.count(), 2)
        for post in (bookmark, note):
            self.assertEqual(post.social_posts.get().role, "syndicated")

    def test_doubtful_ones_are_their_own_posts(self):
        self.write("Hello", published_on=timezone.now() - timedelta(hours=2))
        self.write("Same", "one")
        self.write("Same", "two")
        self.bluesky.add("1", "Hello")
        self.bluesky.add("2", "Same")
        self.poll_bluesky()
        self.assertEqual(Post.objects.exclude(source="manual").count(), 2)

    def test_copy_of_a_post_deleted_here_stays_away(self):
        services.delete_post(services.Actor(), self.write("Garth", kind="bookmark"))
        self.bluesky.add("1", "Garth")
        self.poll_bluesky()
        self.assertFalse(Post.objects.filter(deleted=False).exists())
