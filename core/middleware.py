from django.http import HttpResponse, HttpResponsePermanentRedirect, HttpResponseRedirect
from django.utils.deprecation import MiddlewareMixin

from .models import Redirect
from .theme_pages import page_urls
from .theme_runtime import begin_request, end_request


class HealthCheckMiddleware(MiddlewareMixin):
    """Answer /healthz before ALLOWED_HOSTS validation runs.

    Kamal-proxy health-checks a freshly deployed container directly by its
    Docker container ID/IP (e.g. Host: ed940c7a5a56:8000), which will never
    match ALLOWED_HOSTS. Must sit ahead of CommonMiddleware, which is where
    that validation (request.get_host()) happens.
    """

    def process_request(self, request):
        if request.path == "/healthz":
            return HttpResponse("ok", content_type="text/plain")
        return None


class ThemeMiddleware(MiddlewareMixin):
    """Give each request one theme, and honor ``?theme_preview=`` on public pages.

    Admin and MCP stay on the live theme.
    """

    def process_request(self, request):
        preview = None
        token = request.GET.get("theme_preview")
        if token and not request.path.startswith(("/admin", "/mcp")):
            from core.theme_preview import theme_for_token

            preview = theme_for_token(token)
        begin_request(preview)
        if preview is not None:
            request._theme_preview_slug = preview.slug
            request._skip_analytics = True
        return None

    def process_response(self, request, response):
        end_request()
        slug = getattr(request, "_theme_preview_slug", None)
        if slug:
            from core.theme_preview import mark_preview_response

            mark_preview_response(response, slug)
        return response


class RedirectMiddleware(MiddlewareMixin):
    def process_request(self, request):
        redirect = Redirect.objects.filter(from_path=request.path).first()
        if redirect is None:
            return None
        # A page that the theme switches on is there. Following an older redirect
        # from its address, say /now/ to /page/now/, would even loop.
        if request.path in page_urls().values():
            return None

        if redirect.redirect_type == Redirect.PERMANENTLY:
            return HttpResponsePermanentRedirect(redirect.to_path)

        response = HttpResponseRedirect(redirect.to_path)
        response.status_code = 307
        return response
