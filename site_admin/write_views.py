"""The writer: posts and pages, saved as you type while nobody can see them yet."""

import difflib
import hashlib
import json
import math
import re
from collections import namedtuple
from datetime import date, timedelta
from pathlib import Path

from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from blog import placement
from blog import services as content_service
from blog.mf2 import fetch_target_from_url
from blog.models import Post, PostRevision
from blog.previews import preview_path
from collectors.forge.digests import NOISE
from collectors.markdown import escape_markdown
from core.models import Page, SiteConfiguration
from files.gpx import GpxAnonymizeError, GpxAnonymizeOptions, anonymize_gpx
from files.models import Attachment, File
from indieauth.models import IndieAuthClient
from projects import stats
from projects.models import ForgeCommit, Project

from .forms import PageForm, PostForm, has_generated_title
from .responses import done, failed, wants_json
from .views import _admin_actor, _file_in_use_response, _staff_guard

AUTOSAVE = "autosave"
# Autosaves this close together share one entry in the history.
AUTOSAVE_GAP = timedelta(minutes=30)

PhotoChanges = namedtuple("PhotoChanges", "existing removed uploaded")


# Photos


def _photo_changes(request):
    """What the writer says about photos: {asset id: position, alt, caption} for the
    ones already attached and the new ones, and the ids to take off."""

    def entries(prefix):
        ids, positions, alts, captions = (
            request.POST.getlist(f"{prefix}_{name}") for name in ("ids", "positions", "alts", "captions")
        )
        found = {}
        for index, (raw_id, raw_position) in enumerate(zip(ids, positions)):
            try:
                pk, position = int(raw_id), int(raw_position)
            except ValueError:
                continue
            found[pk] = {
                "position": position,
                "alt": (alts[index] if index < len(alts) else "")[:255],
                "caption": captions[index] if index < len(captions) else "",
            }
        return found

    removed = {int(pk) for pk in request.POST.getlist("existing_remove_ids") if pk.isdigit()}
    return PhotoChanges(entries("existing"), removed, entries("uploaded"))


def _describe(asset, meta):
    if (asset.alt_text, asset.caption) != (meta["alt"], meta["caption"]):
        asset.alt_text, asset.caption = meta["alt"], meta["caption"]
        asset.save(update_fields=["alt_text", "caption"])


def _save_photos(request, item, changes, *, delete_unused=False):
    """Apply PhotoChanges to a post or page. Photos taken off a post are kept, so
    going back to an earlier version can bring them back."""
    for attachment in list(item.attachments.select_related("asset")):
        asset = attachment.asset
        if asset.pk in changes.removed:
            attachment.delete()
            if delete_unused and not asset.is_in_use():
                asset.delete()
        elif meta := changes.existing.get(asset.pk):
            _describe(asset, meta)
            attachment.sort_order = meta["position"]
            attachment.save(update_fields=["sort_order"])
    for asset in File.objects.filter(pk__in=changes.uploaded, owner=request.user):
        meta = changes.uploaded[asset.pk]
        _describe(asset, meta)
        # The same photo can arrive twice if an answer to a save got lost.
        Attachment.objects.update_or_create(
            content_type=ContentType.objects.get_for_model(item),
            object_id=item.pk,
            asset=asset,
            role="photo",
            defaults={"sort_order": meta["position"]},
        )


def _photo_items(request, item, changes=None):
    """The photos to show in the writer, with any changes that aren't saved yet."""
    changes = changes or PhotoChanges({}, set(), {})
    found = []
    if item and item.pk:
        for attachment in item.attachments.filter(role="photo").select_related("asset"):
            asset = attachment.asset
            if asset.pk not in changes.removed:
                meta = {"alt": asset.alt_text, "caption": asset.caption, "position": attachment.sort_order}
                found.append(("existing", asset, {**meta, **changes.existing.get(asset.pk, {})}))
    for asset in File.objects.filter(pk__in=changes.uploaded, owner=request.user):
        found.append(("uploaded", asset, changes.uploaded[asset.pk]))
    found.sort(key=lambda entry: entry[2]["position"])
    return [
        {"kind": kind, "id": asset.pk, "url": asset.file.url, "alt": meta["alt"], "caption": meta["caption"]}
        for kind, asset, meta in found
    ]


# GPX tracks and the details of each kind


def _gpx_form_defaults(request):
    data = request.POST if getattr(request, "POST", None) else {}
    return {
        "gpx_trim_enabled": data.get("gpx_trim", "1") == "1",
        "gpx_trim_distance": data.get("gpx_trim_distance", "500"),
        "gpx_blur_enabled": data.get("gpx_blur", "") == "1",
        "gpx_remove_timestamps": data.get("gpx_remove_timestamps", "") == "1",
    }


def _parse_gpx_anonymize_options(request):
    defaults = _gpx_form_defaults(request)
    errors = []
    trim_distance_m = 500.0
    if defaults["gpx_trim_enabled"]:
        trim_distance = defaults["gpx_trim_distance"]
        try:
            trim_distance_m = float(trim_distance)
        except (TypeError, ValueError):
            trim_distance_m = 500.0
            errors.append("GPX trim distance must be a number of meters.")
        if trim_distance_m < 0:
            trim_distance_m = 500.0
            errors.append("GPX trim distance must be zero or greater.")

    options = GpxAnonymizeOptions(
        trim_enabled=defaults["gpx_trim_enabled"],
        trim_distance_m=trim_distance_m,
        blur_enabled=defaults["gpx_blur_enabled"],
        remove_timestamps=defaults["gpx_remove_timestamps"],
    )
    return options, errors


def _save_post_gpx(request, post, *, gpx_upload, anonymized_gpx, gpx_remove):
    """Replace or remove the post's GPX track, detaching (not deleting) the
    old one. Returns the post's GPX attachments afterwards."""
    gpx_attachments = list(post.attachments.select_related("asset").filter(role="gpx"))
    if gpx_remove or gpx_upload:
        for attachment in gpx_attachments:
            attachment.delete()
        gpx_attachments = []

    if gpx_upload:
        asset = File.objects.create(
            kind=File.DOC,
            file=ContentFile(anonymized_gpx, name=gpx_upload.name),
            owner=request.user,
        )
        gpx_attachments = [Attachment.objects.create(content_object=post, asset=asset, role="gpx")]
    return gpx_attachments


def _post_mf2_from_form(post, form, selected_kind, activity_type, gpx_attachments):
    """The post's mf2 with the per-kind properties the editor manages."""
    mf2_payload = post.mf2 if isinstance(post.mf2, dict) else {}
    if selected_kind == Post.ACTIVITY:
        activity_props = {}
        if activity_type:
            activity_props["activity-type"] = [activity_type]
            activity_props["name"] = [activity_type]
        if gpx_attachments:
            activity_props["track"] = [gpx_attachments[0].asset.file.url]
        if activity_props:
            mf2_payload["activity"] = [{"type": ["h-activity"], "properties": activity_props}]
    else:
        mf2_payload.pop("activity", None)

    # Event mf2 data — event name comes from the post title
    if selected_kind == Post.EVENT:
        event_data = {"name": post.title}
        for key in ("event_start", "event_end", "event_location", "event_url"):
            val = form.cleaned_data.get(key)
            if val:
                field_key = key.replace("event_", "")
                if hasattr(val, "isoformat"):
                    val = val.isoformat()
                event_data[field_key] = val
        mf2_payload["event"] = event_data
    else:
        mf2_payload.pop("event", None)

    # RSVP mf2 data
    if selected_kind == Post.RSVP:
        rsvp_val = form.cleaned_data.get("rsvp_value", "")
        if rsvp_val:
            mf2_payload["rsvp"] = rsvp_val
    else:
        mf2_payload.pop("rsvp", None)

    # Check-in mf2 data
    if selected_kind == Post.CHECKIN:
        checkin_data = {}
        checkin_name = form.cleaned_data.get("checkin_name", "")
        if checkin_name:
            checkin_data["name"] = checkin_name
        lat = form.cleaned_data.get("checkin_latitude")
        lng = form.cleaned_data.get("checkin_longitude")
        if lat is not None:
            checkin_data["latitude"] = lat
        if lng is not None:
            checkin_data["longitude"] = lng
        mf2_payload["checkin"] = checkin_data
    else:
        mf2_payload.pop("checkin", None)
    return mf2_payload


# Saving


def _version(item):
    """Changes whenever the post or page does, to notice someone else editing it."""
    state = [item.title, item.slug, item.content, str(item.published_on)]
    if isinstance(item, Post):
        tags = sorted(item.tags.values_list("tag", flat=True))
        state += [item.kind, item.deleted, item.project_id, tags, item.like_of, item.repost_of]
        state += [item.in_reply_to, item.bookmark_of, item.mf2]
    return hashlib.md5(json.dumps(state, sort_keys=True, default=str).encode(), usedforsecurity=False).hexdigest()


def _changed_elsewhere(request, item):
    sent = request.POST.get("version", "")
    return bool(sent and item and sent != _version(item))


def _back_url(request, name):
    """The list to go back to, with its filters if that's where they came from."""
    home, url = reverse(name), request.GET.get("next", "")
    safe = url_has_allowed_host_and_scheme(url, {request.get_host()}, request.is_secure())
    return url if safe and url.startswith(home) else home


def _problems(form):
    """Form errors as JSON for the page to show next to each field."""
    errors = {name: list(found) for name, found in form.errors.items()}
    first = next(iter(errors.values()))[0]
    return JsonResponse({"text": first, "level": "error", "errors": errors}, status=400)


def _missing(form, *, has_gpx, has_photos):
    """What this kind of post still needs before anyone can see it."""
    data = form.cleaned_data
    kind = data.get("kind")
    content = (data.get("content") or "").strip()
    if kind == Post.LIKE and not data.get("like_of"):
        yield "like_of", "Provide a URL for the like."
    if kind == Post.REPOST and not data.get("repost_of"):
        yield "repost_of", "Provide a URL for the repost."
    if kind == Post.REPLY and not data.get("in_reply_to"):
        yield "in_reply_to", "Provide a URL for the reply."
    if kind == Post.BOOKMARK and not data.get("bookmark_of"):
        yield "bookmark_of", "Provide a URL to bookmark."
    if kind in (Post.ARTICLE, Post.NOTE, Post.RELEASE, Post.DIGEST) and not content:
        yield "content", "Write something first."
    if kind == Post.EVENT and not data.get("event_start"):
        yield "event_start", "Event start time is required."
    if kind == Post.RSVP and not data.get("rsvp_value"):
        yield "rsvp_value", "Select an RSVP response."
    if kind == Post.RSVP and not data.get("in_reply_to"):
        yield "in_reply_to", "Provide the event URL you're responding to."
    if kind == Post.CHECKIN and (data.get("checkin_latitude") is None or data.get("checkin_longitude") is None):
        yield "checkin_latitude", "Latitude and longitude are required for check-ins."
    if kind == Post.ACTIVITY and not (data.get("activity_type") or "").strip():
        yield "activity_type", "Add an activity type (e.g., hike, bike ride)."
    if kind == Post.ACTIVITY and not has_gpx:
        yield None, "Add a GPX file for activity posts."
    if kind == Post.PHOTO and not (content or has_photos):
        yield None, "Add a caption or at least one photo for photo posts."


def _stand_in_content(data, post):
    """Something to read when a post is only a link, a place or an answer."""
    kind = data.get("kind")
    if kind == Post.LIKE:
        return f"Liked {data.get('like_of')}"
    if kind == Post.REPOST:
        return f"Reposted {data.get('repost_of')}"
    if kind == Post.REPLY:
        return f"Reply to {data.get('in_reply_to')}"
    if kind == Post.BOOKMARK:
        return f"Bookmarked {data.get('bookmark_of')}"
    if kind == Post.RSVP:
        return f"RSVP {data.get('rsvp_value') or 'yes'} to {data.get('in_reply_to')}"
    if kind == Post.CHECKIN:
        place = data.get("checkin_name")
        return f"Checked in at {place}" if place else "Checked in"
    if kind == Post.EVENT:
        return post.title or "Event"
    return ""


def _publishing(action, post, now):
    """When the post should go out, given the button that was pressed."""
    if action == "draft":
        return None
    if action == "publish":
        return now
    return post.published_on


def _wait_for_history(post):
    """Whether an autosave can skip its own history entry, because one is recent."""
    newest = post.revisions.first() if post.pk else None
    return bool(
        newest and newest.change_summary == AUTOSAVE and newest.created_at > timezone.now() - AUTOSAVE_GAP
    )


def _where(post):
    """Where a published post shows up, in words."""
    shown = placement.resolve(SiteConfiguration.get_solo().feed_placement)[post.kind]
    return {
        placement.MAIN_FEED: "Published to the main feed.",
        placement.STREAM_ONLY: "Published. It's in the stream, not the main feed.",
        placement.HIDDEN: "Published. Only people with the link will find it.",
    }[shown]


def _said(before, post):
    status = content_service.post_status(post)
    if status == before and status != content_service.SCHEDULED:
        return "Saved."
    if status == content_service.SCHEDULED:
        when = date_format(timezone.localtime(post.published_on), "M j, g:i A")
        return f"It goes out {when}."
    if status == content_service.PUBLISHED:
        return _where(post)
    return "Taken off the site. It's a draft again." if before == content_service.PUBLISHED else "Saved as a draft."


def _slug_for(request, post):
    """The address to save. While it follows the title it never clashes, and an
    empty one leaves a saved post's address alone."""
    raw = request.POST.get("slug", "").strip()
    if not raw:
        return post.slug if post else ""
    if request.POST.get("slug_follows") == "1":
        return content_service.available_slug(post or Post(), raw)
    return raw


@require_http_methods(["GET", "POST"])
def post_edit(request, slug=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug) if slug else None
    if request.method == "GET":
        form = PostForm(instance=post, initial=None if post else _write_up_initial(request))
        return render(request, "site_admin/write/post.html", _post_context(request, form, post))

    is_new = post is None
    autosave = request.POST.get("autosave") == "1"
    before = content_service.post_status(post) if post else None
    was_due = post.published_on if post else None
    old_title = post.title if post else ""
    if autosave and before in (content_service.PUBLISHED, content_service.DELETED):
        return JsonResponse({"text": "People can see this, so it saves when you say so.", "live": True}, status=409)
    if wants_json(request) and _changed_elsewhere(request, post):
        # Nothing is lost if they save again: the other change stays in the history.
        text = "This changed somewhere else since you opened it. Save again to keep yours, or reload to see it."
        return JsonResponse({"text": text, "level": "warning", "version": _version(post), "changed": True}, status=409)

    data = request.POST.copy()
    data["slug"] = _slug_for(request, post)
    form = PostForm(data, instance=post)
    photos = _photo_changes(request)
    gpx_upload = None if autosave else request.FILES.get("gpx_file")
    gpx_remove = not autosave and request.POST.get("gpx_remove") == "1"
    anonymized_gpx = None
    if form.is_valid():
        action = "" if autosave else form.cleaned_data.get("publishing_action")
        attached = post.attachments if post else Attachment.objects.none()
        # Drafts can be half finished.
        if not autosave and action != "draft":
            for field, error in _missing(
                form,
                has_gpx=bool(gpx_upload) or (not gpx_remove and attached.filter(role="gpx").exists()),
                has_photos=bool(photos.uploaded or request.FILES.getlist("photos"))
                or attached.filter(role="photo").exclude(asset__in=photos.removed).exists(),
            ):
                form.add_error(field, error)
        # Before saving anything, so a bad file can't leave a half-saved post behind.
        if gpx_upload:
            gpx_options, option_errors = _parse_gpx_anonymize_options(request)
            if Path(gpx_upload.name).suffix.lower() != ".gpx":
                option_errors.insert(0, "GPX uploads must use a .gpx file.")
            for error in option_errors:
                form.add_error(None, error)
            if not form.errors:
                try:
                    anonymized_gpx = anonymize_gpx(gpx_upload.read(), gpx_options)
                except GpxAnonymizeError as exc:
                    form.add_error(None, str(exc))
    if form.errors:
        if wants_json(request):
            return _problems(form)
        return render(request, "site_admin/write/post.html", _post_context(request, form, post, photos))

    saved = form.save(commit=False)
    now = timezone.now()
    if autosave:
        saved.published_on = was_due
    else:
        saved.published_on = _publishing(action, saved, now)
        if is_new and not action and not saved.published_on and not form.cleaned_data.get("save_as_draft"):
            saved.published_on = now  # clients that don't say
    saved.content = (form.cleaned_data.get("content") or "").strip() if not autosave else saved.content
    if not saved.content and saved.published_on:
        saved.content = _stand_in_content(form.cleaned_data, saved)
    if not saved.title and has_generated_title(old_title, saved.kind):
        saved.title = old_title

    summary = AUTOSAVE if autosave else ("create in admin" if is_new else "edit in admin")
    if action:
        summary = f"{summary} ({action})"
    with content_service.saving(
        _admin_actor(request), saved, summary=summary, record=not (autosave and _wait_for_history(saved))
    ):
        saved.save()
        form.save_tags(saved)
        _save_photos(request, saved, photos)
        for upload in request.FILES.getlist("photos"):
            asset = File.objects.create(kind=File.IMAGE, file=upload, owner=request.user)
            Attachment.objects.create(content_object=saved, asset=asset, role="photo")
        gpx = _save_post_gpx(
            request, saved, gpx_upload=gpx_upload, anonymized_gpx=anonymized_gpx, gpx_remove=gpx_remove
        )
        activity_type = (form.cleaned_data.get("activity_type") or "").strip()
        saved.mf2 = _post_mf2_from_form(saved, form, saved.kind, activity_type, gpx)

    edit_url = reverse("site_admin:post_edit", args=[saved.slug])
    text = _said(before, saved)
    # Buttons and links depend on whether it's out, so then the page is loaded again.
    reload = not autosave and (content_service.post_status(saved) != before or text != "Saved." or bool(gpx_upload))
    if not wants_json(request):
        messages.success(request, text)
        return redirect(edit_url)
    if reload:
        messages.success(request, text)
    return JsonResponse(
        {
            "text": text,
            "level": "success",
            "go": edit_url if reload else "",
            "edit_url": edit_url,
            "slug": saved.slug,
            "version": _version(Post.objects.get(pk=saved.pk)),
            "photos": _photo_items(request, saved),
            "preview_url": _preview_url(request, saved),
            "history_url": reverse("site_admin:post_history", args=[saved.slug]),
            "trash_url": reverse("site_admin:post_trash", args=[saved.slug]),
        }
    )


def _preview_url(request, post):
    if not post or not post.pk or post.deleted or post.is_live():
        return ""
    return request.build_absolute_uri(preview_path(post))


def _slug_follows(post):
    """Whether the address should keep following the title: nobody has the link yet
    and nobody chose it."""
    if post is None:
        return True
    if post.went_live_at or (post.published_on and post.is_live()):
        return False
    made_up = re.sub(r"(-\d{10})?(-\d+)?$", "", post.slug)
    return made_up in ("", post.kind, slugify(post.title), re.sub(r"-\d+$", "", slugify(post.title)))


def _page_data(request, item, photos, **extra):
    """What the writer's script needs to know."""
    return {
        "version": _version(type(item).objects.get(pk=item.pk)) if item else "",
        "photos": _photo_items(request, item, photos),
        "uploadUrl": reverse("site_admin:post_upload_photo"),
        "deleteUrl": reverse("site_admin:post_delete_photo"),
        **extra,
    }


def _post_context(request, form, post, photos=None):
    config = SiteConfiguration.get_solo()
    labels = dict(placement.PLACEMENT_CHOICES)
    gpx = post.attachments.filter(role="gpx").select_related("asset").first() if post else None
    week = _week(request.GET.get("week", ""))
    status = content_service.post_status(Post.objects.get(pk=post.pk)) if post else "new"
    preview_url = _preview_url(request, post)
    return {
        "form": form,
        "post": post,
        "status": status,
        "data": _page_data(
            request,
            post,
            photos,
            isPost=True,
            status=status,
            previewUrl=preview_url,
            slugFollows=_slug_follows(post),
            week=week.isoformat() if week else "",
            placements={
                kind: {"main": where == placement.MAIN_FEED, "label": labels[where]}
                for kind, where in placement.resolve(config.feed_placement).items()
            },
            projects={str(p.pk): {"name": p.name, "public": p.is_public} for p in Project.objects.all()},
            commitsUrl=reverse("site_admin:write_commits"),
            linkUrl=reverse("site_admin:write_link"),
            placesUrl=reverse("site_admin:nearby_checkin_places"),
        ),
        "gpx": {"url": gpx.asset.file.url, "name": Path(gpx.asset.file.name).name} if gpx else None,
        **_gpx_form_defaults(request),
        "back_url": _back_url(request, "site_admin:post_list"),
        "preview_url": preview_url,
        "versions": post.revisions.count() if post else 0,
        "last_change": _by(post.revisions.select_related("actor_user").first(), request.user) if post else None,
    }


@require_http_methods(["GET", "POST"])
def page_edit(request, slug=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    page = get_object_or_404(Page, slug=slug) if slug else None
    if request.method == "GET":
        return render(request, "site_admin/write/page.html", _page_context(request, PageForm(instance=page), page))

    is_new = page is None
    if wants_json(request) and _changed_elsewhere(request, page):
        text = "This changed somewhere else since you opened it. Save again to replace it, or reload to see it."
        return JsonResponse({"text": text, "level": "warning", "version": _version(page), "changed": True}, status=409)
    form = PageForm(request.POST, instance=page)
    photos = _photo_changes(request)
    if not form.is_valid():
        if wants_json(request):
            return _problems(form)
        return render(request, "site_admin/write/page.html", _page_context(request, form, page, photos))

    saved = form.save(commit=False)
    if not saved.author_id:
        saved.author = request.user
    saved.save()
    _save_photos(request, saved, photos, delete_unused=True)
    edit_url = reverse("site_admin:page_edit", args=[saved.slug])
    if is_new or not wants_json(request):
        messages.success(request, "Saved.")
    if not wants_json(request):
        return redirect(edit_url)
    return JsonResponse(
        {
            "text": "Saved.",
            "level": "success",
            "go": edit_url if is_new else "",
            "edit_url": edit_url,
            "slug": saved.slug,
            "version": _version(Page.objects.get(pk=saved.pk)),
            "photos": _photo_items(request, saved),
        }
    )


def _page_context(request, form, page, photos=None):
    return {
        "form": form,
        "page": page,
        "data": _page_data(request, page, photos, isPost=False, status="page", slugFollows=page is None),
        "back_url": _back_url(request, "site_admin:page_list"),
    }


# Material for a post


def _week(value):
    try:
        return stats.week_start(date.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def _write_up_initial(request):
    """An article about a project, for ?project=<slug>&week=<a day in it>. The week's
    commits show next to it, ready to add. Or ?kind= for an empty post of a kind."""
    initial = {}
    if request.GET.get("kind") in dict(Post.KIND_CHOICES):
        initial["kind"] = request.GET["kind"]
    project = Project.objects.filter(slug=request.GET.get("project", "")).first()
    if project:
        initial |= {"kind": Post.ARTICLE, "project": project}
    return initial or None


@require_GET
def write_commits(request):
    """Commits to write about: the asked week's, this week's, or else the latest ones."""
    guard = _staff_guard(request)
    if guard:
        return guard

    project = get_object_or_404(Project, pk=request.GET.get("project") or 0)
    commits = ForgeCommit.objects.filter(project=project).dated()
    week = _week(request.GET.get("week", ""))
    if week:
        label = f"Week of {date_format(week, 'M j')}"
        try:
            found = stats.commits_in_week(week, include_private=True).filter(project=project)
        except OverflowError:
            found = commits.none()
    else:
        label = "The last 7 days"
        found = commits.filter(authored_at__gte=timezone.now() - timedelta(days=7)).order_by("authored_at", "pk")
    found = [commit for commit in found[:200] if not NOISE.match(commit.subject)]
    if not found and not week:
        label = "Latest commits"
        found = [c for c in commits.order_by("-authored_at", "-pk")[:20] if not NOISE.match(c.subject)][:10]
    return JsonResponse(
        {
            "label": label,
            "commits": [{"subject": c.subject, "markdown": f"- {escape_markdown(c.subject)}"} for c in found],
        }
    )


@require_GET
def write_link(request):
    """The title and author of a page someone is about to answer, like or save."""
    guard = _staff_guard(request)
    if guard:
        return guard

    # Only fetches public http(s) addresses.
    found = fetch_target_from_url(request.GET.get("url", "")[:2000]) or {}
    return JsonResponse(
        {
            "title": (found.get("title") or "")[:300],
            "author": (found.get("author_name") or "")[:200],
            "excerpt": (found.get("summary_excerpt") or "")[:300],
        }
    )


# History

FIELD_LABELS = {
    "title": "Title",
    "slug": "Address",
    "kind": "Kind",
    "like_of": "Like of",
    "repost_of": "Repost of",
    "in_reply_to": "Reply to",
    "bookmark_of": "Bookmark of",
    "published_on": "Goes out",
    "tags": "Tags",
    "project": "Project",
    "deleted": "In the trash",
}


def _by(revision, user):
    """Who made a change, as {who, when}."""
    if revision is None:
        return None
    if revision.client_id:
        client = IndieAuthClient.objects.filter(client_id=revision.client_id).first()
        who = (client and client.name) or "An app"
    elif revision.actor_source == "mcp":
        who = "An agent"
    elif revision.actor_source == "admin":
        who = "You" if revision.actor_user_id == user.pk else str(revision.actor_user or "Someone")
    elif revision.actor_source == "system":
        who = "Webstead"
    else:
        who = revision.actor_source.capitalize()
    return {"who": who, "when": revision.created_at}


def _what(revision):
    """A change in a few words."""
    if revision.action == PostRevision.CREATE:
        return "started it"
    if revision.action == PostRevision.DELETE:
        return "moved it to the trash"
    if revision.action == PostRevision.UNDELETE:
        return "took it out of the trash"
    if revision.action == PostRevision.REVERT:
        return "went back to an earlier version"
    if "(publish)" in revision.change_summary or revision.change_summary.startswith("set status to published"):
        return "published it"
    if "(schedule)" in revision.change_summary:
        return "scheduled it"
    if revision.change_summary.startswith("set status to draft"):
        return "made it a draft"
    return "edited it"


def text_changes(before, after):
    """The parts of a text that changed, word by word, as lists of ("same" | "gone" | "new", text).
    Unchanged stretches are cut short."""
    old, new = re.findall(r"\s+|\S+", before), re.findall(r"\s+|\S+", after)
    parts = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=len(old) > 4000).get_opcodes():
        if tag == "equal":
            words = old[i1:i2]
            if len(words) > 60:
                head = "" if i1 == 0 else "".join(words[:24])
                tail = "" if i2 == len(old) else "".join(words[-24:])
                parts += [("same", head), ("cut", ""), ("same", tail)]
            else:
                parts.append(("same", "".join(words)))
            continue
        if i2 > i1:
            parts.append(("gone", "".join(old[i1:i2])))
        if j2 > j1:
            parts.append(("new", "".join(new[j1:j2])))
    return [part for part in parts if part[1] or part[0] == "cut"]


def _field_changes(before, after):
    names = dict(Project.objects.values_list("pk", "name"))

    def show(field, value):
        if field == "project":
            return names.get(value, "none")
        if field == "tags":
            return ", ".join(value) or "none"
        if field == "deleted":
            return "yes" if value else "no"
        if field == "published_on":
            return value[:16].replace("T", " ") if value else "draft"
        return value or "none"

    found = [
        {"label": label, "old": show(field, before.get(field)), "new": show(field, after.get(field))}
        for field, label in FIELD_LABELS.items()
        if field in before and before[field] != after.get(field)
    ]
    count_before, count_after = (
        len([a for a in state.get("attachments", []) if a["role"] == "photo"]) for state in (before, after)
    )
    if before.get("attachments") != after.get("attachments"):
        found.append({"label": "Photos", "old": count_before, "new": count_after})
    return found


@require_GET
def post_history(request, slug):
    """Every change to a post, and what one of them did."""
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    revisions = list(post.revisions.select_related("actor_user").defer("snapshot")[:200])
    picked = next((r for r in revisions if str(r.pk) == request.GET.get("change")), revisions[0] if revisions else None)
    changes = None
    if picked and picked.action != PostRevision.CREATE:
        # A revision holds the post before its change; the next newer one holds it after.
        index = revisions.index(picked)
        newer = next((r for r in reversed(revisions[:index]) if r.action != PostRevision.CREATE), None)
        before = picked.snapshot
        after = newer.snapshot if newer else content_service.snapshot(post)
        if before:
            changes = {
                "text": text_changes(before["content"], after["content"]) if before["content"] != after["content"] else [],
                "fields": _field_changes(before, after),
            }
    return render(
        request,
        "site_admin/write/history.html",
        {
            "post": post,
            "rows": [{"revision": r, "what": _what(r), **_by(r, request.user)} for r in revisions],
            "picked": picked,
            "changes": changes,
        },
    )


@require_POST
def post_go_back(request, slug, revision_id):
    """Put a post back the way it was before a change. That's a change too, so it can be undone."""
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    revision = get_object_or_404(PostRevision, pk=revision_id, post=post)
    try:
        post, missing = content_service.revert_to(_admin_actor(request), post, revision)
    except content_service.ContentError as error:
        return failed(request, f"That didn't work: {error}.", to="site_admin:post_list")
    text = "Went back to the earlier version."
    if missing:
        text += " Some of its photos have been deleted since."
    if wants_json(request):
        return done(request, text)
    messages.success(request, text)
    return redirect("site_admin:post_edit", slug=post.slug)


# Small answers for the page


@require_POST
def upload_post_photo(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    upload = request.FILES.get("photo")
    if not upload:
        return JsonResponse({"error": "No file provided."}, status=400)

    asset = File.objects.create(kind=File.IMAGE, file=upload, owner=request.user)
    return JsonResponse({"id": asset.id, "url": asset.file.url})


@require_POST
def delete_post_photo(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    try:
        asset_id = int(request.POST.get("id", ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid id."}, status=400)

    try:
        asset = File.objects.get(id=asset_id, owner=request.user)
    except File.DoesNotExist:
        return JsonResponse({"error": "Not found."}, status=404)

    in_use_response = _file_in_use_response(asset)
    if in_use_response:
        return in_use_response

    asset.delete()
    return JsonResponse({"status": "deleted"})


@require_GET
def nearby_checkin_places(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    try:
        lat = float(request.GET.get("lat", ""))
        lng = float(request.GET.get("lng", ""))
    except (TypeError, ValueError):
        return JsonResponse({"places": []})

    radius_km = 5
    places = []
    seen_names = set()

    checkins = Post.objects.filter(kind=Post.CHECKIN, deleted=False).exclude(mf2={})
    for post in checkins:
        mf2 = post.mf2 if isinstance(post.mf2, dict) else {}
        checkin = mf2.get("checkin")
        if not isinstance(checkin, dict):
            continue
        p_lat = checkin.get("latitude")
        p_lng = checkin.get("longitude")
        if p_lat is None or p_lng is None:
            continue

        d_lat = math.radians(p_lat - lat)
        d_lng = math.radians(p_lng - lng)
        a = (
            math.sin(d_lat / 2) ** 2
            + math.cos(math.radians(lat))
            * math.cos(math.radians(p_lat))
            * math.sin(d_lng / 2) ** 2
        )
        dist = 6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

        if dist > radius_km:
            continue

        name = checkin.get("name") or post.title
        if not name:
            continue
        key = name.lower().strip()
        if key in seen_names:
            continue
        seen_names.add(key)
        places.append({
            "name": name,
            "latitude": p_lat,
            "longitude": p_lng,
            "distance_km": round(dist, 2),
        })

    places.sort(key=lambda p: p["distance_km"])
    return JsonResponse({"places": places[:10]})
