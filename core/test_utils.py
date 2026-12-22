import json
from pathlib import Path
from typing import Optional, Sequence, Tuple, Union

from core import theme_store
from core.models import SiteConfiguration, Theme
from core.theme_pages import TEMPLATES


def theme_files(
    slug: str,
    *,
    extra_files: Optional[Sequence[Tuple[str, str]]] = None,
    metadata: Optional[dict] = None,
) -> dict[str, bytes]:
    """The files of a minimal valid theme."""
    payload = {"label": "Test Theme", "slug": slug, "version": "1.0", **(metadata or {})}
    files = {
        "theme.json": json.dumps(payload),
        "templates/base.html": "<!doctype html>",
        "static/style.css": "body{}",
        **dict(extra_files or []),
    }
    return {path: content.encode() for path, content in files.items()}


def install_test_theme(slug: str, *, activate: bool = False, **kwargs) -> Theme:
    """Create and publish a theme in the store. Takes the arguments of theme_files()."""
    theme = theme_store.create_theme(slug, "Test Theme", theme_files(slug, **kwargs))
    theme_store.publish_draft(theme)
    theme.refresh_from_db()
    if activate:
        config = SiteConfiguration.get_solo()
        config.active_theme = slug
        config.save()
    return theme


def build_test_theme(
    slug: str,
    base_dir: Union[str, Path],
    *,
    extra_files: Optional[Sequence[Tuple[str, str]]] = None,
    metadata: Optional[dict] = None,
) -> Path:
    """Create a minimal valid theme directory for tests."""
    theme_dir = Path(base_dir) / slug
    for relative_path, content in theme_files(slug, extra_files=extra_files, metadata=metadata).items():
        target = theme_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return theme_dir


def install_pages_theme(slug: str = "pages", *, without: Sequence[str] = (), templates: Optional[dict] = None) -> Theme:
    """Activate a theme with every page of core.theme_pages. ``templates`` replaces or adds sources."""
    sources = {name: f"<html><body>{name}</body></html>" for name in TEMPLATES.values() if name not in without}
    sources.update(templates or {})
    files = [(f"templates/{name}", source) for name, source in sources.items()]
    return install_test_theme(slug, activate=True, extra_files=files)
