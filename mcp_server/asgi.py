"""The HTTP edge of /mcp: what Webstead adds around the SDK's app.

The MCP SDK (mcp_server/server.py) speaks the protocol. This wrapper does the
parts that depend on the site and its request, before and after it:

- the DNS-rebinding guard: a browser Origin must be this site;
- per-request state (mcp_server/state.py): the site origin and the token
  audiences, which depend on the Host the request came in on;
- the OAuth challenge: a 401 names this site's protected-resource metadata
  and the scope a new connection should ask for, and a token with no MCP
  scope gets a 403 insufficient_scope instead;
- the audit trail: one McpRequestLog row per POST, successful or not.

Django's own view of the request (ALLOWED_HOSTS, the proxy headers) is used
to work out the origin, so it matches what the rest of the site sees.
"""
from __future__ import annotations

import io
import json
import logging
import time
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.core.handlers.asgi import ASGIRequest

from indieauth import resources

from . import state
from .auth import DEFAULT_SCOPE
from .models import McpRequestLog
from .threads import to_async

logger = logging.getLogger(__name__)

# JSON-RPC error codes this layer answers with.
INVALID_REQUEST = -32600
UNAUTHORIZED = -31001  # Webstead's, outside the JSON-RPC reserved range


def max_body_bytes() -> int:
    """Room for upload_media's base64 payload plus the JSON-RPC envelope."""
    return settings.MCP_MAX_UPLOAD_BYTES * 4 // 3 + 256 * 1024


def resource_metadata_url(origin: str) -> str:
    return f"{origin}/.well-known/oauth-protected-resource{resources.MCP_PATH}"


def challenge(origin: str, *, error: str = "", description: str = "", scope: str = DEFAULT_SCOPE) -> str:
    """RFC 6750/9728 WWW-Authenticate value that starts (or steps up) OAuth."""
    parts = [f'resource_metadata="{resource_metadata_url(origin)}"', f'scope="{scope}"']
    if error:
        parts.append(f'error="{error}"')
    if description:
        parts.append(f'error_description="{description}"')
    return "Bearer " + ", ".join(parts)


def wrap(mcp_app):
    async def app(scope, receive, send):
        if scope["type"] != "http":
            await mcp_app(scope, receive, send)
            return
        await _serve(mcp_app, scope, receive, send)

    return app


async def _serve(mcp_app, scope, receive, send):
    started = time.monotonic()
    request = ASGIRequest(scope, io.BytesIO())
    try:
        origin = resources.site_origin(request)
        audiences = frozenset(resources.mcp_audiences(request))
        host = request.get_host()
    except DisallowedHost:
        await _respond(send, 400, _rpc_error(INVALID_REQUEST, "Host not allowed"))
        return

    if not _origin_allowed(request.headers.get("Origin"), host):
        await _respond(send, 403, _rpc_error(INVALID_REQUEST, "Origin not allowed"))
        return

    if scope.get("method") != "POST":
        # No standalone SSE stream (GET) or session teardown (DELETE): every
        # request is one POST with one JSON reply. The SDK would hold a GET
        # open as an SSE stream that never carries anything.
        await _respond(send, 405, b"", headers=[(b"allow", b"POST")])
        return

    current = state.McpRequestState(origin=origin, audiences=audiences)
    reset = state.current.set(current)
    try:
        response = _Captured(send, current, origin, has_token=_has_bearer(scope))
        body, too_big = await _read_body(receive)
        if too_big:
            await _respond(send, 413, _rpc_error(INVALID_REQUEST, "Request body too large"))
            return
        await mcp_app(scope, _replay(body), response.send)
    finally:
        state.current.reset(reset)
    header_version = request.headers.get("MCP-Protocol-Version", "")
    await to_async(_log)(body, response, current, header_version, int((time.monotonic() - started) * 1000))


def _origin_allowed(origin: str | None, host: str) -> bool:
    if not origin:
        return True
    allowed = {host}
    allowed.update(urlparse(o).netloc for o in getattr(settings, "CSRF_TRUSTED_ORIGINS", []))
    return urlparse(origin).netloc in allowed


def _has_bearer(scope) -> bool:
    for name, value in scope.get("headers", []):
        if name.lower() == b"authorization":
            return value[:7].lower() == b"bearer " and bool(value[7:].strip())
    return False


async def _read_body(receive) -> tuple[bytes, bool]:
    limit = max_body_bytes()
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"") or b""
        total += len(chunk)
        if total > limit:
            return b"", True
        chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks), False


def _replay(body: bytes):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        # Nothing more to read: wait like a connection that stays open.
        return {"type": "http.disconnect"}

    return receive


class _Captured:
    """Passes the SDK's response through, keeping a copy for the log.

    A 401 from the SDK's auth middleware is replaced with Webstead's
    challenge, which knows this site's metadata URL and why the token was
    refused.
    """

    def __init__(self, send, current: state.McpRequestState, origin: str, *, has_token: bool):
        self._send = send
        self._state = current
        self._origin = origin
        self._has_token = has_token
        self._replaced = False
        self.status = 0
        self.body = bytearray()

    async def send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            if self.status == 401:
                self._replaced = True
                await self._send_challenge()
                return
        elif message["type"] == "http.response.body":
            if self._replaced:
                return
            self.body.extend(message.get("body", b"") or b"")
        await self._send(message)

    async def _send_challenge(self):
        rejection = self._state.rejection if self._has_token else ""
        if rejection == "scope":
            message = "Token has no MCP scopes"
            status, header = 403, challenge(self._origin, error="insufficient_scope", description="No MCP scopes")
        elif rejection == "audience":
            message = "Token wasn't issued for this MCP server"
            status, header = 401, challenge(self._origin, error="invalid_token", description=message)
        elif self._has_token:
            message = "Invalid, expired, or revoked token"
            status, header = 401, challenge(self._origin, error="invalid_token", description=message)
        else:
            message = "Missing bearer token"
            status, header = 401, challenge(self._origin)
        self.status = status
        payload = _rpc_error(UNAUTHORIZED, message)
        self.body = bytearray(payload)
        await _respond(self._send, status, payload, headers=[(b"www-authenticate", header.encode())])


def _rpc_error(code: int, message: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "error": {"code": code, "message": message}}).encode()


async def _respond(send, status: int, body: bytes, headers=()):
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# the audit trail -------------------------------------------------------------


def _log(
    body: bytes, response: _Captured, current: state.McpRequestState, header_version: str, duration_ms: int
) -> None:
    from django.db import close_old_connections

    close_old_connections()
    try:
        _write_log(body, response, current, header_version, duration_ms)
    except Exception:  # logging must never break the response
        logger.exception("Failed to write McpRequestLog")
    finally:
        close_old_connections()


def _write_log(
    body: bytes, response: _Captured, current: state.McpRequestState, header_version: str, duration_ms: int
) -> None:
    message = _json(body)
    if not isinstance(message, dict):
        message = {}
    method = message.get("method") if isinstance(message.get("method"), str) else ""
    if method and "id" not in message:
        return  # a notification, e.g. notifications/initialized
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}

    name = ""
    arguments = {}
    if method in ("tools/call", "prompts/get"):
        name = str(params.get("name") or "")
        if isinstance(params.get("arguments"), dict):
            arguments = _redact(params["arguments"])

    if method == "initialize":
        client_info = params.get("clientInfo")
        version = params.get("protocolVersion")
    else:
        client_info = meta.get("io.modelcontextprotocol/clientInfo")
        version = meta.get("io.modelcontextprotocol/protocolVersion")
    client_name = client_info.get("name", "") if isinstance(client_info, dict) else ""

    status, text = _outcome(response, method)
    reply = _json(bytes(response.body))
    if method == "initialize" and isinstance(reply, dict):
        version = (reply.get("result") or {}).get("protocolVersion", version)

    token = None
    if current.token_id is not None:
        from indieauth.models import IndieAuthAccessToken

        token = IndieAuthAccessToken.objects.filter(pk=current.token_id).first()

    McpRequestLog.objects.create(
        method=method[:64],
        tool=name[:128],
        arguments=arguments,
        status=status,
        http_status=response.status or 500,
        message=text[:2000],
        duration_ms=duration_ms,
        protocol_version=str(version or header_version or "")[:32],
        token=token,
        client_id=token.client_id if token else "",
        client_name=str(client_name)[:255],
    )


def _outcome(response: _Captured, method: str) -> tuple[str, str]:
    reply = _json(bytes(response.body))
    if not isinstance(reply, dict):
        return (McpRequestLog.OK if 200 <= response.status < 300 else McpRequestLog.ERROR), ""
    if isinstance(reply.get("error"), dict):
        return McpRequestLog.ERROR, str(reply["error"].get("message", ""))
    result = reply.get("result")
    if method == "tools/call" and isinstance(result, dict):
        content = result.get("content") or [{}]
        text = content[0].get("text", "") if isinstance(content[0], dict) else ""
        if result.get("isError"):
            return McpRequestLog.TOOL_ERROR, text
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return McpRequestLog.OK, str(structured.get("message", ""))
    return McpRequestLog.OK, ""


def _json(raw: bytes):
    try:
        return json.loads(raw or b"")
    except (ValueError, UnicodeDecodeError):
        return None


def _redact(value, key=""):
    if key in ("data_base64", "content_base64") and isinstance(value, str):
        return f"<{len(value)} chars of base64>"
    if key == "confirm_token":
        return "<redacted>"
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value[:50]]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…"
    return value
