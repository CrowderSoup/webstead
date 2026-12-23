from django.contrib import messages
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from projects.models import Project

from .project_forms import ProjectForm
from .views import _staff_guard


@require_GET
def project_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    projects = Project.objects.select_related("logo").annotate(post_count=Count("posts"))
    return render(request, "site_admin/projects/index.html", {"projects": projects})


@require_http_methods(["GET", "POST"])
def project_edit(request, slug=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug) if slug else None
    form = ProjectForm(request.POST or None, request.FILES or None, instance=project, user=request.user)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved {saved.name}. It is {'public' if saved.is_public else 'private'}.")
        return redirect("site_admin:project_edit", slug=saved.slug)

    # An invalid form leaves its values on the instance; show the saved project.
    return render(
        request,
        "site_admin/projects/edit.html",
        {"form": form, "project": Project.objects.get(pk=project.pk) if project else None},
    )


@require_POST
def project_delete(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    project.delete()
    messages.success(request, f"Deleted {project.name}. Its posts are still here, without a project.")
    return redirect("site_admin:project_list")
