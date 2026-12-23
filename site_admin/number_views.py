"""Numbers: how much the site is read, and which visitors are really bots."""

from datetime import timedelta
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Max
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from analytics.bot_detection import evaluate_user_agent_against_pattern, mark_false_positive, unmark_false_positive
from analytics.models import UserAgentBotRule, UserAgentFalsePositive, UserAgentIgnore, Visit
from analytics.numbers import report
from core.models import SiteConfiguration

from .forms import UserAgentBotRuleForm
from .responses import failed
from .views import _staff_guard

YEAR = 365


@require_GET
def numbers(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    config = SiteConfiguration.get_solo()
    kept = config.analytics_retention_days or YEAR
    longest = min(kept, YEAR)
    choices = [(days, f"{days} days") for days in (7, 30) if days < longest]
    choices.append((longest, "Year" if longest == YEAR else f"{longest} days"))
    chosen = request.GET.get("days", "30")
    days = next((days for days, _label in choices if str(days) == chosen), choices[min(1, len(choices) - 1)][0])
    own_hosts = [urlsplit(request.build_absolute_uri("/")).hostname, urlsplit(config.site_url).hostname]
    return render(
        request,
        "site_admin/numbers/index.html",
        {"report": report(days, own_hosts=own_hosts), "choices": choices, "days": days},
    )


SHOW = {"flagged": "filtered out", "counted": "counted as people", "ignored": "never recorded", "trusted": "always counted"}


@require_http_methods(["GET", "POST"])
def bot_list(request):
    """Browsers and bots by what they call themselves. A POST saves or tries the rule."""
    guard = _staff_guard(request)
    if guard:
        return guard

    rule = UserAgentBotRule.get_current()
    form = UserAgentBotRuleForm(request.POST or None, instance=rule)
    tried = request.POST.get("try", "").strip()
    result = None
    if request.method == "POST" and form.is_valid():
        if request.POST.get("action") == "try":
            result = bool(tried) and evaluate_user_agent_against_pattern(form.cleaned_data["pattern"], tried)
        else:
            form.save()
            messages.success(request, "Saved. It applies to visits from now on.")
            return redirect("site_admin:bot_list")

    show = request.GET.get("show")
    show = show if show in SHOW else "flagged"
    query = request.GET.get("q", "").strip()
    if show in ("ignored", "trusted"):
        model = UserAgentIgnore if show == "ignored" else UserAgentFalsePositive
        rows = model.objects.order_by("-created_at", "-pk").values("user_agent", "created_at")
    else:
        rows = (
            Visit.objects.tracked()
            .filter(started_at__gte=timezone.now() - timedelta(days=30), is_suspected_bot=show == "flagged")
            .exclude(user_agent="").order_by().values("user_agent")
            .annotate(count=Count("pk"), last=Max("started_at")).order_by("-count", "user_agent")
        )
    if query:
        rows = rows.filter(user_agent__icontains=query)
    pages_query = request.GET.copy()
    pages_query.pop("page", None)
    return render(
        request,
        "site_admin/numbers/bots.html",
        {
            "page": Paginator(rows, 50).get_page(request.GET.get("page")),
            "pages_query": pages_query.urlencode(),
            "show": show,
            "choices": SHOW.items(),
            "query": query,
            "form": form,
            "tried": tried,
            "result": result,
        },
    )


@require_POST
def bot_action(request):
    """Do one thing with every user agent that was ticked."""
    guard = _staff_guard(request)
    if guard:
        return guard

    agents = [agent for agent in request.POST.getlist("user_agent") if agent]
    if not agents:
        return failed(request, "Tick at least one first.", to="site_admin:bot_list")
    action = request.POST.get("action")
    count = f"{len(agents)} user agent{'' if len(agents) == 1 else 's'}"
    if action == "ignore":
        deleted = sum(UserAgentIgnore.ignore(agent)[1] for agent in agents)
        text = f"{count} won't be recorded any more. Deleted {deleted} visit{'' if deleted == 1 else 's'}."
    elif action == "unignore":
        UserAgentIgnore.objects.filter(user_agent__in=agents).delete()
        text = f"{count} will be recorded again."
    elif action == "trust":
        for agent in agents:
            mark_false_positive(agent)
        text = f"{count} always count as people now."
    elif action == "untrust":
        for agent in agents:
            unmark_false_positive(agent)
        text = f"The rule decides about {count} again."
    else:
        return failed(request, "Nothing was changed.", to="site_admin:bot_list")
    messages.success(request, text)
    return redirect("site_admin:bot_list")


@require_GET
def ignored_export(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    agents = UserAgentIgnore.objects.order_by("user_agent", "id").values_list("user_agent", flat=True)
    response = HttpResponse("\n".join(agents), content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="ignored-user-agents.txt"'
    return response
