import json
import logging
from urllib.parse import urlencode
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.db import transaction
from django.db.models import Avg, Count, Max
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.forms import inlineformset_factory
from django.forms.models import BaseInlineFormSet
from django.views.decorators.http import require_http_methods, require_GET, require_POST

from blog import services as content_service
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

from files.models import File

from core.models import (
    HCard,
    HCardEmail,
    HCardPhoto,
    HCardUrl,
    Menu,
    MenuItem,
    Page,
    Redirect,
    SiteConfiguration,
)
from core.theme_pages import page_urls, url_for_page

from .forms import (
    HCardEmailForm,
    HCardForm,
    HCardUrlForm,
    MenuForm,
    MenuItemForm,
    RedirectForm,
    SiteConfigurationForm,
    UserAgentBotRuleForm,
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


def _admin_actor(request):
    return content_service.Actor(
        user=request.user,
        source="admin",
        base_url=request.build_absolute_uri("/").rstrip("/"),
    )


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
