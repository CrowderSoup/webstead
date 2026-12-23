"""Connections: what feeds the site, what can act on it, and whether it all works."""

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from analytics.numbers import broken_pages
from blog.models import PostRevision
from collectors.models import CollectorState, HiddenRepo
from collectors.social.tasks import collect_social
from core.models import RequestErrorLog, Theme
from core.theme_store import active_slug
from indieauth.models import (
    IndieAuthAccessToken,
    IndieAuthAuthorizationCode,
    IndieAuthClient,
    IndieAuthConsent,
)
from indieauth.tokens import mint_personal_token
from mastodon_integration.models import MastodonAccount
from mcp_server.models import McpRequestLog
from mcp_server.tools import load_tools
from micropub.models import Webmention
from micropub.tasks import resend_webmention_task
from micropub.webmention import resend_webmention, send_webmention
from projects.models import Project
from strava_integration.models import StravaAccount, StravaActivity
from strava_integration.tasks import import_activity_task, reconcile_strava_activities

from .forms import IndieAuthClientForm, PersonalTokenForm, WebmentionCreateForm
from .responses import done, failed
from .views import _staff_guard

logger = logging.getLogger(__name__)
UNUSED_AFTER = timedelta(days=90)
CAN = [
    (("read",), "read"),
    (("draft",), "write drafts"),
    (("create", "post"), "publish"),
    (("update",), "edit posts"),
    (("delete", "undelete"), "delete"),
    (("media",), "upload"),
    (("moderate",), "answer for you in the inbox"),
    (("analytics",), "see visitor numbers"),
    (("site",), "change pages and settings"),
    (("themes",), "change the theme"),
]


# The overview


def _sources(request):
    """Everything that can feed the site, as rows; ``on`` once it is set up."""
    states = {state.name: state for state in CollectorState.objects.all()}

    def health(*names):
        found = [states[name] for name in names if name in states]
        checked = max((state.last_success_at for state in found if state.last_success_at), default=None)
        return {"broken": any(state.last_error for state in found), "checked": checked}

    mastodon, strava = MastodonAccount.get_active(), StravaAccount.get_active()
    last_activity = StravaActivity.objects.aggregate(last=Max("started_at"))["last"] if strava else None
    repos = dict(
        Project.objects.public().exclude(repo_name="").order_by().values_list("forge").annotate(Count("pk"))
    )
    rows = [
        {
            "icon": "M", "name": "Mastodon", "on": bool(mastodon), "what": "Posts, plus likes and replies",
            "who": f"@{mastodon.username}" if mastodon else "", "url": reverse("site_admin:mastodon_settings"),
            **health("mastodon", "mastodon-notifications", "mastodon-reactions"),
        },
        {
            "icon": "B", "name": "Bluesky", "on": bool(settings.BLUESKY_HANDLE), "what": "Posts, plus likes and replies",
            "who": settings.BLUESKY_HANDLE, "setup": "Set BLUESKY_HANDLE on the server.",
            **health("bluesky", "bluesky-reactions"),
        },
        {
            "icon": "S", "name": "Strava", "on": bool(strava), "what": "Runs, hikes and goals",
            "who": strava.display_name if strava else "", "url": reverse("site_admin:strava_settings"),
            "last": last_activity, "last_what": "last activity", **health("strava"),
        },
    ]
    webhook = request.build_absolute_uri(reverse("forge_webhook"))
    for icon, name, forge, is_set, variables in (
        ("GH", "GitHub", "github", bool(settings.GITHUB_WEBHOOK_SECRET), "GITHUB_WEBHOOK_SECRET"),
        (
            "FJ", "Forgejo", "forgejo", bool(settings.FORGEJO_URL and settings.FORGEJO_WEBHOOK_SECRET),
            "FORGEJO_URL and FORGEJO_WEBHOOK_SECRET",
        ),
    ):
        state = health(f"{forge}-webhook")
        count = repos.get(forge, 0)
        rows.append(
            {
                "icon": icon, "name": name, "on": is_set, "what": "Commits, releases, digests",
                "who": f"{count} repo{'' if count == 1 else 's'}", "url": reverse("site_admin:project_list"),
                "action": "Projects", "last": state["checked"], "last_what": "last push", "broken": state["broken"],
                "webhook": webhook,
                "setup": f"Set {variables} on the server, then add a webhook for {webhook} with the same secret.",
            }
        )
    last = Webmention.objects.filter(is_incoming=True).aggregate(last=Max("created_at"))["last"]
    rows.append(
        {
            "icon": "@", "name": "Webmentions", "on": True, "what": "Links from other sites", "who": "",
            "url": reverse("site_admin:webmention_list"), "action": "All", "last": last, "last_what": "last one",
            "broken": False,
        }
    )
    return rows


def _can(scope):
    scopes = set(scope.split())
    can = [label for names, label in CAN if scopes.intersection(names)]
    if not can:
        return "Can only check who you are"
    return "Can " + (", ".join(can[:-1]) + f" and {can[-1]}" if len(can) > 1 else can[0])


def _apps():
    """Apps that can still get in, last used first. An app gets in with a live token,
    or with an approval it was told to remember."""
    names = {client.client_id: client for client in IndieAuthClient.objects.all()}
    apps = {}

    def add(key, used, scope, **more):
        app = apps.setdefault(key, {"used": used, "scopes": set(), "tokens": 0, **more})
        app["used"] = max(app["used"], used)
        app["scopes"].update(scope.split())
        return app

    for token in IndieAuthAccessToken.objects.live():
        used = token.last_used_at or token.created_at
        if token.is_personal:
            add(f"token-{token.pk}", used, token.scope, token=token, name=token.name or "A script")
        else:
            add(token.client_id, used, token.scope)["tokens"] += 1
    for consent in IndieAuthConsent.objects.all():
        add(consent.client_id, consent.last_used_at or consent.created_at, consent.granted_scope)
    now = timezone.now()
    for key, app in apps.items():
        client = names.get(key)
        app.setdefault("name", (client and client.name) or urlsplit(key).netloc or key)
        app |= {
            "client": client,
            "client_id": "" if app.get("token") else key,
            "can": _can(" ".join(app["scopes"])),
            "unused": now - app["used"] > UNUSED_AFTER,
        }
    return sorted(apps.values(), key=lambda app: app["used"], reverse=True)


def _agent_changes(limit):
    """What agents changed lately, newest first, each with a way to look or go back."""
    rows = []
    newest = {}
    for revision in (
        PostRevision.objects.filter(actor_source="mcp").select_related("post").defer("snapshot").order_by("-id")[:limit]
    ):
        post = revision.post
        if post.pk not in newest:
            newest[post.pk] = post.revisions.order_by("-id").values_list("pk", flat=True).first()
        verb = {
            "create": "Wrote", "update": "Edited", "status": "Published or unpublished", "delete": "Removed",
            "undelete": "Put back", "revert": "Went back on",
        }[revision.action]
        rows.append(
            {
                "when": revision.created_at, "text": verb, "post": post, "revision": revision,
                "undo": revision.pk == newest[post.pk] and revision.action != PostRevision.CREATE,
            }
        )
    posts = {"create_post", "update_post", "publish_post", "unpublish_post", "delete_post", "undelete_post", "revert_post"}
    changing = [
        name for name, tool in load_tools().items() if not tool.annotations.get("readOnlyHint") and name not in posts
    ]
    live = Theme.objects.filter(slug=active_slug()).select_related("published_revision").first()
    current = live and live.published_revision
    for log in (
        McpRequestLog.objects.filter(status=McpRequestLog.OK, tool__in=changing)
        .exclude(message__startswith="Nothing changed yet")
        .exclude(tool="create_theme_upload")[:limit]
    ):
        row = {"when": log.created_at, "text": log.message.split(". ")[0].rstrip("."), "by": log.client_name}
        ours = log.tool == "publish_theme" and current and current.published_at and current.number
        if ours and current.number > 1 and abs(log.created_at - current.published_at) < timedelta(minutes=1):
            row["theme"] = {"slug": live.slug, "number": current.number - 1, "published": current.pk}
        rows.append(row)
    return sorted(rows, key=lambda row: row["when"], reverse=True)[:limit]


@require_GET
def connections(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    sources = _sources(request)
    outgoing = dict(
        Webmention.objects.filter(is_incoming=False).order_by().values_list("status").annotate(Count("pk"))
    )
    apps = _apps()
    return render(
        request,
        "site_admin/connections/index.html",
        {
            "sources": [source for source in sources if source["on"]],
            "more_sources": [source for source in sources if not source["on"]],
            "delivered": outgoing.get(Webmention.ACCEPTED, 0) + outgoing.get(Webmention.PENDING, 0),
            "refused": outgoing.get(Webmention.REJECTED, 0),
            "timed_out": outgoing.get(Webmention.TIMED_OUT, 0),
            "apps": [app for app in apps if not app["unused"]],
            "unused_apps": [app for app in apps if app["unused"]],
            "problems": CollectorState.objects.exclude(last_error=""),
            "broken_pages": broken_pages(),
            "hidden_repos": HiddenRepo.objects.filter(project__is_public=True).select_related("project"),
            "failed_requests": RequestErrorLog.objects.filter(
                created_at__gte=timezone.now() - timedelta(days=7)
            ).count(),
            "changes": _agent_changes(6),
        },
    )


@require_POST
def check_now(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    try:
        collect_social.delay()
        reconcile_strava_activities.delay()
    except Exception:  # the queue is down
        logger.exception("Couldn't queue a check")
        return failed(request, "The background worker can't be reached.", to="site_admin:connections")
    return done(request, "Checking. Anything new shows up in a minute.", to="site_admin:connections")


# Webmentions

SHOW = {
    "incoming": ("coming in", Q(is_incoming=True)),
    "outgoing": ("going out", Q(is_incoming=False)),
    "timed_out": ("no answer", Q(is_incoming=False, status=Webmention.TIMED_OUT)),
    "rejected": ("kept off your site", Q(is_incoming=True, status=Webmention.REJECTED)),
}


@require_http_methods(["GET", "POST"])
def webmention_list(request):
    """Webmentions both ways. A POST sends one by hand."""
    guard = _staff_guard(request)
    if guard:
        return guard

    form = WebmentionCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        existing = Webmention.objects.filter(source=data["source"], target=data["target"], is_incoming=False).first()
        if existing:
            mention = resend_webmention(existing)
        else:
            mention = send_webmention(data["source"], data["target"], mention_type=data["mention_type"])
        return _say_sent(request, mention)

    show = request.GET.get("show")
    show = show if show in SHOW else "incoming"
    query = request.GET.get("q", "").strip()
    mentions = Webmention.objects.filter(SHOW[show][1]).order_by("-created_at", "-pk")
    if query:
        mentions = mentions.filter(Q(source__icontains=query) | Q(target__icontains=query))
    return render(
        request,
        "site_admin/connections/webmentions.html",
        {
            "page": Paginator(mentions, 30).get_page(request.GET.get("page")),
            "pages_query": _query_without_page(request),
            "show": show,
            "choices": [(key, label) for key, (label, _filter) in SHOW.items()],
            "query": query,
            "form": form,
        },
    )


def _say_sent(request, mention):
    text, level = {
        Webmention.ACCEPTED: ("They got it.", "success"),
        Webmention.PENDING: ("They got it, and will check it themselves.", "success"),
        Webmention.TIMED_OUT: ("Still no answer.", "warning"),
        Webmention.REJECTED: (f"They didn't take it: {mention.error or 'no reason given'}", "warning"),
    }[mention.status]
    return done(request, text, level=level, to="site_admin:webmention_list")


@require_POST
def webmention_resend(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id, is_incoming=False)
    if not mention.can_resend:
        return failed(request, "That one already has an answer.", to="site_admin:webmention_list")
    return _say_sent(request, resend_webmention(mention))


@require_POST
def webmention_retry(request):
    """Try everything that timed out once more, in the background."""
    guard = _staff_guard(request)
    if guard:
        return guard

    waiting = list(
        Webmention.objects.filter(is_incoming=False, status=Webmention.TIMED_OUT).values_list("pk", flat=True)
    )
    for number, pk in enumerate(waiting):
        resend_webmention_task.apply_async([pk], countdown=number * 2)
    return done(request, f"Trying {len(waiting)} again in the background.", to="site_admin:connections")


@require_POST
def webmention_delete(request, mention_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    mention = get_object_or_404(Webmention, pk=mention_id)
    if not mention.can_delete:
        return failed(request, "Keep it off your site first.", to="site_admin:webmention_list")
    mention.delete()
    return done(request, "Webmention deleted.", to="site_admin:webmention_list")


# Apps and agents


@require_http_methods(["GET", "POST"])
def app_list(request):
    """Every app that has ever signed in, and tokens for agents and scripts."""
    guard = _staff_guard(request)
    if guard:
        return guard

    form = PersonalTokenForm(request.POST or None)
    new_token = None
    if request.method == "POST" and form.is_valid():
        days = form.cleaned_data["expires_in_days"]
        _token, new_token = mint_personal_token(
            request.user,
            name=form.cleaned_data["name"],
            scopes=form.cleaned_data["scopes"],
            me=request.build_absolute_uri("/"),
            expires_in=timedelta(days=int(days)) if days else None,
        )
        # Shown once in this response and never stored, so no redirect.
        form = PersonalTokenForm()
    apps = _apps()
    known = {app["client_id"] for app in apps}
    return render(
        request,
        "site_admin/connections/apps.html",
        {
            "apps": apps,
            "past": [
                client for client in IndieAuthClient.objects.order_by("name", "client_id") if client.client_id not in known
            ],
            "form": form,
            "new_token": new_token,
            "mcp_url": request.build_absolute_uri("/mcp"),
            "mcp_enabled": settings.MCP_ENABLED,
        },
    )


@require_http_methods(["GET", "POST"])
def app_edit(request, client_pk=None):
    """One app: what it can do, and its details. Without a pk, register one by hand."""
    guard = _staff_guard(request)
    if guard:
        return guard

    client = get_object_or_404(IndieAuthClient, pk=client_pk) if client_pk else None
    form = IndieAuthClientForm(request.POST or None, instance=client)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved {saved}.")
        return redirect("site_admin:app_edit", client_pk=saved.pk)
    if client:
        client.refresh_from_db()
    tokens = IndieAuthAccessToken.objects.live().filter(client_id=client.client_id) if client else []
    return render(
        request,
        "site_admin/connections/app.html",
        {
            "client": client,
            "form": form,
            "tokens": [{"token": token, "can": _can(token.scope)} for token in tokens],
            "consents": IndieAuthConsent.objects.filter(client_id=client.client_id) if client else [],
        },
    )


def _shut_out(client_ids):
    """End every way in for these apps. They have to ask again."""
    IndieAuthAccessToken.objects.filter(client_id__in=client_ids).revoke()
    IndieAuthConsent.objects.filter(client_id__in=client_ids).delete()
    IndieAuthAuthorizationCode.objects.filter(client_id__in=client_ids).delete()


@require_POST
def app_remove(request, client_pk):
    guard = _staff_guard(request)
    if guard:
        return guard

    client = get_object_or_404(IndieAuthClient, pk=client_pk)
    _shut_out([client.client_id])
    client.delete()
    return done(request, f"Removed {client}. It would have to ask again.", to="site_admin:app_list")


@require_POST
def token_revoke(request, token_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    token = get_object_or_404(IndieAuthAccessToken, pk=token_id)
    token.revoke()
    return done(request, "It can't sign in any more.", to="site_admin:app_list")


@require_POST
def apps_remove_unused(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    unused = [app for app in _apps() if app["unused"]]
    _shut_out([app["client_id"] for app in unused if app["client_id"]])
    IndieAuthAccessToken.objects.filter(pk__in=[app["token"].pk for app in unused if app.get("token")]).revoke()
    text = f"Removed {len(unused)} app{'' if len(unused) == 1 else 's'}. They would have to ask again."
    return done(request, text, to="site_admin:connections")


# Logs


@require_GET
def agent_log(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    logs = McpRequestLog.objects.exclude(tool="")
    status, tool = request.GET.get("status", ""), request.GET.get("tool", "").strip()
    if status in dict(McpRequestLog.STATUS_CHOICES):
        logs = logs.filter(status=status)
    if tool:
        logs = logs.filter(tool=tool)
    page = Paginator(logs, 30).get_page(request.GET.get("page"))
    return render(
        request,
        "site_admin/connections/agent_log.html",
        {
            "page": page,
            "pages_query": _query_without_page(request),
            "rows": [{"log": log, "arguments": _pretty(log.arguments)} for log in page.object_list],
            "status": status,
            "tool": tool,
            "retention_days": McpRequestLog.RETENTION_DAYS,
        },
    )


@require_GET
def request_log(request):
    """Requests to the site's own endpoints that failed. Mostly bots."""
    guard = _staff_guard(request)
    if guard:
        return guard

    logs = RequestErrorLog.objects.all()
    source, query = request.GET.get("source", ""), request.GET.get("q", "").strip()
    if source in dict(RequestErrorLog.SOURCE_CHOICES):
        logs = logs.filter(source=source)
    if query:
        logs = logs.filter(
            Q(path__icontains=query) | Q(error__icontains=query) | Q(user_agent__icontains=query)
            | Q(request_body__icontains=query) | Q(response_body__icontains=query)
        )
    page = Paginator(logs, 30).get_page(request.GET.get("page"))
    return render(
        request,
        "site_admin/connections/request_log.html",
        {
            "page": page,
            "pages_query": _query_without_page(request),
            "rows": [
                {"log": log, "headers": _pretty(log.request_headers), "sent": _pretty(log.request_query)}
                for log in page.object_list
            ],
            "source": source,
            "sources": RequestErrorLog.SOURCE_CHOICES,
            "query": query,
        },
    )


def _pretty(value):
    return json.dumps(value, indent=2, sort_keys=True) if value else ""


def _query_without_page(request):
    query = request.GET.copy()
    query.pop("page", None)
    return query.urlencode()


# Mastodon


@require_GET
def mastodon_settings(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    return render(request, "site_admin/connections/mastodon.html", {"account": MastodonAccount.get_active()})


@require_POST
def mastodon_disconnect(request):
    """Revoke the access token and forget the account."""
    guard = _staff_guard(request)
    if guard:
        return guard

    account = MastodonAccount.get_active()
    if account:
        try:
            from mastodon_integration.client import get_client

            get_client(account).revoke_access_token()
        except Exception:
            logger.warning("Couldn't revoke the Mastodon token", exc_info=True)  # forget it here anyway
        account.delete()
        messages.success(request, "Mastodon account disconnected.")
    else:
        messages.info(request, "No active Mastodon account to disconnect.")
    return redirect("site_admin:mastodon_settings")


# Strava


@require_http_methods(["GET", "POST"])
def strava_settings(request):
    """The connection, posting by itself, and Strava's webhook."""
    guard = _staff_guard(request)
    if guard:
        return guard

    account = StravaAccount.get_active()
    if request.method == "POST" and account:
        from strava_integration import client as strava_client

        action = request.POST.get("action")
        if action == "save_settings":
            account.auto_post_enabled = request.POST.get("auto_post_enabled") == "on"
            account.save(update_fields=["auto_post_enabled"])
            on = "New activities post themselves." if account.auto_post_enabled else "New activities wait for you to import them."
            return done(request, on, to="site_admin:strava_settings")
        if action == "enable_webhook":
            # Strava calls back with this token while the subscription is being made, so save it first.
            account.webhook_verify_token = secrets.token_urlsafe(24)
            account.save(update_fields=["webhook_verify_token"])
            try:
                callback = request.build_absolute_uri(reverse("strava_webhook"))
                result = strava_client.create_push_subscription(callback, account.webhook_verify_token)
                account.webhook_subscription_id = str(result.get("id", ""))
                account.save(update_fields=["webhook_subscription_id"])
                messages.success(request, "Strava tells this site about new activities now.")
            except Exception as exc:
                logger.exception("Couldn't create the Strava webhook subscription")
                messages.error(request, f"Strava said no: {exc}")
        elif action == "disable_webhook" and account.webhook_subscription_id:
            try:
                strava_client.delete_push_subscription(account.webhook_subscription_id)
            except Exception:
                logger.exception("Couldn't delete the Strava webhook subscription")
            account.webhook_subscription_id = account.webhook_verify_token = ""
            account.save(update_fields=["webhook_subscription_id", "webhook_verify_token"])
            messages.success(request, "This site checks Strava once an hour now.")
        return redirect("site_admin:strava_settings")
    return render(request, "site_admin/connections/strava.html", {"account": account})


@require_POST
def strava_disconnect(request):
    """Revoke the access token, drop the webhook and forget the account."""
    guard = _staff_guard(request)
    if guard:
        return guard

    from strava_integration import client as strava_client

    account = StravaAccount.get_active()
    if account:
        # Best effort: the account is forgotten here either way.
        try:
            if account.webhook_subscription_id:
                strava_client.delete_push_subscription(account.webhook_subscription_id)
        except Exception:
            logger.warning("Couldn't delete the Strava webhook subscription", exc_info=True)
        try:
            strava_client.revoke_access(account)
        except Exception:
            logger.warning("Couldn't revoke the Strava token", exc_info=True)
        account.delete()
        messages.success(request, "Strava account disconnected.")
    else:
        messages.info(request, "No active Strava account to disconnect.")
    return redirect("site_admin:strava_settings")


def _epoch(value):
    try:
        return int(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt_timezone.utc).timestamp())
    except ValueError:
        return None


@require_http_methods(["GET", "POST"])
def strava_import(request):
    """Pick older activities to bring in."""
    guard = _staff_guard(request)
    if guard:
        return guard

    account = StravaAccount.get_active()
    if not account:
        messages.error(request, "Connect a Strava account first.")
        return redirect("site_admin:strava_settings")

    if request.method == "POST":
        chosen = request.POST.getlist("activity_id")
        for activity_id in chosen:
            import_activity_task.delay(activity_id, skip_if_private=False)
        messages.success(request, f"Bringing in {len(chosen)} activit{'y' if len(chosen) == 1 else 'ies'}.")
        return redirect("site_admin:strava_import")

    from strava_integration import client as strava_client

    page = int(request.GET["page"]) if request.GET.get("page", "").isdigit() else 1
    after, before = request.GET.get("after", ""), request.GET.get("before", "")
    dates = {name: _epoch(value) for name, value in (("after", after), ("before", before))}
    try:
        activities = strava_client.list_activities(
            account, page=max(page, 1), per_page=30, **{name: value for name, value in dates.items() if value}
        )
    except Exception as exc:
        logger.exception("Couldn't list Strava activities")
        messages.error(request, f"Couldn't read from Strava: {exc}")
        activities = []
    imported = set(
        StravaActivity.objects.filter(strava_activity_id__in=[str(a.get("id")) for a in activities]).values_list(
            "strava_activity_id", flat=True
        )
    )
    for activity in activities:
        activity["imported"] = str(activity.get("id")) in imported
    return render(
        request,
        "site_admin/connections/strava_import.html",
        {
            "activities": activities,
            "page": page,
            "after": after,
            "before": before,
            "has_next_page": len(activities) == 30,
        },
    )
