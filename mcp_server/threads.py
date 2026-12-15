"""The threads MCP requests run their Django code on.

Token checks, tool calls, prompts, and request logging are sync Django code
run from the event loop. With sync_to_async's default (thread_sensitive=True)
and no ThreadSensitiveContext around them, which /mcp doesn't have (Django's
handler makes one per request, the MCP app doesn't), every call in the
process would share one thread, so one slow tool (a URL fetch, a theme write)
would hold up every other MCP request, token checks included.

These calls keep no state on their thread between calls (each opens and
returns its own connection), so they run on a small pool of their own, the
same as vPages and vJournal. MCP_THREADS (config/settings.py) bounds it.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import sync_to_async
from django.conf import settings

executor = ThreadPoolExecutor(max_workers=settings.MCP_THREADS, thread_name_prefix="mcp")


def to_async(fn):
    """fn as a coroutine function that runs on one of the MCP threads."""
    return sync_to_async(fn, thread_sensitive=False, executor=executor)
