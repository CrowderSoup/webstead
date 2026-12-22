# Theme Author Guide

This guide is for designers and developers building themes. It explains how themes are structured, how they interact with the system, and how to design themes that are flexible, safe, and pleasant to use.

This guide is intentionally practical and example-driven. For strict rules and validation requirements, refer to the Theme Spec.

---

## What Is a Theme?

A theme controls **presentation only**. It defines:

- HTML templates
- CSS and other static assets
- Optional constants, such as colors, in `theme.json`

A theme **does not**:

- Contain business logic
- Define content models
- Store data
- Change application behavior

If something affects how data is fetched, stored, or processed, it does not belong in a theme.

---

## How a Change Goes Live

A theme has a published revision, which visitors see when the theme is active, and at most one draft.

1. Save changes to the draft, by asking Claude or by uploading a zip in **Settings → Themes**. The whole theme is checked first. When something is wrong nothing is saved, and the message names the file and line.
2. Open the preview link. Each save makes a new link.
3. Publish. If the theme is active, visitors see it on their next page.
4. If it was a mistake, go back to an earlier revision, from the same page or with `revert_theme`.

If you work through the MCP tools, call `get_theme_contract` first. It lists every page with its variables, the tags you may load, the URL names and the limits, as this version of the site has them.

---

## Theme Directory Basics

Every theme has this layout:

```
theme.json
static/
templates/
```

- The theme's **slug** is set when it is created, and `theme.json` must not name another one
- Templates and static assets are only used when the theme is active

You can safely assume:

- Only one theme is active at a time
- A page your theme leaves out comes from the site's plain templates, then from the built-in theme. Otherwise templates are never mixed between themes

---

## `theme.json`: Your Theme's Contract

`theme.json` is the public contract between your theme and the system.

Use it to:

- Name and describe your theme
- Hold constants, such as colors and widths
- Expose metadata to templates

### Minimal example

```json
{
  "label": "My Theme"
}
```

This is a valid theme.

---

## Constants in `theme.json`

Write a value that several templates or styles share once, in `settings.fields`:

```json
{
  "label": "My Theme",
  "settings": {
    "fields": {
      "accent_color": { "type": "color", "default": "#cc3f2e" },
      "overlay_shadow": { "type": "color_alpha", "default": "rgba(0, 0, 0, 0.08)" }
    }
  }
}
```

and read it as `theme.settings`:

```html
<style>
  :root {
    --accent: {{ theme.settings.accent_color }};
    --shadow: {{ theme.settings.overlay_shadow }};
  }
</style>
```

To change the value, edit its `default` and publish. There is no settings form. A static CSS file can't use `theme.settings`, so set CSS variables in `base.html` as above and use those.

---

## Template Tag Loading

The `theme` tag library (`theme_static`) is registered as a Django template **builtin** — you do **not** need `{% load theme %}` in your templates. `theme_static` is always available.

The `author` tag library (`author_hcard_name`) **must** be explicitly loaded:

```html
{% load author %}
```

---

## Template Context: What's Available

Templates receive a mix of standard Django context plus site- and theme-specific data. Context varies by view; always guard optional fields.

### Standard Django context

Available on most views:

- `request` — the current request object
- `user` — the authenticated user, if any
- `messages` — Django messages framework

### Site configuration context

Provided by the `core.context_processors.site_configuration` context processor:

- `settings` — the `SiteConfiguration` object (see fields below)
- `menu_items` — queryset of `MenuItem` objects for the main menu, or `None`
- `footer_menu_items` — queryset of `MenuItem` objects for the footer menu, or `None`
- `feed_url` — absolute URL to the posts RSS feed, or `None`
- `home_feed_mode` — `"home"` or `"blog"` (from Site settings)
- `posts_index_url` — absolute URL to the posts listing (`/stream/` when the theme has it, the homepage when `home_feed_mode` is `"home"`, otherwise `/blog/`)
- `theme_pages` — URLs of the [pages your theme switches on](#pages-your-theme-switches-on), by name
- `live_commit` — the newest commit of a public project (`project`, `subject`, `url`, `authored_at`), or `None`
- `site_author_hcard` — the primary `HCard` object for the site author, or `None`
- `site_author_display_name` — resolved display name string for the site author
- `og_default_image` — absolute URL string for the default Open Graph image

### Theme context

Provided by the `core.context_processors.theme` context processor:

- `active_theme` — the active theme (`slug`, `label`, `metadata`, `static_prefix`)
- `theme.slug` — the theme slug
- `theme.label` — the human-friendly label
- `theme.metadata` — all of `theme.json`
- `theme.settings` — the default of each field in `theme.json`'s `settings.fields`
- `theme.static_prefix` — where the theme's static files are stored; use `{% theme_static %}` for URLs

### `SiteConfiguration` fields

The `settings` object in templates is the `SiteConfiguration` singleton. Fields available:

- `settings.title` — site name
- `settings.tagline` — site tagline
- `settings.home_page` — a `Page` object if a custom home page is set, or `None`
- `settings.favicon` — a `File` object if a favicon is configured, or `None`
- `settings.site_author` — the designated author user, or `None`
- `settings.comments_enabled` — boolean
- `settings.activity_units` — `"imperial"` or `"metric"`
- `settings.developer_tools_enabled` — boolean

### `MenuItem` fields

Each item in `menu_items` and `footer_menu_items`:

- `item.text` — link label
- `item.url` — link href
- `item.weight` — sort order (items are pre-sorted)

### Quick examples

```html
<title>{{ settings.title }}{% if settings.tagline %} — {{ settings.tagline }}{% endif %}</title>
```

```html
<link rel="alternate" type="application/rss+xml" href="{{ feed_url }}">
```

```html
{% if site_author_hcard %}
  <p>By {{ site_author_display_name }}</p>
{% endif %}
```

```html
<link rel="stylesheet" href="{% theme_static 'css/theme.css' %}">
```

```html
{% for item in menu_items %}
  <a href="{{ item.url }}">{{ item.text }}</a>
{% endfor %}
```

---

## Blog Post Templates: Context and Model Fields

The single post template lives at `blog/post.html` and receives the following context.

### Core post context

- `post` — the `Post` model instance (see fields below)
- `project` — the public project it is about, or `None`
- `project_write_ups`, `project_write_up_count` — up to 3 other articles about that project, and how many there are in all
- `previous_post`, `next_post` — the neighbours of the same kind, or `None`
- `release` — for a collected release: `tag`, `version`, `prerelease`, `url`. Otherwise `None`
- Standard context (site configuration, theme settings, etc.)

### `Post` fields and helpers

Core fields:

- `post.title`, `post.slug`, `post.content`
- `post.kind` — one of `article`, `note`, `photo`, `activity`, `like`, `repost`, `reply`, `event`, `rsvp`, `checkin`, `bookmark`, `release`, `digest`. End a switch on kind with an `{% else %}` that renders the title and body, so kinds added later still show
- `post.published_on` — datetime, or `None` if draft
- `post.deleted` — boolean
- `post.like_of`, `post.repost_of`, `post.in_reply_to`, `post.bookmark_of` — URLs for interaction posts (empty string if not applicable)
- `post.mf2` — microformats2 JSON payload dict (may be empty)

- `post.source` — where the post came from: `manual`, `strava`, `forgejo`, `github`, `mastodon`, or `bluesky`
- `post.source_url` — the original on that service (empty string for manual posts)

Relations and helpers:

- `post.public_project` — the project the post is about if that project is public, else `None`. Always use this one: `post.project` can be a private project, and a theme must never show it
- `post.author` — user; may be `None`
- `post.author.hcards` — prefetched; use for author display (access name via `{% author_hcard_name post.author %}`)
- `post.tags` — many-to-many; use `post.tags.all` in templates
- `post.attachments` — generic relation; use `post.attachments.all`
- `post.photo_attachments` — property: attachments filtered to `role="photo"`
- `post.gpx_attachment` — property: first attachment with `role="gpx"`, or `None`
- `post.html()` — markdown rendered to safe HTML (fenced code blocks supported). Headings get ids like `p12-getting-started`, where 12 is the post's id
- `post.toc` — list of the headings in `post.html()`, in order, for an "On this page" list. Each has `level` (1–6), `id`, and `title` (plain text); empty when there are none:
  `{% for entry in post.toc %}<a href="#{{ entry.id }}">{{ entry.title }}</a>{% endfor %}`
- `post.summary()` — plain-text excerpt, max ~500 chars
- `post.reading_minutes` — whole minutes, at least 1
- `post.photos` — list of its photos in order; prefer it in listings
- `post.via` — where a collected post came from (`source`, `label`, `url`), or `None` for one written here
- `post.is_published()` — boolean; `True` when `published_on` is set
- `post.get_absolute_url()` — URL to the post detail page

### Activity context

Set when `post.kind == "activity"`:

- `activity` — dict with keys:
  - `activity.name` — activity type string (e.g. `"Run"`, `"Ride"`)
  - `activity.track_url` — URL to GPX track or external activity link
- `activity_metrics` — the stored numbers of an imported activity as text in the site's units: `type`, `date`, `distance` (`"10.6 mi"`), `moving_time` (h:mm), `pace` (`"10:33/mi"`) and `elevation` (`"312 ft"`), each empty when unknown. `None` for an activity without any, such as one written by hand
- `activity_photos` — list of `Attachment` objects with `role="photo"`

`js/activity_map.js` draws `activity.track_url` in an `.activity-map` element and fills in `data-stat` elements with numbers worked out from the track. It uses the site's units if the map element says them, and kilometers otherwise: `<div class="activity-map" data-gpx-url="{{ activity.track_url }}" data-units="{{ settings.activity_units }}"></div>`.

### Checkin context

Set when `post.kind == "checkin"`:

- `checkin_photos` — list of `Attachment` objects with `role="photo"`
- `checkin_data` — dict from `post.mf2["checkin"]`, or `None`

### Event context

Set when `post.kind == "event"`:

- `event_data` — dict from `post.mf2["event"]`, or `None`

### RSVP context

Set when `post.kind == "rsvp"`:

- `rsvp_value` — string from `post.mf2["rsvp"]`, or `None`

### Interaction context

Set when `post.kind` is `like`, `repost`, `reply`, `bookmark`, or `rsvp`:

- `post.interaction` — dict dynamically attached to the post object:
  - `post.interaction.kind` — the post kind string
  - `post.interaction.label` — e.g. `"Liked"`, `"Reposted"`, `"Replying to"`, `"Bookmarked"`, `"RSVP to"`
  - `post.interaction.target_url` — the URL being interacted with
  - `post.interaction.target` — dict with `title`, `summary_text`, `summary_excerpt`, `summary_truncated` when the target was fetchable; `None` otherwise
  - `post.interaction.show_content` — bool; `False` when the post content is just the default auto-generated text (e.g. "Liked {url}") and should be hidden

### Webmention context

- `webmention_replies` — list of dicts, each with: `source`, `created_at`, `author_name`, `author_url`, `author_photo`, `excerpt`
- `webmention_likes` — list of `Webmention` model instances (accepted likes)
- `webmention_reposts` — list of `Webmention` model instances (accepted reposts)
- `webmention_total` — integer count of all webmentions
- `social_responses` — likes, reposts and replies from Mastodon and Bluesky, and `copies` of the post there; `{% include "blog/social_responses.html" %}` shows them
- `post_responses` — the same, with webmentions and comments included: `likes`, `reposts`, `replies` (each with its own `replies`), `reply_count`, `total`
- `webmention_target` — absolute URL of the post (for the webmention form action)
- `webmention_next` — relative URL of the post (for the webmention redirect)

### Comments context

- `approved_comments` — queryset of approved `Comment` objects, ordered by `created_at`
- `comment_form` — a `CommentForm` instance (only present when comments are enabled and configured)
- `comments_enabled` — boolean
- `comments_configured` — boolean; `True` when comments are enabled AND the required spam protection keys are set
- `turnstile_site_key` — Cloudflare Turnstile site key string (may be empty in development)
- `comments_debug` — boolean; `True` in DEBUG mode (Turnstile and Akismet checks are skipped)

`Comment` model fields (for `approved_comments`):

- `comment.author_name`, `comment.author_url`, `comment.author_email`
- `comment.content` — raw text
- `comment.excerpt` — truncated text excerpt
- `comment.created_at` — datetime

### IndieAuth context

- `indieauth_me` — the logged-in IndieAuth user's me URL from session, or `None`
- `indieauth_login_url` — URL to the IndieAuth login page, pre-configured to return to the current post

### Open Graph context

All OG values default gracefully in `base.html` via the `{% with %}` tag if not explicitly set:

- `og_title` — page title
- `og_description` — short description
- `og_image` — absolute image URL
- `og_image_alt` — image alt text
- `og_url` — canonical URL
- `og_type` — `"article"` for articles, releases, and digests, `"website"` for other post kinds

---

## Posts Listing Template: Context

The posts listing template lives at `blog/posts.html`.

- `posts` — Django `Page` object (paginator page) containing `Post` instances
- `post_kinds` — list of `(value, label)` tuples for the post kinds to offer as filters. Hidden kinds are left out, and so are `release` and `digest` until the site has one
- `selected_kinds` — list of currently filtered kind strings
- `selected_tags` — list of currently filtered tag strings
- `default_kinds` — list of kind strings active when no filter is applied (the kinds placed in the main feed in Site settings; `article`, `note`, `photo`, and `release` on a new site)
- `filter_query` — URL-encoded query string for pagination links
- `feed_filter_query` — URL-encoded query string for the RSS feed link. Without a query, the feed is the main feed kinds only; it accepts `kind`, `tag`, and `all=1` (every kind that isn't hidden), and always stops at 50 items
- `has_active_filters` — boolean; `True` when any filter is applied
- `has_activity` — boolean; `True` when any post in the current page is an activity post

**Dynamic per-post attributes in the listing:**

For posts in the listing queryset, the view dynamically attaches attributes directly to the post object:

- `post.activity` — set for activity posts (same dict as in single post view)
- `post.event_data` — set for event posts (from `post.mf2["event"]`)
- `post.checkin_data` — set for checkin posts (from `post.mf2["checkin"]`)
- `post.interaction` — set for like/reply/repost/bookmark posts (same dict as in single post view)

These are not model properties — they are attached at request time. Guard them in templates:

```html
{% if post.kind == 'activity' and post.activity %}
  <p>{{ post.activity.name }}</p>
{% endif %}
```

Pagination (standard Django paginator):

```html
{% if posts.has_previous %}
  <a href="?page={{ posts.previous_page_number }}">Newer</a>
{% endif %}
<span>Page {{ posts.number }} of {{ posts.paginator.num_pages }}</span>
{% if posts.has_next %}
  <a href="?page={{ posts.next_page_number }}">Older</a>
{% endif %}
```

---

## Index Template: Context

The home page template lives at `core/index.html`.

Always available:

- `recent_posts` — queryset of last 5 published articles
- `home_page` — a `Page` object if a custom home page is set in settings, or `None`
- `bench` — what is on the bench, or `None`. `bench.project` and `bench.snapshot` can each be `None`, so test both
- `project_cards`, `project_totals` — public projects and totals over all of them
- `release_radar`, `lately` — the latest releases, and the latest notes and photos
- `goals`, `on_foot`, `articles_this_year` — active goals, this month's activities, and a count

Each of these is looked up only when a template uses it. `get_theme_contract` (MCP) lists their fields.

When `home_feed_mode` is `"home"` (set in Site settings), the full posts listing context is also merged into the index context. This means all variables from the Posts Listing context above are available in `core/index.html` as well. Use this to build a single-page feed layout. When it is `"blog"`, those variables are missing, so list `recent_posts` instead.

---

## Page Templates: Context and Model Fields

The page template lives at `core/page.html` and receives:

- `page` — the `Page` model instance
- Standard context listed above (site configuration, theme settings, etc.)
- Open Graph context (`og_title`, `og_description`, `og_image`, `og_image_alt`, `og_url`, `og_type`)

### `Page` fields and helpers

- `page.title`, `page.slug`, `page.content`
- `page.published_on` — datetime
- `page.updated` — when it was last saved
- `page.is_gallery` — boolean; `True` when the page is designated as a photo gallery
- `page.author` — user; may be `None`
- `page.author.hcards` — prefetched; use for author display
- `page.attachments` — generic relation; use `page.attachments.all`
- `page.html()` — markdown rendered to safe HTML

---

## Pages Your Theme Switches On

These pages exist only while the active theme has a template for them. There is no built-in version: without the template, the address is a 404 (`/stream/` redirects to the posts listing instead).

| Template | Address | What changes |
| --- | --- | --- |
| `projects/index.html` | `/projects/` | `/page/projects/` redirects here |
| `projects/detail.html` | `/projects/<slug>/` | |
| `blog/stream.html` | `/stream/` | `/blog/` redirects here, and the homepage no longer gets the posts listing |
| `blog/archive.html` | `/writing/` | |
| `core/now.html` | `/now/` | `/page/now/` redirects here |
| `core/about.html` | `/about/` | `/page/about/` redirects here |

Link to them through `theme_pages`, which has only the ones that are on:

```html
{% if theme_pages.now %}<a href="{{ theme_pages.now }}">Now</a>{% endif %}
```

`page` is `None` on `/now/` and `/about/` until the site has a page with that slug. Private projects never reach a template, so an index can show `private_count` but nothing else about them. The variables of each page are in the theme contract (`get_theme_contract` in MCP, or `core/theme_contract.py`).

---

## Attachments and Assets

Both posts and pages use `Attachment` objects linked to `File` assets:

- `attachment.asset` — the `File` object
- `attachment.asset.file.url` — file URL
- `attachment.asset.alt_text` — alt text string
- `attachment.asset.caption` — caption string
- `attachment.asset.kind` — `"image"`, `"doc"`, or `"video"`
- `attachment.role` — theme-defined role like `"photo"`, `"hero"`, `"inline"`, `"gallery"`, `"gpx"`
- `attachment.sort_order` — integer; attachments are pre-sorted by this

---

## Author Data and IndieWeb Conventions

### Author h-cards

The `site_author_hcard` context variable is an `HCard` model instance. Notable fields:

- `site_author_hcard.name` — display name
- `site_author_hcard.note` — bio text (markdown)
- `site_author_hcard.note_html` — bio rendered to safe HTML (pre-rendered by the context processor)
- `site_author_hcard.photos` — related `HCardPhoto` objects
- `site_author_hcard.primary_photo` — the first `HCardPhoto`, or `None`
- `site_author_hcard.primary_photo_url` — URL string of the primary photo, or `""`
- `site_author_hcard.urls` — related `HCardUrl` objects
- `site_author_hcard.emails` — related `HCardEmail` objects

`HCardUrl` fields:

- `url.value` — raw URL or email string
- `url.href` — URL with `mailto:` prefix automatically applied for email kind
- `url.kind` — one of `"x"`, `"bsky"`, `"email"`, `"mastodon"`, `"github"`, `"instagram"`, `"other"`

Use the `author_hcard_name` template tag instead of accessing h-card name directly:

```html
{% load author %}

<p>By {% author_hcard_name post.author %}</p>
```

This ensures proper h-card resolution and graceful fallback to the site author.

### IndieWeb endpoints in `base.html`

Your `base.html` should include the IndieWeb endpoint links. These enable Micropub clients, IndieAuth, and Webmention:

```html
<link rel="indieauth-metadata" href="{% url 'indieauth-metadata' %}">
<link rel="authorization_endpoint" href="{% url 'indieauth-authorize' %}">
<link rel="token_endpoint" href="{% url 'indieauth-token' %}">
<link rel="micropub" href="{% url 'micropub-endpoint' %}">
<link rel="webmention" href="{% url 'webmention-endpoint' %}">
```

If you omit these, IndieAuth login, Micropub posting, and incoming Webmentions will not work.

---

## Templates: Structure and Expectations

Themes provide templates under `templates/`. The exact structure is flexible, but some conventions exist.

### `blog/post.html`: the post dispatcher

The system renders all post types through `blog/post.html`. The default pattern is to branch on `post.kind` and `{% include %}` per-kind partials:

```html
{% extends 'base.html' %}

{% block content %}
  {% if post.kind == 'note' %}
    {% include 'blog/note.html' %}
  {% elif post.kind == 'article' %}
    {% include 'blog/article.html' %}
  {# ... etc #}
  {% endif %}
{% endblock %}
```

You are not required to use this pattern, but it keeps templates readable.

### Error templates

Keep the error templates (`400.html`, `403.html`, `404.html`, `500.html`) simple. They normally get the usual context, but they are also what visitors see when the database is down, so don't rely on `settings`, `theme`, or `menu_items` without a fallback.

### Base template blocks

`base.html` should define at minimum:

- `{% block head %}` — for per-page `<head>` additions
- `{% block content %}` — for page body content

Additional blocks are up to you. The default theme also defines `{% block footer_extra %}`.

Example:

```html
{% extends "base.html" %}

{% block content %}
  <article>
    {{ page.html }}
  </article>
{% endblock %}
```

---

## Static Assets

Static assets live under `static/` inside your theme.

Use `theme_static` to reference them (it is auto-loaded — no `{% load %}` needed):

```html
<link rel="stylesheet" href="{% theme_static 'css/theme.css' %}">
<script src="{% theme_static 'js/theme.js' %}" defer></script>
```

Why this matters:

- It ensures the correct theme is used
- It avoids hard-coding paths
- It allows themes to be moved or renamed safely

---

## Progressive Enhancement

Themes should work well even when:

- JavaScript is unavailable
- Optional features are disabled
- Content is missing or incomplete

Aim for:

- Semantic HTML
- CSS-first layouts
- Enhancements layered on top, not required

---

## Common Mistakes to Avoid

- Using `settings.site_name` — the field is `settings.title`
- Relying on undocumented context variables
- Hard-coding static paths — always use `theme_static`
- Using themes to implement features
- Needing the full context in an error template

If you find yourself needing logic, stop and reconsider the design.

---

## Testing Your Theme

Before publishing, open the draft's preview link. It shows the whole site with the draft, and only to people who have the link. In the preview:

- Test missing content (no title, no author, no menu items)
- Test all post kinds: article, note, photo, activity, like, reply, repost, event, rsvp, checkin, bookmark, release, digest
- Test with comments enabled and disabled
- Test with no site author configured

A good theme fails quietly and predictably.

---

## Final Advice

A great theme:

- Looks good by default
- Is hard to break
- Makes few assumptions
- Respects user content

If you optimize for those goals, your theme will age well.
