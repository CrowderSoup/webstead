# Webstead

![Webstead badge](static/logo_hero.png)

Webstead is your digital homestead, a Django-powered blogging platform with themes, Micropub, and Webmention support.

## Alpha software warning

This project is in a very early alpha state. Expect breaking changes, data loss risks, and incomplete features. Use at your own risk.

## Deployment

For Docker + GHCR deployment instructions (including automatic DB wait, bucket bootstrap, collectstatic, and reverse proxy/TLS examples), see `docs/DeploymentGuide.md`.

## Themes

A theme is a bundle of files: a `theme.json` metadata file plus `templates/` and `static/` folders:

```
theme.json
templates/
  core/index.html
  blog/post.html
static/
  css/theme.css
```

`theme.json` can include `label`, `author`, `version`, and any extra metadata you want to surface. Example:

```json
{
  "label": "Cool Theme",
  "author": "ACME",
  "version": "1.0.0",
  "description": "Blue gradients and serif type."
}
```

How it works:

- Themes live in object storage as immutable revisions, under `theme-revisions/<theme id>/<revision id>/`. Publishing a revision takes effect on the next request in every process, with no cache clearing or `collectstatic`.
- Templates resolve from the active theme first (using the same relative paths as the default templates) then from the site's plain templates, then from the built-in theme.
- Reference static assets with `{% theme_static 'css/theme.css' %}`. Files under `static/` are public; templates and `theme.json` are private.
- The built-in theme, `themes/webstead-default-2026`, stays on disk and is read-only. The site uses it when no theme is active, or when the active theme can't be read from storage.
- The `theme` context processor exposes:
  - `theme.slug` / `theme.label`
  - `theme.metadata` for everything in `theme.json`
  - `theme.settings` for the defaults in `theme.json`'s `settings.fields`. They are constants: to change one, edit the theme

### Workbench

`examples/themes/workbench/` is the theme of crowdersoup.com. It is an ordinary bundle that is not part of the app or its image. To install it, zip it and upload the zip under **Site → Theme** in the admin:

```bash
(cd examples/themes/workbench && zip -r /tmp/workbench.zip .)
```

### Changing a theme

Every change goes to a draft. Visitors see nothing until the draft is published, so it is safe to edit the active theme.

With Claude ([connect it](docs/ConnectClaude.md) with the `themes` scope), describe the change. The tools are:

| Tool | What it does |
| --- | --- |
| `list_themes`, `get_theme`, `read_theme_file` | Look at themes, their files, and their revisions |
| `get_theme_contract` | What a theme may contain, and what each page gives its template |
| `create_theme` | Start a theme, empty or as a copy of another one |
| `create_theme_upload` | Get a signed URL to send one file to, such as an image |
| `save_theme_draft` | Write, edit, or delete files in the draft |
| `publish_theme`, `activate_theme`, `revert_theme` | Change what is live. Each shows a plan first |
| `discard_theme_draft` | Drop the draft |

Without Claude, go to **Site → Theme** in the admin: download a theme as a zip, change it, and upload it again. The upload becomes the draft. The same page has previews, Publish, Activate, Discard, and the list of revisions to go back to.

A theme is checked before it is saved, including that every template compiles. See the [Theme Author Guide](docs/ThemeAuthorGuide.md) and the [Theme Spec](docs/ThemeSpec.md).

To move a theme that you keep in git to the site, zip the folder that has `theme.json` in it and upload that.

### Themes from before revisions

`manage.py theme_import` runs at startup and imports the active theme, and every theme with an install record, from the old locations: `themes/<slug>/` in the bucket, or `themes/<slug>/` on disk. It never changes the old copies and skips themes it has already imported. Set `THEME_IMPORT=false` to skip it. `THEMES_ROOT` and `THEME_STORAGE_PREFIX` say where the old copies are.

Theme settings that were saved in the admin become the defaults in the imported `theme.json`, so the site looks the same. Values saved for the built-in theme are not carried over, because it is read-only. The import prints a message if there are any.

## Micropub and Webmention

This project ships with a simple Micropub server and Webmention endpoint so that you can publish posts from compatible IndieWeb clients and accept mentions from other sites.

- **Micropub endpoint:** `/micropub`
- **Media endpoint:** `/micropub/media`
- **Webmention endpoint:** `/webmention`

Micropub requests must include a bearer token. Tokens are validated against the IndieAuth token endpoint at `https://tokens.indieauth.com/token`, so clients should request their own tokens and send them via the `Authorization: Bearer ...` header (or `access_token` parameter). Requests without a valid token receive `401` responses.

The Micropub endpoint supports creating the following post types based on the Micropub vocabulary:

- Articles (`name` provided)
- Notes (no `name`)
- Photo posts (`photo` uploads or URLs)
- Likes (`like-of`)
- Reposts (`repost-of`)
- Replies (`in-reply-to`)

Webmentions are stored with their source and target URLs, along with an optional `wm-property` to mark likes, reposts, and replies. When you publish a post, outgoing Webmentions are automatically discovered and sent to any linked URLs (including `like-of`, `repost-of`, and `in-reply-to` targets).

## Collectors

Collectors copy activity from other services onto the site. All of them are optional and off until their environment variables are set (see `sample.env`). **Connections** in the admin shows what is on and how the last runs went.

### Commits and releases

`POST /collect/forge` takes webhooks from GitHub (`GITHUB_WEBHOOK_SECRET`) and Forgejo (`FORGEJO_WEBHOOK_SECRET`). In the repo's or organization's webhook settings, use content type `application/json` and the same secret, and send pushes and releases. On GitHub also send "Repositories" events, so that a repo turning private is noticed at once.

- Only public projects that name the repo collect anything. Events for other repos, and private ones, are dropped.
- Commits on the default branch are stored. A published release becomes a post; a version tag without a release is only remembered.
- Every morning at 7:00 in the site's `TIME_ZONE`, last week's commits are written up in one digest per project family.
- If you change a collected post's title, text or project, later changes from the source are ignored. A post you delete doesn't come back.
- Forgejo leaves commits out of larger pushes. Set `FORGEJO_URL` so they can be looked up. `GITHUB_TOKEN` and `FORGEJO_TOKEN` are optional for public repos.

`manage.py backfill_forge` collects history: `--dry-run` counts first, `--project` and `--since` narrow it, and `--digests` also writes past digests. If a rate limit stops it, run the same command again to continue.

### Mastodon and Bluesky

Connect Mastodon under **Connections** in the admin, and set `BLUESKY_HANDLE` (a handle or DID; no login is needed). Every ten minutes, your new posts become notes or photos here, and likes, reposts and replies show up under the matching post. Nothing is ever posted to either network.

- Only your public and unlisted posts are collected. Boosts and replies to others are not. A thread you write within a day becomes one post.
- The same post on both networks becomes one post here. A copy of a post written on this site isn't imported, only linked to it for its reactions.
- A post you delete there within two weeks is deleted here too; older ones stay. Posts edited or deleted here are left alone, as with commits and releases.
- Replies are checked by Akismet. Without `AKISMET_API_KEY`, or when in doubt, they wait in the inbox. To make every reply wait, turn off **Site → Comments → Show replies from Mastodon and Bluesky**. What you remove doesn't come back.
- Undone likes and deleted replies disappear within ten minutes on a post among your latest 40 to 50, and otherwise within six hours to 30 days, depending on the post's age.
- A Mastodon connection made before this existed may not be allowed to read notifications. **Connections** says so; reconnecting fixes it.

Only posts made after you connect are collected. `manage.py backfill_social --dry-run` counts what older posts would become, and without `--dry-run` it imports them with their reactions. `--network`, `--since` and `--limit` narrow it. It can be run again at any time and continues where it stopped.

Themes can include `blog/social_responses.html`, or use `post_responses` (webmentions, comments and these together) in their own markup; see `blog/responses.py`.

## The admin

The admin is at `/admin/`. It opens on **Today**, which shows what came in and what needs you. The other places are Inbox, Content, Projects, Goals, Numbers, Connections and Site. Press Ctrl K (or ⌘ K) to find or do anything, and C to write.

Projects and Goals show once they are used. To turn them on by hand, choose **Add a section** in the menu.

If you work on it:

- `site_admin/navigation.py` lists every place and screen. The sidebar, the phone tab bar, the back links and the command palette all read it, and a test opens each one.
- Styles are in `site_admin/static/site_admin/css/workbench.css`. There is no build step. Every class starts with `wb-`; look for one that does the job before adding another.
- Shared behaviour is in `site_admin/static/site_admin/js/admin.js` and is switched on with `data-` attributes. A form with `data-quick` is sent in the background, and `site_admin/responses.py` answers it, with an Undo where there is one. Without scripts the same form is an ordinary post, so every action keeps working.
- Try changes on a phone-sized screen and in dark mode too.

## License

MIT. See `LICENSE`.
