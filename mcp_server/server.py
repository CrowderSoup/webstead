"""Webstead's MCP server, built on the MCP Python SDK.

The SDK owns the protocol: both client eras (the 2026-07-28 stateless
revision and the older initialize handshake), header validation, JSON-RPC
errors, and result fields such as ttlMs/cacheScope. config/asgi.py mounts
`server` at /mcp next to Django, as vJournal and vPages do.

Tools, prompts, and resources keep their own registries (mcp_server/tools,
mcp_server/prompts, mcp_server/resources.py) with hand-written JSON schemas
and per-scope visibility. WebsteadTool and WebsteadPrompt adapt those entries
to the SDK, and ScopeFilter hides what a token's scopes don't unlock.

Every handler is sync Django code, run on an MCP thread (threads.py) with
stale connections dropped before and after.
"""
from __future__ import annotations

import json
import time
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from mcp.server.mcpserver.prompts.base import Message, Prompt, PromptArgument
from mcp.server.mcpserver.resources import TextResource
from mcp.server.mcpserver.tools.base import Tool
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from blog.services import Actor, ContentError
from indieauth.models import IndieAuthAccessToken

from . import state
from .auth import WebsteadTokenVerifier
from .prompts import Prompt as PromptEntry
from .prompts import load_prompts
from .resources import INSTRUCTIONS, RESOURCES
from .schema import validate
from .threads import to_async
from .tools import Tool as ToolEntry
from .tools import ToolContext, ToolError, load_tools

SERVER_NAME = "webstead"
SERVER_VERSION = "1.0.0"


def _context() -> ToolContext:
    """The ToolContext for the token the SDK accepted for this request."""
    access = get_access_token()
    if access is None:
        raise ToolError("not signed in")
    token = IndieAuthAccessToken.objects.select_related("user").get(pk=access.claims["token_id"])
    origin = state.get().origin
    return ToolContext(
        actor=Actor(
            user=token.user,
            source="mcp",
            token_id=token.pk,
            client_id=token.client_id,
            base_url=origin,
        ),
        token=token,
        scopes=set(access.scopes),
        base_url=origin,
    )


def _scopes() -> set[str]:
    access = get_access_token()
    return set(access.scopes) if access else set()


# tools -------------------------------------------------------------------


def _no_arguments() -> None:  # pragma: no cover - never called, see WebsteadTool
    """Placeholder the SDK builds a Tool's function metadata from."""


class WebsteadTool(Tool):
    """An entry from the webstead tool registry, served by the SDK.

    The registry's hand-written inputSchema is what clients see, and run()
    validates arguments against it with mcp_server/schema.py, so error
    messages stay the ones written for a model to read and fix.
    """

    entry: Any = Field(exclude=True)

    @classmethod
    def from_entry(cls, entry: ToolEntry) -> WebsteadTool:
        base = Tool.from_function(
            _no_arguments,
            name=entry.name,
            title=entry.title,
            description=entry.description,
            annotations=ToolAnnotations(title=entry.title, **entry.annotations),
            structured_output=False,
        )
        fields = {name: getattr(base, name) for name in Tool.model_fields}
        fields["parameters"] = entry.input_schema
        return cls(**fields, entry=entry)

    async def run(self, arguments: dict[str, Any], context, convert_result: bool = False) -> CallToolResult:
        try:
            return await to_async(_call_tool)(self.entry, arguments)
        except Exception as exc:
            # A bug, not something the model can fix: keep its text on the server.
            raise UnexpectedToolError(f"Error executing tool {self.name}") from exc


def _call_tool(entry: ToolEntry, arguments: dict) -> CallToolResult:
    close_old_connections()
    try:
        ctx = _context()
        if not entry.visible_to(ctx.scopes):
            needed = " or ".join(f"`{scope}`" for scope in entry.scopes)
            return _tool_error(f"This token can't use {entry.name}: it needs the {needed} scope.")
        limited = _rate_limited(ctx)
        if limited:
            return _tool_error(limited)
        errors = validate(arguments, entry.input_schema)
        if errors:
            return _tool_error("Invalid arguments: " + "; ".join(errors))
        try:
            data = entry.handler(ctx, arguments)
        except (ToolError, ContentError) as exc:
            return _tool_error(str(exc))
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False, default=str))],
            structured_content=json.loads(json.dumps(data, default=str)),
            is_error=False,
        )
    finally:
        close_old_connections()


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _rate_limited(ctx: ToolContext) -> str:
    limit = getattr(settings, "MCP_RATE_LIMIT", 60)
    window = int(time.time() // 60)
    key = f"mcp:rate:{ctx.token.pk}:{window}"
    cache.add(key, 0, timeout=120)
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=120)
        count = 1
    if count > limit:
        wait = 60 - int(time.time()) % 60
        return f"Rate limit: {limit} tool calls a minute for this token. Try again in {wait} seconds."
    return ""


# prompts -----------------------------------------------------------------


class WebsteadPrompt(Prompt):
    """An entry from the webstead prompt registry, served by the SDK."""

    entry: Any = Field(exclude=True)

    @classmethod
    def from_entry(cls, entry: PromptEntry) -> WebsteadPrompt:
        return cls(
            name=entry.name,
            title=entry.title,
            description=entry.description,
            arguments=[
                PromptArgument(
                    name=arg["name"],
                    description=arg.get("description"),
                    required=bool(arg.get("required")),
                )
                for arg in entry.arguments
            ]
            or None,
            fn=_no_arguments,
            entry=entry,
        )

    async def render(self, arguments: dict[str, Any] | None, context) -> list[Message]:
        result = await to_async(_render_prompt)(self.entry, arguments or {})
        return [Message(**message) for message in result["messages"]]


def _render_prompt(entry: PromptEntry, arguments: dict) -> dict:
    close_old_connections()
    try:
        ctx = _context()
        if not isinstance(arguments, dict):
            raise MCPError(INVALID_PARAMS, "arguments must be an object")
        errors = validate(arguments, entry.input_schema)
        if errors:
            raise MCPError(INVALID_PARAMS, "Invalid arguments: " + "; ".join(errors))
        try:
            return entry.handler(ctx, arguments)
        except ToolError as exc:
            raise MCPError(INVALID_PARAMS, str(exc)) from exc
    finally:
        close_old_connections()


# scope filtering -----------------------------------------------------------


class ScopeFilter:
    """Show a token only the tools and prompts its scopes unlock.

    tools/call keeps answering hidden tools with an isError result that names
    the missing scope (WebsteadTool.run); prompts/get refuses unknown and
    hidden prompts with INVALID_PARAMS before the SDK looks them up.
    """

    async def __call__(self, ctx, call_next):
        if ctx.method == "prompts/get":
            _check_prompt(ctx.params or {})
        result = await call_next(ctx)
        if ctx.method == "tools/list":
            result = _only_visible(result, "tools", load_tools())
        elif ctx.method == "prompts/list":
            result = _only_visible(result, "prompts", load_prompts())
        return result


def _only_visible(result, key: str, registry: dict):
    """Drop the entries of a list result that this token's scopes don't unlock.

    Results reach middleware as SDK models or, once serialized, as dicts.
    """
    scopes = _scopes()

    def visible(item) -> bool:
        name = item.get("name") if isinstance(item, dict) else item.name
        return name in registry and registry[name].visible_to(scopes)

    if isinstance(result, dict):
        return {**result, key: [item for item in result.get(key, []) if visible(item)]}
    return result.model_copy(update={key: [item for item in getattr(result, key) if visible(item)]})


def _check_prompt(params: dict) -> None:
    name = params.get("name")
    entry = load_prompts().get(name)
    if entry is None:
        raise MCPError(INVALID_PARAMS, f"Unknown prompt: {name}")
    if not entry.visible_to(_scopes()):
        needed = " or ".join(f"`{scope}`" for scope in entry.scopes)
        raise MCPError(INVALID_PARAMS, f"This token can't use {name}: it needs the {needed} scope.")


# the server ----------------------------------------------------------------


def _build() -> MCPServer:
    built = MCPServer(
        SERVER_NAME,
        title="Webstead",
        version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
        token_verifier=WebsteadTokenVerifier(),
        auth=AuthSettings(
            # Required by the SDK, but only used for the authorization-server
            # routes it doesn't serve here. The protected-resource metadata
            # depends on the request's host, so Django serves it
            # (mcp_server/views.py), and the 401 challenge pointing at it
            # comes from mcp_server/asgi.py.
            issuer_url="http://localhost",
            resource_server_url=None,
            # Any one MCP scope is enough, and WebsteadTokenVerifier checks
            # that; the SDK's required_scopes would demand all of them.
            required_scopes=None,
        ),
        tools=[WebsteadTool.from_entry(entry) for entry in load_tools().values()],
        resources=[
            TextResource(
                uri=item["uri"],
                name=item["name"],
                title=item["title"],
                description=item["description"],
                mime_type=item["mimeType"],
                text=item["text"],
            )
            for item in RESOURCES.values()
        ],
        middleware=[ScopeFilter()],
        # Nothing here pushes events to clients.
        subscriptions=False,
    )
    for entry in load_prompts().values():
        built.add_prompt(WebsteadPrompt.from_entry(entry))
    return built


server = _build()
