"""Public project pages, for themes that have them (core.theme_pages)."""
from django.shortcuts import get_object_or_404, render

from core.theme_pages import TEMPLATES, theme_page

from .models import Project


@theme_page("projects")
def index(request):
    return render(request, TEMPLATES["projects"], {})


@theme_page("project")
def detail(request, slug):
    # A private project gets the same 404 as one that doesn't exist.
    project = get_object_or_404(Project.objects.public(), slug=slug)
    return render(request, TEMPLATES["project"], {"project": project})
