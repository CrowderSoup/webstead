import functools

from django.conf import settings as django_settings
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.core.validators import URLValidator
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils.functional import SimpleLazyObject
from django.utils.text import Truncator
from django.utils import timezone

from urllib.parse import urlencode, urlparse

from . import placement, previews, services
from .models import Comment, Post, Tag
from .forms import CommentForm
from .mf2 import DEFAULT_AVATAR_URL, fetch_target_from_url
from .comments import AkismetError, check_comment, comments_configured, verify_turnstile
from core import theme_pages
from .responses import responses_for, social_responses_for
from core.models import SiteConfiguration
from core.theme_pages import get_posts_index_url, should_redirect_posts_index
from core.og import absolute_url, first_attachment_image_url, first_html_image_url
from micropub.models import Webmention
from strava_integration.display import stored_metrics


MORE_WRITE_UPS = 3


def _activity_from_mf2(post):
    """
    Extract h-activity data for template rendering.

    `properties` generically surfaces every x-*-prefixed extension property
    from strava_integration.importer._build_mf2 (distance, elevation, heart
    rate, etc.) under a template-safe key (the "x-" prefix stripped and
    hyphens replaced with underscores, e.g. "x-total-elevation-gain" ->
    "total_elevation_gain") -- new properties added there show up here
    automatically, without needing a matching change on this side.
    """
    activity = {"name": "", "activity_type": "", "track_url": "", "properties": {}}
    mf2_data = post.mf2 if isinstance(post.mf2, dict) else {}
    activity_items = mf2_data.get("activity") or []
    activity_item = activity_items[0] if isinstance(activity_items, list) and activity_items else activity_items
    if isinstance(activity_item, dict):
        properties = activity_item.get("properties") or {}
        if isinstance(properties, dict):
            for key in ("name", "activity-type", "category"):
                values = properties.get(key) or []
                if values and not activity["name"]:
                    activity["name"] = str(values[0])
            activity_type_values = properties.get("activity-type") or []
            if activity_type_values:
                activity["activity_type"] = str(activity_type_values[0])
            track_values = properties.get("track") or []
            if track_values:
                activity["track_url"] = track_values[0]
            for key, values in properties.items():
                if key.startswith("x-") and values and isinstance(values[0], str):
                    template_key = key[2:].replace("-", "_")
                    activity["properties"][template_key] = values[0]
    if not activity["track_url"] and post.gpx_attachment:
        activity["track_url"] = post.gpx_attachment.asset.file.url
    return activity


def _staff_guard(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return HttpResponse(status=401)
    return None

def _is_default_interaction_content(post, target_url):
    content = (post.content or "").strip()
    if not content:
        return True
    if not target_url:
        return False
    if post.kind == Post.LIKE:
        return content == f"Liked {target_url}"
    if post.kind == Post.REPOST:
        return content == f"Reposted {target_url}"
    if post.kind == Post.REPLY:
        return content == f"Reply to {target_url}"
    if post.kind == Post.BOOKMARK:
        return content == f"Bookmarked {target_url}"
    return False


def _local_slug(target_url, request):
    """The slug in a URL that is on this site, or ""."""
    parsed = urlparse(target_url)
    if (parsed.scheme or parsed.netloc) and not (request and parsed.netloc == request.get_host()):
        return ""
    return parsed.path.rstrip("/").split("/")[-1]


def _local_posts(slugs):
    """Posts that a response here may be to, by slug."""
    posts = Post.objects.live().filter(slug__in=[slug for slug in slugs if slug]).only("slug", "title", "content", "kind")
    return {post.slug: post for post in posts}


def _local_target(target_url, target_post):
    if not target_post:
        return None

    summary_text = target_post.summary()
    summary_excerpt = Truncator(summary_text).chars(240, truncate="...")

    return {
        "original_url": target_url,
        "summary_excerpt": summary_excerpt,
        "summary_truncated": len(summary_text) > 240,
        "summary_text": summary_text,
        "summary_html": None,
        "title": target_post.title,
    }


_INTERACTIONS = {
    Post.LIKE: ("like_of", "Liked"),
    Post.REPOST: ("repost_of", "Reposted"),
    Post.REPLY: ("in_reply_to", "Replying to"),
    Post.RSVP: ("in_reply_to", "RSVP to"),
    Post.BOOKMARK: ("bookmark_of", "Bookmarked"),
}


def _interaction_payload(post, request=None, fetch_remote=True):
    if post.kind not in _INTERACTIONS:
        return None
    target_url = getattr(post, _INTERACTIONS[post.kind][0]) or ""
    target = fetch_target_from_url(target_url) if (fetch_remote and target_url) else None
    slug = _local_slug(target_url, request) if target_url and not target else ""
    if slug:
        target = _local_target(target_url, _local_posts([slug]).get(slug))
    return _interaction(post, target_url, target)


def _interaction(post, target_url, target):
    return {
        "kind": post.kind,
        "label": _INTERACTIONS[post.kind][1],
        "target_url": target_url,
        "target": target,
        "show_content": not _is_default_interaction_content(post, target_url),
    }


def attach_interactions(posts, request):
    """Set post.interaction on many posts, with one query and without asking
    other sites: only targets on this site have details."""
    targets = {post: getattr(post, _INTERACTIONS[post.kind][0]) for post in posts if post.kind in _INTERACTIONS}
    slugs = {url: _local_slug(url, request) for url in targets.values()}
    local = _local_posts(slugs.values()) if any(slugs.values()) else {}
    for post, url in targets.items():
        post.interaction = _interaction(post, url, _local_target(url, local.get(slugs[url])))


def _normalize_webmention_reply(source_url, created_at, payload):
    author_name = payload.get("author_name") or payload.get("author_url") or source_url
    author_url = payload.get("author_url") or source_url
    author_photo = payload.get("author_photo") or DEFAULT_AVATAR_URL
    excerpt = (
        payload.get("summary_excerpt")
        or payload.get("summary_text")
        or payload.get("title")
        or ""
    )
    return {
        "source": source_url,
        "created_at": created_at,
        "author_name": author_name,
        "author_url": author_url,
        "author_photo": author_photo,
        "excerpt": excerpt,
    }


def _webmentions_for_post(post, request=None):
    target_urls = {post.get_absolute_url()}
    if request:
        target_urls.add(request.build_absolute_uri(post.get_absolute_url()))

    mentions = (
        Webmention.objects.filter(status=Webmention.ACCEPTED, is_incoming=True)
        .filter(Q(target_post=post) | Q(target__in=target_urls))
        .only("source", "mention_type", "created_at")
    )

    replies = []
    likes = []
    reposts = []
    for mention in mentions:
        if mention.mention_type == Webmention.REPLY:
            cache_key = f"webmention:source:{mention.source}"
            payload = cache.get(cache_key)
            if payload is None:
                payload = fetch_target_from_url(mention.source) or {}
                cache.set(cache_key, payload, timeout=60 * 10)
            replies.append(_normalize_webmention_reply(mention.source, mention.created_at, payload))
        elif mention.mention_type == Webmention.REPOST:
            reposts.append(mention)
        elif mention.mention_type in (Webmention.LIKE, Webmention.MENTION, Webmention.BOOKMARK):
            likes.append(mention)

    replies.sort(key=lambda item: item["created_at"], reverse=True)
    likes.sort(key=lambda item: item.created_at)
    reposts.sort(key=lambda item: item.created_at)

    return replies, likes, reposts


def _comments_for_post(post):
    return Comment.objects.filter(post=post, status=Comment.APPROVED).order_by("created_at")


def _sanitize_referrer(referrer):
    if not referrer:
        return ""
    referrer = referrer.strip()
    max_length = Comment._meta.get_field("referrer").max_length or 2000
    if len(referrer) > max_length:
        referrer = referrer[:max_length]
    validator = URLValidator()
    try:
        validator(referrer)
    except ValidationError:
        return ""
    return referrer


def _comment_context(request, post, *, comment_form=None):
    settings_obj = SiteConfiguration.get_solo()
    enabled = settings_obj.comments_enabled
    configured = enabled and comments_configured()
    if comment_form is None and enabled and configured:
        comment_form = CommentForm()
    return {
        "comment_form": comment_form,
        "comments_enabled": enabled,
        "comments_configured": configured,
        "turnstile_site_key": django_settings.TURNSTILE_SITE_KEY,
        "comments_debug": django_settings.DEBUG,
        "approved_comments": _comments_for_post(post),
    }


def _neighbours(post):
    """What a post page can say about other posts. Each value is a function that
    a template calls by using it, so a theme pays only for what it shows."""
    project = post.public_project

    @functools.cache
    def visible():
        return placement.visible_kinds(SiteConfiguration.get_solo().feed_placement)

    def titles(**filters):
        return Post.objects.live().filter(**filters).defer("content", "mf2")

    @functools.cache
    def previous_post():
        """The older one of the same kind."""
        if not post.published_on or post.kind not in visible():
            return None
        older = Q(published_on__lt=post.published_on) | Q(published_on=post.published_on, pk__lt=post.pk)
        return titles(kind=post.kind).filter(older).order_by("-published_on", "-pk").first()

    @functools.cache
    def next_post():
        if not post.published_on or post.kind not in visible():
            return None
        newer = Q(published_on__gt=post.published_on) | Q(published_on=post.published_on, pk__gt=post.pk)
        return titles(kind=post.kind).filter(newer).order_by("published_on", "pk").first()

    @functools.cache
    def project_write_ups():
        if project is None or Post.ARTICLE not in visible():
            return []
        write_ups = titles(kind=Post.ARTICLE, project=project).exclude(pk=post.pk)
        return list(write_ups.order_by("-published_on", "-pk")[:MORE_WRITE_UPS])

    @functools.cache
    def project_write_up_count():
        if project is None or Post.ARTICLE not in visible():
            return 0
        return titles(kind=Post.ARTICLE, project=project).count()

    @functools.cache
    def release():
        about_private = post.project_id and project is None
        return None if about_private else getattr(post, "forge_release", None)

    return {
        "project": project,
        "project_write_ups": project_write_ups,
        "project_write_up_count": project_write_up_count,
        "previous_post": previous_post,
        "next_post": next_post,
        "release": release,
    }


def _post_context(request, post, *, comment_form=None):
    activity = _activity_from_mf2(post) if post.kind == Post.ACTIVITY else None
    if post.kind in (Post.LIKE, Post.REPLY, Post.REPOST, Post.RSVP, Post.BOOKMARK):
        post.interaction = _interaction_payload(post, request=request)
    activity_photos = list(post.photo_attachments) if post.kind == Post.ACTIVITY else []
    checkin_photos = list(post.photo_attachments) if post.kind == Post.CHECKIN else []
    webmentions = _webmentions_for_post(post, request=request)
    webmention_replies, webmention_likes, webmention_reposts = webmentions
    og_image = ""
    og_image_alt = ""
    if activity_photos or checkin_photos:
        first_photo = (activity_photos or checkin_photos)[0]
        og_image = first_photo.asset.file.url
        og_image_alt = first_photo.asset.alt_text or ""
    else:
        og_image, og_image_alt = first_attachment_image_url(post.attachments.all())
    if not og_image:
        og_image, og_image_alt = first_html_image_url(post.html())

    mf2 = post.mf2 if isinstance(post.mf2, dict) else {}
    event_data = mf2.get("event") if post.kind == Post.EVENT else None
    rsvp_value = mf2.get("rsvp") if post.kind == Post.RSVP else None
    checkin_data = mf2.get("checkin") if post.kind == Post.CHECKIN else None

    context = {
        "post": post,
        "activity": activity,
        "activity_metrics": stored_metrics(post) if post.kind == Post.ACTIVITY else None,
        "activity_photos": activity_photos,
        "checkin_photos": checkin_photos,
        "event_data": event_data,
        "rsvp_value": rsvp_value,
        "checkin_data": checkin_data,
        "webmention_replies": webmention_replies,
        "webmention_likes": webmention_likes,
        "webmention_reposts": webmention_reposts,
        "webmention_total": len(webmention_replies) + len(webmention_likes) + len(webmention_reposts),
        "post_responses": SimpleLazyObject(lambda: responses_for(post, webmentions)),
        "social_responses": SimpleLazyObject(lambda: social_responses_for(post)),
        "indieauth_me": request.session.get("indieauth_me"),
        "indieauth_login_url": f"{reverse('indieauth-login')}?{urlencode({'next': post.get_absolute_url()})}",
        "webmention_target": request.build_absolute_uri(post.get_absolute_url()),
        "webmention_next": post.get_absolute_url(),
        "og_title": post.title,
        "og_description": Truncator(post.summary()).chars(200, truncate="..."),
        "og_image": absolute_url(request, og_image),
        "og_image_alt": og_image_alt or post.title,
        "og_url": request.build_absolute_uri(post.get_absolute_url()),
        "og_type": "article" if post.kind in (Post.ARTICLE, Post.RELEASE, Post.DIGEST) else "website",
    }
    context.update(_neighbours(post))
    context.update(_comment_context(request, post, comment_form=comment_form))
    return context

def split_filter_values(values):
    items = []
    for value in values:
        if value is None:
            continue
        for chunk in value.replace("\0", "").split(","):  # PostgreSQL refuses NUL
            chunk = chunk.strip()
            if chunk:
                items.append(chunk.lower())
    seen = set()
    deduped = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped

def _build_filter_query(selected_kinds, selected_tags):
    params = []
    if selected_kinds:
        params.append(("kind", ",".join(selected_kinds)))
    if selected_tags:
        params.append(("tag", ",".join(selected_tags)))
    return urlencode(params, safe=",")


def build_posts_listing_context(request, *, include_og=True):
    settings = SiteConfiguration.get_solo()
    requested_kinds = split_filter_values(request.GET.getlist("kind"))
    selected_tags = split_filter_values(request.GET.getlist("tag"))
    valid_kinds = {kind for kind, _ in Post.KIND_CHOICES}
    selected_kinds = [kind for kind in requested_kinds if kind in valid_kinds]
    visible_kinds = placement.visible_kinds(settings.feed_placement)
    # Offer kinds that collectors write only once the site has some.
    unused_kinds = {Post.RELEASE, Post.DIGEST} - set(
        Post.objects.live()
        .filter(kind__in=(Post.RELEASE, Post.DIGEST))
        .order_by()
        .values_list("kind", flat=True)
        .distinct()
    )
    default_kinds = [kind for kind in placement.main_feed_kinds(settings.feed_placement) if kind not in unused_kinds]
    if selected_kinds:
        selected_kinds = [kind for kind in selected_kinds if kind in visible_kinds]
        listed_kinds = selected_kinds
    elif selected_tags:
        listed_kinds = visible_kinds
    else:
        selected_kinds = listed_kinds = default_kinds
    filter_query = _build_filter_query(selected_kinds, selected_tags)
    has_active_filters = bool(requested_kinds or selected_tags)

    query_set = (
        Post.objects.select_related("author", "project")
        .prefetch_related("author__hcards", "tags")
        .live()
        .filter(kind__in=listed_kinds)
        .order_by("-published_on")
    )
    for tag in selected_tags:
        query_set = query_set.filter(tags__tag=tag)
    query_set = query_set.distinct()

    paginator = Paginator(query_set, 10)
    page_number = request.GET.get("page")

    try:
        posts = paginator.page(page_number)
    except PageNotAnInteger:
        posts = paginator.page(1)
    except EmptyPage:
        posts = paginator.page(paginator.num_pages)

    has_activity = False
    for post in posts:
        if post.kind == Post.ACTIVITY:
            has_activity = True
            post.activity = _activity_from_mf2(post)
            post.activity_photos = list(post.photo_attachments)
        elif post.kind == Post.EVENT:
            mf2_data = post.mf2 if isinstance(post.mf2, dict) else {}
            post.event_data = mf2_data.get("event")
        elif post.kind == Post.CHECKIN:
            mf2_data = post.mf2 if isinstance(post.mf2, dict) else {}
            post.checkin_data = mf2_data.get("checkin")
            post.checkin_photos = list(post.photo_attachments)
        elif post.kind in (Post.LIKE, Post.REPLY, Post.REPOST, Post.BOOKMARK):
            post.interaction = _interaction_payload(post, request=request)

    context = {
        "posts": posts,
        "post_kinds": [
            (kind, label)
            for kind, label in Post.KIND_CHOICES
            if kind in visible_kinds and kind not in unused_kinds
        ],
        "selected_kinds": selected_kinds,
        "selected_tags": selected_tags,
        "default_kinds": default_kinds,
        "filter_query": filter_query,
        # A tag alone lists every visible kind; the feed needs all=1 to match.
        "feed_filter_query": f"{filter_query}&all=1" if selected_tags and not selected_kinds else filter_query,
        "has_active_filters": has_active_filters,
        "has_activity": has_activity,
    }
    if include_og:
        context.update(
            {
                "og_title": f"{settings.title} posts" if settings.title else "Posts",
                "og_description": settings.tagline,
                "og_url": request.build_absolute_uri(),
            }
        )

    return context

def posts_index(request):
    if theme_pages.is_on("stream"):
        return theme_pages.redirect_keeping(request, reverse("stream"), "kind", "tag")
    if should_redirect_posts_index():
        target = reverse("index")
        if request.META.get("QUERY_STRING"):
            target = f"{target}?{request.META['QUERY_STRING']}"
        return redirect(target, permanent=True)
    return posts(request)

def posts(request):
    context = build_posts_listing_context(request, include_og=True)
    return render(request, "blog/posts.html", context)

def posts_by_tag(request, tag):
    tag = get_object_or_404(Tag, tag=tag)
    target = f"{get_posts_index_url()}?{urlencode({'tag': tag.tag})}"
    return redirect(target, permanent=not theme_pages.is_on("stream"))

def tag_suggestions(request):
    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse({"tags": []})

    suggestions = (
        Tag.objects.filter(tag__icontains=query)
        .annotate(post_count=Count("post"))
        .order_by("-post_count", "tag")
        .values_list("tag", flat=True)[:8]
    )
    return JsonResponse({"tags": list(suggestions)})


@require_POST
def suggest_tags_for_content(request):
    import json

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        body = {}
    content = (body.get("content") or "").strip().lower()
    title = (body.get("title") or "").strip().lower()
    text = f"{title} {content}"

    if not text.strip():
        return JsonResponse({"tags": []})

    all_tags = list(
        Tag.objects.annotate(post_count=Count("post"))
        .order_by("-post_count", "tag")
        .values_list("tag", "post_count")
    )

    exact_matches = []
    for tag_name, count in all_tags:
        if tag_name.lower() in text:
            exact_matches.append(tag_name)

    popular_tags = [t for t, _ in all_tags[:10] if t not in exact_matches]

    results = exact_matches[:10] + popular_tags[: 10 - len(exact_matches)]
    return JsonResponse({"tags": results[:10]})


def post(request, slug):
    post = get_object_or_404(
        Post.objects.select_related("author", "project").prefetch_related(
            "author__hcards",
            "tags",
            "attachments__asset",
        ),
        slug=slug,
        deleted=False,
    )
    if post.is_live():
        return render(request, "blog/post.html", _post_context(request, post))
    # Not live yet: logged-in users and holders of a valid preview link see it.
    if not (request.user.is_authenticated or previews.token_is_valid(request.GET.get("preview", ""), post)):
        raise Http404
    response = render(request, "blog/post.html", _post_context(request, post))
    return previews.mark_preview_response(request, response, post)


@require_POST
def comment_create(request, slug):
    post = get_object_or_404(
        Post.objects.select_related("author", "project").prefetch_related(
            "author__hcards",
            "tags",
            "attachments__asset",
        ),
        slug=slug,
        deleted=False,
    )
    if not post.is_live():
        raise Http404

    settings_obj = SiteConfiguration.get_solo()
    if not settings_obj.comments_enabled:
        return HttpResponse(status=404)

    form = CommentForm(request.POST)
    if not comments_configured():
        form.add_error(None, "Comments are enabled but missing spam protection keys.")
    if form.is_valid() and not django_settings.DEBUG:
        turnstile_token = request.POST.get("cf-turnstile-response", "")
        if not turnstile_token:
            form.add_error(None, "Please complete the Turnstile challenge.")
        else:
            remote_ip = request.META.get("REMOTE_ADDR")
            turnstile_ok, _ = verify_turnstile(turnstile_token, remoteip=remote_ip)
            if not turnstile_ok:
                form.add_error(None, "Turnstile verification failed. Please try again.")

    if not form.is_valid():
        return render(request, "blog/post.html", _post_context(request, post, comment_form=form))

    author_name = form.cleaned_data["author_name"].strip()
    author_email = form.cleaned_data.get("author_email") or ""
    author_url = form.cleaned_data.get("author_url") or ""
    content = form.cleaned_data["content"].strip()
    ip_address = request.META.get("REMOTE_ADDR")
    user_agent = request.META.get("HTTP_USER_AGENT", "")
    referrer = _sanitize_referrer(request.META.get("HTTP_REFERER", ""))
    excerpt = Truncator(content).chars(240, truncate="...")

    akismet_payload = {
        "blog": request.build_absolute_uri("/"),
        "user_ip": ip_address or "",
        "user_agent": user_agent or "",
        "referrer": referrer or "",
        "permalink": request.build_absolute_uri(post.get_absolute_url()),
        "comment_type": "comment",
        "comment_author": author_name,
        "comment_author_email": author_email,
        "comment_author_url": author_url,
        "comment_content": content,
        "comment_date_gmt": timezone.now().isoformat(),
    }

    if django_settings.DEBUG:
        akismet_result = None
    else:
        try:
            akismet_result = check_comment(akismet_payload)
        except AkismetError:
            form.add_error(None, "Unable to verify comment content right now. Please try again later.")
            return render(request, "blog/post.html", _post_context(request, post, comment_form=form))

    status = Comment.PENDING if django_settings.DEBUG else (Comment.SPAM if akismet_result.is_spam else Comment.PENDING)
    comment = Comment.objects.create(
        post=post,
        author_name=author_name,
        author_email=author_email or None,
        author_url=author_url,
        content=content,
        excerpt=excerpt,
        ip_address=ip_address,
        user_agent=user_agent,
        referrer=referrer,
        status=status,
        akismet_score=akismet_result.score if akismet_result else None,
        akismet_classification=akismet_result.classification if akismet_result else "",
        akismet_submit_hash=akismet_result.submit_hash if akismet_result else "",
    )

    if comment.status == Comment.SPAM:
        messages.warning(request, "Thanks! Your comment is pending moderation.")
    else:
        messages.success(request, "Thanks! Your comment is awaiting moderation.")

    return redirect(f"{post.get_absolute_url()}#comments")


@require_POST
def delete_post(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    services.delete_post(services.Actor(user=request.user, source="admin"), post)
    return redirect(get_posts_index_url())
