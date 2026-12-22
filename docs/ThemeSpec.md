# Theme Spec

## Files and directory structure

This is the directory structure and base set of files for a theme:

```
<slug>/
  ├── theme.json
  ├── static/
  └── templates/
      ├── base.html
      ├── 400.html
      ├── 403.html
      ├── 404.html
      ├── 500.html
      ├── blog/
      │   ├── post.html
      │   ├── posts.html
      │   ├── stream.html        (optional, switches on /stream/)
      │   ├── archive.html       (optional, switches on /writing/)
      │   ├── article.html       (optional per-kind template)
      │   ├── note.html          (optional per-kind template)
      │   ├── photo.html         (optional per-kind template)
      │   ├── activity.html      (optional per-kind template)
      │   ├── like.html          (optional per-kind template)
      │   ├── reply.html         (optional per-kind template)
      │   ├── repost.html        (optional per-kind template)
      │   ├── event.html         (optional per-kind template)
      │   ├── rsvp.html          (optional per-kind template)
      │   ├── checkin.html       (optional per-kind template)
      │   └── bookmark.html      (optional per-kind template)
      ├── core/
      │   ├── index.html
      │   ├── page.html
      │   ├── now.html           (optional, switches on /now/)
      │   └── about.html         (optional, switches on /about/)
      ├── projects/
      │   ├── index.html         (optional, switches on /projects/)
      │   └── detail.html        (optional, switches on /projects/<slug>/)
      ├── indieauth/
      │   ├── authorize.html
      │   └── error.html
      └── micropub/
          └── indieauth_login.html
```

No single template is required: a page that a theme leaves out comes from the site's plain templates, then from the built-in theme. The templates that switch a page on are the exception: without one, its address is a 404, or for `/stream/` a redirect to the posts listing. `static/` and `templates/` must each have at least one file, and nothing else may sit next to them except `theme.json`. Subdirectories are optional but recommended based on the features the theme supports.

Per-kind post templates (`article.html`, `note.html`, etc.) are optional. The dispatcher in `blog/post.html` typically uses `{% include %}` to compose them; themes are free to structure this however they like.

Keep the error templates (`400.html`, `403.html`, `404.html`, `500.html`) simple. They must still render when something else is broken.

## Checks

A theme is checked as a whole before it is saved, and nothing is saved when a check fails:

- Every template must compile. A template named by a plain string in `{% extends %}` or `{% include %}` must exist, in the theme, in the site's own templates, or in the built-in theme.
- `{% load %}` may only name `static`, `i18n`, `l10n`, `tz`, `cache`, `author`, `widgets`, or `theme`.
- Files under `templates/` must be UTF-8 text ending in `.html`, `.htm`, `.txt`, `.xml`, `.md`, `.css`, `.js`, `.json`, or `.svg`, and at most 256 KB each.
- Files under `static/` may also be `.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.woff2`, or `.ico`, and at most 5 MB each.
- A theme has at most 300 files and 25 MB.

Files under `static/` are public and cached for a year. Every revision has its own URLs, so a change is never hidden by a cache. Refer to other static files with relative URLs in CSS. Templates and `theme.json` are not public.

## `theme.json` (Theme Metadata)

`theme.json` lives at the root of the theme and must be a valid JSON object. It names the theme and holds the constants its templates use.

### Required fields

- `label` (string) or `name` (string): Human-friendly theme name used in the admin and templates. If both are present, `label` is preferred.

### Optional fields

- `slug` (string): If provided, it must slugify to a URL-safe lowercase value and must match the theme's slug.
- `version` (string): Theme version for display. The site numbers revisions itself.
- `author` (string): Theme author for display.
- `description` (string): Short description for display.
- `widget_areas` (array of `{slug, label}`): Where widgets can go. Render one with `{% load widgets %}{% render_widget_area "footer" %}`.
- `settings` (object): Constants for templates (see below).
- Any extra keys. Templates can read all of `theme.json` as `theme.metadata`.

### Constants (`settings`)

`settings.fields` names values that templates can use, so that a color or a width is written down once. Each field has:

- `default`: The value. Any JSON value.
- `type`: One of `string`, `text`, `boolean`, `number`, `color`, `color_alpha`, `select`. Defaults to `string`. It documents the value and doesn't change it.
- `choices` (array), `label`, `help`: Optional notes for whoever edits the theme.

`{{ theme.settings.accent }}` is the `default` of the field `accent`. A field without a `default` is missing from `theme.settings`.

There is no form for these. To change one, change its `default` in `theme.json` and publish. Older versions saved values in the admin. `theme_import` writes those into the imported theme's defaults.

### Validation notes

- `theme.json` must exist and be valid JSON.
- If `slug` is provided, it must match the theme's slug.
- `version` must be a string if present.
- If `settings` is present, it must be an object.
- If `settings` is present, `settings.fields` must be an object.

### Example

```json
{
  "label": "Cool Theme",
  "slug": "cool-theme",
  "author": "ACME",
  "version": "1.0.0",
  "description": "Blue gradients and serif type.",
  "settings": {
    "fields": {
      "accent": { "type": "color", "default": "#111111" },
      "shadow": { "type": "color_alpha", "default": "rgba(0, 0, 0, 0.08)" },
      "layout": {
        "type": "select",
        "choices": ["wide", "narrow"],
        "default": "wide"
      }
    }
  }
}
```

In a template:

```html
<style>
  :root {
    --accent: {{ theme.settings.accent }};
    --shadow: {{ theme.settings.shadow }};
  }
</style>
```

## Template Tags

### `theme` library (auto-loaded)

The `theme` template tag library is registered as a Django template builtin. You do **not** need `{% load theme %}` in your templates.

#### `theme_static`

##### What it does

Returns the URL of a file in the active theme's `static/` folder. A file that doesn't exist gets a URL that returns 404, not an error.

##### Usage

```html
<link rel="stylesheet" href="{% theme_static 'css/theme.css' %}" />
<img src="{% theme_static 'images/logo.svg' %}" alt="Logo" />
```

##### Notes

- Accepts paths with or without a leading slash.
- If the theme prefix is already included in the path, it will not be double-prepended.

---

### `author` library (must be loaded explicitly)

#### Purpose

Expose author h-card data in templates with sensible fallbacks.

#### Tag(s)

##### `author_hcard_name`

###### What it does

Returns a display name for an author, in this order:

1. the first named h-card associated with the passed-in user
2. `site_author_hcard` from context (if present)
3. `settings.site_author` h-card (if configured)
4. empty string

###### Usage

```html
{% load author %}

<p>By {% author_hcard_name user %}</p>
```

If you omit the user argument, only the context and settings fallbacks are used:

```html
{% load author %}

<p>By {% author_hcard_name %}</p>
```
