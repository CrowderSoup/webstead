"""Per-token rate limits, counted in the shared cache so they hold across containers."""
from __future__ import annotations

import time

from django.conf import settings
from django.core.cache import cache


def seconds_to_wait(token_id: int, kind: str) -> int:
    """Count one ``kind`` of request for a token: 0 when allowed, or how long to wait."""
    now = int(time.time())
    key = f"mcp:{kind}:{token_id}:{now // 60}"
    cache.add(key, 0, timeout=120)
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=120)
        count = 1
    return 60 - now % 60 if count > settings.MCP_RATE_LIMIT else 0
