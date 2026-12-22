"""Which theme renders the current request, and its templates.

The active theme is worked out once per request, with one small query, and kept
in a request-scoped object that the middleware starts and ends. Outside a
request (Celery, commands, MCP tools) nothing is kept, so every call is fresh.

A stored theme is used only when every one of its templates can be read. If
storage is down and they aren't cached, the whole request uses the built-in
theme: templates, settings, widget areas and static URLs together.
"""
from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousOperation
from django.templatetags.static import static

from . import theme_storage
from .theme_bundle import META, TEMPLATES, is_template, path_issue
from .themes import DEFAULT_THEME_SLUG

logger = logging.getLogger(__name__)

# Revisions kept in each process: the live one, the one before it, and previews.
MAX_LOADED = 4
CACHE_SECONDS = 30 * 24 * 60 * 60
# After a failed read, use the built-in theme for this long before trying
# again, so that an outage doesn't make every request wait for a timeout.
RETRY_SECONDS = 30


class ThemeUnavailable(Exception):
    """A revision's templates can't be read from the cache or from storage."""


@dataclass(frozen=True, eq=False)
class RenderTheme:
    """A theme as templates see it (``active_theme``) and as the loaders use it."""

    slug: str
    label: str
    metadata: dict
    static_prefix: str
    template_prefix: str
    # Identifies the exact templates. Compiled templates are cached under it.
    key: str
    # Template sources by path, or None for the built-in theme, which is on disk.
    templates: Mapping[str, str] | None = field(default=None, repr=False)
    static_files: frozenset[str] = field(default=frozenset(), repr=False)
    # The constants that theme.json's settings.fields give as defaults.
    settings: dict = field(default_factory=dict, repr=False)
    widget_areas: list = field(default_factory=list, repr=False)

    @property
    def author(self):
        return self.metadata.get("author")

    @property
    def version(self):
        return self.metadata.get("version")

    @property
    def description(self):
        return self.metadata.get("description")

    @property
    def is_builtin(self) -> bool:
        return self.templates is None

    def has_template(self, name: str) -> bool:
        """Whether the theme itself has this template. The built-in theme is
        what other themes fall back to, so it never counts as having one."""
        return not self.is_builtin and f"{TEMPLATES}{name}" in self.templates

    def static_url(self, path: str) -> str:
        """The URL of a static file. A file that doesn't exist gets a URL that 404s."""
        path = path.lstrip("/").removeprefix(self.static_prefix)
        if self.is_builtin:
            return static(posixpath.join(self.static_prefix, path))
        if path not in self.static_files and ".." in path.split("/"):
            path = ""
        try:
            return theme_storage.url(self.static_prefix + path)
        except (SuspiciousOperation, ValueError):
            return theme_storage.url(self.static_prefix)


@dataclass
class _RequestState:
    theme: RenderTheme | None = None


_request: ContextVar[_RequestState | None] = ContextVar("theme_request", default=None)
_loaded: OrderedDict[tuple, RenderTheme] = OrderedDict()
_retry_at: dict[tuple, float] = {}
_state_lock = threading.Lock()
_load_lock = threading.Lock()


# --- Request scope ---------------------------------------------------------


def begin_request(preview: RenderTheme | None = None) -> None:
    _request.set(_RequestState(theme=preview))


def end_request() -> None:
    # Not ContextVar.reset(): under ASGI the start and end of a request run in
    # different contexts, and reset() refuses a token from another context.
    _request.set(None)


def get_active_theme() -> RenderTheme:
    """The theme to render with: a preview, the live theme, or the built-in one."""
    state = _request.get()
    if state is None:
        return _resolve_live()
    if state.theme is None:
        state.theme = _resolve_live()
    return state.theme


# --- Resolving -------------------------------------------------------------


def default_settings(metadata: dict) -> dict:
    """What templates see as ``theme.settings``: each field's default in theme.json."""
    schema = metadata.get("settings")
    fields = schema.get("fields") if isinstance(schema, dict) else None
    if not isinstance(fields, dict):
        return {}
    return {
        name: definition["default"]
        for name, definition in fields.items()
        if isinstance(definition, dict) and "default" in definition
    }


def builtin_theme() -> RenderTheme:
    root = f"themes/{DEFAULT_THEME_SLUG}/"
    metadata = json.loads((builtin_root() / DEFAULT_THEME_SLUG / META).read_text())
    return RenderTheme(
        slug=DEFAULT_THEME_SLUG,
        label=_label(DEFAULT_THEME_SLUG, metadata),
        metadata=metadata,
        static_prefix=f"{root}static/",
        template_prefix=f"{root}{TEMPLATES}",
        key="builtin",
        settings=default_settings(metadata),
        widget_areas=_widget_areas(metadata),
    )


def _label(slug: str, metadata: dict) -> str:
    return str(metadata.get("label") or metadata.get("name") or slug.replace("-", " ").title())


def _widget_areas(metadata: dict) -> list[dict]:
    areas = metadata.get("widget_areas")
    return [
        area
        for area in (areas if isinstance(areas, list) else [])
        if isinstance(area, dict) and area.get("slug") and area.get("label")
    ]


def builtin_root() -> Path:
    # Not THEMES_ROOT, which can point at a directory without the built-in theme.
    return Path(settings.BASE_DIR) / "themes"


def builtin_files() -> dict[str, bytes]:
    """The files of the built-in theme that belong in a theme, so not its README."""
    root = builtin_root() / DEFAULT_THEME_SLUG
    paths = {path.relative_to(root).as_posix(): path for path in sorted(root.rglob("*")) if path.is_file()}
    return {name: path.read_bytes() for name, path in paths.items() if path_issue(name) is None}


def _live_revision() -> tuple | None:
    """(id, created_at) of the active theme's published revision, in one query."""
    from .models import SiteConfiguration, Theme

    active = SiteConfiguration.objects.filter(pk=SiteConfiguration.singleton_instance_id)
    return (
        Theme.objects.filter(slug__in=active.values("active_theme"), published_revision__isnull=False)
        .values_list("published_revision_id", "published_revision__created_at")
        .first()
    )


def _resolve_live() -> RenderTheme:
    try:
        identity = _live_revision()
        if identity is not None:
            return _load(identity)
    except ThemeUnavailable:
        pass  # logged where it failed
    except Exception:
        # The database may be down or not migrated yet.
        logger.warning("Couldn't resolve the active theme; using the built-in one.", exc_info=True)
    return builtin_theme()


def load_revision(revision) -> RenderTheme:
    """A specific revision, live or not. Raises ThemeUnavailable."""
    return _load((revision.pk, revision.created_at), revision)


def configured_theme() -> RenderTheme:
    """The active theme's metadata, read from the database only.

    Admin screens use this rather than get_active_theme(), so that a storage
    outage doesn't make them show the built-in theme's widget areas.
    ``templates`` is empty here; this isn't for rendering.
    """
    from .models import SiteConfiguration, Theme

    slug = SiteConfiguration.get_solo().active_theme
    theme = (
        Theme.objects.select_related("published_revision")
        .filter(slug=slug, published_revision__isnull=False)
        .first()
    )
    return revision_theme(theme.slug, theme.published_revision) if theme else builtin_theme()


def revision_theme(slug: str, revision) -> RenderTheme:
    """A revision's metadata, read from the database only. Not for rendering."""
    return _render_theme(slug, revision, {})


# --- Loading a revision ----------------------------------------------------


def _load(identity: tuple, revision=None) -> RenderTheme:
    """Load a revision, from this process, then the cache, then storage.

    The identity includes created_at because a restored database can hand out
    the same id again.
    """
    theme = _remembered(identity)
    if theme is not None:
        return theme
    with _load_lock:  # one thread reads; the others wait for its result
        theme = _remembered(identity)
        if theme is not None:
            return theme
        if _retry_at.get(identity, 0) > time.monotonic():
            raise ThemeUnavailable(f"Theme revision {identity[0]} couldn't be read a moment ago.")
        if revision is None:
            from .models import ThemeRevision

            revision = ThemeRevision.objects.select_related("theme").get(pk=identity[0])
        try:
            templates = _read_templates(revision)
        except Exception as exc:
            with _state_lock:
                if len(_retry_at) >= 64:
                    _retry_at.clear()
                _retry_at[identity] = time.monotonic() + RETRY_SECONDS
            logger.error(
                "Theme %s revision %s can't be read; not using it for %s seconds.",
                revision.theme.slug,
                revision.pk,
                RETRY_SECONDS,
                exc_info=True,
            )
            raise ThemeUnavailable(f"Theme revision {revision.pk} can't be read: {exc}") from exc
        theme = _render_theme(revision.theme.slug, revision, templates)
        with _state_lock:
            _retry_at.pop(identity, None)
            _loaded[identity] = theme
            while len(_loaded) > MAX_LOADED:
                _loaded.popitem(last=False)
        return theme


def _remembered(identity: tuple) -> RenderTheme | None:
    with _state_lock:
        theme = _loaded.get(identity)
        if theme is not None:
            _loaded.move_to_end(identity)
        return theme


def forget_loaded() -> None:
    """Drop what this process remembers, as a restart would."""
    with _state_lock:
        _loaded.clear()
        _retry_at.clear()


def _cache_key(revision_id: int) -> str:
    return f"theme-revision-templates:{revision_id}"


def _matches(revision, sources: Mapping[str, bytes]) -> bool:
    expected = {path: entry["sha256"] for path, entry in revision.files.items() if is_template(path)}
    return expected == {path: hashlib.sha256(body).hexdigest() for path, body in sources.items()}


def _read_templates(revision) -> dict[str, str]:
    """All template sources, checked against the manifest.

    They are cached as one value, so a cached theme is always complete.
    """
    try:
        cached = json.loads(cache.get(_cache_key(revision.pk)) or "null")
        if isinstance(cached, dict) and _matches(
            revision, {path: source.encode() for path, source in cached.items()}
        ):
            return cached
    except Exception:
        logger.warning("Couldn't read theme templates from the cache.", exc_info=True)

    paths = [path for path in revision.files if is_template(path)]
    prefix = theme_storage.revision_prefix(revision.theme_id, revision.pk)
    sources = theme_storage.read_files(prefix, paths)
    if not _matches(revision, sources):
        raise ValueError("a stored template doesn't match its checksum")
    templates = {path: source.decode() for path, source in sources.items()}
    remember_templates(revision, templates)
    return templates


def remember_templates(revision, templates: Mapping[str, str]) -> None:
    """Put a revision's templates in the shared cache, for every process to use."""
    try:
        cache.set(_cache_key(revision.pk), json.dumps(templates), CACHE_SECONDS)
    except Exception:
        logger.warning("Couldn't cache theme templates.", exc_info=True)


def forget_templates(revision_id: int) -> None:
    try:
        cache.delete(_cache_key(revision_id))
    except Exception:
        logger.warning("Couldn't remove theme templates from the cache.", exc_info=True)


def _render_theme(slug: str, revision, templates: Mapping[str, str]) -> RenderTheme:
    metadata = revision.metadata
    prefix = theme_storage.revision_prefix(revision.theme_id, revision.pk)
    return RenderTheme(
        slug=slug,
        label=_label(slug, metadata),
        metadata=metadata,
        static_prefix=f"{prefix}static/",
        template_prefix=f"{prefix}{TEMPLATES}",
        key=f"{revision.pk}@{revision.created_at.timestamp()}",
        templates=templates,
        static_files=frozenset(
            path.removeprefix("static/") for path in revision.files if path.startswith("static/")
        ),
        settings=default_settings(metadata),
        widget_areas=_widget_areas(metadata),
    )
