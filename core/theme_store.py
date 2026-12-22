"""Create, change, publish and revert themes.

A theme has a published revision, a draft revision, or both. Revisions are
immutable: changing a draft makes a new one and drops the old one. No function
here takes effect partway: files are written first, under a prefix nothing
points at yet, and a short transaction then moves the pointer.

Changing a draft never affects the live site, even when the theme is the
active one. activate() does, and so do publish_draft() and revert() for the
active theme.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Collection, Mapping
from datetime import timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import theme_bundle as bundle
from . import theme_runtime as runtime
from . import theme_storage as storage
from .models import SiteConfiguration, Theme, ThemeRevision
from .theme_validation import ThemeValidationIssue
from .themes import DEFAULT_THEME_SLUG

logger = logging.getLogger(__name__)

MAX_SLUG_LENGTH = 64
NOTE_LENGTH = 500
# How often to redo a patch on top of someone else's change before giving up.
MAX_ATTEMPTS = 4
# An unreferenced revision this old isn't still being written.
ABANDONED_AFTER = timedelta(hours=1)
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Slugs from before this module may have capitals and underscores.
_LEGACY_SLUG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
# Imported themes must at least be able to render these.
_ESSENTIAL_TEMPLATES = {"templates/base.html", "templates/core/index.html"}


class ThemeStoreError(Exception):
    """Base class. The message is written for the person or client making the call."""


class ThemeInvalid(ThemeStoreError):
    """The theme would not be valid. ``issues`` lists every problem found."""

    def __init__(self, issues: list[ThemeValidationIssue]):
        self.issues = issues
        super().__init__(
            " ".join(f"{issue.message} {issue.hint}" if issue.hint else issue.message for issue in issues)
        )


class ThemeConflict(ThemeStoreError):
    """Someone else changed the theme, or the slug is taken. Read it again and retry."""


class ThemeNotFound(ThemeStoreError):
    """There is no such theme, revision, draft or file."""


class ThemeStorageError(ThemeStoreError):
    """Object storage failed. Nothing changed, and trying again later may work."""


# --- Public API ------------------------------------------------------------


def create_theme(slug: str, label: str, files: Mapping[str, bytes], *, note: str = "") -> Theme:
    """Create a theme with ``files`` as its draft. It isn't published.

    theme.json is written from the slug and label when ``files`` has none.
    """
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug) or len(slug) > MAX_SLUG_LENGTH:
        raise ThemeInvalid(
            [
                ThemeValidationIssue(
                    "invalid_slug",
                    "slug must be lowercase letters, numbers and single hyphens, "
                    f"{MAX_SLUG_LENGTH} characters or fewer.",
                    field="slug",
                )
            ]
        )
    if slug == DEFAULT_THEME_SLUG:
        raise ThemeConflict(f"{slug} is the built-in theme. Pick another slug.")
    if Theme.objects.installed().filter(slug=slug).exists():
        raise ThemeConflict(f"A theme named {slug} already exists.")
    files = dict(files)
    if bundle.META not in files:
        meta = {"slug": slug, "label": label, "version": "0.1.0"}
        files[bundle.META] = (json.dumps(meta, indent=2) + "\n").encode()
    issues = _change_issues(files)
    if issues:
        raise ThemeInvalid(issues)
    metadata, templates = _validate(slug, _manifest(files), files, {}, {})
    theme = _empty_theme(slug, label)
    revision = _write_revision(theme, _manifest(files), metadata, templates, note, files)
    _fill_empty_theme(theme, revision, publish=False)
    theme.refresh_from_db()
    return theme


def save_draft(
    theme: Theme,
    changes: Mapping[str, bytes],
    *,
    delete: Collection[str] = (),
    mode: str = "patch",
    note: str = "",
    expected_base: int | None = None,
) -> ThemeRevision:
    """Save ``changes`` to the theme's draft and return the new draft revision.

    ``patch`` applies them on top of the draft, or of the published revision
    when there is no draft. ``replace`` makes them the whole theme.

    Two patches at once both survive: the second is redone on top of the first.
    Pass ``expected_base`` (the id of the revision the changes were made from)
    to get ThemeConflict instead when that isn't the latest any more. A
    ``replace`` without it overwrites whatever is there.
    """
    if mode not in ("patch", "replace"):
        raise ValueError("mode must be 'patch' or 'replace'.")
    if mode == "replace" and delete:
        raise ValueError("delete only applies to mode='patch'.")
    changes = dict(changes)
    delete = set(delete)
    issues = _change_issues(changes)
    issues += [
        ThemeValidationIssue("changed_and_deleted", f"{path} is both changed and deleted.", field=path)
        for path in sorted(delete & set(changes))
    ]
    if issues:
        raise ThemeInvalid(issues)

    for _attempt in range(MAX_ATTEMPTS):
        theme = _reload(theme)
        base = theme.draft_revision or theme.published_revision
        base_id = base.pk if base else None
        if expected_base is not None and base_id != expected_base:
            raise _stale(expected_base, base_id)
        try:
            revision = _write_changes(theme, base, changes, delete, mode, note)
        except ThemeStorageError:
            # The base's files go away when another save replaces it.
            if _latest_id(theme) == base_id:
                raise
            continue
        with _discard_on_error(revision), transaction.atomic():
            locked = _lock(theme)
            latest = locked.draft_revision_id or locked.published_revision_id
            moved = latest != base_id
            if not moved or (mode == "replace" and expected_base is None):
                superseded = locked.draft_revision_id
                locked.draft_revision = revision
                locked.save(update_fields=["draft_revision", "updated_at"])
                if superseded:
                    transaction.on_commit(lambda: _discard(superseded))
                transaction.on_commit(lambda: _discard_abandoned(theme))
                return revision
        _discard(revision.pk)
        if expected_base is not None:
            raise _stale(expected_base, latest)
    raise ThemeConflict(f"{theme.slug} keeps changing. Read it again and retry.")


def publish_draft(theme: Theme, note: str = "", *, expected_draft: int | None = None) -> ThemeRevision:
    """Make the draft the published revision and return it.

    No file is copied and no URL changes. ``expected_draft`` is the id of the
    draft that was reviewed; if it isn't the current one, this raises
    ThemeConflict and publishes nothing.
    """
    theme = _reload(theme)
    draft = theme.draft_revision
    if draft is None:
        raise ThemeNotFound(f"{theme.slug} has no draft to publish.")
    if expected_draft is not None and draft.pk != expected_draft:
        raise _stale(expected_draft, draft.pk)
    # Checked again because the site's own templates and tags may have changed
    # since the draft was saved. Reading it also proves that storage has it.
    issues = bundle.template_issues(_templates(draft))
    if issues:
        raise ThemeInvalid(issues)
    with transaction.atomic():
        locked = _lock(theme)
        if locked.draft_revision_id != draft.pk:
            raise _stale(draft.pk, locked.draft_revision_id)
        _publish(locked, draft, note)
        locked.draft_revision = None
        locked.save(update_fields=["published_revision", "draft_revision", "label", "updated_at"])
    return draft


def active_slug() -> str:
    """The theme the site is set to use. Until it is published, the site shows the built-in one."""
    return SiteConfiguration.get_solo().active_theme or DEFAULT_THEME_SLUG


def activate(slug: str, *, expected_revision: int | None = None) -> None:
    """Make a theme the live one.

    Its published revision goes live and a draft stays a draft. A theme that
    was never published has its draft published first. ``expected_revision``
    is the id of the revision that was reviewed; ThemeConflict when another
    one would go live.
    """
    if slug == DEFAULT_THEME_SLUG:
        _set_active(slug)
        return
    theme = Theme.objects.installed().filter(slug=slug).first()
    if theme is None:
        raise ThemeNotFound(f"No theme named {slug}.")
    if theme.published_revision is None:
        revision = publish_draft(theme, expected_draft=expected_revision)
    else:
        revision = theme.published_revision
        if expected_revision is not None and revision.pk != expected_revision:
            raise _stale(expected_revision, revision.pk)
        _refuse_broken(revision)
    with transaction.atomic():
        locked = _lock(theme)
        if locked.published_revision_id != revision.pk:
            raise _stale(revision.pk, locked.published_revision_id)
        _set_active(slug)


def _set_active(slug: str) -> None:
    config = SiteConfiguration.get_solo()
    config.active_theme = slug
    config.save(update_fields=["active_theme"])


def discard_draft(theme: Theme) -> bool:
    """Drop the draft. Returns False when there was none.

    A theme that was never published is gone after this, and its slug is free.
    """
    with transaction.atomic():
        locked = _lock(theme)
        draft_id = locked.draft_revision_id
        if draft_id is None:
            return False
        locked.draft_revision = None
        locked.save(update_fields=["draft_revision", "updated_at"])
        transaction.on_commit(lambda: _discard(draft_id))
    return True


def revert(
    theme: Theme, number: int, note: str = "", *, expected_published: int | None = None
) -> ThemeRevision:
    """Publish the contents of published revision ``number`` again, as a new revision.

    The history only ever grows, so it shows what was live and when, and a
    revert can be reverted. The draft is left alone. ``expected_published`` is
    the id of the published revision that this is meant to replace.
    """
    theme = _reload(theme)
    if expected_published is not None and theme.published_revision_id != expected_published:
        raise _stale(expected_published, theme.published_revision_id)
    source = theme.revisions.filter(number=number).first()
    if source is None:
        raise ThemeNotFound(f"{theme.slug} has no published revision {number}.")
    if source.pk == theme.published_revision_id:
        raise ThemeConflict(f"Revision {number} of {theme.slug} is already the published one.")
    templates = _refuse_broken(source)
    note = note or f"Revert to revision {number}"
    revision = _write_revision(theme, source.files, source.metadata, templates, note, {}, source)
    with _discard_on_error(revision), transaction.atomic():
        locked = _lock(theme)
        if locked.published_revision_id != theme.published_revision_id:
            raise ThemeConflict(f"{theme.slug} was published while reverting. Check it and retry.")
        _publish(locked, revision)
        locked.save(update_fields=["published_revision", "label", "updated_at"])
    return revision


def read_file(revision: ThemeRevision, path: str) -> bytes:
    """Read one file of a revision."""
    return read_files(revision, [path])[path]


def read_files(revision: ThemeRevision, paths: Collection[str] | None = None) -> dict[str, bytes]:
    """Read some files of a revision, or all of them."""
    paths = list(revision.files if paths is None else paths)
    for path in paths:
        if path not in revision.files:
            raise ThemeNotFound(f"{path} isn't in this revision.")
    try:
        files = storage.read_files(storage.revision_prefix(revision.theme_id, revision.pk), paths)
    except Exception as exc:
        raise ThemeStorageError(f"{', '.join(paths[:3])} can't be read from storage: {exc}") from exc
    for path, content in files.items():
        if _sha256(content) != revision.files[path]["sha256"]:
            raise ThemeStorageError(f"{path} in storage doesn't match its checksum.")
    return files


def changed_files(before: ThemeRevision | None, after: ThemeRevision) -> dict[str, list[str]]:
    """Which files differ between two revisions."""
    old, new = before.files if before else {}, after.files
    return {
        "added": sorted(set(new) - set(old)),
        "changed": sorted(path for path in set(new) & set(old) if new[path]["sha256"] != old[path]["sha256"]),
        "deleted": sorted(set(old) - set(new)),
    }


def import_theme(slug: str, files: Mapping[str, bytes], *, note: str = "") -> tuple[Theme | None, list[str]]:
    """Publish a theme from before this store as revision 1. Returns (theme, warnings).

    The theme is None when the slug is already in use, which makes this safe to
    repeat and to run in two processes at once. Unsafe paths and oversized
    files raise ThemeInvalid; so does a theme whose layout or home page can't
    compile. Anything else that save_draft() would refuse is a warning.
    """
    if not _LEGACY_SLUG_RE.fullmatch(slug) or slug == DEFAULT_THEME_SLUG:
        raise ThemeInvalid([ThemeValidationIssue("invalid_slug", f"{slug!r} can't be imported.", field="slug")])
    if Theme.objects.installed().filter(slug=slug).exists():
        return None, []
    files = dict(files)
    manifest = _manifest(files)
    fatal = [issue for issue in map(bundle.path_issue, files) if issue]
    fatal += bundle.size_issues(_sizes(manifest))
    structure = bundle.structure_issues(files)
    fatal += [issue for issue in structure if issue.code in ("path_conflict", "missing_templates")]
    templates, not_text = bundle.decode_templates(files)
    fatal += not_text
    if fatal:
        raise ThemeInvalid(fatal)

    warnings = [issue for issue in structure if issue not in fatal]
    warnings += [issue for issue in map(bundle.suffix_issue, files) if issue]
    metadata = {}
    if bundle.META in files:
        metadata, issues = bundle.parse_metadata(files[bundle.META])
        warnings += issues
    if metadata:
        warnings += bundle.metadata_issues(metadata, slug)
    warnings += bundle.library_issues(templates)
    broken = bundle.compile_issues(templates)
    if any(issue.field in _ESSENTIAL_TEMPLATES and issue.code != "missing_template" for issue in broken):
        raise ThemeInvalid(broken)
    warnings += broken

    theme = _empty_theme(slug, slug.replace("-", " ").title())
    revision = _write_revision(theme, manifest, metadata, templates, note, files)
    try:
        _fill_empty_theme(theme, revision, publish=True)
    except ThemeConflict:
        return None, []
    theme.refresh_from_db()
    return theme, [issue.message for issue in warnings]


# --- Validation ------------------------------------------------------------


def _change_issues(changes: Mapping[str, bytes]) -> list[ThemeValidationIssue]:
    issues = []
    for path, content in changes.items():
        issue = bundle.path_issue(path) or bundle.suffix_issue(path)
        if issue:
            issues.append(issue)
        elif not isinstance(content, bytes):
            raise TypeError(f"{path} must be bytes.")
    return issues


def _validate(slug, manifest, changes, base_templates, base_metadata) -> tuple[dict, dict[str, str]]:
    """Check the merged theme. Returns its metadata and template sources."""
    issues = bundle.structure_issues(manifest) + bundle.size_issues(_sizes(manifest))
    if issues:  # don't parse or compile something oversized
        raise ThemeInvalid(issues)
    metadata = base_metadata
    if bundle.META in changes:
        metadata, issues = bundle.parse_metadata(changes[bundle.META])
    elif not metadata:
        issues = [ThemeValidationIssue("invalid_meta", "theme.json isn't valid. Replace it.", field=bundle.META)]
    if metadata:
        issues += bundle.metadata_issues(metadata, slug)
    changed, not_text = bundle.decode_templates(changes)
    issues += not_text
    templates = {path: source for path, source in base_templates.items() if path in manifest} | changed
    issues += bundle.template_issues(templates)
    if issues:
        raise ThemeInvalid(issues)
    return metadata, templates


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _manifest(files: Mapping[str, bytes]) -> dict[str, dict]:
    return {
        path: {
            "sha256": _sha256(content),
            "size": len(content),
            "content_type": storage.content_type(path),
        }
        for path, content in sorted(files.items())
    }


def _sizes(manifest: Mapping[str, dict]) -> dict[str, int]:
    return {path: entry["size"] for path, entry in manifest.items()}


# --- Writing revisions -----------------------------------------------------


def _write_changes(theme, base, changes, delete, mode, note) -> ThemeRevision:
    if mode == "replace" or base is None:
        base, base_files, base_templates, base_metadata = None, {}, {}, {}
    else:
        base_files, base_templates, base_metadata = base.files, _templates(base), base.metadata
    missing = sorted(delete - set(base_files))
    if missing:
        raise ThemeNotFound(f"{', '.join(missing)} isn't in {theme.slug}, so it can't be deleted.")
    kept = {path: entry for path, entry in base_files.items() if path not in delete}
    manifest = dict(sorted((kept | _manifest(changes)).items()))
    metadata, templates = _validate(theme.slug, manifest, changes, base_templates, base_metadata)
    return _write_revision(theme, manifest, metadata, templates, note, changes, base)


def _write_revision(theme, manifest, metadata, templates, note, files, source=None) -> ThemeRevision:
    """Store a revision that nothing points at yet: ``files``, and the rest copied from ``source``."""
    revision = ThemeRevision.objects.create(
        theme=theme, files=manifest, metadata=metadata, note=note[:NOTE_LENGTH]
    )
    prefix = storage.revision_prefix(theme.pk, revision.pk)
    try:
        storage.write_files(prefix, files)
        copies = [path for path in manifest if path not in files]
        if copies:
            storage.copy_files(storage.revision_prefix(theme.pk, source.pk), prefix, copies)
    except Exception as exc:
        _discard(revision.pk)
        raise ThemeStorageError(f"The theme's files couldn't be stored, so nothing changed: {exc}") from exc
    runtime.remember_templates(revision, templates)
    return revision


def _publish(locked: Theme, revision: ThemeRevision, note: str = "") -> None:
    """Number a revision and point the locked theme at it. The caller saves the theme."""
    highest = locked.revisions.aggregate(highest=Max("number"))["highest"] or 0
    revision.number = highest + 1
    revision.published_at = timezone.now()
    revision.note = (note or revision.note)[:NOTE_LENGTH]
    revision.save(update_fields=["number", "published_at", "note"])
    locked.published_revision = revision
    label = revision.metadata.get("label") or revision.metadata.get("name")
    if label:
        locked.label = str(label)[:255]


def _empty_theme(slug: str, label: str) -> Theme:
    """The theme's row. One left empty by a failed create is used again."""
    return Theme.objects.get_or_create(slug=slug, defaults={"label": label[:255]})[0]


def _fill_empty_theme(theme: Theme, revision: ThemeRevision, *, publish: bool) -> None:
    with _discard_on_error(revision), transaction.atomic():
        locked = _lock(theme)
        if locked.published_revision_id or locked.draft_revision_id:
            raise ThemeConflict(f"A theme named {theme.slug} already exists.")
        if publish:
            _publish(locked, revision)
        else:
            locked.draft_revision = revision
            locked.label = theme.label
        locked.save()


def _refuse_broken(revision: ThemeRevision) -> Mapping[str, str]:
    """Check a revision that was live once, and return its templates.

    Only for what would break every page using it: a missing include may be in
    a template that is never reached.
    """
    templates = _templates(revision)
    issues = [issue for issue in bundle.template_issues(templates) if issue.code != "missing_template"]
    if issues:
        raise ThemeInvalid(issues)
    return templates


def _templates(revision: ThemeRevision) -> Mapping[str, str]:
    try:
        return runtime.load_revision(revision).templates
    except runtime.ThemeUnavailable as exc:
        raise ThemeStorageError(str(exc)) from exc


# --- Pointers and locks ----------------------------------------------------


def _reload(theme: Theme) -> Theme:
    found = (
        Theme.objects.select_related("draft_revision__theme", "published_revision__theme")
        .filter(pk=theme.pk)
        .first()
    )
    if found is None:
        raise ThemeNotFound(f"{theme.slug} no longer exists.")
    return found


def _lock(theme: Theme) -> Theme:
    locked = Theme.objects.select_for_update().filter(pk=theme.pk).first()
    if locked is None:
        raise ThemeNotFound(f"{theme.slug} no longer exists.")
    return locked


def _latest_id(theme: Theme) -> int | None:
    current = _reload(theme)
    return current.draft_revision_id or current.published_revision_id


def _stale(expected: int, latest: int | None) -> ThemeConflict:
    return ThemeConflict(
        f"The theme changed since revision id {expected}; the latest is {latest}. Read it again and retry."
    )


# --- Cleaning up -----------------------------------------------------------


class _discard_on_error:
    """Drop a new revision when the pointer couldn't be moved to it."""

    def __init__(self, revision: ThemeRevision):
        self.revision_id = revision.pk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None:
            _discard(self.revision_id)


def _unused():
    """Revisions that were never published and aren't a draft."""
    return ThemeRevision.objects.filter(number=None, published_for=None, draft_for=None)


def _discard(revision_id: int) -> None:
    """Delete an unused revision's files, then its row. Never raises.

    The row goes last, so files that couldn't be deleted are still on record
    and _discard_abandoned() tries again.
    """
    try:
        revision = _unused().filter(pk=revision_id).first()
        if revision is None:
            return
        runtime.forget_templates(revision.pk)
        storage.delete_files(storage.revision_prefix(revision.theme_id, revision.pk), revision.files)
        with transaction.atomic():
            _unused().filter(pk=revision_id).delete()
    except Exception:
        logger.warning("Couldn't clean up theme revision %s; it will be retried.", revision_id, exc_info=True)


def _discard_abandoned(theme: Theme) -> None:
    """Clean up what interrupted writes and failed deletes left behind."""
    cutoff = timezone.now() - ABANDONED_AFTER
    abandoned = _unused().filter(theme_id=theme.pk, created_at__lt=cutoff)
    for revision_id in list(abandoned.values_list("pk", flat=True)[:20]):
        _discard(revision_id)
