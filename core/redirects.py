"""What a redirect may lead from and to. The admin and the MCP tools share these rules."""

from urllib.parse import urlparse

from django.core.exceptions import ValidationError

# upsert_redirect applies immediately, so these stay put.
_RESERVED_REDIRECTS = {"/healthz", "/favicon.ico", "/robots.txt", "/sitemap.xml"}
_RESERVED_REDIRECT_PREFIXES = ("/mcp", "/.well-known", "/indieauth", "/admin")


def _is_reserved(path):
    return path in _RESERVED_REDIRECTS or any(
        path == prefix or path.startswith(prefix + "/") for prefix in _RESERVED_REDIRECT_PREFIXES
    )


def clean_from(value):
    path = value.strip()
    if (
        not path.startswith("/")
        or path.startswith("//")
        or any(char.isspace() for char in path)
        or any(char in path for char in "?#\\")
    ):
        raise ValidationError(
            "from must be a site path starting with /, with no scheme, query, or fragment. "
            "It matches the request path exactly, including any trailing slash."
        )
    if len(path) > 2000:
        raise ValidationError("from must be at most 2000 characters.")
    if _is_reserved(path):
        raise ValidationError(f"{path} is reserved and can't be redirected.")
    return path


def clean_to(value):
    target = value.strip()
    if len(target) > 2000:
        raise ValidationError("to must be at most 2000 characters.")
    if target and not any(char.isspace() for char in target) and "\\" not in target:
        if target.startswith("/") and not target.startswith("//"):
            return target
        parsed = urlparse(target)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return target
    raise ValidationError("to must be a site path starting with / or an http(s) URL.")
