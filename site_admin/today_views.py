from datetime import date, timedelta

from django.db.models import Count, Max
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from analytics.models import Visit
from blog import placement, services
from blog.models import Post
from collectors.models import CollectorState, HiddenRepo, SkippedWriteUp
from collectors.unwritten import unwritten_weeks
from core.models import HCard, SiteConfiguration
from goals.models import Goal
from goals.progress import progress_for
from projects.models import ForgeCommit, Project
from projects.stats import week_start

from . import inbox
from .responses import done, failed
from .views import _admin_actor, _staff_guard

LOOK_BACK_DAYS = 7
COLLECTED = (Post.STRAVA, Post.MASTODON, Post.BLUESKY, Post.GITHUB, Post.FORGEJO, Post.DIGEST)


def _greeting(user, now):
    hcard = HCard.objects.filter(user=user).order_by("pk").first()
    name = (hcard and (hcard.given_name or hcard.name)) or user.first_name or user.get_username()
    part = "Morning" if 4 <= now.hour < 12 else "Afternoon" if 12 <= now.hour < 17 else "Evening"
    return f"{part}, {name.split()[0]}."


def _came_in(config, now):
    """What collectors brought in lately: their posts, and commits that have no post yet."""
    since = now - timedelta(days=LOOK_BACK_DAYS)
    placements = placement.resolve(config.feed_placement)
    labels = dict(placement.PLACEMENT_CHOICES)
    rows = [
        {"post": post, "when": post.published_on, "placement": placements[post.kind], "shown": labels[placements[post.kind]]}
        for post in Post.objects.live()
        .filter(source__in=COLLECTED, published_on__gte=since)
        .select_related("project")
        .order_by("-published_on")[:8]
    ]
    pushes = {}
    for commit in (
        ForgeCommit.objects.filter(authored_at__gte=now - timedelta(days=1), authored_at__lte=now)
        .select_related("project")
        .order_by("-authored_at")[:300]
    ):
        push = pushes.setdefault(
            commit.project_id,
            {"project": commit.project, "subject": commit.subject, "when": commit.authored_at, "commits": 0},
        )
        push["commits"] += 1
    return sorted([*rows, *pushes.values()], key=lambda row: row["when"], reverse=True)[:8]


@require_GET
def today(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    config = SiteConfiguration.get_solo()
    now = timezone.localtime()
    posts = Post.objects.filter(deleted=False)
    collectors = list(CollectorState.objects.all())
    waiting = inbox.messages_for(inbox.PENDING)
    return render(
        request,
        "site_admin/today/index.html",
        {
            "greeting": _greeting(request.user, now),
            "now": now,
            "visits": Visit.objects.tracked()
            .humans()
            .filter(started_at__gte=now.replace(hour=0, minute=0, second=0, microsecond=0))
            .aggregate(people=Count("session_key", distinct=True))["people"],
            "waiting": waiting[:4],
            "more_waiting": max(len(waiting) - 4, 0),
            "unwritten": unwritten_weeks(Project.objects.public()),
            "broken": [state for state in collectors if state.last_error],
            "hidden_repos": HiddenRepo.objects.filter(project__is_public=True).select_related("project"),
            "came_in": _came_in(config, now),
            "drafts": posts.filter(published_on__isnull=True)
            .annotate(edited=Max("revisions__created_at"))
            .order_by("-edited", "-pk")[:5],
            "scheduled_posts": posts.filter(published_on__gt=now).order_by("published_on")[:5],
            "goals": progress_for(Goal.objects.active().filter(year=now.year)),
            "last_check": max((state.last_success_at for state in collectors if state.last_success_at), default=None),
            "sources": len(collectors),
            "projects": Project.objects.order_by("name"),
        },
    )


@require_POST
def quick_post(request):
    """Publish a note, or a photo post if there are photos, straight from Today."""
    guard = _staff_guard(request)
    if guard:
        return guard

    content = request.POST.get("content", "").strip()
    uploads = request.FILES.getlist("photos")
    if not content and not uploads:
        return failed(request, "Write something or add a photo first.")
    if any(not (upload.content_type or "").startswith("image/") for upload in uploads):
        return failed(request, "Only images can go in a note.")
    project = None
    if request.POST.get("project"):
        project = Project.objects.filter(slug=request.POST["project"]).first()
        if project is None:
            return failed(request, "That project doesn't exist any more.")

    actor = _admin_actor(request)
    alts = request.POST.getlist("alts")
    photos = []
    for index, upload in enumerate(uploads):
        asset = services.create_media(actor, upload, alt=alts[index].strip() if index < len(alts) else "")
        photos.append(asset.file.url)
    draft = request.POST.get("action") == "draft"
    post = services.create_post(
        actor,
        kind=Post.PHOTO if photos else Post.NOTE,
        content=content,
        photos=photos,
        project=project,
        status=services.DRAFT if draft else services.PUBLISHED,
    )
    if draft:
        link = {"url": reverse("site_admin:post_edit", args=[post.slug]), "label": "Open it"}
        return done(request, "Saved as a draft.", link=link)
    return done(request, "Posted.", link={"url": post.get_absolute_url(), "label": "See it"})


@require_POST
def skip_write_up(request, slug):
    """Stop asking about a project's busy week, or with ``undo`` ask again."""
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, slug=slug)
    url = reverse("site_admin:skip_write_up", args=[slug])
    before = SkippedWriteUp.objects.filter(project=project).first()
    if "undo" in request.POST:
        SkippedWriteUp.objects.filter(project=project).delete()
        if request.POST["undo"]:
            SkippedWriteUp.objects.create(project=project, through=_day(request.POST["undo"]))
        return done(request, "Back on the list.")
    SkippedWriteUp.objects.update_or_create(
        project=project, defaults={"through": week_start(_day(request.POST.get("week", "")))}
    )
    return done(
        request,
        f"Skipped. You'll only hear about newer weeks of {project.name}.",
        undo=(url, {"undo": before.through.isoformat() if before else ""}),
    )


def _day(value):
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Http404("Not a date") from None


@require_POST
def post_trash(request, slug):
    """Take a post off the site, or with ``restore`` put it back."""
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    actor = _admin_actor(request)
    if request.POST.get("restore"):
        services.undelete_post(actor, post)
        return done(request, "Put back.", to="site_admin:post_list")
    services.delete_post(actor, post)
    return done(
        request,
        "Moved to the trash.",
        undo=(reverse("site_admin:post_trash", args=[slug]), {"restore": "1"}),
        to="site_admin:post_list",
    )
