"""What one /mcp HTTP request knows about itself, shared across layers.

The ASGI wrapper (mcp_server/asgi.py) creates it before the MCP SDK runs.
The token verifier (auth.py) records which token it accepted, or why it
refused one; tools read the site origin from it. It's a mutable object in a
ContextVar, so a change made in one task or thread is seen by the others
handling the same request.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class McpRequestState:
    origin: str  # this site's origin as the client sees it, e.g. https://example.com
    audiences: frozenset[str]  # resource values that mean this MCP endpoint
    token_id: int | None = None
    # Why the verifier refused the token: "invalid", "audience", or "scope".
    rejection: str = ""


current: ContextVar[McpRequestState | None] = ContextVar("webstead_mcp_request", default=None)


def get() -> McpRequestState:
    state = current.get()
    if state is None:
        raise RuntimeError("No MCP request in progress")
    return state
