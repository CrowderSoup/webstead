"""The themes page: what is live, what is waiting, and the way back.

Editing happens over MCP or by uploading a zip, and always ends up in a draft.
"""
import io
import json
import zipfile
import zlib

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from core import theme_bundle as bundle
from core import theme_store
from core.models import Theme, ThemeRevision
from core.theme_preview import preview_path
from core.theme_runtime import builtin_files, builtin_theme
from core.themes import DEFAULT_THEME_SLUG

from .forms import ThemeUploadForm
from .views import _staff_guard

SHOWN_REVISIONS = 10


@require_http_methods(["GET", "POST"])
def theme_settings(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    form = ThemeUploadForm()
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "upload":
            form = ThemeUploadForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    messages.success(request, _upload(form.cleaned_data["archive"]))
                    return redirect("site_admin:theme_settings")
                except theme_store.ThemeStoreError as exc:
                    form.add_error("archive", str(exc))
        else:
            try:
                messages.success(request, _change(action, request.POST))
            except theme_store.ThemeStoreError as exc:
                messages.error(request, f"Nothing changed. {exc}")
            return redirect("site_admin:theme_settings")

    active = theme_store.active_slug()
    themes = [_row(theme, active) for theme in Theme.objects.installed().order_by("label", "slug")]
    builtin = builtin_theme()
    shown = {DEFAULT_THEME_SLUG, *(row["theme"].slug for row in themes if row["published"])}
    return render(
        request,
        "site_admin/site/themes.html",
        {
            "themes": sorted(themes, key=lambda row: not row["active"]),
            "builtin": builtin,
            "builtin_active": active == builtin.slug,
            "builtin_preview": preview_path(),
            "active_slug": active,
            "missing_theme": active if active not in shown else "",
            "upload_form": form,
        },
    )


@require_GET
def theme_download(request, slug, revision_id=None):
    """A zip of one revision, or of the built-in theme."""
    guard = _staff_guard(request)
    if guard:
        return guard

    if slug == DEFAULT_THEME_SLUG and revision_id is None:
        files, name = builtin_files(), slug
    else:
        revision = get_object_or_404(ThemeRevision, pk=revision_id, theme__slug=slug)
        name = f"{slug}-{revision.number or 'draft'}"
        try:
            files = theme_store.read_files(revision)
        except theme_store.ThemeStoreError as exc:
            messages.error(request, str(exc))
            return redirect("site_admin:theme_settings")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        for path, content in files.items():
            zipped.writestr(f"{slug}/{path}", content)
    response = HttpResponse(archive.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{name}.zip"'
    return response


def _row(theme: Theme, active: str) -> dict:
    draft, published = theme.draft_revision, theme.published_revision
    changes = theme_store.changed_files(published, draft) if draft else {}
    return {
        "theme": theme,
        "active": theme.slug == active,
        "published": published,
        "published_preview": preview_path(published) if published else "",
        "draft": draft,
        "draft_preview": preview_path(draft) if draft else "",
        "changes": [(verb, paths) for verb, paths in changes.items() if paths],
        "revisions": [
            {"revision": revision, "preview": preview_path(revision)}
            for revision in theme.revisions.exclude(number=None).order_by("-number")[:SHOWN_REVISIONS]
        ],
    }


def live_theme():
    """The theme on the site, or None for the built-in one."""
    active = theme_store.active_slug()
    theme = Theme.objects.installed().filter(slug=active).first()
    return _row(theme, active) if theme else None


def _expected(data, name: str) -> int:
    """The id the page showed, so that a button does what its label said or nothing."""
    try:
        return int(data.get(name, ""))
    except ValueError:
        raise theme_store.ThemeConflict("The form is incomplete. Reload the page and try again.") from None


def _change(action: str, data) -> str:
    slug = data.get("slug", "")
    active = theme_store.active_slug()
    if action != "discard" and data.get("active") != active:
        # The confirmation said whether the live site would change.
        raise theme_store.ThemeConflict("The active theme changed in the meantime. Check the page and try again.")
    if action == "activate":
        expected = None if slug == DEFAULT_THEME_SLUG else _expected(data, "revision")
        theme_store.activate(slug, expected_revision=expected)
        return f"{slug} is live now."

    theme = Theme.objects.installed().filter(slug=slug).first()
    if theme is None:
        raise theme_store.ThemeNotFound(f"There is no theme named {slug}.")
    live = " It is live now." if slug == active else ""
    if action == "publish":
        revision = theme_store.publish_draft(theme, expected_draft=_expected(data, "revision"))
        return f"Published {slug} as revision {revision.number}.{live}"
    if action == "revert":
        revision = theme_store.revert(
            theme, _expected(data, "number"), expected_published=_expected(data, "published")
        )
        return f"{slug} is back to revision {data['number']}, published as revision {revision.number}.{live}"
    if action == "discard":
        if theme.draft_revision_id != _expected(data, "revision"):
            raise theme_store.ThemeConflict("The draft changed in the meantime. Check the page and try again.")
        theme_store.discard_draft(theme)
        return f"Discarded the draft of {slug}."
    raise theme_store.ThemeConflict("Unknown action.")


def _upload(archive) -> str:
    files = _unzip(archive)
    try:
        slug = json.loads(files[bundle.META])["slug"]
    except (KeyError, TypeError, ValueError):
        raise _refused('The zip needs a theme.json that has a "slug", which says which theme it is.') from None
    theme = Theme.objects.installed().filter(slug=slug).first() if isinstance(slug, str) else None
    note = "Uploaded as a zip"
    if theme:
        theme_store.save_draft(theme, files, mode="replace", note=note)
    else:
        theme_store.create_theme(slug, slug, files, note=note)
    return f"Uploaded {slug} as a draft. Preview it, then publish or activate it."


def _refused(message: str) -> theme_store.ThemeStoreError:
    return theme_store.ThemeStoreError(message)


def _unzip(archive) -> dict[str, bytes]:
    """Read a theme out of a zip, in memory and within a theme's limits.

    Nothing is extracted to disk, sizes are counted as the data is unpacked
    rather than taken from the zip, and the store checks every path. Files
    outside theme.json, templates/ and static/ are skipped.
    """
    files, total = {}, 0
    try:
        with zipfile.ZipFile(archive) as zipped:
            names = [info.filename for info in zipped.infolist()]
            # A zip often has everything in one folder.
            folders = {name.removesuffix(bundle.META) for name in names if name.count("/") == 1 and name.endswith("/" + bundle.META)}
            root = "" if bundle.META in names or len(folders) != 1 else folders.pop()
            for info in zipped.infolist():
                path = info.filename.removeprefix(root)
                wanted = path == bundle.META or path.startswith((bundle.TEMPLATES, bundle.STATIC))
                hidden = path.rsplit("/", 1)[-1].startswith(".")
                if info.is_dir() or hidden or not wanted or not info.filename.startswith(root):
                    continue
                if len(files) >= bundle.MAX_FILES:
                    raise _refused(f"A theme can have at most {bundle.MAX_FILES} files.")
                with zipped.open(info) as member:
                    content = member.read(bundle.MAX_FILE_BYTES + 1)
                total += len(content)
                if len(content) > bundle.MAX_FILE_BYTES or total > bundle.MAX_TOTAL_BYTES:
                    raise _refused(f"{path} is too large, or makes the theme too large.")
                files[path] = content
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError) as exc:
        raise _refused(f"The zip can't be read: {exc}") from exc
    return files
