"""Cleaning of text that other services send."""
import re
from datetime import datetime, timezone as dt_timezone
from urllib.parse import urlsplit

from django.utils.dateparse import parse_datetime

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_NOT_IN_URLS = re.compile(r"[\s<>\"'`\\]")


def clean_text(value, max_length: int) -> str:
    """``value`` as text without control characters, cut to ``max_length``."""
    if not isinstance(value, str):
        return ""
    # A little more than needed, so that huge input isn't scanned in full.
    text = value[: max_length * 2].replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text)[:max_length]


def http_url(value) -> str:
    """``value`` if it is an http(s) URL that is safe to link to, else ""."""
    if not isinstance(value, str) or len(value) > 2000 or _CONTROL.search(value) or _NOT_IN_URLS.search(value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc:
            return value
    except ValueError:
        pass
    return ""


def parse_date(value) -> datetime | None:
    """An ISO date with a time zone as UTC, or None if it is missing or nonsense."""
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
        if parsed is None or parsed.tzinfo is None or not 1970 < parsed.year < 2200:
            return None
        return parsed.astimezone(dt_timezone.utc)
    except (ValueError, OverflowError):
        return None
