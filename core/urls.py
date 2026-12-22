from django.urls import path

from blog.archive import archive
from blog.stream import stream
from projects import views as projects

from . import views

# Pages the theme switches on (core.theme_pages). Each is also there without its
# last slash; theme_page() says why.
_THEME_PAGES = [
    ("projects", projects.index, "projects"),
    ("projects/<slug:slug>", projects.detail, "project"),
    ("stream", stream, "stream"),
    ("writing", archive, "writing"),
    ("now", views.now, "now"),
    ("about", views.about, "about"),
]

urlpatterns = [
    path("", views.index, name="index"),
    path("healthz", views.healthz, name="healthz"),
    path("favicon.ico", views.favicon, name="favicon"),
    path("page/<slug:slug>/", views.page, name="page"),
    path("robots.txt", views.robots_txt, name="robots_txt"),
    path("sitemap.xml", views.sitemap, name="sitemap"),
    *[path(f"{route}/", view, name=name) for route, view, name in _THEME_PAGES],
    *[path(route, view) for route, view, _name in _THEME_PAGES],
]
