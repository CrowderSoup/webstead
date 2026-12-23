import logging

from django.contrib import messages
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from blog.models import Post
from collectors.forge.api import ForgeAPIError, client_for
from collectors.forge.releases import latest_versions
from collectors.models import HiddenRepo
from collectors.tasks import collect_history
from collectors.unwritten import unwritten_weeks
from projects.models import ForgeCommit, Project

from .project_forms import ProjectForm, RepoForm, logo_from_repo
from .responses import done
from .views import _staff_guard

logger = logging.getLogger(__name__)
WRITTEN = Q(posts__kind__in=(Post.ARTICLE, Post.NOTE), posts__deleted=False, posts__published_on__isnull=False)


@require_GET
def project_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    projects = list(
        Project.objects.select_related("logo")
        .annotate(written=Count("posts", filter=WRITTEN, distinct=True))
        .order_by("sort_order", "name")  # grouping drops the model's own order
    )
    commits = dict(ForgeCommit.objects.order_by().values_list("project_id").annotate(Count("pk")))
    unwritten = {item.project.pk: item for item in unwritten_weeks(projects)}
    rows = [
        {"project": project, "commits": commits.get(project.pk, 0), "unwritten": unwritten.get(project.pk)}
        for project in projects
    ]
    used = {project.family for project in projects}
    return render(
        request,
        "site_admin/projects/index.html",
        {"rows": rows, "families": [choice for choice in Project.Family.choices if choice[0] in used]},
    )


@require_http_methods(["GET", "POST"])
def project_edit(request, slug=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug) if slug else None
    before = (project.forge, project.repo_name) if project else ("", "")
    form = ProjectForm(request.POST or None, request.FILES or None, instance=project, user=request.user)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved {saved.name}. It is {'public' if saved.is_public else 'private'}.")
        if (saved.forge, saved.repo_name) != before:
            _collect_history(request, saved)
        return redirect("site_admin:project_edit", slug=saved.slug)

    # An invalid form leaves its values on the instance; show the saved project.
    saved = Project.objects.select_related("logo").get(pk=project.pk) if project else None
    version = latest_versions([saved], include_private=True).get(saved.pk) if saved else None
    return render(
        request,
        "site_admin/projects/edit.html",
        {
            "form": form,
            "project": saved,
            "last_push": saved and saved.commits.dated().aggregate(last=Max("authored_at"))["last"],
            "version": version.release if version else None,
            "repo_is_private": saved and HiddenRepo.objects.filter(project=saved).exists(),
            "written": saved
            and saved.posts.filter(kind__in=(Post.ARTICLE, Post.NOTE), deleted=False).order_by("-published_on")[:6],
        },
    )


@require_http_methods(["GET", "POST"])
def project_from_repo(request):
    """Start a private project from its repo: name, description, logo and what it's built with."""
    guard = _staff_guard(request)
    if guard:
        return guard

    form = RepoForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        forge, name, url = form.cleaned_data["repo"]
        try:
            client = client_for(forge)
            about = client.about(name)
        except ForgeAPIError as exc:
            form.add_error("repo", str(exc))
        else:
            project = Project(
                name=about["title"] or name.split("/")[1],
                description=about["description"],
                live_url=about["homepage"],
                stack=[about["language"]] if about["language"] else [],
                started_on=about["created_at"] and about["created_at"].date(),
                forge=forge,
                repo_name=about["name"] or name,
                repo_url=about["url"] or url,
                default_branch=about["default_branch"] or "main",
            )
            try:
                logo_from_repo(project, client, request.user)
            except ForgeAPIError as exc:
                logger.info("No logo from %s: %s", name, exc)  # the rest is still useful
            project.save()
            messages.success(request, f"Added {project.name}. Only you can see it until you make it public.")
            return redirect("site_admin:project_edit", slug=project.slug)
    return render(request, "site_admin/projects/from_repo.html", {"form": form})


@require_POST
def project_order(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    ids = [int(pk) for pk in request.POST.get("order", "").split(",") if pk.isdigit()]
    projects = list(Project.objects.all())
    # One added meanwhile isn't in the list; new ones come first.
    place = {pk: number for number, pk in enumerate(ids, 1)}
    for project in projects:
        project.sort_order = place.get(project.pk, 0)
    Project.objects.bulk_update(projects, ["sort_order"])
    return done(request, "Order saved.", to="site_admin:project_list")


@require_POST
def project_feature(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    project.featured = "featured" in request.POST
    project.save(update_fields=["featured", "updated_at"])
    return done(
        request,
        f"{project.name} is {'on' if project.featured else 'off'} your homepage.",
        to="site_admin:project_list",
    )


@require_POST
def project_visibility(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    project.is_public = request.POST.get("public") == "1"
    project.save(update_fields=["is_public", "updated_at"])
    if project.is_public:
        messages.success(request, f"{project.name} is public now.")
        _collect_history(request, project)
    else:
        messages.success(request, f"{project.name} is private now. Nobody else can see it.")
    return redirect("site_admin:project_edit", slug=project.slug)


@require_POST
def project_logo_from_repo(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project.objects.exclude(repo_name=""), slug=slug)
    to_project = reverse("site_admin:project_edit", args=[slug])
    try:
        found = logo_from_repo(project, client_for(project.forge), request.user)
    except ForgeAPIError as exc:
        messages.error(request, str(exc))
    else:
        if found:
            project.save(update_fields=["logo", "updated_at"])
            messages.success(request, "Got the logo from the repo.")
        else:
            messages.warning(request, "No logo.svg, logo.png or icon in the repo.")
    return redirect(to_project)


@require_POST
def project_delete(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    project.delete()
    messages.success(request, f"Deleted {project.name}. Its posts are still here, without a project.")
    return redirect("site_admin:project_list")


def _collect_history(request, project):
    """Fetch what a public project's repo has so far, in the background."""
    if not (project.is_public and project.repo_name):
        return
    try:
        collect_history.delay(project.pk)
    except Exception:  # the queue is down
        logger.exception("Couldn't queue the history of project %s", project.pk)
        messages.warning(request, "Its history couldn't be fetched right now.")
    else:
        messages.info(request, "Its commits and releases will show up in a few minutes.")
