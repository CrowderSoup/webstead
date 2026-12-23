"""What the Numbers page shows: which pages people read, and how they found them."""

import difflib
import re
from collections import Counter
from datetime import timedelta
from statistics import median
from urllib.parse import urlsplit

from django.db.models import Count, Min, Q
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from core.models import MenuItem, Page, Redirect
from core.theme_pages import page_urls, url_for_page
from projects.models import Project

from .models import Visit
from .reports import daily_counts

# Addresses that answer, but that nobody reads.
NOT_PAGES = (
    r"^/(blog/feed|blog/tags/|indieauth|micropub|microsub|webmention|\.well-known|robots\.txt|sitemap|healthz"
    r"|favicon|llms\.txt|static/|media/|mastodon/|strava/|webhooks/)|/(comment|delete)/?$"
)
# What scanners look for. Everything else that is missing may be a page that moved.
PROBE = re.compile(
    r"/[._~]|/(wp|cgi|xmlrpc|vendor|actuator|api|ipfs|admin|login|graphql|console|backup|config|phpmyadmin|server-status)\b"
    r"|\.(?!html?$|xml$|rss$|atom$)[\w~]+$|[^\w/.%-]",
    re.I,
)
SEARCH = re.compile(r"(^|\.)(google|bing|duckduckgo|yahoo|ecosia|startpage|qwant|kagi|baidu|yandex)\.")
SITES = {
    "t.co": "X", "x.com": "X", "twitter.com": "X", "bsky.app": "Bluesky", "go.bsky.app": "Bluesky",
    "news.ycombinator.com": "Hacker News", "reddit.com": "Reddit", "out.reddit.com": "Reddit",
    "facebook.com": "Facebook", "l.facebook.com": "Facebook", "instagram.com": "Instagram",
    "l.instagram.com": "Instagram", "linkedin.com": "LinkedIn", "github.com": "GitHub",
}
SHOWN = 6


def read_pages(since, until):
    """Pages people opened. Feeds, sign-ins and other machinery don't count."""
    return (
        Visit.objects.tracked().between(since, until).humans()
        .filter(Q(response_status_code=200) | Q(response_status_code=None))
        .exclude(path__regex=NOT_PAGES)
    )


def report(days, *, own_hosts=()):
    until = timezone.localdate()
    since = until - timedelta(days=days - 1)
    visits = read_pages(since, until)
    daily = daily_counts(visits, since, until)
    total = sum(count for _day, count in daily)
    return {
        "total": total,
        "since": since,
        "until": until,
        "change": _change(total, since, days),
        "bars": _bars(daily),
        "peak": _peak(daily, visits),
        "pages": _rows(_by_page(visits), names=titles),
        "sources": _rows(_by_source(visits, own_hosts)),
        "countries": _rows(Counter(dict(_count(visits.exclude(country=""), "country")))),
        "bots": Visit.objects.tracked().between(since, until).filter(is_suspected_bot=True).count(),
    }


def _count(visits, field):
    return visits.order_by().values_list(field).annotate(count=Count("pk"))


def _change(total, since, days):
    """Percent up or down on the same number of days before, if those are still kept."""
    before = since - timedelta(days=days)
    first = Visit.objects.aggregate(first=Min("started_at"))["first"]
    if first is None or timezone.localtime(first).date() > before:
        return None
    earlier = read_pages(before, since - timedelta(days=1)).count()
    return round((total - earlier) / earlier * 100) if earlier else None


def _bars(daily):
    """One bar a day, or one a week when that would be too many."""
    step = 7 if len(daily) > 60 else 1
    groups = [daily[start : start + step] for start in range(0, len(daily), step)]
    bars = [{"since": group[0][0], "until": group[-1][0], "count": sum(count for _day, count in group)} for group in groups]
    top = max(bar["count"] for bar in bars) or 1
    for bar in bars:
        bar["height"] = round(bar["count"] / top * 100)
    return bars


def _peak(daily, visits):
    """The day that stands out, and what people came for."""
    day, count = max(daily, key=lambda row: row[1])
    if count < 20 or count < 2 * median(number for _day, number in daily):
        return None
    (path, _count_there), = _by_page(visits.filter(started_at__date=day)).most_common(1)
    return {"day": day, "count": count, "page": titles([path])[path]}


def _by_page(visits):
    pages = Counter()
    for path, count in _count(visits, "path"):
        pages[path.rstrip("/") + "/"] += count
    return pages


def _by_source(visits, own_hosts):
    """Where people came from. Going from one page of the site to the next isn't arriving."""
    own = {host.removeprefix("www.") for host in own_hosts if host}
    sources = Counter()
    for referrer, count in _count(visits, "referrer"):
        if not referrer:
            sources["Directly"] += count
            continue
        try:
            host = urlsplit(referrer if "//" in referrer else f"//{referrer}").hostname or ""
        except ValueError:
            continue
        host = host.removeprefix("www.")
        if host and host not in own:
            sources["Search" if SEARCH.search(host) else SITES.get(host, host)] += count
    return sources


def _rows(counter, names=None):
    top = counter.most_common(SHOWN)
    labels = names([key for key, _count in top]) if names else {}
    return [
        {"key": key, "label": labels.get(key, key), "count": count, "width": round(count / top[0][1] * 100)}
        for key, count in top
    ]


def titles(paths):
    """What each address is called, or the address itself."""
    names = {path: path for path in paths} | {"/": "Home", reverse("posts"): "All posts"}
    names |= {url: name.title() for name, url in page_urls().items()}
    for model, start, name in ((Post, "/blog/post/", "title"), (Page, "/page/", "title"), (Project, "/projects/", "name")):
        slugs = {path.removeprefix(start).strip("/"): path for path in paths if path.startswith(start) and path != start}
        for slug, label in model.objects.filter(slug__in=slugs).values_list("slug", name):
            names[slugs[slug]] = label or slugs[slug]
    return names


# Pages people asked for that aren't there


def destinations():
    """Every address on the site that a redirect or a menu could lead to."""
    posts = Post.objects.filter(deleted=False, published_on__lte=timezone.now()).order_by("-published_on")
    found = {url: name.title() for name, url in page_urls().items()} | {"/": "Home"}
    for slug, title in Page.objects.order_by("title").values_list("slug", "title"):
        found.setdefault(url_for_page(slug), title)
    for url in MenuItem.objects.filter(url__startswith="/").values_list("url", flat=True):
        found.setdefault(url, "")
    for slug, title in posts.values_list("slug", "title"):
        found[reverse("post", args=[slug])] = title
    return found


def missing_pages(limit=5, days=30):
    """Addresses that several people asked for and that look like a page, most wanted
    first, each with a guess at where it went."""
    since = timezone.now() - timedelta(days=days)
    wanted = (
        Visit.objects.tracked().humans()
        .filter(started_at__gte=since, response_status_code=404)
        .order_by().values("path")
        .annotate(count=Count("pk"), people=Count("ip_address", distinct=True))
        .filter(people__gte=2).order_by("-people", "-count", "path")
    )
    known = destinations()
    # What works by now, with or without its last slash.
    fixed = {url.rstrip("/") for url in known} | {
        path.rstrip("/") for path in Redirect.objects.values_list("from_path", flat=True)
    }
    rows = []
    for row in wanted.iterator():
        path = row["path"]
        if PROBE.search(path) or path.rstrip("/") in fixed:
            continue
        rows.append({**row, "guess": _guess(path, known)})
        if len(rows) == limit:
            break
    return rows


def _guess(path, known):
    if re.search(r"\b(feed|rss|atom|index\.xml)\b", path):
        return reverse("posts_feed")
    by_slug = {url.rstrip("/").rsplit("/", 1)[-1]: url for url in known if url.startswith("/") and url != "/"}
    slug = re.sub(r"\.\w+$", "", path.rstrip("/").rsplit("/", 1)[-1]).lower()
    close = difflib.get_close_matches(slug, by_slug, n=1, cutoff=0.8)
    return by_slug[close[0]] if close else ""


def broken_pages(hours=24):
    """Addresses that crashed lately."""
    return list(
        Visit.objects.filter(
            started_at__gte=timezone.now() - timedelta(hours=hours), response_status_code__gte=500
        ).order_by().values("path").annotate(count=Count("pk")).order_by("-count")[:5]
    )
