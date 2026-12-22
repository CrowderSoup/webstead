"""Public project pages, for themes that have them (core.theme_pages)."""
from django.shortcuts import get_object_or_404, render

from collectors.bench import current_bench
from collectors.unwritten import unwritten_weeks
from core.models import SiteConfiguration
from core.theme_pages import TEMPLATES, theme_page

from . import pages
from .cards import cards_for, public_cards, totals
from .models import ForgeCommit, Project


@theme_page("projects")
def index(request):
    cards = public_cards()
    return render(
        request,
        TEMPLATES["projects"],
        {
            "project_cards": cards,
            "families": pages.by_family(cards),
            "featured": [card for card in cards if card.project.featured],
            "project_totals": totals(cards),
            "private_count": Project.objects.filter(is_public=False).count(),
            "og_title": "Projects",
            "og_description": SiteConfiguration.get_solo().tagline,
            "og_url": request.build_absolute_uri(request.path),
        },
    )


@theme_page("project")
def detail(request, slug):
    # A private project gets the same 404 as one that doesn't exist.
    project = get_object_or_404(Project.objects.public(), slug=slug)
    settings = SiteConfiguration.get_solo()
    show = request.GET.get("show", "")
    if show not in dict(pages.TIMELINE_FILTERS):
        show = ""
    return render(
        request,
        TEMPLATES["project"],
        {
            "project": project,
            "card": cards_for([project])[0],
            "last_commit": ForgeCommit.objects.public().filter(project=project).dated().first(),
            "heatmap": pages.heatmap(project),
            "timeline": pages.timeline(project, settings, show=show, page=request.GET.get("page")),
            "timeline_filters": pages.TIMELINE_FILTERS,
            "timeline_show": show,
            "changelog": pages.changelog(project, settings),
            "write_ups": pages.write_ups(project, settings),
            "related_projects": project.public_related(),
            "bench": current_bench() if project.is_on_bench else None,
            # For the owner only.
            "unwritten": next(iter(unwritten_weeks([project])), None) if request.user.is_staff else None,
            "og_title": project.name,
            "og_description": project.summary(),
            "og_url": request.build_absolute_uri(project.get_absolute_url()),
        },
    )
