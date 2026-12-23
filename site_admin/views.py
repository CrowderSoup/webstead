import json
import logging
from urllib.parse import urlencode, urlparse
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.db import transaction
from django.db.models import Avg, Count, Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.forms import inlineformset_factory
from django.forms.models import BaseInlineFormSet
from django.views.decorators.http import require_http_methods, require_GET, require_POST

from blog import services as content_service
from indieauth.tokens import mint_personal_token
from blog.models import Post
from analytics.bot_detection import (
    evaluate_user_agent_against_pattern,
    mark_false_positive,
    unmark_false_positive,
)
from analytics.models import (
    UserAgentBotRule,
    UserAgentFalsePositive,
    UserAgentIgnore,
    Visit,
)
from analytics.reports import InvalidDateRange, daily_counts, date_range

from files.models import Attachment, File
from mcp_server.models import McpRequestLog
from mastodon_integration.models import MastodonAccount
from strava_integration.models import StravaAccount, StravaActivity
from strava_integration.tasks import import_activity_task

from core.models import (
    HCard,
    HCardEmail,
    HCardPhoto,
    HCardUrl,
    Menu,
    MenuItem,
    Page,
    Redirect,
    RequestErrorLog,
    SiteConfiguration,
)
from core.theme_pages import page_urls, url_for_page
from micropub.models import MicropubRequestLog, Webmention
from indieauth.models import (
    IndieAuthAccessToken,
    IndieAuthAuthorizationCode,
    IndieAuthClient,
    IndieAuthConsent,
    IndieAuthRequestLog,
)
from micropub.webmention import (
    resend_webmention,
    send_webmention,
)

from .forms import (
    HCardEmailForm,
    HCardForm,
    HCardUrlForm,
    FileForm,
    MenuForm,
    MenuItemForm,
    PageFilterForm,
    PostFilterForm,
    RedirectForm,
    SiteConfigurationForm,
    UserAgentBotRuleForm,
    WebmentionCreateForm,
    WebmentionFilterForm,
    ErrorLogFilterForm,
    IndieAuthFilterForm,
    PersonalTokenForm,
    IndieAuthClientForm,
)

logger = logging.getLogger(__name__)


class MenuItemInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        urls = set()
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get("DELETE"):
                continue
            url = (form.cleaned_data.get("url") or "").strip()
            if url in urls:
                raise ValidationError("Each menu destination can appear only once.")
            urls.add(url)


MenuItemFormSet = inlineformset_factory(
    Menu,
    MenuItem,
    form=MenuItemForm,
    formset=MenuItemInlineFormSet,
    fields=["text", "url", "weight"],
    extra=0,
    can_delete=True,
)
HCardUrlFormSet = inlineformset_factory(
    HCard,
    HCardUrl,
    form=HCardUrlForm,
    fields=["value", "kind"],
    extra=0,
    can_delete=True,
)
HCardEmailFormSet = inlineformset_factory(
    HCard,
    HCardEmail,
    form=HCardEmailForm,
    fields=["value"],
    extra=0,
    can_delete=True,
)

def _parse_positioned_ids(ids, positions):
    meta = {}
    for i in range(min(len(ids), len(positions))):
        try:
            item_id = int(ids[i])
            position = int(positions[i])
        except (TypeError, ValueError):
            continue
        meta[item_id] = {"position": position}
    return meta


def _build_profile_photo_items(
    *,
    request,
    hcard,
    existing_meta=None,
    existing_remove_ids=None,
    uploaded_meta=None,
):
    existing_meta = existing_meta or {}
    existing_remove_ids = existing_remove_ids or set()
    uploaded_meta = uploaded_meta or {}

    photo_items = []
    if hcard and hcard.pk:
        for photo in hcard.photos.select_related("asset"):
            if photo.id in existing_remove_ids:
                continue
            meta = existing_meta.get(photo.id, {})
            photo_items.append(
                {
                    "kind": "existing",
                    "id": photo.id,
                    "url": photo.url,
                    "order": meta.get("position", photo.sort_order),
                }
            )

    if uploaded_meta:
        uploaded_assets = File.objects.filter(
            id__in=uploaded_meta.keys(), owner=request.user
        )
        for asset in uploaded_assets:
            meta = uploaded_meta.get(asset.id, {})
            photo_items.append(
                {
                    "kind": "uploaded",
                    "id": asset.id,
                    "url": asset.file.url,
                    "order": meta.get("position", 0),
                }
            )

    photo_items.sort(key=lambda item: item.get("order", 0))
    return photo_items


def _file_in_use_response(asset):
    message = asset.in_use_message()
    if message:
        return JsonResponse({"error": message}, status=409)
    return None


def _file_usage_items(asset, *, request=None):
    items = []
    attachments = Attachment.objects.filter(asset=asset).select_related("content_type")
    for attachment in attachments:
        content_object = attachment.content_object
        label = attachment.content_type.name or "Attachment"
        detail = str(content_object) if content_object else "Unknown item"
        url = None
        if isinstance(content_object, Post):
            label = "Post"
            detail = content_object.title or content_object.slug
            url = reverse("site_admin:post_edit", kwargs={"slug": content_object.slug})
        elif isinstance(content_object, Page):
            label = "Page"
            detail = content_object.title or content_object.slug
            url = reverse("site_admin:page_edit", kwargs={"slug": content_object.slug})
        if attachment.role:
            detail = f"{detail} (role: {attachment.role})"
        items.append({"label": label, "detail": detail, "url": url})

    for photo in asset.hcard_photos.select_related("hcard__user"):
        hcard = photo.hcard
        name = hcard.name or (hcard.user.username if hcard.user_id else "Profile")
        url = None
        if request and hcard.user_id == request.user.id:
            url = reverse("site_admin:profile_edit")
        items.append({"label": "Profile photo", "detail": name, "url": url})

    for project in asset.project_logos.all():
        url = reverse("site_admin:project_edit", kwargs={"slug": project.slug})
        items.append({"label": "Project logo", "detail": project.name, "url": url})

    return items


def _sync_profile_photos(
    *,
    request,
    hcard,
    existing_meta,
    existing_remove_ids,
    uploaded_meta,
):
    if existing_remove_ids:
        removed = HCardPhoto.objects.filter(
            hcard=hcard, id__in=existing_remove_ids
        ).select_related("asset")
        for photo in removed:
            asset = photo.asset if photo.asset_id else None
            photo.delete()
            if asset and asset.owner_id == request.user.id:
                still_used = HCardPhoto.objects.filter(asset_id=asset.id).exists()
                if not still_used and not asset.attachments.exists():
                    asset.delete()

    if existing_meta:
        for photo in HCardPhoto.objects.filter(
            hcard=hcard, id__in=existing_meta.keys()
        ):
            new_order = existing_meta.get(photo.id, {}).get(
                "position", photo.sort_order
            )
            if photo.sort_order != new_order:
                photo.sort_order = new_order
                photo.save(update_fields=["sort_order"])

    if uploaded_meta:
        assets = File.objects.filter(
            id__in=uploaded_meta.keys(), owner=request.user
        )
        for asset in assets:
            meta = uploaded_meta.get(asset.id, {})
            HCardPhoto.objects.create(
                hcard=hcard,
                asset=asset,
                value=asset.file.url,
                sort_order=meta.get("position", 0),
            )


def _staff_guard(request):
    if not request.user.is_authenticated:
        login_url = reverse("site_admin:login")
        query = urlencode({"next": request.get_full_path()})
        return redirect(f"{login_url}?{query}")
    if not request.user.is_staff:
        return HttpResponseForbidden()
    return None


class SiteAdminLoginView(LoginView):
    template_name = "site_admin/login.html"
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        if not user.is_staff:
            form.add_error(None, "You do not have access to the site admin.")
            return self.form_invalid(form)
        return super().form_valid(form)


class SiteAdminLogoutView(LogoutView):
    next_page = "site_admin:login"


@require_http_methods(["GET"])
def admin_bar(request):
    if not request.user.is_authenticated:
        return HttpResponse(status=204)
    if not request.user.is_staff:
        return HttpResponseForbidden()

    return render(request, "site_admin/_admin_bar.html")


def _strip_page_query(request):
    query_params = request.GET.copy()
    query_params.pop("page", None)
    return query_params.urlencode()


def _strip_query_param(request, param):
    query_params = request.GET.copy()
    query_params.pop(param, None)
    return query_params.urlencode()


def _is_local_url(url, request):
    if not url:
        return False
    parsed = urlparse(url)
    if not parsed.netloc:
        return False
    return parsed.netloc == request.get_host()


def _webmention_host_prefixes(request):
    host = request.get_host()
    if not host:
        return []
    return [f"http://{host}", f"https://{host}"]


def _filter_webmentions_by_direction(webmentions, direction, request):
    if direction not in ("incoming", "outgoing"):
        return webmentions
    prefixes = _webmention_host_prefixes(request)
    if not prefixes:
        return webmentions
    if direction == "incoming":
        query = Q()
        for prefix in prefixes:
            query |= Q(target__startswith=prefix)
        return webmentions.filter(query)
    query = Q()
    for prefix in prefixes:
        query |= Q(source__startswith=prefix)
    return webmentions.filter(query)


def _redact_token_hash(token_hash):
    if not token_hash:
        return ""
    prefix = token_hash[:6]
    suffix = token_hash[-4:] if len(token_hash) > 10 else token_hash[-2:]
    return f"{prefix}...{suffix}"


def _redirect_path_suggestions():
    pages = Page.objects.values_list("slug", flat=True)
    posts = Post.objects.filter(deleted=False, published_on__isnull=False).values_list(
        "slug", flat=True
    )
    menu_paths = MenuItem.objects.values_list("url", flat=True)
    suggestions = {
        "/",
        *[url_for_page(slug) for slug in pages],
        *page_urls().values(),
        *[reverse("post", kwargs={"slug": slug}) for slug in posts],
    }
    suggestions.update(path for path in menu_paths if path and path.startswith("/"))
    return sorted(suggestions)


def _parse_analytics_day(request, name):
    value = request.GET.get(name) or request.POST.get(name)
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_analytics_date_range(request):
    start_date = _parse_analytics_day(request, "start")
    end_date = _parse_analytics_day(request, "end")
    today = timezone.localdate()
    try:
        days = date_range(start_date, end_date)
    except InvalidDateRange:
        days = date_range(end_date or today, start_date)
    start_date, end_date, window_days = days.since, days.until, days.days
    month_start = today.replace(day=1)
    presets = {
        "last_7": {
            "label": "Last 7 days",
            "start": (today - timedelta(days=6)).isoformat(),
            "end": today.isoformat(),
        },
        "last_30": {
            "label": "Last 30 days",
            "start": (today - timedelta(days=29)).isoformat(),
            "end": today.isoformat(),
        },
        "last_90": {
            "label": "Last 90 days",
            "start": (today - timedelta(days=89)).isoformat(),
            "end": today.isoformat(),
        },
        "this_month": {
            "label": "This month",
            "start": month_start.isoformat(),
            "end": today.isoformat(),
        },
    }
    return start_date, end_date, window_days, presets


def analytics_dashboard(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    start_date, end_date, window_days, presets = _parse_analytics_date_range(request)
    qs = Visit.objects.tracked().between(start_date, end_date)
    stats = qs.aggregate(
        total_page_views=Count("id"),
        unique_sessions=Count("session_key", distinct=True),
        unique_users=Count("user", distinct=True),
        unique_ips=Count("ip_address", distinct=True),
        avg_duration=Avg("duration_seconds"),
    )
    views_by_day = daily_counts(qs, start_date, end_date)
    daily_labels = [day.strftime("%b %d") for day, _ in views_by_day]
    daily_views = [count for _, count in views_by_day]
    daily_sessions = [
        count for _, count in daily_counts(qs, start_date, end_date, distinct="session_key")
    ]

    top_paths = list(
        qs.values("path")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )
    top_referrers = list(
        qs.exclude(referrer="")
        .values("referrer")
        .annotate(count=Count("id"))
        .order_by("-count")[:8]
    )
    top_user_agents = list(
        qs.exclude(user_agent="")
        .values("user_agent")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )
    ignored_user_agents = UserAgentIgnore.ignored_among(row["user_agent"] for row in top_user_agents)
    countries = list(
        qs.exclude(country="")
        .values("country")
        .annotate(count=Count("id"))
        .order_by("-count")[:8]
    )
    error_visits = list(
        qs.filter(response_status_code__gte=400)
        .values("path", "response_status_code")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )

    return render(
        request,
        "site_admin/analytics/index.html",
        {
            "stats": stats,
            "daily_labels": daily_labels,
            "daily_views": daily_views,
            "daily_sessions": daily_sessions,
            "top_paths": top_paths,
            "top_referrers": top_referrers,
            "top_user_agents": top_user_agents,
            "ignored_user_agents": ignored_user_agents,
            "countries": countries,
            "error_visits": error_visits,
            "window_days": window_days,
            "start_date": start_date,
            "end_date": end_date,
            "presets": presets,
        },
    )


def analytics_user_agents(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    start_date, end_date, window_days, presets = _parse_analytics_date_range(request)
    query = (request.GET.get("q") or "").strip()
    qs = Visit.objects.tracked().between(start_date, end_date).exclude(user_agent="")
    if query:
        qs = qs.filter(user_agent__icontains=query)

    user_agents = list(
        qs.values("user_agent")
        .annotate(count=Count("id"), last_seen=Max("started_at"))
        .order_by("-count", "-last_seen")[:100]
    )
    ignored_user_agents = UserAgentIgnore.ignored_among(row["user_agent"] for row in user_agents)

    return render(
        request,
        "site_admin/analytics/user_agents.html",
        {
            "user_agents": user_agents,
            "ignored_user_agents": ignored_user_agents,
            "query": query,
            "window_days": window_days,
            "start_date": start_date,
            "end_date": end_date,
            "presets": presets,
        },
    )


def analytics_ignored_user_agents(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    ignored_user_agents = UserAgentIgnore.objects.order_by("user_agent", "id")
    return render(
        request,
        "site_admin/analytics/ignored_user_agents.html",
        {
            "ignored_user_agents": ignored_user_agents,
        },
    )


@require_GET
def analytics_ignored_user_agents_export(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    rows = UserAgentIgnore.objects.order_by("user_agent", "id").values_list(
        "user_agent", flat=True
    )
    content = "\n".join(rows)
    response = HttpResponse(content, content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="ignored-user-agents.txt"'
    return response


@require_http_methods(["GET", "POST"])
def analytics_bot_detection(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    start_date, end_date, window_days, presets = _parse_analytics_date_range(request)
    rule = UserAgentBotRule.get_current()
    test_user_agent = ""
    test_result = None

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "save_rule":
            form = UserAgentBotRuleForm(request.POST, instance=rule)
            if form.is_valid():
                form.save()
                messages.success(request, "Bot detection rule saved.")
                return redirect("site_admin:analytics_bot_detection")
        elif action == "test_rule":
            form = UserAgentBotRuleForm(request.POST, instance=rule)
            test_user_agent = (request.POST.get("test_user_agent") or "").strip()
            if not (request.POST.get("pattern") or "").strip():
                messages.error(request, "Provide a regex pattern to test.")
            elif not test_user_agent:
                messages.error(request, "Provide a user agent string to test.")
            elif form.is_valid():
                test_result = evaluate_user_agent_against_pattern(
                    form.cleaned_data["pattern"], test_user_agent
                )
        else:
            form = UserAgentBotRuleForm(instance=rule)
    else:
        form = UserAgentBotRuleForm(instance=rule)

    flagged_user_agents = list(
        Visit.objects.tracked()
        .between(start_date, end_date)
        .filter(is_suspected_bot=True)
        .exclude(user_agent="")
        .values("user_agent")
        .annotate(count=Count("id"), last_seen=Max("started_at"))
        .order_by("-count", "-last_seen")[:100]
    )
    flagged_values = [row["user_agent"] for row in flagged_user_agents]
    ignored_user_agents = UserAgentIgnore.ignored_among(flagged_values)
    false_positive_user_agents = set(
        UserAgentFalsePositive.objects.filter(user_agent__in=flagged_values).values_list(
            "user_agent", flat=True
        )
    )
    false_positive_rows = UserAgentFalsePositive.objects.order_by("user_agent", "id")

    return render(
        request,
        "site_admin/analytics/bot_detection.html",
        {
            "form": form,
            "rule": rule,
            "test_user_agent": test_user_agent,
            "test_result": test_result,
            "flagged_user_agents": flagged_user_agents,
            "ignored_user_agents": ignored_user_agents,
            "false_positive_user_agents": false_positive_user_agents,
            "false_positive_rows": false_positive_rows,
            "window_days": window_days,
            "start_date": start_date,
            "end_date": end_date,
            "presets": presets,
        },
    )


@require_POST
def analytics_mark_false_positive_user_agent(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    user_agent = (request.POST.get("user_agent") or "").strip()
    if not user_agent:
        messages.error(request, "Provide a user agent to mark as false positive.")
    else:
        if mark_false_positive(user_agent):
            messages.success(request, "User agent marked as false positive.")
        else:
            messages.info(request, "User agent is already marked as false positive.")

    return redirect("site_admin:analytics_bot_detection")


@require_POST
def analytics_unmark_false_positive_user_agent(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    user_agent = (request.POST.get("user_agent") or "").strip()
    if not user_agent:
        messages.error(request, "Provide a user agent to remove from false positives.")
        return redirect("site_admin:analytics_bot_detection")

    if not unmark_false_positive(user_agent):
        messages.info(request, "User agent was not marked as false positive.")
        return redirect("site_admin:analytics_bot_detection")

    messages.success(request, "User agent removed from false positives.")
    return redirect("site_admin:analytics_bot_detection")


def analytics_errors_by_user_agent(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    start_date, end_date, window_days, presets = _parse_analytics_date_range(request)
    status_class = (request.GET.get("class") or "all").strip().lower()
    if status_class not in {"all", "4xx", "5xx"}:
        status_class = "all"
    qs = (
        Visit.objects.tracked()
        .between(start_date, end_date)
        .exclude(user_agent="")
        .filter(response_status_code__gte=400)
    )
    if status_class == "4xx":
        qs = qs.filter(response_status_code__gte=400, response_status_code__lt=500)
    elif status_class == "5xx":
        qs = qs.filter(response_status_code__gte=500, response_status_code__lt=600)

    user_agent_counts = list(
        qs.values("user_agent")
        .annotate(count=Count("id"))
        .order_by("-count")[:100]
    )
    status_rows = qs.values("user_agent", "response_status_code").annotate(
        count=Count("id")
    )
    status_map = {}
    for row in status_rows:
        ua = row["user_agent"]
        status_map.setdefault(ua, []).append(
            {"status": row["response_status_code"], "count": row["count"]}
        )
    for ua, rows in status_map.items():
        rows.sort(key=lambda item: item["count"], reverse=True)

    ignored_user_agents = UserAgentIgnore.ignored_among(row["user_agent"] for row in user_agent_counts)

    for row in user_agent_counts:
        row["status_list"] = status_map.get(row["user_agent"], [])

    return render(
        request,
        "site_admin/analytics/errors_by_user_agent.html",
        {
            "user_agent_counts": user_agent_counts,
            "ignored_user_agents": ignored_user_agents,
            "status_class": status_class,
            "window_days": window_days,
            "start_date": start_date,
            "end_date": end_date,
            "presets": presets,
        },
    )


@require_POST
def analytics_ignore_user_agent(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    user_agent = (request.POST.get("user_agent") or "").strip()
    if not user_agent:
        messages.error(request, "Provide a user agent to ignore.")
    else:
        created, deleted = UserAgentIgnore.ignore(user_agent)
        if created:
            messages.success(request, "User agent added to ignore list.")
        else:
            messages.info(request, "User agent is already ignored.")
        if deleted:
            messages.success(
                request,
                f"Removed {deleted} visit{'s' if deleted != 1 else ''} for that user agent.",
            )
        else:
            messages.info(request, "No visits matched that user agent.")

    redirect_target = (request.POST.get("next") or "").strip()
    if redirect_target and url_has_allowed_host_and_scheme(
        redirect_target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(redirect_target)

    params = {}
    start = request.POST.get("start")
    end = request.POST.get("end")
    if start:
        params["start"] = start
    if end:
        params["end"] = end
    url = reverse("site_admin:analytics_dashboard")
    if params:
        url = f"{url}?{urlencode(params)}"
    return redirect(url)


@require_POST
def analytics_ignore_user_agents_bulk(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    start_date, end_date, _, _ = _parse_analytics_date_range(request)
    query = (request.POST.get("q") or "").strip()
    ignore_all = request.POST.get("ignore_all") == "1"
    selected = [value for value in request.POST.getlist("user_agents") if value]

    user_agents = selected
    if ignore_all:
        qs = Visit.objects.tracked().between(start_date, end_date).exclude(user_agent="")
        if query:
            qs = qs.filter(user_agent__icontains=query)
        user_agents = list(
            qs.values_list("user_agent", flat=True).distinct()
        )

    if not user_agents:
        messages.error(request, "Select at least one user agent to ignore.")
    else:
        created_count = 0
        deleted_total = 0
        for user_agent in user_agents:
            created, deleted = UserAgentIgnore.ignore(user_agent)
            created_count += created
            deleted_total += deleted

        if created_count:
            messages.success(
                request,
                f"Ignored {created_count} user agent{'s' if created_count != 1 else ''}.",
            )
        else:
            messages.info(request, "All selected user agents were already ignored.")

        if deleted_total:
            messages.success(
                request,
                f"Removed {deleted_total} visit{'s' if deleted_total != 1 else ''}.",
            )

    redirect_target = (request.POST.get("next") or "").strip()
    if redirect_target and url_has_allowed_host_and_scheme(
        redirect_target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(redirect_target)

    return redirect("site_admin:analytics_user_agents")


@require_POST
def analytics_unignore_user_agent(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    user_agent = (request.POST.get("user_agent") or "").strip()
    if not user_agent:
        messages.error(request, "Provide a user agent to unignore.")
    else:
        deleted, _ = UserAgentIgnore.objects.filter(user_agent=user_agent).delete()
        if deleted:
            messages.success(request, "User agent removed from ignore list.")
        else:
            messages.info(request, "User agent was not ignored.")

    return redirect("site_admin:analytics_ignored_user_agents")


@require_POST
def analytics_delete_error(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    path = (request.POST.get("path") or "").strip()
    status_value = (request.POST.get("status") or "").strip()
    status_code = None
    if status_value:
        try:
            status_code = int(status_value)
        except (TypeError, ValueError):
            status_code = None

    if not path:
        messages.error(request, "Provide a path to delete errors for.")
    elif status_code is None:
        messages.error(request, "Provide a status code to delete.")
    else:
        deleted, _ = Visit.objects.filter(
            path=path, response_status_code=status_code
        ).delete()
        if deleted:
            messages.success(
                request,
                f"Removed {deleted} visit{'s' if deleted != 1 else ''} for {path}.",
            )
        else:
            messages.info(request, "No visits matched that error.")

    params = {}
    start = request.POST.get("start")
    end = request.POST.get("end")
    if start:
        params["start"] = start
    if end:
        params["end"] = end
    url = reverse("site_admin:analytics_dashboard")
    if params:
        url = f"{url}?{urlencode(params)}"
    return redirect(url)


@require_http_methods(["GET"])
def menu_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    menus = Menu.objects.order_by("title").prefetch_related("menuitem_set")
    return render(
        request,
        "site_admin/menus/index.html",
        {
            "menus": menus,
            "main_menu_id": settings_obj.main_menu_id,
            "footer_menu_id": settings_obj.footer_menu_id,
        },
    )


@require_http_methods(["GET", "POST"])
def menu_edit(request, menu_id=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    menu = None
    if menu_id is not None:
        menu = get_object_or_404(Menu, pk=menu_id)

    if request.method == "POST":
        form = MenuForm(request.POST, instance=menu)
        formset = MenuItemFormSet(request.POST, instance=menu, prefix="items")
        if form.is_valid() and formset.is_valid():
            menu = form.save()
            formset.instance = menu
            formset.save()
            messages.success(request, "Menu saved.")
            return redirect("site_admin:menu_edit", menu_id=menu.id)
    else:
        form = MenuForm(instance=menu)
        formset = MenuItemFormSet(instance=menu, prefix="items")

    settings_obj = SiteConfiguration.get_solo()
    theme_pages = page_urls()
    path_suggestions = [{"url": url, "label": f"Page: {name.title()}"} for name, url in theme_pages.items()]
    path_suggestions.extend(
        {"url": url_for_page(page.slug), "label": f"Page: {page.title}"}
        for page in Page.objects.order_by("title")
        if page.slug not in theme_pages
    )
    path_suggestions.extend(
        {
            "url": post.get_absolute_url(),
            "label": f"Post: {post.title or post.slug}",
        }
        for post in Post.objects.filter(deleted=False, published_on__lte=timezone.now())
        .order_by("-published_on")[:50]
    )

    return render(
        request,
        "site_admin/menus/edit.html",
        {
            "form": form,
            "formset": formset,
            "menu": menu,
            "is_main_menu": bool(menu and settings_obj.main_menu_id == menu.id),
            "is_footer_menu": bool(menu and settings_obj.footer_menu_id == menu.id),
            "path_suggestions": path_suggestions,
        },
    )


@require_POST
def menu_item_delete(request, item_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    item = get_object_or_404(MenuItem, pk=item_id)
    item.delete()
    return HttpResponse("")


@require_POST
def menu_delete(request, menu_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    menu = get_object_or_404(Menu, pk=menu_id)
    settings_obj = SiteConfiguration.get_solo()
    uses = []
    if settings_obj.main_menu_id == menu.id:
        uses.append("main navigation")
    if settings_obj.footer_menu_id == menu.id:
        uses.append("footer navigation")
    if uses:
        messages.error(
            request,
            f"This menu is still assigned to {' and '.join(uses)}. Choose another menu in General settings first.",
        )
        return redirect("site_admin:menu_edit", menu_id=menu.id)
    menu.delete()
    messages.success(request, "Menu deleted.")
    return redirect("site_admin:menu_list")


@require_http_methods(["GET"])
def redirect_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    redirects = Redirect.objects.order_by("from_path", "id")
    return render(
        request,
        "site_admin/redirects/index.html",
        {
            "redirects": redirects,
        },
    )


@require_http_methods(["GET", "POST"])
def redirect_edit(request, redirect_id=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    redirect_obj = None
    if redirect_id is not None:
        redirect_obj = get_object_or_404(Redirect, pk=redirect_id)

    initial = {}
    if redirect_obj is None:
        from_path = request.GET.get("from")
        to_path = request.GET.get("to")
        if from_path:
            initial["from_path"] = from_path
        if to_path:
            initial["to_path"] = to_path
    if request.method == "POST":
        form = RedirectForm(request.POST, instance=redirect_obj)
        if form.is_valid():
            redirect_obj = form.save()
            messages.success(request, "Redirect saved.")
            return redirect("site_admin:redirect_edit", redirect_id=redirect_obj.id)
    else:
        form = RedirectForm(instance=redirect_obj, initial=initial)
    form.fields["to_path"].widget.attrs["list"] = "redirect-path-options"
    path_suggestions = _redirect_path_suggestions()

    return render(
        request,
        "site_admin/redirects/edit.html",
        {
            "form": form,
            "redirect_obj": redirect_obj,
            "path_suggestions": path_suggestions,
        },
    )


@require_POST
def redirect_delete(request, redirect_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    redirect_obj = get_object_or_404(Redirect, pk=redirect_id)
    redirect_obj.delete()
    return redirect("site_admin:redirect_list")


def _filtered_pages(request):
    form = PageFilterForm(request.GET)
    pages = Page.objects.order_by("-published_on", "-id")
    if form.is_valid():
        query = form.cleaned_data.get("q")
        if query:
            pages = pages.filter(
                Q(title__icontains=query)
                | Q(slug__icontains=query)
                | Q(content__icontains=query)
            )
    return form, pages


@require_http_methods(["GET"])
def page_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    filter_form, pages = _filtered_pages(request)
    paginator = Paginator(pages, 20)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "filter_form": filter_form,
        "page_obj": page_obj,
        "paginator": paginator,
        "base_query": _strip_page_query(request),
    }

    if request.headers.get("HX-Request"):
        return render(request, "site_admin/pages/_list.html", context)

    return render(request, "site_admin/pages/index.html", context)


@require_POST
def page_delete(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    page = get_object_or_404(Page, slug=slug)
    page.delete()
    return redirect("site_admin:page_list")


def _filtered_posts(request):
    form = PostFilterForm(request.GET)
    posts = Post.objects.select_related("project").order_by("-published_on", "-id")
    if form.is_valid():
        query = form.cleaned_data.get("q")
        kind = form.cleaned_data.get("kind")
        status = form.cleaned_data.get("status")
        if query:
            posts = posts.filter(
                Q(title__icontains=query)
                | Q(slug__icontains=query)
                | Q(content__icontains=query)
            )
        if kind:
            posts = posts.filter(kind=kind)
        if status == "draft":
            posts = posts.filter(published_on__isnull=True, deleted=False)
        elif status == "scheduled":
            posts = posts.filter(published_on__gt=timezone.now(), deleted=False)
        elif status == "published":
            posts = posts.filter(published_on__lte=timezone.now(), deleted=False)
        elif status == "deleted":
            posts = posts.filter(deleted=True)
        else:
            posts = posts.filter(deleted=False)
    return form, posts


@require_http_methods(["GET"])
def post_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    filter_form, posts = _filtered_posts(request)
    paginator = Paginator(posts, 20)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "filter_form": filter_form,
        "page_obj": page_obj,
        "paginator": paginator,
        "base_query": _strip_page_query(request),
        "current_status": request.GET.get("status", ""),
        "status_counts": {
            "all": Post.objects.filter(deleted=False).count(),
            "draft": Post.objects.filter(deleted=False, published_on__isnull=True).count(),
            "scheduled": Post.objects.filter(
                deleted=False, published_on__gt=timezone.now()
            ).count(),
            "published": Post.objects.filter(
                deleted=False, published_on__lte=timezone.now()
            ).count(),
            "deleted": Post.objects.filter(deleted=True).count(),
        },
    }

    if request.headers.get("HX-Request"):
        return render(request, "site_admin/posts/_list.html", context)

    return render(request, "site_admin/posts/index.html", context)


@require_POST
def post_bulk_action(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    try:
        post_ids = {int(value) for value in request.POST.getlist("post_ids")}
    except (TypeError, ValueError):
        post_ids = set()
    action = request.POST.get("action", "")
    posts = Post.objects.filter(id__in=post_ids)

    if not post_ids:
        messages.warning(request, "Select at least one post.")
    elif action == "draft":
        actor = _admin_actor(request)
        targets = list(posts.filter(deleted=False))
        for post in targets:
            content_service.set_status(actor, post, content_service.DRAFT)
        messages.success(request, f"Moved {len(targets)} post(s) to drafts.")
    elif action == "remove":
        actor = _admin_actor(request)
        targets = list(posts.filter(deleted=False))
        for post in targets:
            content_service.delete_post(actor, post)
        messages.success(request, f"Removed {len(targets)} post(s) from the site.")
    elif action == "restore":
        actor = _admin_actor(request)
        targets = list(posts.filter(deleted=True))
        for post in targets:
            content_service.undelete_post(actor, post)
        messages.success(request, f"Restored {len(targets)} post(s).")
    else:
        messages.error(request, "Choose a valid bulk action.")

    return_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        return_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ) or not return_url.startswith(reverse("site_admin:post_list")):
        return_url = reverse("site_admin:post_list")
    return redirect(return_url)


def _filtered_webmentions(request, data=None):
    form = WebmentionFilterForm(data or request.GET or None)
    webmentions = Webmention.objects.select_related("target_post").order_by("-created_at", "-id")
    if form.is_valid():
        query = form.cleaned_data.get("q")
        status = form.cleaned_data.get("status")
        direction = form.cleaned_data.get("direction")
        mention_type = form.cleaned_data.get("mention_type")
        if query:
            webmentions = webmentions.filter(
                Q(source__icontains=query) | Q(target__icontains=query)
            )
        if status:
            webmentions = webmentions.filter(status=status)
        if direction:
            webmentions = _filter_webmentions_by_direction(webmentions, direction, request)
        if mention_type:
            webmentions = webmentions.filter(mention_type=mention_type)
    return form, webmentions


def _filtered_error_logs(request):
    data = request.GET.copy() if request.GET else None
    if data is not None and data.get("type") and not data.get("source"):
        data["source"] = data.get("type")
    form = ErrorLogFilterForm(data or None)
    logs = RequestErrorLog.objects.order_by("-created_at", "-id")
    if form.is_valid():
        query = form.cleaned_data.get("q")
        status_code = form.cleaned_data.get("status_code")
        source = form.cleaned_data.get("source")
        if query:
            logs = logs.filter(
                Q(path__icontains=query)
                | Q(error__icontains=query)
                | Q(request_body__icontains=query)
                | Q(response_body__icontains=query)
            )
        if status_code:
            logs = logs.filter(status_code=int(status_code))
        if source:
            logs = logs.filter(source=source)
    return form, logs


@require_http_methods(["GET"])
def webmention_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    data = request.GET.copy()
    direction = data.get("direction") or "incoming"
    if "direction" not in data:
        data["direction"] = direction
    filter_form, webmentions = _filtered_webmentions(request, data)
    if filter_form.is_valid():
        direction = filter_form.cleaned_data.get("direction") or direction
    paginator = Paginator(webmentions, 20)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "filter_form": filter_form,
        "page_obj": page_obj,
        "paginator": paginator,
        "base_query": urlencode({key: value for key, value in data.items() if key != "page"}),
        "endpoint_url": request.build_absolute_uri(reverse("webmention-endpoint")),
        "direction": direction,
    }

    if request.headers.get("HX-Request"):
        return render(request, "site_admin/webmentions/_list.html", context)

    return render(request, "site_admin/webmentions/index.html", context)


@require_http_methods(["GET"])
def error_log_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    if not settings_obj.developer_tools_enabled:
        messages.warning(request, "Enable developer tools to access error logs.")
        return redirect("site_admin:site_settings")

    filter_form, logs = _filtered_error_logs(request)
    paginator = Paginator(logs, 20)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "filter_form": filter_form,
        "page_obj": page_obj,
        "paginator": paginator,
        "base_query": _strip_page_query(request),
        "endpoint_urls": [
            ("Micropub", request.build_absolute_uri(reverse("micropub-endpoint"))),
            ("IndieAuth Authorization", request.build_absolute_uri(reverse("indieauth-authorize"))),
            ("IndieAuth Token", request.build_absolute_uri(reverse("indieauth-token"))),
            ("IndieAuth Introspection", request.build_absolute_uri(reverse("indieauth-introspect"))),
            ("IndieAuth Userinfo", request.build_absolute_uri(reverse("indieauth-userinfo"))),
        ],
    }

    if request.headers.get("HX-Request"):
        return render(request, "site_admin/settings/errors/_list.html", context)

    return render(request, "site_admin/settings/errors/index.html", context)


@require_http_methods(["GET"])
def error_log_detail(request, log_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    if not settings_obj.developer_tools_enabled:
        messages.warning(request, "Enable developer tools to access error logs.")
        return redirect("site_admin:site_settings")

    log_entry = get_object_or_404(RequestErrorLog, pk=log_id)
    headers_text = json.dumps(log_entry.request_headers or {}, indent=2, sort_keys=True)
    query_text = json.dumps(log_entry.request_query or {}, indent=2, sort_keys=True)
    return render(
        request,
        "site_admin/settings/errors/detail.html",
        {
            "log": log_entry,
            "headers_text": headers_text,
            "query_text": query_text,
        },
    )


@require_http_methods(["GET"])
def mcp_activity_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    logs = McpRequestLog.objects.select_related("token").order_by("-created_at", "-id")
    status = request.GET.get("status", "")
    tool = (request.GET.get("tool") or "").strip()
    valid_status = {choice for choice, _label in McpRequestLog.STATUS_CHOICES}
    if status in valid_status:
        logs = logs.filter(status=status)
    else:
        status = ""
    if tool:
        logs = logs.filter(tool=tool)

    paginator = Paginator(logs, 20)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "page_obj": page_obj,
        "paginator": paginator,
        "base_query": _strip_page_query(request),
        "status": status,
        "tool": tool,
        "statuses": McpRequestLog.STATUS_CHOICES,
        "retention_days": McpRequestLog.RETENTION_DAYS,
    }
    if request.headers.get("HX-Request"):
        return render(request, "site_admin/settings/agent_activity/_list.html", context)
    return render(request, "site_admin/settings/agent_activity/index.html", context)


@require_http_methods(["GET"])
def mcp_activity_detail(request, log_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    log = get_object_or_404(McpRequestLog.objects.select_related("token"), pk=log_id)
    return render(
        request,
        "site_admin/settings/agent_activity/detail.html",
        {
            "log": log,
            "arguments_text": json.dumps(log.arguments or {}, indent=2, sort_keys=True),
            "retention_days": McpRequestLog.RETENTION_DAYS,
        },
    )


@require_http_methods(["GET"])
def micropub_error_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    if not settings_obj.developer_tools_enabled:
        messages.warning(request, "Enable developer tools to access error logs.")
        return redirect("site_admin:site_settings")

    query = request.GET.copy()
    query["type"] = RequestErrorLog.SOURCE_MICROPUB
    target = reverse("site_admin:error_log_list")
    if query:
        target = f"{target}?{query.urlencode()}"
    return redirect(target)


@require_http_methods(["GET"])
def indieauth_error_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    if not settings_obj.developer_tools_enabled:
        messages.warning(request, "Enable developer tools to access error logs.")
        return redirect("site_admin:site_settings")

    query = request.GET.copy()
    query["type"] = RequestErrorLog.SOURCE_INDIEAUTH
    target = reverse("site_admin:error_log_list")
    if query:
        target = f"{target}?{query.urlencode()}"
    return redirect(target)


@require_http_methods(["GET"])
def micropub_error_detail(request, log_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    log_entry = get_object_or_404(MicropubRequestLog, pk=log_id)
    headers_text = json.dumps(log_entry.request_headers or {}, indent=2, sort_keys=True)
    query_text = json.dumps(log_entry.request_query or {}, indent=2, sort_keys=True)
    return render(
        request,
        "site_admin/micropub_errors/detail.html",
        {
            "log": log_entry,
            "headers_text": headers_text,
            "query_text": query_text,
        },
    )


@require_http_methods(["GET"])
def indieauth_error_detail(request, log_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    log_entry = get_object_or_404(IndieAuthRequestLog, pk=log_id)
    headers_text = json.dumps(log_entry.request_headers or {}, indent=2, sort_keys=True)
    query_text = json.dumps(log_entry.request_query or {}, indent=2, sort_keys=True)
    return render(
        request,
        "site_admin/indieauth_errors/detail.html",
        {
            "log": log_entry,
            "headers_text": headers_text,
            "query_text": query_text,
        },
    )


@require_http_methods(["GET", "POST"])
def indieauth_settings(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    token_form = PersonalTokenForm()
    new_token = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create_personal_token":
            token_form = PersonalTokenForm(request.POST)
            if token_form.is_valid():
                days = token_form.cleaned_data["expires_in_days"]
                _, new_token = mint_personal_token(
                    request.user,
                    name=token_form.cleaned_data["name"],
                    scopes=token_form.cleaned_data["scopes"],
                    me=request.build_absolute_uri("/"),
                    expires_in=timezone.timedelta(days=int(days)) if days else None,
                )
                # Shown once in this response and never stored, so no redirect.
                token_form = PersonalTokenForm()
        if action == "revoke_token":
            token_id = request.POST.get("token_id")
            token = get_object_or_404(IndieAuthAccessToken, pk=token_id)
            if token.revoke():
                messages.success(request, "Access token revoked.")
            else:
                messages.info(request, "Access token is already revoked.")
            return redirect("site_admin:indieauth_settings")
        if action == "delete_client":
            client_pk = request.POST.get("client_pk")
            client = get_object_or_404(IndieAuthClient, pk=client_pk)
            token_updates = IndieAuthAccessToken.objects.filter(
                client_id=client.client_id
            ).revoke()
            consent_deletes, _ = IndieAuthConsent.objects.filter(
                client_id=client.client_id
            ).delete()
            code_deletes, _ = IndieAuthAuthorizationCode.objects.filter(
                client_id=client.client_id
            ).delete()
            client.delete()
            messages.success(
                request,
                (
                    "Client removed. "
                    f"Revoked {token_updates} token(s), "
                    f"deleted {consent_deletes} consent(s), "
                    f"deleted {code_deletes} authorization code(s)."
                ),
            )
            return redirect("site_admin:indieauth_settings")

    data = request.GET.copy() if request.GET else None
    if data is not None and not data.get("status"):
        if data.get("revoked"):
            data["status"] = "revoked"
        elif data.get("active"):
            data["status"] = "active"
    filter_form = IndieAuthFilterForm(data or None)

    clients = IndieAuthClient.objects.all().order_by("name", "client_id")
    tokens = IndieAuthAccessToken.objects.select_related("user").order_by(
        "-created_at", "-id"
    )
    if filter_form.is_valid():
        query = filter_form.cleaned_data.get("q")
        client_id = filter_form.cleaned_data.get("client_id")
        me = filter_form.cleaned_data.get("me")
        user = filter_form.cleaned_data.get("user")
        scope = filter_form.cleaned_data.get("scope")
        status = filter_form.cleaned_data.get("status")

        if query:
            clients = clients.filter(
                Q(client_id__icontains=query) | Q(name__icontains=query)
            )
            tokens = tokens.filter(
                Q(client_id__icontains=query)
                | Q(me__icontains=query)
                | Q(scope__icontains=query)
                | Q(user__username__icontains=query)
                | Q(user__email__icontains=query)
            )
        if client_id:
            clients = clients.filter(client_id__icontains=client_id)
            tokens = tokens.filter(client_id__icontains=client_id)
        if me:
            tokens = tokens.filter(me__icontains=me)
        if user:
            tokens = tokens.filter(
                Q(user__username__icontains=user)
                | Q(user__email__icontains=user)
                | Q(user__first_name__icontains=user)
                | Q(user__last_name__icontains=user)
            )
        if scope:
            tokens = tokens.filter(scope__icontains=scope)
        if status == "active":
            tokens = tokens.unrevoked()
        elif status == "revoked":
            tokens = tokens.revoked()

    clients_paginator = Paginator(clients, 20)
    tokens_paginator = Paginator(tokens, 20)

    clients_page_number = request.GET.get("clients_page")
    tokens_page_number = request.GET.get("tokens_page")
    try:
        clients_page_obj = clients_paginator.page(clients_page_number)
    except PageNotAnInteger:
        clients_page_obj = clients_paginator.page(1)
    except EmptyPage:
        clients_page_obj = clients_paginator.page(clients_paginator.num_pages)

    try:
        tokens_page_obj = tokens_paginator.page(tokens_page_number)
    except PageNotAnInteger:
        tokens_page_obj = tokens_paginator.page(1)
    except EmptyPage:
        tokens_page_obj = tokens_paginator.page(tokens_paginator.num_pages)

    for token in tokens_page_obj.object_list:
        token.redacted_hash = _redact_token_hash(token.token_hash)

    context = {
        "filter_form": filter_form,
        "token_form": token_form,
        "new_token": new_token,
        "mcp_url": request.build_absolute_uri("/mcp"),
        "mcp_enabled": getattr(settings, "MCP_ENABLED", False),
        "clients_page_obj": clients_page_obj,
        "clients_paginator": clients_paginator,
        "tokens_page_obj": tokens_page_obj,
        "tokens_paginator": tokens_paginator,
        "clients_base_query": _strip_query_param(request, "clients_page"),
        "tokens_base_query": _strip_query_param(request, "tokens_page"),
        "clients_count": IndieAuthClient.objects.count(),
        "active_tokens_count": IndieAuthAccessToken.objects.unrevoked().count(),
        "revoked_tokens_count": IndieAuthAccessToken.objects.revoked().count(),
    }

    return render(request, "site_admin/settings/indieauth/index.html", context)


@require_http_methods(["GET", "POST"])
def indieauth_client_detail(request, client_pk):
    guard = _staff_guard(request)
    if guard:
        return guard

    client = get_object_or_404(IndieAuthClient, pk=client_pk)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "revoke_token":
            token_id = request.POST.get("token_id")
            token = get_object_or_404(IndieAuthAccessToken, pk=token_id)
            if token.revoke():
                messages.success(request, "Access token revoked.")
            else:
                messages.info(request, "Access token is already revoked.")
            return redirect("site_admin:indieauth_client_detail", client_pk=client_pk)
        if action == "delete_client":
            token_updates = IndieAuthAccessToken.objects.filter(
                client_id=client.client_id
            ).revoke()
            consent_deletes, _ = IndieAuthConsent.objects.filter(
                client_id=client.client_id
            ).delete()
            code_deletes, _ = IndieAuthAuthorizationCode.objects.filter(
                client_id=client.client_id
            ).delete()
            client.delete()
            messages.success(
                request,
                (
                    "Client removed. "
                    f"Revoked {token_updates} token(s), "
                    f"deleted {consent_deletes} consent(s), "
                    f"deleted {code_deletes} authorization code(s)."
                ),
            )
            return redirect("site_admin:indieauth_settings")

    tokens = (
        IndieAuthAccessToken.objects.filter(client_id=client.client_id)
        .select_related("user")
        .order_by("-created_at", "-id")
    )
    consents = (
        IndieAuthConsent.objects.filter(client_id=client.client_id)
        .select_related("user")
        .order_by("-last_used_at", "-created_at", "-id")
    )
    for token in tokens:
        token.redacted_hash = _redact_token_hash(token.token_hash)

    return render(
        request,
        "site_admin/settings/indieauth/client_detail.html",
        {
            "client": client,
            "tokens": tokens,
            "consents": consents,
        },
    )


@require_http_methods(["GET", "POST"])
def indieauth_client_create(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    if request.method == "POST":
        form = IndieAuthClientForm(request.POST)
        if form.is_valid():
            client = form.save()
            messages.success(request, f"Client \"{client}\" registered.")
            return redirect(
                "site_admin:indieauth_client_detail", client_pk=client.pk
            )
    else:
        form = IndieAuthClientForm()

    return render(
        request,
        "site_admin/settings/indieauth/client_form.html",
        {"form": form, "is_edit": False},
    )


@require_http_methods(["GET", "POST"])
def indieauth_client_edit(request, client_pk):
    guard = _staff_guard(request)
    if guard:
        return guard

    client = get_object_or_404(IndieAuthClient, pk=client_pk)

    if request.method == "POST":
        form = IndieAuthClientForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(request, f"Client \"{client}\" updated.")
            return redirect(
                "site_admin:indieauth_client_detail", client_pk=client.pk
            )
    else:
        form = IndieAuthClientForm(instance=client)

    return render(
        request,
        "site_admin/settings/indieauth/client_form.html",
        {"form": form, "client": client, "is_edit": True},
    )


@require_http_methods(["GET", "POST"])
def webmention_create(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    if request.method == "POST":
        form = WebmentionCreateForm(request.POST)
        if form.is_valid():
            logger.info(
                "Webmention send requested",
                extra={
                    "webmention_source": form.cleaned_data["source"],
                    "webmention_target": form.cleaned_data["target"],
                    "webmention_type": form.cleaned_data["mention_type"],
                },
            )
            try:
                mention = send_webmention(
                    form.cleaned_data["source"],
                    form.cleaned_data["target"],
                    mention_type=form.cleaned_data["mention_type"],
                )
            except Exception:
                logger.exception(
                    "Webmention send crashed",
                    extra={
                        "webmention_source": form.cleaned_data["source"],
                        "webmention_target": form.cleaned_data["target"],
                        "webmention_type": form.cleaned_data["mention_type"],
                    },
                )
                raise
            if mention.status == Webmention.ACCEPTED:
                messages.success(request, "Webmention sent successfully.")
            elif mention.status == Webmention.PENDING:
                messages.warning(
                    request,
                    "Webmention accepted for processing and is still pending.",
                )
            elif mention.status == Webmention.TIMED_OUT:
                messages.warning(
                    request,
                    "Webmention request timed out. You can retry it later.",
                )
            else:
                messages.error(
                    request,
                    "Webmention was rejected by the target endpoint.",
                )
            return redirect("site_admin:webmention_detail", mention_id=mention.id)
        logger.info(
            "Webmention form invalid",
            extra={
                "webmention_errors": form.errors.as_json(),
                "webmention_post": request.POST.dict(),
            },
        )
    else:
        form = WebmentionCreateForm()

    return render(
        request,
        "site_admin/webmentions/new.html",
        {
            "form": form,
            "endpoint_url": request.build_absolute_uri(reverse("webmention-endpoint")),
        },
    )


@require_http_methods(["GET"])
def webmention_detail(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    can_resend = mention.can_resend and _is_local_url(mention.source, request)
    can_delete = mention.can_delete
    can_moderate = mention.can_moderate and _is_local_url(mention.target, request)
    return render(
        request,
        "site_admin/webmentions/detail.html",
        {
            "mention": mention,
            "can_resend": can_resend,
            "can_delete": can_delete,
            "can_moderate": can_moderate,
        },
    )


@require_POST
def webmention_resend(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    if not mention.can_resend:
        messages.error(request, "Only pending or timed-out webmentions can be resent.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    if not _is_local_url(mention.source, request):
        messages.error(request, "Only webmentions sourced from this site can be resent.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)

    resend_webmention(mention)
    if mention.status == Webmention.ACCEPTED:
        messages.success(request, "Webmention resent successfully.")
    elif mention.status == Webmention.PENDING:
        messages.warning(request, "Webmention is still pending after resend.")
    elif mention.status == Webmention.TIMED_OUT:
        messages.warning(request, "Webmention resend timed out.")
    else:
        messages.error(request, "Webmention resend was rejected.")
    return redirect("site_admin:webmention_detail", mention_id=mention.id)


@require_POST
def webmention_delete(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    if not mention.can_delete:
        messages.error(request, "Only rejected incoming webmentions can be deleted.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    mention.delete()
    messages.success(request, "Webmention deleted.")
    return redirect("site_admin:webmention_list")


@require_POST
def webmention_approve(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    if not mention.is_incoming:
        messages.error(request, "Cannot approve outgoing webmentions.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    if not mention.can_moderate:
        messages.error(request, "Only pending webmentions can be approved.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    mention.accept()
    messages.success(request, "Webmention approved.")
    return redirect("site_admin:webmention_detail", mention_id=mention.id)


@require_POST
def webmention_reject(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    if not mention.is_incoming:
        messages.error(request, "Cannot reject outgoing webmentions.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    if not mention.can_moderate:
        messages.error(request, "Only pending webmentions can be rejected.")
        return redirect("site_admin:webmention_detail", mention_id=mention.id)
    mention.reject()
    messages.success(request, "Webmention rejected.")
    return redirect("site_admin:webmention_detail", mention_id=mention.id)


@require_http_methods(["GET"])
def file_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    current_kind = request.GET.get("kind", "")
    if current_kind not in {"", File.IMAGE, File.DOC, File.VIDEO}:
        current_kind = ""
    query = request.GET.get("q", "").strip()
    files = File.objects.annotate(
        attachment_count=Count("attachments", distinct=True),
        profile_count=Count("hcard_photos", distinct=True),
        logo_count=Count("project_logos", distinct=True),
    ).order_by("-created_at", "-id")
    if current_kind:
        files = files.filter(kind=current_kind)
    if query:
        files = files.filter(
            Q(file__icontains=query)
            | Q(alt_text__icontains=query)
            | Q(caption__icontains=query)
            | Q(owner__username__icontains=query)
        )
    paginator = Paginator(files, 24)
    page_number = request.GET.get("page")
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    return render(
        request,
        "site_admin/files/index.html",
        {
            "page_obj": page_obj,
            "paginator": paginator,
            "base_query": _strip_page_query(request),
            "current_kind": current_kind,
            "query": query,
            "kind_counts": {
                "all": File.objects.count(),
                "image": File.objects.filter(kind=File.IMAGE).count(),
                "doc": File.objects.filter(kind=File.DOC).count(),
                "video": File.objects.filter(kind=File.VIDEO).count(),
            },
        },
    )


def _safe_file_list_url(request):
    return_url = request.POST.get("next") or request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(
        return_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ) or not return_url.startswith(reverse("site_admin:file_list")):
        return reverse("site_admin:file_list")
    return return_url


@require_http_methods(["GET", "POST"])
def file_create(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    if request.method == "POST":
        form = FileForm(request.POST, request.FILES)
        if form.is_valid():
            asset = form.save(commit=False)
            if not asset.owner_id:
                asset.owner = request.user
            asset.save()
            messages.success(request, "File uploaded.")
            edit_url = reverse("site_admin:file_edit", kwargs={"file_id": asset.id})
            return redirect(f"{edit_url}?{urlencode({'next': _safe_file_list_url(request)})}")
    else:
        form = FileForm(initial={"owner": request.user})

    return render(
        request,
        "site_admin/files/new.html",
        {
            "form": form,
            "file_list_url": _safe_file_list_url(request),
        },
    )


@require_http_methods(["GET", "POST"])
def file_edit(request, file_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    asset = get_object_or_404(File, pk=file_id)

    if request.method == "POST":
        form = FileForm(request.POST, request.FILES, instance=asset)
        form.fields["kind"].disabled = True
        form.fields["file"].disabled = True
        if form.is_valid():
            form.save()
            messages.success(request, "File updated.")
            edit_url = reverse("site_admin:file_edit", kwargs={"file_id": asset.id})
            return redirect(f"{edit_url}?{urlencode({'next': _safe_file_list_url(request)})}")
    else:
        form = FileForm(instance=asset)
        form.fields["kind"].disabled = True
        form.fields["file"].disabled = True

    file_list_url = _safe_file_list_url(request)

    return render(
        request,
        "site_admin/files/edit.html",
        {
            "form": form,
            "asset": asset,
            "usage_items": _file_usage_items(asset, request=request),
            "file_list_url": file_list_url,
        },
    )


@require_http_methods(["GET", "POST"])
def file_delete(request, file_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    asset = get_object_or_404(File, pk=file_id)
    in_use_message = asset.in_use_message()
    can_delete = not in_use_message
    usage_items = _file_usage_items(asset, request=request)

    if request.method == "POST":
        if not can_delete:
            return render(
                request,
                "site_admin/files/delete.html",
                {
                    "asset": asset,
                    "can_delete": can_delete,
                    "in_use_message": in_use_message,
                    "usage_items": usage_items,
                    "file_list_url": _safe_file_list_url(request),
                },
                status=409,
            )
        asset.delete()
        return redirect(_safe_file_list_url(request))

    return render(
        request,
        "site_admin/files/delete.html",
        {
            "asset": asset,
            "can_delete": can_delete,
            "in_use_message": in_use_message,
            "usage_items": usage_items,
            "file_list_url": _safe_file_list_url(request),
        },
    )


def _admin_actor(request):
    return content_service.Actor(
        user=request.user,
        source="admin",
        base_url=request.build_absolute_uri("/").rstrip("/"),
    )


@require_POST
def post_permanent_delete(request, slug):
    guard = _staff_guard(request)
    if guard:
        return guard

    post = get_object_or_404(Post, slug=slug)
    post.delete()
    return redirect("site_admin:post_list")


@require_http_methods(["GET", "POST"])
def site_settings(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    settings_obj = SiteConfiguration.get_solo()
    if request.method == "POST":
        form = SiteConfigurationForm(request.POST, instance=settings_obj)
        if form.is_valid():
            form.save()
            messages.success(request, "Settings saved.")
            return redirect("site_admin:site_settings")
    else:
        form = SiteConfigurationForm(instance=settings_obj)

    return render(
        request,
        "site_admin/settings/edit.html",
        {
            "form": form,
            "settings_obj": settings_obj,
        },
    )


@require_http_methods(["GET", "POST"])
def profile_edit(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    hcard = HCard.objects.filter(user=request.user).order_by("pk").first()
    parent_instance = hcard or HCard(user=request.user)
    existing_meta = None
    uploaded_meta = None
    existing_remove_ids = None

    if request.method == "POST":
        form = HCardForm(request.POST, instance=parent_instance)
        url_formset = HCardUrlFormSet(
            request.POST,
            instance=parent_instance,
            prefix="urls",
        )
        email_formset = HCardEmailFormSet(
            request.POST,
            instance=parent_instance,
            prefix="emails",
        )
        existing_meta = _parse_positioned_ids(
            request.POST.getlist("existing_ids"),
            request.POST.getlist("existing_positions"),
        )
        uploaded_meta = _parse_positioned_ids(
            request.POST.getlist("uploaded_ids"),
            request.POST.getlist("uploaded_positions"),
        )
        existing_remove_ids = set()
        for raw_id in request.POST.getlist("existing_remove_ids"):
            try:
                existing_remove_ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue
        if form.is_valid() and url_formset.is_valid() and email_formset.is_valid():
            try:
                with transaction.atomic():
                    hcard = form.save(commit=False)
                    if not hcard.user_id:
                        hcard.user = request.user
                    hcard.save()
                    parent_instance = hcard
                    url_formset.instance = hcard
                    url_formset.save()
                    email_formset.instance = hcard
                    email_formset.save()
                    _sync_profile_photos(
                        request=request,
                        hcard=hcard,
                        existing_meta=existing_meta,
                        existing_remove_ids=existing_remove_ids,
                        uploaded_meta=uploaded_meta,
                    )
            except Exception:
                logger.exception("Profile save failed for user %s", request.user.pk)
                form.add_error(
                    None,
                    "Unable to save your profile right now. Please try again.",
                )
            else:
                messages.success(request, "Profile saved.")
                return redirect("site_admin:profile_edit")
        elif not form.non_field_errors():
            form.add_error(None, "Please correct the errors below and try again.")
    else:
        initial = {}
        if not parent_instance.uid:
            initial["uid"] = request.build_absolute_uri("/")
        form = HCardForm(instance=parent_instance, initial=initial)
        url_formset = HCardUrlFormSet(instance=parent_instance, prefix="urls")
        email_formset = HCardEmailFormSet(instance=parent_instance, prefix="emails")

    return render(
        request,
        "site_admin/profile/edit.html",
        {
            "form": form,
            "url_formset": url_formset,
            "email_formset": email_formset,
            "existing_photos_json": json.dumps(
                _build_profile_photo_items(
                    request=request,
                    hcard=parent_instance,
                    existing_meta=existing_meta if request.method == "POST" else None,
                    existing_remove_ids=existing_remove_ids if request.method == "POST" else None,
                    uploaded_meta=uploaded_meta if request.method == "POST" else None,
                )
            ),
            "photo_upload_url": reverse("site_admin:profile_upload_photo"),
            "photo_delete_url": reverse("site_admin:profile_delete_photo"),
        },
    )


@require_POST
def profile_url_delete(request, url_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    url = get_object_or_404(HCardUrl, pk=url_id, hcard__user=request.user)
    url.delete()
    return HttpResponse("")


@require_POST
def profile_email_delete(request, email_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    email = get_object_or_404(HCardEmail, pk=email_id, hcard__user=request.user)
    email.delete()
    return HttpResponse("")


@require_POST
def profile_upload_photo(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    upload = request.FILES.get("photo")
    if not upload:
        return JsonResponse({"error": "No file provided."}, status=400)

    asset = File.objects.create(kind=File.IMAGE, file=upload, owner=request.user)
    return JsonResponse({"id": asset.id, "url": asset.file.url})


@require_POST
def profile_delete_photo(request):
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


# ---------------------------------------------------------------------------
# Mastodon
# ---------------------------------------------------------------------------

@require_GET
def mastodon_settings(request):
    """Mastodon settings page. Shows connection status."""
    guard = _staff_guard(request)
    if guard:
        return guard

    return render(request, "site_admin/mastodon/settings.html", {"account": MastodonAccount.get_active()})


@require_POST
def mastodon_disconnect(request):
    """Revoke access token and remove the active MastodonAccount."""
    guard = _staff_guard(request)
    if guard:
        return guard

    account = MastodonAccount.get_active()
    if account:
        try:
            from mastodon_integration.client import get_client
            client = get_client(account)
            client.revoke_access_token()
        except Exception:
            pass  # Revocation is best-effort; always remove the local record
        account.delete()
        messages.success(request, "Mastodon account disconnected.")
    else:
        messages.info(request, "No active Mastodon account to disconnect.")

    return redirect("site_admin:mastodon_settings")


def _parse_date_to_epoch(value: str):
    if not value:
        return None
    try:
        from datetime import datetime, timezone as dt_timezone
        dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt_timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


@require_http_methods(["GET", "POST"])
def strava_settings(request):
    """
    Strava settings page. Shows connection status, the auto-post toggle, and
    webhook enable/disable controls.
    """
    guard = _staff_guard(request)
    if guard:
        return guard

    account = StravaAccount.get_active()

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "save_settings" and account:
            account.auto_post_enabled = request.POST.get("auto_post_enabled") == "on"
            account.save(update_fields=["auto_post_enabled"])
            messages.success(request, "Strava settings saved.")
            return redirect("site_admin:strava_settings")

        if action == "enable_webhook" and account:
            import secrets

            from strava_integration import client as strava_client

            verify_token = secrets.token_urlsafe(24)
            callback_url = request.build_absolute_uri(reverse("strava_webhook"))

            # Strava verifies the subscription synchronously, GETing callback_url
            # with this verify_token, as part of the create call below — so it
            # must already be saved before we call create_push_subscription().
            account.webhook_verify_token = verify_token
            account.save(update_fields=["webhook_verify_token"])
            try:
                result = strava_client.create_push_subscription(callback_url, verify_token)
                account.webhook_subscription_id = str(result.get("id", ""))
                account.save(update_fields=["webhook_subscription_id"])
                messages.success(request, "Strava webhook enabled.")
            except Exception as exc:
                logger.exception("strava_settings: failed to create webhook subscription")
                messages.error(request, f"Could not enable webhook: {exc}")
            return redirect("site_admin:strava_settings")

        if action == "disable_webhook" and account and account.webhook_subscription_id:
            from strava_integration import client as strava_client

            try:
                strava_client.delete_push_subscription(account.webhook_subscription_id)
            except Exception:
                logger.exception("strava_settings: failed to delete webhook subscription")
            account.webhook_subscription_id = ""
            account.webhook_verify_token = ""
            account.save(update_fields=["webhook_subscription_id", "webhook_verify_token"])
            messages.success(request, "Strava webhook disabled.")
            return redirect("site_admin:strava_settings")

    return render(
        request,
        "site_admin/strava/settings.html",
        {"account": account},
    )


@require_POST
def strava_disconnect(request):
    """Revoke access token, delete the webhook subscription, and remove the active StravaAccount."""
    guard = _staff_guard(request)
    if guard:
        return guard

    from strava_integration import client as strava_client

    account = StravaAccount.get_active()
    if account:
        if account.webhook_subscription_id:
            try:
                strava_client.delete_push_subscription(account.webhook_subscription_id)
            except Exception:
                pass  # Best-effort; always remove the local record
        try:
            strava_client.revoke_access(account)
        except Exception:
            pass
        account.delete()
        messages.success(request, "Strava account disconnected.")
    else:
        messages.info(request, "No active Strava account to disconnect.")

    return redirect("site_admin:strava_settings")


@require_http_methods(["GET", "POST"])
def strava_import(request):
    """
    Historical import page: list/paginate the athlete's Strava activities and
    queue an idempotent import task for each one the user selects.
    """
    guard = _staff_guard(request)
    if guard:
        return guard

    account = StravaAccount.get_active()
    if not account:
        messages.error(request, "Connect a Strava account first.")
        return redirect("site_admin:strava_settings")

    if request.method == "POST":
        selected_ids = request.POST.getlist("activity_id")
        for activity_id in selected_ids:
            import_activity_task.delay(activity_id, skip_if_private=False)
        count = len(selected_ids)
        messages.success(
            request,
            f"Import queued for {count} activit{'y' if count == 1 else 'ies'}.",
        )
        return redirect("site_admin:strava_import")

    from strava_integration import client as strava_client

    try:
        page = int(request.GET.get("page", 1) or 1)
    except ValueError:
        page = 1
    after_raw = request.GET.get("after", "")
    before_raw = request.GET.get("before", "")

    kwargs = {"page": page, "per_page": 30}
    after_ts = _parse_date_to_epoch(after_raw)
    before_ts = _parse_date_to_epoch(before_raw)
    if after_ts:
        kwargs["after"] = after_ts
    if before_ts:
        kwargs["before"] = before_ts

    try:
        activities = strava_client.list_activities(account, **kwargs)
    except Exception as exc:
        logger.exception("strava_import: failed to list activities")
        messages.error(request, f"Could not fetch activities from Strava: {exc}")
        activities = []

    imported_ids = set(
        StravaActivity.objects.filter(
            strava_activity_id__in=[str(a.get("id")) for a in activities]
        ).values_list("strava_activity_id", flat=True)
    )
    for activity in activities:
        activity["imported"] = str(activity.get("id")) in imported_ids
        distance_m = activity.get("distance") or 0
        activity["distance_km"] = round(distance_m / 1000, 2)

    return render(
        request,
        "site_admin/strava/import.html",
        {
            "account": account,
            "activities": activities,
            "page": page,
            "after": after_raw,
            "before": before_raw,
            "has_next_page": len(activities) == 30,
        },
    )
