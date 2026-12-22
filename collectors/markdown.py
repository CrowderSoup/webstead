"""Making other people's Markdown safe to store as a post.

Posts are rendered with raw HTML allowed, because their author is trusted. Text
from elsewhere isn't, so ``safe_markdown`` takes the HTML out, renders the
result the way a post is, and checks it. What doesn't pass is shown as plain
text instead.
"""
import re
from html.parser import HTMLParser

from markdown.extensions.fenced_code import FencedBlockPreprocessor

from blog.models import Post

from .text import clean_text, http_url

_ALLOWED = {
    **dict.fromkeys(("p", "br", "hr", "ul", "ol", "li", "strong", "em", "pre", "blockquote"), ()),
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6"), ("id",)),
    "code": ("class",),
    "a": ("href", "title"),
}
_HTML_TAG = re.compile(
    r"</?(?:a|abbr|b|big|blockquote|br|center|code|dd|del|details|div|dl|dt|em|font|h[1-6]|hr|i|img|ins|kbd|li|ol|p"
    r"|picture|pre|s|samp|small|source|span|strike|strong|sub|summary|sup|table|tbody|td|tfoot|th|thead|tr|tt|u|ul"
    r"|var|video)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)
_CODE_SPAN = re.compile(r"(`+[^`\n]+`+)")
_BARE_URL = re.compile(r"(?<![\w(<\[\"'=:/])https?://[^\s<>()\[\]`*\"'\\]+[^\s<>()\[\]`*\"'\\.,;:!?_]")


def safe_markdown(value, max_length=100_000) -> str:
    """Untrusted Markdown as Markdown that renders to harmless HTML.

    Raw HTML is dropped, images become links (so readers' browsers don't call
    other sites), and only http(s) links stay links.
    """
    source = clean_text(value, max_length).strip()
    result = []
    position = 0
    for fence in FencedBlockPreprocessor.FENCED_BLOCK_RE.finditer(source):
        result += [_clean_prose(source[position : fence.start()]), fence.group()]
        position = fence.end()
    text = "".join([*result, _clean_prose(source[position:])]).strip()
    return text if _is_safe(text) else _as_plain_text(source)


def escape_markdown(value) -> str:
    """One line of plain text, so that it reads the same inside Markdown."""
    return escape_line_start(escape_inline(re.sub(r"\s+", " ", str(value)).strip()))


def escape_inline(text) -> str:
    """For a piece of a line. The line's start needs ``escape_line_start``."""
    return re.sub(r"([\\`*_\[\]])", r"\\\1", text).replace("&", "&amp;").replace("<", "&lt;")


def escape_line_start(line) -> str:
    """Stop a line from opening a heading, quote or list."""
    line = re.sub(r"^(\d+)([.)])", r"\1\\\2", line)
    return re.sub(r"^([#+>-])", r"\\\1", line)


def markdown_link(text, url) -> str:
    """A link to an http(s) URL, or just the text without one."""
    label = escape_markdown(text)
    if not http_url(url):
        return label
    return f"[{label}]({url.replace('(', '%28').replace(')', '%29')})"


def _clean_prose(text):
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    parts = _CODE_SPAN.split(text)
    parts[::2] = map(_clean_outside_code, parts[::2])
    return "".join(parts)


def _clean_outside_code(text):
    text = re.sub(r"<(https?://[^\s<>]+)>", r"\1", text)
    text = _HTML_TAG.sub("", text).replace("<", "&lt;")
    # A linked badge keeps the badge's text and the outer link.
    text = re.sub(r"\[!\[([^\[\]]*)\]\([^()]*\)\]", r"[\1]", text)
    text = text.replace("![](", "[image](").replace("![", "[")
    text = re.sub(r"\]\((?!https?://)(?:[^()]|\([^()]*\))*\)", "]", text)
    text = re.sub(r"^ {0,3}\[[^\[\]]+\]:(?![ \t]*https?://).*$", "", text, flags=re.MULTILINE)
    return _BARE_URL.sub(r"<\g<0>>", text)


def _as_plain_text(source):
    paragraphs = [re.split(r"\n", part) for part in re.split(r"\n\s*\n", source)]
    return "\n\n".join("  \n".join(filter(None, map(escape_markdown, lines))) for lines in paragraphs)


class _Checker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.safe = True

    def handle_starttag(self, tag, attrs):
        allowed = _ALLOWED.get(tag)
        if allowed is None or any(name not in allowed for name, _value in attrs):
            self.safe = False
        elif tag == "a" and not http_url(dict(attrs).get("href")):
            self.safe = False

    def handle_comment(self, data):
        self.safe = False

    handle_decl = handle_pi = unknown_decl = handle_comment


def _is_safe(text):
    checker = _Checker()
    checker.feed(Post(content=text).html())
    checker.close()
    return checker.safe
