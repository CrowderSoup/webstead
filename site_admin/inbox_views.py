from django.core.cache import cache
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from blog import services
from blog.models import InvalidTransition

from . import inbox as messages_box
from .responses import done, failed
from .views import _admin_actor, _staff_guard

SAID = {
    "approve": "On your site now.",
    "reject": "Kept off your site.",
    "spam": "Marked as spam.",
    "delete": "Deleted.",
}


@require_GET
def inbox(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    status = request.GET.get("status", messages_box.PENDING)
    if status not in messages_box.STATUSES:
        status = messages_box.PENDING
    query = request.GET.get("q", "").strip()
    page = Paginator(messages_box.messages_for(status, query), 40).get_page(request.GET.get("page"))
    return render(
        request,
        "site_admin/inbox/index.html",
        {
            "status": status,
            "query": query,
            "counts": messages_box.counts(),
            "page": page,
            "reactions": messages_box.recent_reactions() if status == messages_box.APPROVED and not query else [],
        },
    )


@require_POST
def moderate(request, kind, pk):
    """Approve, reject, mark as spam, delete, or put back with ``action=restore``."""
    guard = _staff_guard(request)
    if guard:
        return guard

    row = messages_box.find(kind, pk)
    if row is None:
        raise Http404("No such message")
    action = request.POST.get("action", "")
    reply = request.POST.get("reply", "").strip()
    root = request.build_absolute_uri("/")
    before = messages_box.status_of(row)
    told = True
    try:
        if action == "restore":
            messages_box.restore(row, request.POST.get("status", ""), site_root=root)
        elif action in messages_box.ACTIONS:
            told = messages_box.moderate(row, action, site_root=root)
        else:
            return failed(request, "Choose what to do with it.", to="site_admin:inbox")
    except InvalidTransition:
        return failed(request, "That can't be done to this message any more.", to="site_admin:inbox")

    cache.delete(f"interactions_counts_{request.user.pk}")
    waiting = {"waiting": messages_box.waiting_count()}
    if action == "restore":
        return done(request, "Put back.", to="site_admin:inbox", **waiting)

    text, level = SAID[action], "success"
    undo = None
    if reply and action == "approve":
        try:
            messages_box.reply(row, reply, actor=_admin_actor(request))
        except (ValueError, services.ContentError) as error:
            text, level = f"{text} Your reply wasn't sent: {error}", "warning"
        else:
            # A reply may already have reached the other site, so there is no undo.
            text = f"{text} Your reply is too."
    elif before in messages_box.STATUSES:
        undo = (reverse("site_admin:inbox_moderate", args=[kind, pk]), {"action": "restore", "status": before})
    if not told:
        text, level = f"{text} The spam filter couldn't be told.", "warning"
    return done(request, text, level=level, undo=undo, to="site_admin:inbox", **waiting)
