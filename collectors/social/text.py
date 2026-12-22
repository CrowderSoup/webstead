"""Turn posts from other networks into Markdown and plain text.

Remote text never becomes markup here. Both networks' formats are reduced to
runs of plain text, some with a link. Markdown is built from those, with
everything Markdown or HTML could act on escaped.
"""
import re
from html.parser import HTMLParser
from typing import NamedTuple

from django.utils.encoding import iri_to_uri
from django.utils.text import Truncator, slugify

from collectors.markdown import escape_inline, escape_line_start, markdown_link
from collectors.text import clean_text, http_url

MAX_TAG = 64  # blog.Tag

_BARE_URL = re.compile(r"https?://[^\s<>\"]+")
_HASHTAG_LINE = re.compile(r"\n[ \t]*#[^\s#]+(?:[ \t]+#[^\s#]+)*\s*\Z")
_REORDERING = re.compile("[\ud800-\udfff\u202a-\u202e\u2066-\u2069]")
_URLISH = re.compile(r"\S+\.\S+")
_EMOJI_CODE = re.compile(r":[A-Za-z0-9_]{2,}:")


class Run(NamedTuple):
    text: str
    url: str = ""
    is_mention: bool = False


def clean(value, limit=100_000) -> str:
    """Text without control characters, lone surrogates (which can't be stored)
    or the marks that reorder what follows."""
    return _REORDERING.sub("", clean_text(value, limit))


def clean_name(value, limit=200) -> str:
    """A display name on one line, without custom emoji codes."""
    return " ".join(_EMOJI_CODE.sub("", clean(value)).split())[:limit]


def safe_url(value) -> str:
    """The URL, encoded, if it is plain http(s), else ""."""
    try:
        return http_url(iri_to_uri(clean(value).strip()).replace("'", "%27"))
    except ValueError:
        return ""


class _HTMLRuns(HTMLParser):
    BLOCKS = {"p", "div", "blockquote", "ul", "ol", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
    IGNORED = {"script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.runs = []
        self.href = ""
        self.is_mention = False
        self.spans = []
        self.ignoring = ""  # the tag whose end stops us ignoring text

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if self.ignoring:
            return
        if tag in self.IGNORED or "quote-inline" in classes:
            self.ignoring = tag
        elif tag == "br":
            self.runs.append(Run("\n"))
        elif tag in self.BLOCKS:
            self.runs.append(Run("\n\n"))
        elif tag == "li":
            self.runs.append(Run("\n- "))
        elif tag == "span":
            self.spans.append(classes)
        elif tag == "a":
            # Hashtags point at the instance's tag page; here they become tags.
            self.href = "" if "hashtag" in classes else safe_url(attrs.get("href"))
            self.is_mention = "mention" in classes

    def handle_endtag(self, tag):
        if self.ignoring:
            if tag == self.ignoring:
                self.ignoring = ""
        elif tag == "a":
            self.href, self.is_mention = "", False
        elif tag == "span" and self.spans:
            if "ellipsis" in self.spans.pop():
                self.runs.append(Run("…", self.href, self.is_mention))
        elif tag in self.BLOCKS:
            self.runs.append(Run("\n\n"))

    def handle_data(self, data):
        if self.ignoring or any("invisible" in classes for classes in self.spans):
            return
        self.runs.append(Run(re.sub(r"[ \t\r\n]+", " ", clean(data)), self.href, self.is_mention))


def html_runs(html) -> list[Run]:
    parser = _HTMLRuns()
    parser.feed(str(html or ""))
    parser.close()
    return tidy(parser.runs)


def tidy(runs) -> list[Run]:
    """Join neighbours that share a link and link bare URLs."""
    joined = []
    for run in runs:
        if joined and joined[-1][1:] == run[1:]:
            joined[-1] = run._replace(text=joined[-1].text + run.text)
        elif run.text:
            joined.append(run)
    result = []
    for run in joined:
        if run.url:
            result.append(run)
            continue
        position = 0
        for match in _BARE_URL.finditer(run.text):
            found = match.group().rstrip(".,;:!?'\"*_]}")
            while found.endswith(")") and found.count(")") > found.count("("):
                found = found[:-1].rstrip(".,;:!?'\"*_]}")
            url = safe_url(found)
            if url:
                result.append(run._replace(text=run.text[position : match.start()]))
                result.append(Run(found, url))
                position = match.start() + len(found)
        result.append(run._replace(text=run.text[position:]))
    return [run for run in result if run.text]


def drop_hashtag_line(runs) -> list[Run]:
    """Without a last line that only holds hashtags, since a post lists its
    tags anyway. Kept if a hashtag couldn't become a tag here."""
    text = "".join(run.text for run in runs)
    match = _HASHTAG_LINE.search(text)
    if not match or not text[: match.start()].strip() or not all(slugify(tag) for tag in match.group().split()):
        return runs
    kept, room = [], match.start()
    for run in runs:
        if room <= 0:
            break
        kept.append(run._replace(text=run.text[:room]))
        room -= len(run.text)
    return kept


def tag_slugs(names) -> list[str]:
    return sorted({slug for name in names if (slug := slugify(str(name))[:MAX_TAG].strip("-"))})


def _escape_start(line) -> str:
    line = line.strip()
    # Below another line these make a heading, and tildes open a code block.
    if line.startswith(("=", "~")):
        return f"&#{ord(line[0])};{line[1:]}"
    return escape_line_start(line)


def link(text, url) -> str:
    """A Markdown link, or just the text if the URL isn't one we'd link to."""
    text = clean(text)
    return markdown_link(text, safe_url(url)) if text.strip() else ""


def markdown(runs) -> str:
    text = "".join(link(run.text, run.url) if run.url else escape_inline(run.text) for run in runs)
    paragraphs = re.split(r"\n\s*\n", text.strip())
    return "\n\n".join(
        "  \n".join(_escape_start(line) for line in paragraph.split("\n") if line.strip())
        for paragraph in paragraphs
        if paragraph.strip()
    )


def plain(runs, limit=20000) -> str:
    """Text for people and for comparing. Links are written out in full."""
    parts = []
    for run in runs:
        if not run.url or run.is_mention:
            parts.append(run.text)
        elif _URLISH.fullmatch(run.text.strip()):
            parts.append(run.url)
        else:
            parts.append(f"{run.text} ({run.url})")
    text = "\n".join(line.strip() for line in "".join(parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:limit]


def last_link(runs) -> str:
    """The URL the text ends with, if it ends with one (maybe in brackets)."""
    for run in reversed(runs):
        if run.url:
            return "" if run.is_mention else run.url
        if run.text.strip().strip(").").strip():
            return ""
    return ""


def title_from(text, limit=80) -> str:
    """The first line of a post, without URLs, as its title."""
    for line in text.split("\n"):
        line = " ".join(re.sub(r"\(?https?://\S+", "", line).split())
        if re.search(r"\w", line):
            return Truncator(line).chars(limit, truncate="…")
    return ""
