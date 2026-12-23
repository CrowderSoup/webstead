from django.contrib import messages
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from blog.models import Post
from core.models import Page, SiteConfiguration
from projects.models import Project

from .navigation import SECTIONS, sections
from .templatetags.site_admin_tags import admin_post_title
from .views import _staff_guard

FIND_LIMIT = 6


@require_GET
def find(request):
    """Posts, pages and projects matching ``q``, for the command palette."""
    guard = _staff_guard(request)
    if guard:
        return guard

    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})

    pages = Page.objects.filter(Q(title__icontains=query) | Q(slug__icontains=query))
    projects = Project.objects.filter(Q(name__icontains=query) | Q(slug__icontains=query))
    posts = Post.objects.filter(deleted=False)
    # Titles first: a word in the text of a post is a weaker match.
    titled = list(posts.filter(title__icontains=query).order_by("-published_on", "-id")[:FIND_LIMIT])
    if len(titled) < FIND_LIMIT:
        titled += (
            posts.filter(content__icontains=query)
            .exclude(pk__in=[post.pk for post in titled])
            .order_by("-published_on", "-id")[: FIND_LIMIT - len(titled)]
        )

    results = [
        {"label": page.title, "url": reverse("site_admin:page_edit", args=[page.slug]), "hint": "page"}
        for page in pages.order_by("title")[:FIND_LIMIT]
    ]
    results += [
        {"label": project.name, "url": reverse("site_admin:project_edit", args=[project.slug]), "hint": "project"}
        for project in projects.order_by("name")[:FIND_LIMIT]
    ]
    results += [
        {
            "label": admin_post_title(post) or post.slug,
            "url": reverse("site_admin:post_edit", args=[post.slug]),
            "hint": post.get_kind_display().lower(),
        }
        for post in titled
    ]
    return JsonResponse({"results": results})


@require_http_methods(["GET", "POST"])
def section_list(request):
    """Turn optional parts of the admin on or off."""
    guard = _staff_guard(request)
    if guard:
        return guard

    if request.method == "POST":
        section = next((item for item in SECTIONS if item.key == request.POST.get("section")), None)
        if section is None:
            raise Http404("No such section")
        turn_on = request.POST.get("on") == "1"
        config = SiteConfiguration.get_solo()
        config.admin_sections = {**config.admin_sections, section.key: turn_on}
        config.save(update_fields=["admin_sections"])
        if turn_on:
            messages.success(request, f"{section.label} is on. You'll find it in the menu from now on.")
            return redirect(section.place.url)
        messages.success(request, f"{section.label} is out of the menu. Nothing was deleted.")
        return redirect("site_admin:section_list")

    return render(request, "site_admin/settings/sections.html", {"sections": sections()})
