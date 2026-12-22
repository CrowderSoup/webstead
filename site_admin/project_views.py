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

    projects = Project.objects.annotate(post_count=Count("posts"))
    return render(request, "site_admin/projects/index.html", {"projects": projects})


@require_http_methods(["GET", "POST"])
def project_edit(request, slug=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug) if slug else None
    form = ProjectForm(request.POST or None, instance=project)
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


@require_POST
def project_bench(request, slug):
    """Put a project on the bench, or take it off with ``action=remove``."""
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    if request.POST.get("action") == "remove":
        project.take_off_bench()
        messages.success(request, f"{project.name} is off the bench.")
    else:
        previous = project.put_on_bench()
        replaced = f" It replaced {previous.name}." if previous else ""
        messages.success(request, f"{project.name} is on the bench.{replaced}")
    return redirect("site_admin:project_list")
