"""Content: posts, pages, media and the trash."""

import re
from collections import defaultdict
from pathlib import PurePosixPath

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from analytics.models import Visit
from blog import services as content_service
from blog.models import Post, PostRevision
from core.models import Page, SiteConfiguration
from core.theme_pages import url_for_page
from files.models import File
from indieauth.models import IndieAuthClient
from projects.models import Project

from .forms import FileForm
from .responses import done, failed, wants_json
from .views import _admin_actor, _staff_guard

UPLOAD = re.compile(r"uploads/\w+/\d{4}/\d{2}/[\w.-]+")


def _next_url(request, name):
    """Where to go afterwards: the list they came from with its filters, or the plain list."""
    home, url = reverse(name), request.POST.get("next") or request.GET.get("next", "")
    safe = url_has_allowed_host_and_scheme(url, {request.get_host()}, request.is_secure())
    return url if safe and url.startswith(home) else home


def _query_for_pages(request):
    query = request.GET.copy()
    query.pop("page", None)
    return query.urlencode()


def _search(queryset, query, *fields):
    if not query:
        return queryset
    found = Q()
    for field in fields:
        found |= Q(**{f"{field}__icontains": query})
    return queryset.filter(found)


# Posts

PICKS = {
    "mine": "made by me",
    "collected": "came in on its own",
    "draft": "drafts",
    "scheduled": "scheduled",
}


def _picked(posts, status, now):
    if status == "draft":
        return posts.filter(published_on__isnull=True)
    if status == "scheduled":
        return posts.filter(published_on__gt=now)
    if status == "published":
        return posts.filter(published_on__lte=now)
    if status == "mine":
        return posts.filter(source=Post.MANUAL)
    if status == "collected":
        return posts.exclude(source=Post.MANUAL)
    return posts


def _came_from(posts):
    """{post id: who or what made it}, for the posts on one page."""
    made = {
        row["post_id"]: row
        for row in PostRevision.objects.filter(post__in=posts, action=PostRevision.CREATE).values(
            "post_id", "actor_source", "client_id"
        )
    }
    names = dict(
        IndieAuthClient.objects.filter(client_id__in={row["client_id"] for row in made.values()}).values_list(
            "client_id", "name"
        )
    )

    def label(post):
        if post.source != Post.MANUAL:
            return post.get_source_display()
        row = made.get(post.pk)
        if row and row["actor_source"] in ("mcp", "micropub"):
            return names.get(row["client_id"]) or {"mcp": "An agent", "micropub": "An app"}[row["actor_source"]]
        return "You"

    return {post.pk: label(post) for post in posts}


def _views(posts):
    """{post id: how often people opened it}, for the posts on one page."""
    paths = {post.get_absolute_url(): post.pk for post in posts}
    rows = Visit.objects.humans().filter(path__in=paths).order_by().values_list("path").annotate(Count("pk"))
    return {paths[path]: count for path, count in rows}


@require_GET
def post_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    if request.GET.get("status") == "deleted":
        return redirect("site_admin:trash_list")
    now = timezone.now()
    status, kind, query = (request.GET.get(name, "").strip() for name in ("status", "kind", "q"))
    everything = Post.objects.filter(deleted=False)
    posts = _search(_picked(everything, status, now), query, "title", "slug", "content")
    if kind in dict(Post.KIND_CHOICES):
        posts = posts.filter(kind=kind)
    # Drafts first: they're what's left to do.
    posts = posts.select_related("project").order_by(F("published_on").desc(nulls_first=True), "-id")
    page = Paginator(posts, 25).get_page(request.GET.get("page"))
    came_from, views = _came_from(page.object_list), _views(page.object_list)
    kinds = set(everything.order_by().values_list("kind", flat=True).distinct())
    return render(
        request,
        "site_admin/content/posts.html",
        {
            "page": page,
            "rows": [
                {"post": post, "from": came_from[post.pk], "views": views.get(post.pk, 0)}
                for post in page.object_list
            ],
            "status": status,
            "kind": kind,
            "query": query,
            "picks": PICKS,
            "kinds": [(key, label) for key, label in Post.KIND_CHOICES if key in kinds],
            "pages_query": _query_for_pages(request),
            "has_projects": Project.objects.exists(),
        },
    )


@require_POST
def post_bulk_action(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    ids = [value for value in request.POST.getlist("post_ids") if value.isdigit()]
    action = request.POST.get("action", "")
    actor = _admin_actor(request)
    posts = Post.objects.filter(pk__in=ids)
    if not ids:
        messages.warning(request, "Select at least one post.")
    elif action == "draft":
        chosen = list(posts.filter(deleted=False, published_on__isnull=False))
        for post in chosen:
            content_service.set_status(actor, post, content_service.DRAFT)
        messages.success(request, f"{_posts(chosen)} now a draft." if len(chosen) == 1 else f"{_posts(chosen)} now drafts.")
    elif action == "remove":
        chosen = list(posts.filter(deleted=False))
        for post in chosen:
            content_service.delete_post(actor, post)
        messages.success(request, f"Moved {_posts(chosen)} to the trash.")
    elif action == "restore":
        chosen = list(posts.filter(deleted=True))
        for post in chosen:
            content_service.undelete_post(actor, post)
        messages.success(request, f"Put back {_posts(chosen)}.")
    else:
        messages.error(request, "Choose what to do with them.")
    return redirect(_next_url(request, "site_admin:trash_list" if action == "restore" else "site_admin:post_list"))


def _posts(chosen):
    return f"{len(chosen)} post{'' if len(chosen) == 1 else 's'}"


@require_GET
def trash_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    query = request.GET.get("q", "").strip()
    posts = _search(Post.objects.filter(deleted=True), query, "title", "slug", "content").order_by("-pk")
    page = Paginator(posts, 25).get_page(request.GET.get("page"))
    removed = {}
    for pk, when in (
        PostRevision.objects.filter(post__in=page.object_list, action=PostRevision.DELETE)
        .order_by("created_at")
        .values_list("post_id", "created_at")
    ):
        removed[pk] = when
    return render(
        request,
        "site_admin/content/trash.html",
        {
            "page": page,
            "rows": [{"post": post, "when": removed.get(post.pk)} for post in page.object_list],
            "query": query,
            "pages_query": _query_for_pages(request),
        },
    )


@require_POST
def post_permanent_delete(request, slug):
    """For good. Only from the trash, so it always takes two decisions."""
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    if not post.deleted:
        return failed(request, "Move it to the trash first.", to="site_admin:post_list")
    post.delete()
    return done(request, "Deleted for good.", to="site_admin:trash_list")


# Pages


def _links_to_pages():
    """{address: the menus that link to it}."""
    config = SiteConfiguration.get_solo()
    links = defaultdict(list)
    for menu, where in ((config.main_menu, "In the menu"), (config.footer_menu, "In the footer")):
        for url in menu.menuitem_set.values_list("url", flat=True) if menu else ():
            links[url.rstrip("/")].append(where)
    return links


@require_GET
def page_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    query = request.GET.get("q", "").strip()
    links = _links_to_pages()
    rows = []
    for page in _search(Page.objects.order_by("title"), query, "title", "slug", "content"):
        # A menu can still have a page's old address, which redirects.
        addresses = {url_for_page(page.slug), reverse("page", args=[page.slug])}
        addresses |= {request.build_absolute_uri(address) for address in addresses}
        linked = {where: True for address in addresses for where in links.get(address.rstrip("/"), ())}
        rows.append({"page": page, "url": url_for_page(page.slug), "linked": " and ".join(sorted(linked, reverse=True))})
    return render(request, "site_admin/content/pages.html", {"rows": rows, "query": query})


@require_POST
def page_delete(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    get_object_or_404(Page, slug=slug).delete()
    messages.success(request, "Page deleted.")
    return redirect("site_admin:page_list")


# Media


def _texts():
    """Every place whose text can hold an image: (label, title, admin address, text)."""
    for post in Post.objects.filter(content__contains="uploads/").only("title", "slug", "kind", "content"):
        yield "Post", post.title, reverse("site_admin:post_edit", args=[post.slug]), post.content
    for page in Page.objects.filter(content__contains="uploads/").only("title", "slug", "content"):
        yield "Page", page.title, reverse("site_admin:page_edit", args=[page.slug]), page.content
    for project in Project.objects.filter(description__contains="uploads/").only("name", "slug", "description"):
        yield "Project", project.name, reverse("site_admin:project_edit", args=[project.slug]), project.description


def _names_in_texts():
    """The stored names of files that some text shows."""
    return {name for _label, _title, _url, text in _texts() for name in UPLOAD.findall(text)}


def _uses(asset, user):
    """Where a file is used, as {label, title, url}."""
    found = []
    for attachment in asset.attachments.select_related("content_type"):
        item = attachment.content_object
        url = ""
        if isinstance(item, Post):
            url = reverse("site_admin:post_edit", args=[item.slug])
        elif isinstance(item, Page):
            url = reverse("site_admin:page_edit", args=[item.slug])
        found.append(
            {"label": attachment.content_type.name.capitalize(), "title": str(item or "something deleted"), "url": url}
        )
    for photo in asset.hcard_photos.select_related("hcard"):
        url = reverse("site_admin:site_settings") + "#you" if photo.hcard.user_id == user.pk else ""
        found.append({"label": "Profile photo", "title": photo.hcard.name or "Profile", "url": url})
    for project in asset.project_logos.all():
        url = reverse("site_admin:project_edit", args=[project.slug])
        found.append({"label": "Project logo", "title": project.name, "url": url})
    if asset.site_favicons.exists():
        found.append({"label": "Site icon", "title": "Settings", "url": reverse("site_admin:site_settings")})
    found += [
        {"label": f"In the text of a {label.lower()}", "title": title, "url": url}
        for label, title, url, text in _texts()
        if asset.file.name in text
    ]
    return found


@require_GET
def file_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    everything = File.objects.all()
    unused = everything.filter(attachments=None, hcard_photos=None, project_logos=None, site_favicons=None)
    in_texts = _names_in_texts()
    unused_ids = [pk for pk, name in unused.values_list("pk", "file") if name not in in_texts]
    undescribed = everything.filter(kind=File.IMAGE, alt_text="")
    show, query = request.GET.get("show", ""), request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "")
    if show == "undescribed":
        files = undescribed
    elif show == "unused":
        files = everything.filter(pk__in=unused_ids)
    else:
        show, files = "", everything
    if kind in dict(File.KIND_CHOICES):
        files = files.filter(kind=kind)
    else:
        kind = ""
    page = Paginator(
        _search(files, query, "file", "alt_text", "caption").order_by("-created_at", "-id"), 48
    ).get_page(request.GET.get("page"))
    kinds = set(everything.order_by().values_list("kind", flat=True).distinct())
    return render(
        request,
        "site_admin/content/media.html",
        {
            "page": page,
            "show": show,
            "kind": kind,
            "query": query,
            "counts": {"all": everything.count(), "undescribed": undescribed.count(), "unused": len(unused_ids)},
            "unused_ids": set(unused_ids),
            "kinds": [(File.IMAGE, "images"), (File.DOC, "documents"), (File.VIDEO, "videos")] if len(kinds) > 1 else [],
            "pages_query": _query_for_pages(request),
        },
    )


def _kind_of(upload):
    major = (upload.content_type or "").split("/")[0]
    return {"image": File.IMAGE, "video": File.VIDEO}.get(major, File.DOC)


@require_POST
def file_create(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    uploads = request.FILES.getlist("files")
    if not uploads:
        return failed(request, "Choose a file first.", to="site_admin:file_list")
    for upload in uploads:
        File.objects.create(kind=_kind_of(upload), file=upload, owner=request.user)
    text = f"Uploaded {uploads[0].name}." if len(uploads) == 1 else f"Uploaded {len(uploads)} files."
    if wants_json(request):
        return JsonResponse({"text": text, "level": "success"})
    return done(request, text, to="site_admin:file_list")


@require_http_methods(["GET", "POST"])
def file_edit(request, file_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    asset = get_object_or_404(File, pk=file_id)
    back = _next_url(request, "site_admin:file_list")
    if request.method == "POST":
        if wants_json(request):  # just the description, from the list
            asset.alt_text = request.POST.get("alt_text", "").strip()[:255]
            asset.save(update_fields=["alt_text"])
            return done(request, "Described." if asset.alt_text else "Description removed.")
        form = FileForm(request.POST, instance=asset)
        if form.is_valid():
            form.save()
            messages.success(request, "Saved.")
            return redirect(back)
    else:
        form = FileForm(instance=asset)
    return render(
        request,
        "site_admin/content/file.html",
        {
            "form": form,
            "asset": asset,
            "name": PurePosixPath(asset.file.name).name,
            "uses": _uses(asset, request.user),
            "back": back,
        },
    )


@require_POST
def file_delete(request, file_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    asset = get_object_or_404(File, pk=file_id)
    uses = _uses(asset, request.user)
    if uses:
        first = f"{uses[0]['label']}: {uses[0]['title']}"
        messages.error(request, f"It's still used ({first}), so it wasn't deleted.")
        return redirect("site_admin:file_edit", file_id=asset.pk)
    asset.delete()
    messages.success(request, "File deleted.")
    return redirect(_next_url(request, "site_admin:file_list"))
