from django.test import SimpleTestCase

from blog.models import Post
from collectors.social import text
from collectors.social.text import Run


def rendered(markdown):
    return Post(content=markdown).html()


class HTMLTests(SimpleTestCase):
    def convert(self, html):
        return text.markdown(text.html_runs(html))

    def test_paragraphs_and_line_breaks(self):
        self.assertEqual(
            rendered(self.convert("<p>One<br>two</p><p>Three</p>")), "<p>One<br />\ntwo</p>\n<p>Three</p>"
        )

    def test_shortened_links_mentions_and_hashtags(self):
        html = (
            '<p><a href="https://example.com/a/long/path" rel="nofollow"><span class="invisible">https://</span>'
            '<span class="ellipsis">example.com/a/lo</span><span class="invisible">ng/path</span></a> by '
            '<span class="h-card"><a href="https://other.example/@bob" class="u-url mention">@<span>bob</span></a>'
            '</span> <a href="https://social.example/tags/Cats" class="mention hashtag">#<span>Cats</span></a></p>'
        )
        self.assertEqual(
            self.convert(html),
            "[example.com/a/lo…](https://example.com/a/long/path) by [@bob](https://other.example/@bob) #Cats",
        )
        self.assertEqual(
            text.plain(text.html_runs(html)), "https://example.com/a/long/path by @bob #Cats"
        )

    def test_markup_and_scripts_cannot_get_through(self):
        html = (
            "<script>alert(1)</script><p>&lt;img src=x onerror=alert(1)&gt; "
            '<a href="javascript:alert(1)">click</a> <img src=x onerror=alert(2)>'
            '<a href="https://user:pass@evil.example/">creds</a></p>'
        )
        self.assertEqual(rendered(self.convert(html)), "<p>&lt;img src=x onerror=alert(1)&gt; click creds</p>")

    def test_markdown_in_the_text_stays_literal(self):
        for source in (
            "# heading", "> quote", "- item", "1. item", "+ item", "*stars* and _lines_", "`code`", "~~~", "***",
            "[a](https://b.example)", "![a](https://b.example/x.png)", "[id]: https://b.example", "&copy; <b>",
            "back\\slash", "    indented", "- - -",
        ):
            with self.subTest(source):
                html = rendered(text.markdown([Run(source)]))
                self.assertTrue(html.startswith("<p>") and html.count("<") == 2, html)
        self.assertNotIn("<h", rendered(text.markdown([Run("Title\n=====\nText\n---")])))

    def test_a_link_cannot_be_broken_out_of(self):
        html = rendered(text.link("a](https://evil.example) [b", 'https://ok.example/a(b)"onclick="x<y>'))
        self.assertEqual(html.count("<a "), 1)
        self.assertIn('href="https://ok.example/a%28b%29%22onclick=%22x%3Cy%3E"', html)

    def test_inline_quote_fallback_is_dropped(self):
        html = '<p class="quote-inline">RE: <a href="https://a.example/1">x</a></p><p>So true</p>'
        self.assertEqual(self.convert(html), "So true")


class HelperTests(SimpleTestCase):
    def test_bare_urls_are_linked_without_their_punctuation(self):
        runs = text.tidy([Run("See https://a.example/x_(y). (https://b.example/z)")])
        self.assertEqual(
            text.markdown(runs),
            "See [https://a.example/x\\_(y)](https://a.example/x_%28y%29). ([https://b.example/z](https://b.example/z))",
        )

    def test_safe_url(self):
        self.assertEqual(text.safe_url("https://bücher.example/ü"), "https://xn--bcher-kva.example/%C3%BC")
        for bad in ("ftp://a.example", "//a.example", "https://", "https://a.example:x/", "data:text/html,x", None):
            self.assertEqual(text.safe_url(bad), "")
        self.assertEqual(text.safe_url("https://a.example/" + "x" * 2000), "")

    def test_last_hashtag_line_is_dropped_but_not_inline_ones(self):
        self.assertEqual(text.markdown(text.drop_hashtag_line([Run("I like #cats\n\n#dogs #birds")])), "I like #cats")
        for kept in ("#dogs #birds", "Cats\n#日本語"):
            self.assertEqual("".join(run.text for run in text.drop_hashtag_line([Run(kept)])), kept)

    def test_last_link(self):
        link = Run("blog.example/…", "https://blog.example/x")
        self.assertEqual(text.last_link([Run("Title ("), link, Run(")")]), link.url)
        self.assertEqual(text.last_link([link, Run(" is what I wrote")]), "")

    def test_names_lose_emoji_codes_and_direction_marks(self):
        self.assertEqual(text.clean_name("Al\u202eice :blobcat:\n\x00"), "Alice")

    def test_title(self):
        self.assertEqual(text.title_from("https://a.example\nHello *you*\nmore"), "Hello *you*")
        self.assertEqual(len(text.title_from("word " * 50)), 80)
        self.assertEqual(text.title_from("🎉"), "")
