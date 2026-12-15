"""Django views for the MCP endpoint's public documents.

/mcp itself is served by the MCP SDK (mcp_server/server.py), mounted next to
Django in config/asgi.py. What stays in Django is what depends on the site
and its request: the OAuth protected-resource metadata (RFC 9728) for the
host the client used, and the public agent guide at /llms.txt.
"""
from __future__ import annotations

from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse

from indieauth import resources

from .auth import MCP_SCOPES
from .resources import public_agent_guide


def llms_txt(request):
    """Public agent guide. Sanitized: no scopes, tools, or confirm tokens."""
    from core.models import SiteConfiguration

    config = SiteConfiguration.get_solo()
    body = public_agent_guide(
        title=config.title,
        tagline=config.tagline,
        mcp_enabled=getattr(settings, "MCP_ENABLED", False),
    )
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


def protected_resource_metadata(request, *, at_root=False):
    """RFC 9728 metadata naming this site as the MCP endpoint's authorization server."""
    if not getattr(settings, "MCP_ENABLED", False):
        raise Http404
    from core.models import SiteConfiguration

    resource = resources.site_origin(request) if at_root else resources.mcp_resource(request)
    response = JsonResponse(
        {
            "resource": resource,
            "authorization_servers": [resources.site_origin(request)],
            "scopes_supported": sorted(MCP_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": SiteConfiguration.get_solo().title or "Webstead",
        }
    )
    response["Cache-Control"] = "public, max-age=3600"
    response["Access-Control-Allow-Origin"] = "*"
    return response
