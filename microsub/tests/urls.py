"""The site's URLs with the real Microsub routes in front of the 410 ones."""

from django.urls import include, path

from config.urls import urlpatterns as site_urlpatterns

urlpatterns = [path("", include("microsub.urls")), *site_urlpatterns]
