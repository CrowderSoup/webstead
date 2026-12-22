from django.conf import settings
from django.urls import path, include
from django.conf.urls.static import static

from core.views import microsub_gone

urlpatterns = [
    path('', include('indieauth.urls')),
    path('', include('mcp_server.urls')),
    path('', include('core.urls')),
    path('blog/', include('blog.urls')),
    path('admin/', include('site_admin.urls')),
    path('', include('micropub.urls')),
    # Microsub is switched off. Live themes still link to the endpoint by name.
    path('microsub', microsub_gone, name='microsub-endpoint'),
    path('microsub/websub/callback/<int:subscription_id>/', microsub_gone, name='microsub-websub-callback'),
    path("", include("mastodon_integration.urls")),
    path("", include("strava_integration.urls")),
    path("", include("collectors.urls")),
]

handler500 = "core.views.server_error"

if settings.DEBUG:
    from debug_toolbar.toolbar import debug_toolbar_urls
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += debug_toolbar_urls()
