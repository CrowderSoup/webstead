"""Checks for a theme as a set of files, before any of it is stored.

A bundle is ``{path: bytes}`` plus the files that are already stored, which are
known only by their size. Every problem is reported at once, with the file and
line where there is one, so that a client can fix them in one pass.
"""
from __future__ import annotations

import json
import posixpath
from collections.abc import Iterable, Mapping

from django.conf import settings
from django.template import Origin, TemplateDoesNotExist, TemplateSyntaxError, engines
from django.template.base import Lexer, Template, TokenType
from django.template.engine import Engine
from django.template.loader_tags import ExtendsNode, IncludeNode
from django.utils.text import slugify

from .theme_validation import ThemeValidationIssue, parse_theme_metadata, theme_metadata_issues

META = "theme.json"
TEMPLATES = "templates/"
STATIC = "static/"

TEXT_SUFFIXES = (".html", ".htm", ".txt", ".xml", ".md", ".css", ".js", ".json", ".svg")
ALLOWED_SUFFIXES = (*TEXT_SUFFIXES, ".png", ".jpg", ".jpeg", ".webp", ".gif", ".woff2", ".ico")
ALLOWED_TEMPLATE_LIBRARIES = frozenset({"static", "i18n", "l10n", "tz", "cache", "author", "theme"})
# Accepted so that older themes can still be saved, but not offered to authors.
# See core/templatetags/widgets.py.
RETIRED_TEMPLATE_LIBRARIES = frozenset({"widgets"})

MAX_FILES = 300
MAX_PATH_LENGTH = 200
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TEMPLATE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 25 * 1024 * 1024

Issue = ThemeValidationIssue


def is_template(path: str) -> bool:
    return path.startswith(TEMPLATES)


def path_issue(path) -> Issue | None:
    """Check that a path is safe and in a place themes may use."""
    if (
        not isinstance(path, str)
        or not path
        or "\\" in path
        or not path.isprintable()
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        return Issue("unsafe_path", f"Unsafe theme path: {path!r}.", field=str(path))
    if len(path) > MAX_PATH_LENGTH:
        return Issue("path_too_long", f"{path} is longer than {MAX_PATH_LENGTH} characters.", field=path)
    if any(part.startswith(".") for part in path.split("/")):
        return Issue("hidden_path", f"{path} has a name starting with a dot.", field=path)
    if path != META and not path.startswith((TEMPLATES, STATIC)):
        return Issue(
            "path_location", f"{path} must be theme.json or be under templates/ or static/.", field=path
        )
    return None


def suffix_issue(path: str) -> Issue | None:
    allowed = TEXT_SUFFIXES if is_template(path) else ALLOWED_SUFFIXES
    if posixpath.splitext(path)[1].lower() in allowed:
        return None
    return Issue("suffix", f"{path} must end in one of: {', '.join(allowed)}.", field=path)


def size_issues(sizes: Mapping[str, int]) -> list[Issue]:
    issues = []
    if len(sizes) > MAX_FILES:
        issues.append(Issue("too_many_files", f"The theme has {len(sizes)} files. The limit is {MAX_FILES}."))
    for path, size in sizes.items():
        limit = MAX_TEMPLATE_BYTES if is_template(path) or path == META else MAX_FILE_BYTES
        if size > limit:
            issues.append(
                Issue("file_too_large", f"{path} is {size} bytes. The limit is {limit}.", field=path)
            )
    total = sum(sizes.values())
    if total > MAX_TOTAL_BYTES:
        issues.append(
            Issue("theme_too_large", f"The theme is {total} bytes. The limit is {MAX_TOTAL_BYTES}.")
        )
    return issues


def structure_issues(paths: Iterable[str]) -> list[Issue]:
    paths = set(paths)
    issues = []
    for path in sorted(paths):
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent in paths:
                issues.append(
                    Issue("path_conflict", f"{path} can't exist because {parent} is a file.", field=path)
                )
    if META not in paths:
        issues.append(
            Issue(
                "missing_meta",
                "theme.json is missing.",
                hint="Include theme.json at the root of the theme.",
                field=META,
            )
        )
    for folder, code in ((TEMPLATES, "missing_templates"), (STATIC, "missing_static")):
        if not any(path.startswith(folder) for path in paths):
            issues.append(Issue(code, f"Theme must include at least one file in {folder}."))
    return issues


def parse_metadata(content: bytes) -> tuple[dict, list[Issue]]:
    """Parse theme.json. The metadata is {} when there are issues."""
    try:
        text = content.decode()
        metadata, issues = parse_theme_metadata(text)
        # PostgreSQL can store neither of these in a JSON column.
        json.dumps(metadata, allow_nan=False)
        if "\\u0000" in json.dumps(metadata):
            raise ValueError("NUL characters aren't allowed")
    except (ValueError, RecursionError) as exc:
        return {}, [Issue("invalid_meta", f"theme.json can't be used: {exc}", field=META)]
    return metadata, issues


def metadata_issues(metadata: dict, slug: str) -> list[Issue]:
    issues = theme_metadata_issues(metadata)
    declared = metadata.get("slug")
    if declared is not None and slugify(declared) != slugify(slug):
        issues.append(
            Issue(
                "slug_mismatch_expected",
                f"theme.json has slug {declared!r}, but this theme is {slug!r}.",
                field="slug",
            )
        )
    return issues


def decode_templates(files: Mapping[str, bytes]) -> tuple[dict[str, str], list[Issue]]:
    """Decode the template files in ``files``; other files are ignored."""
    templates, issues = {}, []
    for path, content in files.items():
        if not is_template(path):
            continue
        try:
            templates[path] = content.decode()
        except UnicodeDecodeError as exc:
            issues.append(Issue("not_text", f"{path} is not UTF-8 text: {exc}.", field=path))
    return templates, issues


def library_issues(templates: Mapping[str, str]) -> list[Issue]:
    """Refuse {% load %} of anything outside the allowlist, reading tags the way Django does."""
    issues = []
    for path, source in templates.items():
        for token in Lexer(source).tokenize():
            if token.token_type != TokenType.BLOCK:
                continue
            bits = token.contents.split()
            if not bits or bits[0] != "load":
                continue
            # {% load a b from library %} loads one library; otherwise each word is one.
            names = [bits[-1]] if len(bits) >= 4 and bits[-2] == "from" else bits[1:]
            blocked = sorted(set(names) - ALLOWED_TEMPLATE_LIBRARIES - RETIRED_TEMPLATE_LIBRARIES)
            if blocked:
                allowed = ", ".join(sorted(ALLOWED_TEMPLATE_LIBRARIES))
                issues.append(
                    Issue(
                        "blocked_library",
                        f"{path} line {token.lineno} loads {', '.join(blocked)}, which isn't allowed. "
                        f"Use only: {allowed}.",
                        field=path,
                        line=token.lineno,
                    )
                )
    return issues


def _syntax_issue(path: str, exc: Exception) -> Issue:
    debug = getattr(exc, "template_debug", None)
    if not debug:
        return Issue("template_syntax", f"{path} doesn't compile: {exc}", field=path)
    return Issue(
        "template_syntax",
        f"{path} line {debug['line']} doesn't compile: {exc} (near {debug['during']!r})",
        field=path,
        line=debug["line"],
    )


def _constant(expression) -> str | None:
    """The template name in {% include "x" %}, or None when it depends on the context."""
    if expression is None or expression.filters or not isinstance(expression.var, str):
        return None
    return str(expression.var)


class _AppTemplates:
    """Which templates exist outside the theme."""

    def __init__(self, engine: Engine):
        self.loaders = engine.template_loaders
        self.known: dict[str, bool] = {}

    def __contains__(self, name: str) -> bool:
        if name not in self.known:
            self.known[name] = self._find(name)
        return self.known[name]

    def _find(self, name: str) -> bool:
        for loader in self.loaders:
            for origin in loader.get_template_sources(name):
                try:
                    loader.get_contents(origin)
                    return True
                except TemplateDoesNotExist:
                    continue
        return False


def _checking_engine() -> Engine:
    """The site's engine in debug mode (for line numbers), without the active theme."""
    site = engines["django"].engine
    return Engine(
        debug=True,
        libraries=site.libraries,
        builtins=site.builtins,
        loaders=settings.FALLBACK_TEMPLATE_LOADERS,
    )


def compile_issues(templates: Mapping[str, str]) -> list[Issue]:
    """Compile every template, and check that what it extends or includes exists.

    Only names written as plain strings can be checked.
    """
    engine = _checking_engine()
    app_templates = _AppTemplates(engine)
    issues = []
    parents: dict[str, str] = {}
    for path, source in templates.items():
        name = path.removeprefix(TEMPLATES)
        try:
            template = Template(source, Origin(path, name), name, engine)
        except TemplateSyntaxError as exc:
            issues.append(_syntax_issue(path, exc))
            continue
        except Exception as exc:  # a tag can fail to parse with any exception
            issue = _syntax_issue(path, exc)
            issue.message += f" [{type(exc).__name__}]"
            issues.append(issue)
            continue
        for node in template.nodelist.get_nodes_by_type(ExtendsNode):
            parent = _constant(node.parent_name)
            if parent is not None:
                parents[name] = parent
        for node in template.nodelist.get_nodes_by_type(IncludeNode):
            included = _constant(node.template)
            if (
                included is not None
                and TEMPLATES + included not in templates
                and included not in app_templates
            ):
                issues.append(
                    Issue(
                        "missing_template",
                        f"{path} includes {included!r}, which is neither in the theme nor in the site's own templates.",
                        field=path,
                        line=node.token.lineno,
                    )
                )

    for name in parents:
        # Follow the chain the way Django does: a theme template is used once,
        # and after that the name means the built-in one.
        used, current = {name}, name
        while current in parents:
            parent = parents[current]
            if TEMPLATES + parent in templates and parent not in used:
                used.add(parent)
                current = parent
                continue
            if parent not in app_templates:
                path = TEMPLATES + name
                issues.append(
                    Issue(
                        "missing_parent",
                        f"{path} extends {parent!r}, which is neither in the theme nor in the site's own templates.",
                        field=path,
                    )
                )
            break
    return issues


def template_issues(templates: Mapping[str, str]) -> list[Issue]:
    return library_issues(templates) or compile_issues(templates)
