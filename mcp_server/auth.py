"""Checks MCP clients' bearer tokens against this site's IndieAuth tokens.

The tokens are issued by this same app (indieauth), so there's no network
hop: look the token up by its hash, then check it's usable, issued for this
endpoint (RFC 8707 audience), and carries at least one MCP scope. The MCP SDK
gets an AccessToken whose subject is the owner's user id and whose claims
carry the token's id; tools rebuild their ToolContext from that
(mcp_server/server.py).

The audience depends on the host the request came in on, so the expected
values come from the request state the ASGI wrapper sets up
(mcp_server/state.py). When a token is refused the reason goes there too, so
the wrapper can answer with the right challenge (401 vs 403).
"""
from __future__ import annotations

from django.db import close_old_connections
from mcp.server.auth.provider import AccessToken

from indieauth.tokens import active_local_token

from . import state
from .threads import to_async

# Scopes that mean anything here; a token needs at least one of them.
MCP_SCOPES = frozenset({
    "read", "draft", "create", "update", "delete", "undelete", "media",
    "analytics", "site", "moderate", "themes",
})
# What a new OAuth connection asks for: draft anything, publish from the
# preview link. The consent screen lets the owner grant more.
DEFAULT_SCOPE = "read draft media"


class WebsteadTokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        request = state.get()
        return await to_async(_verify)(token, request)


def _verify(raw: str, request: state.McpRequestState) -> AccessToken | None:
    # Runs on an MCP thread, outside Django's request cycle: drop stale
    # connections before and after, as the request cycle would.
    close_old_connections()
    try:
        return _check(raw, request)
    finally:
        close_old_connections()


def _check(raw: str, request: state.McpRequestState) -> AccessToken | None:
    # Only tokens this site issued: never remote introspection.
    token = active_local_token(raw)
    if token is None:
        request.rejection = "invalid"
        return None
    # Audience (RFC 8707): OAuth tokens must have been issued for this
    # endpoint. Personal tokens are minted in the admin for MCP and scripts.
    if not token.is_personal and token.resource not in request.audiences:
        request.rejection = "audience"
        return None
    scopes = token.scopes & MCP_SCOPES
    if not scopes:
        request.rejection = "scope"
        return None
    token.mark_used()
    request.token_id = token.pk
    return AccessToken(
        token=raw,
        client_id=token.client_id or "",
        scopes=sorted(scopes),
        expires_at=int(token.expires_at.timestamp()) if token.expires_at else None,
        subject=str(token.user_id),
        claims={"token_id": token.pk},
    )
