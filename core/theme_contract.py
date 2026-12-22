"""What a theme author can rely on, as data.

Limits, template libraries, URL names and post kinds are read from the code
that enforces or defines them. The variables each page passes can't be, so
PAGES and EVERY_PAGE list them, and core/test_theme_contract.py renders every
page and fails when a list and the view disagree.
"""
from __future__ import annotations

import posixpath
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.template import engines
from django.template.library import import_library
from django.urls import get_resolver

from blog.models import Post

from . import theme_bundle as bundle
from .theme_runtime import builtin_files
from .theme_validation import THEME_SETTINGS_FIELD_TYPES

LISTING = {
    "posts": "One page of posts (a Django paginator page). In a listing, activity, event, checkin and "
    "response posts also carry post.activity, post.event_data, post.checkin_data and post.interaction.",
    "post_kinds": "(value, label) for every post kind, for a filter.",
    "selected_kinds": "Kinds being shown.",
    "selected_tags": "Tags being filtered by.",
    "default_kinds": "Kinds shown when nothing is filtered.",
    "filter_query": "Query string of the current filter, for pagination links.",
    "feed_filter_query": "Query string of the current filter, for the feed link.",
    "has_active_filters": "True when a filter is applied.",
    "has_activity": "True when this page of posts includes an activity, which needs the map scripts.",
}
OPEN_GRAPH = {
    "og_title": "Title for link previews.",
    "og_description": "Description for link previews.",
    "og_image": "Absolute image URL, or empty.",
    "og_image_alt": "Alt text of og_image.",
    "og_url": "Canonical URL.",
    "og_type": "article or website.",
}
OPEN_GRAPH_TEXT = {name: OPEN_GRAPH[name] for name in ("og_title", "og_description", "og_url")}
EVERY_PAGE = {
    "request": "The request.",
    "user": "The signed-in user, or an anonymous one.",
    "perms": "Django permissions of the user.",
    "messages": "Notices to show once, such as after sending a comment.",
    "DEFAULT_MESSAGE_LEVELS": "Django message levels.",
    "csrf_token": "Use {% csrf_token %} in every form that posts.",
    "settings": "Site configuration: title, tagline, favicon, home_page, comments_enabled, activity_units (imperial or metric) and more. "
    "Not the theme's settings.",
    "menu_items": "Main menu items (text, url), or None.",
    "footer_menu_items": "Footer menu items (text, url), or None.",
    "feed_url": "Absolute URL of the RSS feed.",
    "home_feed_mode": "home when the full posts feed is on the homepage, otherwise blog. Always blog with a stream.",
    "posts_index_url": "Where the full posts feed is.",
    "site_author_hcard": "The site author's h-card (name, note_html, primary_photo_url, urls), or None.",
    "site_author_display_name": "The site author's name.",
    "og_default_image": "Absolute URL of the image to use when a page has none.",
    "request_url": "Absolute URL of this page.",
    "theme_pages": "URLs of the pages this theme switches on by having a template for them: projects, stream, "
    "writing, now, about. Empty for one it doesn't have, so {% if theme_pages.now %} works in a menu.",
    "live_commit": "The newest commit of a public project, or None: project, subject, url, authored_at.",
    "active_theme": "The theme being rendered. theme_static needs it.",
    "theme": "slug, label, metadata (all of theme.json), settings (the defaults in theme.json).",
}
CARD = (
    "project (name, slug, html, description, family, status, stack, color, featured, is_on_bench, repo_url, live_url, "
    "runs_on, started_on), url, version (tag, version, released_at, prerelease, url) or None, commits_since that "
    "version, sparkline (14 weeks of start, count, percent), last_push, commit_count, recent_commits (26 weeks), "
    "write_ups (how many articles)"
)
TOTALS = (
    "projects, commits (since the date in since), pushed_this_month and write_ups, over all public projects."
)
BENCH = (
    "What is on the bench, or None: project (bench_blurb, bench_target and all else) and snapshot (tasks as title and "
    "state todo, doing or done; done in the last two weeks, total, percent, synced_at, is_stale). Either can be None, "
    "so test each. The tasks are what the owner is working on, not the project's: don't show them as its own."
)
GOALS = (
    "Active goals: goal (title, note, start, end, mode), summary like 10.6 / 13.1 mi, current_display, "
    "target_display, unit, percent (0 to 100), is_complete, items (title, url, date, creator, detail), newest first."
)
SUMMARY = (
    "start, end, count, distance (59.2) and unit (mi), moving_time (h:mm), elevation (312 ft), types (label, count, "
    "distance), longest (title, url, distance, date) or None, bars (start, end, distance, percent)"
)
PAGES = {
    "core/index.html": {
        "shown": "The homepage.",
        "context": {
            "recent_posts": "The 5 latest articles.",
            "home_page": "The page chosen as homepage content, or None.",
            "bench": BENCH,
            "project_cards": f"Public projects: {CARD}.",
            "project_totals": TOTALS,
            "release_radar": "The 5 latest release posts. Each has public_project and forge_release (tag, prerelease).",
            "lately": "The 6 latest notes and photos, imported ones included. post.photos has the images (asset.file.url, "
            "asset.alt_text), post.via where an imported one came from.",
            "goals": GOALS,
            "on_foot": f"This month's runs, walks and hikes, or None: {SUMMARY}. A bar is a week.",
            "articles_this_year": "How many articles went out this year.",
        },
        "context_when_home_feed_mode_is_home": LISTING,
    },
    "core/page.html": {
        "shown": "A page such as /page/about/.",
        "context": {"page": "The page: title, html, author, attachments, is_gallery, published_on.", **OPEN_GRAPH},
    },
    "blog/posts.html": {
        "shown": "The posts listing at /blog/, with filters by kind and tag.",
        "context": LISTING | OPEN_GRAPH_TEXT,
    },
    "blog/post.html": {
        "shown": "One post, of any kind. Branch on post.kind.",
        "context": {
            "post": "The post: title, kind, html, toc (level, id, title), summary, reading_minutes, published_on, author, "
            "tags, attachments, photo_attachments, get_absolute_url. post.via (source, label, url) says where a "
            "collected post came from and is None for others. Responses also have post.interaction.",
            "activity": "For an activity: name, activity_type, track_url and properties. Otherwise None.",
            "activity_metrics": "An activity's stored numbers as text in the site's units: type (trail run), date, "
            "distance (10.6 mi), moving_time (h:mm), pace (10:33/mi) and elevation (312 ft), each empty when unknown. "
            "None without any, as for an activity written by hand. js/activity_map.js works numbers out from the track "
            "instead, in the units its .activity-map element names: data-units=\"{{ settings.activity_units }}\".",
            "activity_photos": "Photos of an activity.",
            "checkin_photos": "Photos of a checkin.",
            "event_data": "Microformats data of an event, or None.",
            "rsvp_value": "The answer of an rsvp, or None.",
            "checkin_data": "Microformats data of a checkin, or None.",
            "project": "The project it is about, or None. Never use post.project: that one can be private.",
            "project_write_ups": "Up to 3 other articles about the project: title, published_on, get_absolute_url.",
            "project_write_up_count": "How many articles are about the project, this one included.",
            "previous_post": "The next older post of the same kind, or None.",
            "next_post": "The next newer post of the same kind, or None.",
            "release": "For a collected release: tag, version (the tag without its v), prerelease, url. Otherwise None.",
            "webmention_replies": "Replies from other sites: source, created_at, author_name, author_url, "
            "author_photo, excerpt.",
            "webmention_likes": "Likes from other sites.",
            "webmention_reposts": "Reposts from other sites.",
            "webmention_total": "How many webmentions there are.",
            "social_responses": "Responses from Mastodon and Bluesky: likes, reposts, replies (a tree: each has "
            "replies), reply_count, total, and copies (network, label, url) of the post there. An imported post "
            "is its own first copy, so leave out the one whose network is post.via.source. A response has source, "
            "author_name, author_handle, author_url, author_photo (may be empty), url, content (plain text), date and "
            "is_owner. blog/social_responses.html shows them.",
            "post_responses": "The same, with webmentions and comments included. Use it instead of the lists above "
            "and approved_comments, not next to them.",
            "webmention_target": "Absolute URL of the post, for the webmention form.",
            "webmention_next": "Where the webmention form returns to.",
            "indieauth_me": "The visitor's own site when they signed in with it, or None.",
            "indieauth_login_url": "Where a visitor signs in with their own site.",
            "comment_form": "The comment form, or None when comments are off.",
            "comments_enabled": "True when comments are on.",
            "comments_configured": "True when comments can be accepted.",
            "turnstile_site_key": "Cloudflare Turnstile key for the comment form.",
            "comments_debug": "True in development, when spam checks are skipped.",
            "approved_comments": "Comments to show.",
            **OPEN_GRAPH,
        },
    },
    "blog/feed_item.html": {
        "shown": "The body of one item in the RSS feed. Use absolute URLs and no styles.",
        "every_page_context": False,
        "context": {
            "post": "The post.",
            "post_url": "Absolute URL of the post.",
            "interaction": "What a like, repost or reply responds to, or None.",
            "media_items": "Attachments: kind, url, alt, caption, name.",
            "track_url": "Absolute URL of the GPX track, or empty.",
        },
    },
    "projects/index.html": {
        "only_with_this_template": "/projects/",
        "shown": "All public projects.",
        "context": {
            "project_cards": f"Public projects: {CARD}.",
            "families": "The same cards by family: slug, label, cards. Only families with projects.",
            "featured": "The cards of featured projects.",
            "project_totals": TOTALS,
            "private_count": "How many projects are private. Nothing else about them is ever available.",
            **OPEN_GRAPH_TEXT,
        },
    },
    "projects/detail.html": {
        "only_with_this_template": "/projects/<slug>/",
        "shown": "One public project.",
        "context": {
            "project": "The project. See card. When is_on_bench, show bench_blurb and bench_target.",
            "card": f"Its numbers: {CARD}.",
            "last_commit": "Its newest commit (subject, url, sha, authored_at), or None.",
            "heatmap": "Commits per day: weeks (26 of 7 days from Monday, each day with date, count, level 0 to 4 and "
            "is_future), start, end, total.",
            "timeline": "One page (a Django paginator page) of posts about it and digests it is in, newest first: type "
            "(release, post or digest), post, date. A digest also has week (a Monday), commit_count and commits: this "
            "project's own, at most 10.",
            "timeline_filters": "(value, label) for ?show=. The first value is empty.",
            "timeline_show": "The filter in use. Keep it in pagination links: ?show=...&page=2.",
            "changelog": "Its 20 latest versions: release (tag, version, released_at, prerelease, url) and post, the "
            "notes, or None for a plain tag.",
            "write_ups": "Its 5 latest articles: title, published_on, get_absolute_url. card.write_ups counts them all.",
            "related_projects": "Related public projects: name, summary, get_absolute_url, status, color.",
            "unwritten": "For signed-in staff, a busy week without an article or note: week (a Monday), commit_count, "
            "draft_url. None for everyone else.",
            **OPEN_GRAPH_TEXT,
        },
    },
    "blog/stream.html": {
        "only_with_this_template": "/stream/",
        "shown": "Every post in one list. Replaces /blog/, which then redirects here. By default the main feed, which "
        "is what the RSS feed has; ?all=1 for everything; ?kind=note,photo and ?tag= filter.",
        "context": {
            "entries": "One page (a Django paginator page) of entries, newest first: kind, date, and post, or week for "
            "activities, which come as one entry per week. week has summary "
            f"({SUMMARY}; a bar is a day), activities (post, type, date, distance, moving_time, pace, elevation) and "
            "photos (attachments). A post has what it has in blog/posts.html, and post.photos. "
            "interaction.target is only known for posts of this site.",
            "groups": "The same entries under a label: This week, Last week, or a month. Each has label and entries.",
            "feed": "main or all: which side of the switch is on. A tag alone is all.",
            "kind_filters": "Kinds the site has: value, label, count, selected, in_main_feed.",
            "selected_kinds": "Kinds picked with ?kind=.",
            "selected_tags": "Tags picked with ?tag=.",
            "filter_query": "Query string of the current filter, for pagination links.",
            "feed_filter_query": "The same for a link to the RSS feed.",
            **OPEN_GRAPH_TEXT,
        },
    },
    "blog/archive.html": {
        "only_with_this_template": "/writing/",
        "shown": "Every article. ?q= searches titles and text, ?tag= and ?project=<slug> filter.",
        "context": {
            "years": "Articles found, by year: year and articles (title, published_on, tags, public_project, "
            "get_absolute_url). Don't use html, summary or reading_minutes: the text isn't loaded.",
            "found_count": "How many were found.",
            "article_count": "How many there are.",
            "query": "What was searched for.",
            "selected_tag": "The tag filtered by, or empty.",
            "selected_project": "The project filtered by, or None.",
            "filter_query": "Query string of the current search and filters.",
            "tags": "Tags of all articles, most used first: tag, count, size (1 to 4).",
            "projects": "Public projects with articles: project, count.",
            "start_here": "Up to 3 articles tagged start-here, newest first.",
            **OPEN_GRAPH_TEXT,
        },
    },
    "core/now.html": {
        "only_with_this_template": "/now/",
        "shown": "The page with the slug now. /page/now/ then redirects here.",
        "context": {
            "page": "The page, or None if there isn't one: title, html, updated (a date).",
            "bench": BENCH,
            "goals": GOALS,
            **OPEN_GRAPH,
        },
    },
    "core/about.html": {
        "only_with_this_template": "/about/",
        "shown": "The page with the slug about, next to site_author_hcard. /page/about/ then redirects here.",
        "context": {
            "page": "The page, or None if there isn't one: title, html, updated (a date).",
            "start_here": "Up to 3 articles tagged start-here, newest first.",
            "project_cards": f"Public projects: {CARD}.",
            **OPEN_GRAPH,
        },
    },
    "indieauth/authorize.html": {
        "shown": "The consent screen where the owner approves an app. Keep every form field of the built-in one: "
        "without them nobody can connect, including MCP clients.",
        "context": {
            "is_mcp": "True when the app wants to edit the site over MCP.",
            "resource": "What access is asked for, when is_mcp.",
            "redirect_host": "Where the browser goes next.",
            "redirect_is_loopback": "True when that is the owner's own computer.",
            "scope_options": "Scopes to choose from, when is_mcp.",
            "client": "The app: name, logo_url, client_id.",
            "client_id": "The app's URL.",
            "redirect_uri": "Form field.",
            "me": "Form field: the owner's site.",
            "scope": "Form field: scopes asked for.",
            "scopes": "The same scopes as a list.",
            "state": "Form field.",
            "code_challenge": "Form field.",
            "code_challenge_method": "Form field.",
        },
    },
    "indieauth/error.html": {
        "shown": "When connecting an app fails.",
        "context": {"message": "What went wrong."},
    },
    "micropub/indieauth_login.html": {
        "shown": "Where a visitor enters their own site to sign in and reply.",
        "context": {"next": "Form field: where to go afterwards."},
    },
    "404.html": {
        "shown": "A page that doesn't exist.",
        "context": {"request_path": "The path that was asked for.", "exception": "Why, for developers."},
    },
    "403.html": {
        "shown": "A page the visitor may not see.",
        "context": {"exception": "Why, for developers."},
    },
    "400.html": {
        "shown": "A malformed request.",
        "context": {},
    },
    "500.html": {
        "shown": "Something failed. Keep it simple: it must render when other things don't.",
        "context": {},
    },
}


def _libraries() -> dict:
    paths = engines["django"].engine.libraries
    found = {}
    for name in sorted(bundle.ALLOWED_TEMPLATE_LIBRARIES):
        library = import_library(paths[name])
        found[name] = {"tags": sorted(library.tags), "filters": sorted(library.filters)}
    return found


def _url_names() -> dict[str, list[str]]:
    """Every public URL name, with the arguments of its first form."""
    patterns = get_resolver().reverse_dict
    names = sorted(name for name in patterns if isinstance(name, str))
    return {name: patterns.getlist(name)[0][0][0][1] for name in names}


def _app_templates() -> set[str]:
    """Templates that apps provide and a theme can replace or include."""
    found = set()
    for config in apps.get_app_configs():
        root = Path(config.path)
        ours = root.is_relative_to(settings.BASE_DIR) and "site-packages" not in root.parts
        if not ours or config.label == "site_admin":
            continue
        templates = root / "templates"
        found |= {path.relative_to(templates).as_posix() for path in templates.rglob("*") if path.is_file()}
    # Private to the site: the preview banners.
    return {name for name in found if not posixpath.basename(name).startswith("_")}


def contract() -> dict:
    builtin = {
        path.removeprefix(bundle.TEMPLATES) for path in builtin_files() if bundle.is_template(path)
    }
    return {
        "files": {
            "required": [issue.message for issue in bundle.structure_issues(())],
            "where": "theme.json at the root, and everything else under templates/ or static/.",
            "allowed_suffixes": {
                "templates/": list(bundle.TEXT_SUFFIXES),
                "static/": list(bundle.ALLOWED_SUFFIXES),
            },
            "limits": {
                "files": bundle.MAX_FILES,
                "bytes_per_template": bundle.MAX_TEMPLATE_BYTES,
                "bytes_per_static_file": bundle.MAX_FILE_BYTES,
                "bytes_in_total": bundle.MAX_TOTAL_BYTES,
                "characters_in_a_path": bundle.MAX_PATH_LENGTH,
            },
        },
        "theme_json": {
            "required": "label (or name).",
            "optional": "slug (must be the theme's own), version (a string), author, description "
            "and settings. Templates can read all of it as theme.metadata.",
            "settings": "Constants for templates: {\"fields\": {\"accent\": {\"type\": \"color\", "
            "\"default\": \"#cc3368\"}}} makes {{ theme.settings.accent }} render #cc3368. To change a value, "
            "edit its default. There is no form for them.",
            "setting_types": sorted(THEME_SETTINGS_FIELD_TYPES),
        },
        "templates": {
            "rule": "No single template is required. A page is looked up in the theme, then in the site's "
            "plain templates, then in the built-in theme. Pages marked only_with_this_template are different: they exist "
            "only if the theme itself has the template.",
            "pages": PAGES,
            "context_on_every_page": EVERY_PAGE,
            "in_the_site": sorted(_app_templates()),
            "in_the_builtin_theme": sorted(builtin),
        },
        "template_tags": {
            "always_available": "Django's built-in tags and filters, and theme_static.",
            "loadable": _libraries(),
            "rule": "{% load %} of anything else is refused.",
        },
        "static_files": {
            "in_templates": "{% theme_static 'css/theme.css' %} gives the URL of static/css/theme.css.",
            "in_css": "Use relative URLs, such as url('../img/pattern.svg').",
            "caching": "Files are public and cached for a year. Each revision has its own URLs, so a change "
            "shows at once and no version suffix is needed.",
        },
        "url_names": {
            "use": "{% url 'post' slug=post.slug %}. A name that isn't here breaks the page when it renders.",
            "names": _url_names(),
            "admin": "Also site_admin:admin_bar, site_admin:login and site_admin:dashboard.",
        },
        "post_kinds": [{"kind": kind, "label": label} for kind, label in Post.KIND_CHOICES],
        "read_more": "webstead://docs/theme-author-guide describes the fields of posts, pages and h-cards.",
    }
