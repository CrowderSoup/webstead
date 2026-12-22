"""Copy themes from before core.theme_store into it. Runs at every startup.

Reads the old copies (object storage under THEME_STORAGE_PREFIX, or THEMES_ROOT
on disk) and never changes them: a rollback still needs them.
"""
from __future__ import annotations

import logging
from pathlib import Path

from django.core.management.base import BaseCommand

from core.models import SiteConfiguration, Theme, ThemeInstall
from core.theme_bundle import MAX_FILE_BYTES, MAX_FILES, META
from core.theme_store import ThemeStoreError, import_theme
from core.themes import (
    DEFAULT_THEME_SLUG,
    _is_missing_storage_key_error,
    _iter_storage_files,
    get_theme_storage,
    get_theme_storage_prefix,
    get_themes_root,
)

logger = logging.getLogger(__name__)
FOLDERS = ("templates", "static")


class Command(BaseCommand):
    help = "Import themes installed before themes had revisions. Safe to repeat."

    def handle(self, *args, **options):
        # Startup must go on whatever happens here: the site then uses the
        # built-in theme, and the next startup tries again.
        try:
            active = SiteConfiguration.get_solo().active_theme
            wanted = {*ThemeInstall.objects.values_list("slug", flat=True), active}
            wanted -= {"", DEFAULT_THEME_SLUG}
            wanted -= set(Theme.objects.installed().values_list("slug", flat=True))
        except Exception:
            logger.exception("Couldn't look for themes to import.")
            self.stderr.write("Couldn't look for themes to import.")
            return
        for slug in sorted(wanted, key=lambda slug: (slug != active, slug)):
            self._import(slug, is_active=slug == active)

    def _import(self, slug: str, *, is_active: bool) -> None:
        try:
            files, skipped = read_legacy_theme(slug)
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


def _read_storage(slug: str) -> tuple[dict[str, bytes], list[str]]:
    storage = get_theme_storage()
    prefix = f"{get_theme_storage_prefix().rstrip('/')}/{slug}/"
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
    root = get_themes_root() / slug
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
