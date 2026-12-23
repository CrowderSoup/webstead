"""What the Numbers page shows: which pages people read, and how they found them."""

import difflib
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from functools import cache
from statistics import median
from urllib.parse import urlsplit

from django.db.models import Count, Min, Q
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

from blog.models import Post
from core.models import MenuItem, Page, Redirect
from core.theme_pages import page_urls, url_for_page
from projects.models import Project

from .models import EXCLUDED_PATH_PREFIXES, Visit

# Addresses that answer, but that nobody reads.
NOT_PAGES = re.compile(
    r"^/(blog/feed|blog/tags/|indieauth|micropub|microsub|webmention|\.well-known|robots\.txt|sitemap|healthz"
    r"|favicon|llms\.txt|static/|media/|mastodon/|strava/|webhooks/)|/(comment|delete)/?$"
)
# Where pages have lived, here or on the kind of blog a site moves from. Scanners try
# every other word there is, so anything else has to match a page by name.
PAGE_LIKE = re.compile(r"^/(page|blog|posts?|articles?|notes|projects|tags?|categor(y|ies)|(19|20)\d\d)/[\w/%-]+(\.html?)?$", re.I)
SEARCH = re.compile(r"(^|\.)(google|bing|duckduckgo|yahoo|ecosia|startpage|qwant|kagi|baidu|yandex)\.")
SITES = {
    "t.co": "X", "x.com": "X", "twitter.com": "X", "bsky.app": "Bluesky", "go.bsky.app": "Bluesky",
    "news.ycombinator.com": "Hacker News", "reddit.com": "Reddit", "out.reddit.com": "Reddit",
    "facebook.com": "Facebook", "l.facebook.com": "Facebook", "instagram.com": "Instagram",
    "l.instagram.com": "Instagram", "linkedin.com": "LinkedIn", "github.com": "GitHub",
}
SHOWN = 6


def report(days, *, own_hosts=()):
    until = timezone.localdate()
    since = until - timedelta(days=days - 1)
    before = since - timedelta(days=days)
    daily = {since + timedelta(days=number): 0 for number in range(days)}
    earlier, paths, sources, countries = 0, defaultdict(Counter), Counter(), Counter()
    is_page = cache(lambda path: not NOT_PAGES.search(path) and not path.startswith(EXCLUDED_PATH_PREFIXES))
    for day, path, referrer, country, count in _visits(before):
        if not is_page(path):
            continue
        if day not in daily:
            earlier += count
            continue
        daily[day] += count
        paths[day][path.rstrip("/") + "/"] += count
        sources[referrer] += count
        countries[country] += count
    del countries[""]
    first = Visit.objects.aggregate(first=Min("started_at"))["first"]
    total = sum(daily.values())
    return {
        "total": total,
        "since": since,
        "until": until,
        # On the same number of days before, if those are still kept
        "change": round((total - earlier) / earlier * 100) if earlier and timezone.localtime(first).date() <= before else None,
        "bars": _bars(list(daily.items())),
        "peak": _peak(daily, paths),
        "pages": _rows(sum(paths.values(), Counter()), names=titles),
        "sources": _rows(_by_source(sources, own_hosts)),
        "countries": _rows(countries),
        "bots": Visit.objects.filter(started_at__gte=_midnight(since), is_suspected_bot=True).count(),
    }


def _midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _visits(since):
    """(day, path, referrer, country, count) for what people opened. One pass over a big
    table: sorting out which paths are pages is much faster here than in the database."""
    return (
        Visit.objects.humans()
        .filter(Q(response_status_code=200) | Q(response_status_code=None), started_at__gte=_midnight(since))
        .order_by().annotate(day=TruncDate("started_at"))
        .values_list("day", "path", "referrer", "country").annotate(count=Count("pk"))
    )


def _bars(daily):
    """One bar a day, or one a week when that would be too many."""
    step = 7 if len(daily) > 60 else 1
    groups = [daily[start : start + step] for start in range(0, len(daily), step)]
    bars = [{"since": group[0][0], "until": group[-1][0], "count": sum(count for _day, count in group)} for group in groups]
    top = max(bar["count"] for bar in bars) or 1
    for bar in bars:
        bar["height"] = round(bar["count"] / top * 100)
    return bars


def _peak(daily, paths):
    """The day that stands out, and what people came for."""
    day, count = max(daily.items(), key=lambda row: row[1])
    if count < 20 or count < 2 * median(daily.values()):
        return None
    ((path, _count),) = paths[day].most_common(1)
    return {"day": day, "count": count, "page": titles([path])[path]}


def _by_source(referrers, own_hosts):
    """Where people came from. Going from one page of the site to the next isn't arriving."""
    own = {host.removeprefix("www.") for host in own_hosts if host}
    sources = Counter()
    for referrer, count in referrers.items():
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
    """Addresses that several people asked for and that look like a page of this site, most wanted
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
    by_slug = {url.rstrip("/").rsplit("/", 1)[-1]: url for url in known if url.startswith("/") and url != "/"}
    rows = []
    for row in wanted.iterator():
        path = row["path"]
        if path.rstrip("/") in fixed:
            continue
        page_like = bool(PAGE_LIKE.search(path))
        guess = _guess(path, by_slug, close=page_like)
        if not guess and not page_like:
            continue
        rows.append({**row, "guess": guess})
        if len(rows) == limit:
            break
    return rows


def _guess(path, by_slug, *, close):
    if re.search(r"^/([\w-]+/)?(feed|rss|atom|index)(\.xml|\.rss|/)?$", path):
        return reverse("posts_feed")
    slug = re.sub(r"\.html?$", "", path.rstrip("/").rsplit("/", 1)[-1]).lower()
    if slug in by_slug or not close:
        return by_slug.get(slug, "")
    found = difflib.get_close_matches(slug, by_slug, n=1, cutoff=0.8)
    return by_slug[found[0]] if found else ""


def broken_pages(hours=24):
    """Addresses that crashed lately."""
    return list(
        Visit.objects.filter(
            started_at__gte=timezone.now() - timedelta(hours=hours), response_status_code__gte=500
        ).order_by().values("path").annotate(count=Count("pk")).order_by("-count")[:5]
    )
