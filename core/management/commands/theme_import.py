"""Copy themes from before core.theme_store into it. Runs at every startup.

Reads the old copies (object storage under THEME_STORAGE_PREFIX, or THEMES_ROOT
on disk) and never changes them: a rollback still needs them.

Settings used to be saved per theme in SiteConfiguration.theme_settings. They
are now constants in theme.json, so an imported theme gets its saved values
written there as the defaults.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

from django.conf import settings
from django.core.files.storage import Storage, default_storage
from django.core.management.base import BaseCommand

from core.models import SiteConfiguration, Theme, ThemeInstall
from core.theme_bundle import MAX_FILE_BYTES, MAX_FILES, META
from core.theme_store import ThemeStoreError, import_theme
from core.themes import DEFAULT_THEME_SLUG

logger = logging.getLogger(__name__)
FOLDERS = ("templates", "static")


class Command(BaseCommand):
    help = "Import themes installed before themes had revisions. Safe to repeat."

    def handle(self, *args, **options):
        # Startup must go on whatever happens here: the site then uses the
        # built-in theme, and the next startup tries again.
        try:
            config = SiteConfiguration.get_solo()
            active = config.active_theme
            saved = config.theme_settings if isinstance(config.theme_settings, dict) else {}
            wanted = {*ThemeInstall.objects.values_list("slug", flat=True), active}
            wanted -= {"", DEFAULT_THEME_SLUG}
            wanted -= set(Theme.objects.installed().values_list("slug", flat=True))
        except Exception:
            logger.exception("Couldn't look for themes to import.")
            self.stderr.write("Couldn't look for themes to import.")
            return
        if saved.get(DEFAULT_THEME_SLUG):
            self.stdout.write(
                f"Saved settings for the built-in theme {DEFAULT_THEME_SLUG} no longer apply: it is read-only. "
                "To use them, create a theme from a copy of it and edit theme.json."
            )
        for slug in sorted(wanted, key=lambda slug: (slug != active, slug)):
            self._import(slug, saved.get(slug), is_active=slug == active)

    def _import(self, slug: str, saved, *, is_active: bool) -> None:
        try:
            files, skipped = read_legacy_theme(slug)
            if META in files:
                files[META] = bake_settings(files[META], saved)
            theme, warnings = import_theme(slug, files, note="Imported from the previous theme storage")
        except Exception as exc:
            if is_active:
                message = (
                    f"THE ACTIVE THEME {slug!r} WAS NOT IMPORTED, so the site is using the built-in theme: {exc}"
                )
                logger.critical(message, exc_info=not isinstance(exc, ThemeStoreError))
            else:
                message = f"Theme {slug!r} was not imported: {exc}"
                logger.error(message, exc_info=not isinstance(exc, ThemeStoreError))
            self.stderr.write(message)
            return
        if theme is None:
            self.stdout.write(f"Theme {slug} was already imported.")
            return
        for warning in [*skipped, *warnings]:
            logger.warning("Theme %s: %s", slug, warning)
            self.stdout.write(f"  {slug}: {warning}")
        self.stdout.write(f"Imported theme {slug} as revision 1 ({len(files)} files).")


def bake_settings(theme_json: bytes, saved) -> bytes:
    """theme.json with the site's saved values as the defaults.

    As when settings were editable, a value is used as it was saved, and one
    for a field the theme doesn't declare is ignored.
    """
    try:
        metadata = json.loads(theme_json)
        fields = metadata["settings"]["fields"].items()
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return theme_json  # it has no settings, or the import will report it
    names = [
        name for name, definition in fields if isinstance(definition, dict) and name in saved
    ] if isinstance(saved, dict) else []
    if not names:
        return theme_json
    for name in names:
        metadata["settings"]["fields"][name]["default"] = saved[name]
    return (json.dumps(metadata, indent=2, ensure_ascii=False) + "\n").encode()


def read_legacy_theme(slug: str) -> tuple[dict[str, bytes], list[str]]:
    """The files a theme uses, and a message for each one left out.

    Any other read error propagates: a partial copy must not be published.
    """
    if Path(slug).name != slug:
        raise ValueError(f"{slug!r} is not a theme directory name.")
    files, skipped = _read_storage(slug)
    if not files:
        files, skipped = _read_disk(slug)
    if not files:
        raise FileNotFoundError(f"no files for {slug} in storage or on disk")
    return files, skipped


def get_theme_storage() -> Storage:
    """Where the old copies are, which isn't the ``themes`` storage of revisions."""
    return default_storage


def _iter_storage_files(storage: Storage, prefix: str) -> Iterator[str]:
    """Yield all file keys (recursively) under the given prefix."""
    dirs, files = storage.listdir(prefix)
    for filename in files:
        yield f"{prefix.rstrip('/')}/{filename}".lstrip("/")
    for directory in dirs:
        next_prefix = f"{prefix.rstrip('/')}/{directory}".rstrip("/") + "/"
        yield from _iter_storage_files(storage, next_prefix)


def _is_missing_storage_key_error(exc: Exception) -> bool:
    """
    Return True when an exception from storage represents a missing key/prefix.
    Handles S3 ClientError NoSuchKey responses which don't raise FileNotFoundError.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code == "NoSuchKey":
            return True
    return "NoSuchKey" in str(exc)


def _read_storage(slug: str) -> tuple[dict[str, bytes], list[str]]:
    storage = get_theme_storage()
    prefix = f"{settings.THEME_STORAGE_PREFIX.rstrip('/')}/{slug}/"
    try:
        folders, names = storage.listdir(prefix)
    except Exception as exc:
        if isinstance(exc, FileNotFoundError) or _is_missing_storage_key_error(exc):
            return {}, []
        raise
    keys = [prefix + META] if META in names else []
    for folder in FOLDERS:
        if folder in folders:
            keys.extend(_iter_storage_files(storage, f"{prefix}{folder}/"))
    return _collect((key.removeprefix(prefix), lambda key=key: storage.open(key, "rb")) for key in keys)


def _read_disk(slug: str) -> tuple[dict[str, bytes], list[str]]:
    root = Path(settings.THEMES_ROOT) / slug
    paths = [root / META]
    for folder in FOLDERS:
        paths.extend(sorted((root / folder).rglob("*")))
    return _collect(
        (path.relative_to(root).as_posix(), lambda path=path: path.open("rb"))
        for path in paths
        if path.is_file() and path.resolve().is_relative_to(root.resolve())
    )


def _collect(entries) -> tuple[dict[str, bytes], list[str]]:
    files, skipped = {}, []
    for relative, open_file in entries:
        if any(part.startswith(".") and part != ".." for part in relative.split("/")):
            skipped.append(f"left out hidden file {relative}")
            continue
        if len(files) >= MAX_FILES:
            raise ValueError(f"it has more than {MAX_FILES} files")
        with open_file() as handle:
            # One byte over the limit is enough for the store to refuse it.
            files[relative] = handle.read(MAX_FILE_BYTES + 1)
    return files, skipped
