from __future__ import annotations

import threading
from collections import OrderedDict

from django.template import Origin
from django.template.loaders.cached import Loader as CachedLoader
from django.template.loaders.filesystem import Loader as FileSystemLoader

from core.theme_bundle import TEMPLATES
from core.theme_runtime import builtin_root, get_active_theme


class ThemeTemplateLoader(FileSystemLoader):
    """
    Look for template overrides in the active theme before falling back
    to the default loaders.

    A stored theme's templates are already in memory (core.theme_runtime). The
    built-in theme's are read from disk.
    """

    def get_dirs(self):
        theme = get_active_theme()
        return [builtin_root() / theme.slug / "templates"] if theme.is_builtin else []

    def get_template_sources(self, template_name):
        theme = get_active_theme()
        if theme.is_builtin:
            yield from super().get_template_sources(template_name)
            return
        source = theme.templates.get(f"{TEMPLATES}{template_name}")
        if source is not None:
            origin = Origin(f"{theme.template_prefix}{template_name}", template_name, self)
            origin.theme_source = source
            yield origin

    def get_contents(self, origin):
        source = getattr(origin, "theme_source", None)
        return super().get_contents(origin) if source is None else source


class ThemeAwareCachedLoader(CachedLoader):
    """Cache compiled templates per theme revision, for the last few revisions.

    A publish changes the revision, and so the key: nothing needs clearing.
    """

    max_themes = 4

    def __init__(self, engine, loaders):
        super().__init__(engine, loaders)
        self._themes: OrderedDict[str, None] = OrderedDict()
        self._themes_lock = threading.Lock()

    def get_template(self, template_name, skip=None):
        self._keep(get_active_theme().key)
        return super().get_template(template_name, skip)

    def cache_key(self, template_name, skip=None):
        return f"{get_active_theme().key}:{super().cache_key(template_name, skip)}"

    def _keep(self, theme_key: str) -> None:
        with self._themes_lock:
            known = theme_key in self._themes
            self._themes[theme_key] = None
            self._themes.move_to_end(theme_key)
            if known:
                return
            while len(self._themes) > self.max_themes:
                self._themes.popitem(last=False)
            for key in list(self.get_template_cache):
                if key.split(":", 1)[0] not in self._themes:
                    self.get_template_cache.pop(key, None)
