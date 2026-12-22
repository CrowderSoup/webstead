"""One ASGI app for everything: Django, plus the MCP server at /mcp.

/mcp goes to the MCP app (mcp_server/server.py, wrapped by
mcp_server/asgi.py), and /mcp/uploads/ to the app that receives theme files
(mcp_server/uploads.py); every other path goes to Django, including the IndieAuth
server that issues MCP tokens and the OAuth protected-resource metadata,
which depends on the request's host. With MCP_ENABLED off, they go to
Django too, which answers 404. Lifespan events go to the MCP app, which needs
them to start its session manager; Django doesn't take them.

Run with: uvicorn config.asgi:application
"""

import os

from asgiref.sync import SyncToAsync, ThreadSensitiveContext
from django.core.asgi import get_asgi_application
from django.db import connections

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django_app = get_asgi_application()

from django.conf import settings  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

from mcp_server import asgi as mcp_edge  # noqa: E402
from mcp_server import uploads  # noqa: E402
from mcp_server.server import server  # noqa: E402

MCP_PATHS = ("/mcp", "/mcp/")


def make_mcp_app():
    """A fresh MCP app. Its session manager starts once per instance, so tests
    build their own."""
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        # Stateless and plain JSON: any worker can answer any request, and no
        # tool needs to push messages back to the client.
        stateless_http=True,
        json_response=True,
        max_request_body_size=mcp_edge.max_body_bytes(),
        # The SDK's DNS-rebinding protection is for servers on localhost.
        # mcp_server/asgi.py checks Origin against this site's own hosts.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def build(mcp_app):
    edge = mcp_edge.wrap(mcp_app)

    async def application(scope, receive, send):
        if scope["type"] == "lifespan":
            await mcp_app(scope, receive, send)
            return
        if scope["type"] == "http" and getattr(settings, "MCP_ENABLED", False):
            path = scope.get("path", "")
            if path in MCP_PATHS:
                # The SDK routes on the exact path; send /mcp/ there too.
                await edge({**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send)
                return
            if path.startswith(uploads.PATH):
                await uploads.app(scope, receive, send)
                return
        await _serve_django(scope, receive, send)

    return application


async def _serve_django(scope, receive, send):
    """Run Django's ASGI handler inside an outer ThreadSensitiveContext so
    abnormal exits (CancelledError, client disconnects or errors in
    send_response that bypass Django's response.close() / request_finished)
    still return any pooled DB connection on the request's worker thread
    before ThreadSensitiveContext shuts that thread down."""
    async with ThreadSensitiveContext() as ctx:
        try:
            await django_app(scope, receive, send)
        except BaseException:
            executor = SyncToAsync.context_to_thread_executor.get(ctx)
            if executor is not None:
                executor.submit(connections.close_all)
            raise


application = build(make_mcp_app())
