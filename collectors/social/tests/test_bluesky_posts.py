from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from blog import services
from blog.models import Post
from collectors.models import CollectorState, SocialPost
from collectors.social import bluesky, text
from collectors.social.remote import RemoteGone, SocialError

from .base import DID, SocialTestCase, at_uri


def facet(words, part, **feature):
    start = words.encode().index(part.encode())
    return {
        "index": {"byteStart": start, "byteEnd": start + len(part.encode())},
        "features": [{"$type": f"app.bsky.richtext.facet#{feature.pop('type')}", **feature}],
    }


class FacetTests(SimpleTestCase):
    def test_offsets_count_bytes(self):
        words = "🎉 café example.com/lo... by @bob.example #Fun"
        record = {
            "text": words,
            "facets": [
                facet(words, "@bob.example", type="mention", did="did:plc:bob"),
                facet(words, "example.com/lo...", type="link", uri="https://example.com/long"),
                facet(words, "#Fun", type="tag", tag="Fun"),
            ],
        }
        self.assertEqual(
            text.markdown(bluesky.facet_runs(record)),
            "🎉 café [example.com/lo...](https://example.com/long) by "
            "[@bob.example](https://bsky.app/profile/did:plc:bob) #Fun",
        )

    def test_bad_facets_leave_the_text_alone(self):
        def link(start, end, uri="https://a.example"):
            return {"index": {"byteStart": start, "byteEnd": end}, "features": [{"$type": "x#link", "uri": uri}]}

        words = "🎉 hello"
        for facets in ([link(1, 3)], [link(0, 99)], [link(5, 5)], [link(-1, 4)], [link("0", 4)], [{}],
                       [link(5, 10, "javascript:alert(1)")]):
            with self.subTest(facets):
                self.assertEqual(text.markdown(bluesky.facet_runs({"text": words, "facets": facets})), words)
        overlapping = bluesky.facet_runs({"text": words, "facets": [link(5, 8), link(6, 10)]})
        self.assertEqual("".join(run.text for run in overlapping), words)


class BlueskyPostTests(SocialTestCase):
    def setUp(self):
        super().setUp()
        self.connect_bluesky()

    def content_with(self, embed, words="Look", record=None):
        self.bluesky.add("1", words, view=embed, **(record or {}))
        self.assertTrue(self.poll_bluesky())
        return Post.objects.get().content

    def test_note(self):
        self.bluesky.add("1", "Hello\nthere", minutes_ago=5)
        self.poll_bluesky()
        self.poll_bluesky()
        post = Post.objects.get()
        self.assertEqual((post.kind, post.title, post.content), ("note", "Hello", "Hello  \nthere"))
        self.assertEqual((post.source, post.source_id), ("bluesky", at_uri("1")))
        self.assertEqual(post.source_url, f"https://bsky.app/profile/{DID}/post/1")
        self.webmentions.assert_not_called()

    def test_handle_is_resolved_once(self):
        CollectorState.objects.all().delete()
        self.poll_bluesky()
        self.poll_bluesky()
        self.assertEqual(self.bluesky.requests.count("resolveHandle"), 1)
        self.assertEqual(CollectorState.objects.get().cursor["did"], DID)

    def test_date_is_never_after_bluesky_saw_it(self):
        post = self.bluesky.add("1", createdAt="2099-01-01T00:00:00Z")
        self.bluesky.add("2", createdAt="nonsense")
        self.poll_bluesky()
        self.assertTrue(all(post.is_live() for post in Post.objects.all()))
        self.assertEqual(Post.objects.get(source_id=post["uri"]).published_on.isoformat(), post["indexedAt"])

    def test_skips_reposts_and_replies_to_others_and_joins_threads(self):
        other = self.bluesky.add("9", did="did:plc:bob")
        self.bluesky.reposts.append({"post": other, "reason": {"indexedAt": other["indexedAt"]}})
        self.bluesky.add("1", "In reply", reply_to=other["uri"])
        self.bluesky.add("2", "Mine again", reply_to=at_uri("1"), root=other["uri"])
        self.bluesky.add("3", "One", minutes_ago=3)
        self.bluesky.add("4", "Two", reply_to=at_uri("3"), minutes_ago=2)
        self.poll_bluesky()
        self.assertEqual(Post.objects.get().content, "One\n\nTwo")

    def test_deletions(self):
        self.bluesky.add("1")
        self.bluesky.add("2")
        self.bluesky.add("0", minutes_ago=9)
        self.poll_bluesky()
        services.delete_post(services.Actor(), Post.objects.get(source_id=at_uri("1")))
        Post.objects.get(source_id=at_uri("2")).delete()
        del self.bluesky.posts[at_uri("0")]
        self.bluesky.add("00", minutes_ago=10)
        self.poll_bluesky()
        self.assertEqual(Post.objects.get(deleted=False).source_id, at_uri("00"))

    def test_images(self):
        view = {"$type": "app.bsky.embed.images#view", "images": [{"fullsize": "https://cdn.example/a", "alt": "A cat"}]}
        record = {"embed": {"images": [{"image": {"ref": {"$link": "bafy1"}}}]}}
        self.content_with(view, record=record)
        post = Post.objects.get()
        self.assertEqual((post.kind, post.photo_attachments.get().asset.alt_text), ("photo", "A cat"))
        self.assertEqual(SocialPost.objects.get().images[0]["key"], "bafy1")

    def test_link_card(self):
        card = {"$type": "app.bsky.embed.external#view", "external": {"uri": "https://a.example/x", "title": "A [title]"}}
        self.assertEqual(self.content_with(card), "Look\n\n[A \\[title\\]](https://a.example/x)")

    def test_gif(self):
        card = {
            "$type": "app.bsky.embed.external#view",
            "external": {"uri": "https://media.tenor.com/x/yes.gif?hh=1&ww=2", "title": "a man nods"},
        }
        self.assertEqual(
            self.content_with(card), "Look\n\n[GIF: a man nods](https://media.tenor.com/x/yes.gif?hh=1&ww=2)"
        )

    def test_link_card_already_in_the_text(self):
        words = "Look a.example"
        card = {"$type": "app.bsky.embed.external#view", "external": {"uri": "https://a.example/x", "title": "T"}}
        facets = [facet(words, "a.example", type="link", uri="https://a.example/x")]
        self.assertEqual(self.content_with(card, words, {"facets": facets}), "Look [a.example](https://a.example/x)")

    def test_quote_links_to_the_post_without_its_text(self):
        quoted = {"uri": at_uri("5", "did:plc:bob"), "author": {"handle": "bob.example"}, "value": {"text": "Secret"}}
        self.assertEqual(
            self.content_with({"$type": "app.bsky.embed.record#view", "record": quoted}),
            "Look\n\nQuoting [@bob.example](https://bsky.app/profile/did:plc:bob/post/5)",
        )

    def test_quote_of_a_deleted_post_leaves_nothing(self):
        gone = {"$type": "app.bsky.embed.record#viewNotFound", "uri": at_uri("5", "did:plc:bob"), "notFound": True}
        self.assertEqual(self.content_with({"$type": "app.bsky.embed.record#view", "record": gone}), "Look")

    def test_quoted_feed_and_quote_with_image(self):
        feed = {
            "uri": "at://did:plc:bob/app.bsky.feed.generator/cats", "creator": {"did": "did:plc:bob"}, "displayName": "Cats",
        }
        embed = {
            "$type": "app.bsky.embed.recordWithMedia#view",
            "record": {"record": feed},
            "media": {"$type": "app.bsky.embed.images#view", "images": [{"fullsize": "https://cdn.example/a"}]},
        }
        self.assertEqual(
            self.content_with(embed), "Look\n\n[Cats](https://bsky.app/profile/did:plc:bob/feed/cats)"
        )
        self.assertEqual(Post.objects.get().kind, "photo")

    def test_video_thumbnail_warning_and_tags(self):
        embed = {"$type": "app.bsky.embed.video#view", "cid": "v", "thumbnail": "https://video.example/t.jpg", "alt": "Me"}
        content = self.content_with(
            embed, record={"labels": {"values": [{"val": "nudity"}]}, "tags": ["Big Cats"]}
        )
        self.assertEqual(
            content,
            "**Content warning:** nudity\n\nLook\n\n"
            f"[Watch the video on Bluesky](https://bsky.app/profile/{DID}/post/1)",
        )
        post = Post.objects.get()
        self.assertEqual((post.kind, post.tags.get().tag), ("photo", "big-cats"))

    def test_copy_of_a_blog_post_is_linked(self):
        post = Post.objects.create(title="Here", slug="here", content="x")
        url = "https://blog.example/blog/post/here"
        self.bluesky.add("1", f"Here ({url})", facets=[facet(f"Here ({url})", url, type="link", uri=url)])
        self.bluesky.add(
            "2", "Here", view={"$type": "app.bsky.embed.external#view", "external": {"uri": url, "title": "Here"}}
        )
        self.poll_bluesky()
        self.assertEqual(Post.objects.get(), post)
        self.assertEqual(post.social_posts.filter(role="syndicated").count(), 2)


class RequestTests(SimpleTestCase):
    def request(self, *responses, **kwargs):
        mocks = []
        for status, body, headers in responses:
            response = MagicMock(status_code=status, headers=headers)
            response.__enter__.return_value = response
            response.iter_content.return_value = [body]
            mocks.append(response)
        with patch("collectors.social.bluesky.safe_get", side_effect=mocks):
            return bluesky._get("x", {}, **kwargs)

    def test_errors(self):
        for status, body, error, message in (
            (400, b'{"error": "NotFound"}', RemoteGone, "no longer exists"),
            (429, b"", SocialError, "rate limit"),
            (502, b"<html>secret</html>", SocialError, "failed: 502"),
        ):
            with self.subTest(status), self.assertRaisesRegex(error, message):
                self.request((status, body, {}))

    def test_oversized(self):
        with patch("collectors.social.bluesky.MAX_RESPONSE_BYTES", 5), self.assertRaisesRegex(SocialError, "oversized"):
            self.request((200, b'{"a": 1}', {}))

    def test_backfill_waits_for_the_rate_limit(self):
        with patch("collectors.social.bluesky.time.sleep") as sleep:
            self.assertEqual(self.request((429, b"", {}), (200, b'{"a": 1}', {}), wait=True), {"a": 1})
        sleep.assert_called_once_with(60)
