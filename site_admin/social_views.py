"""Moderating likes, reposts and replies from other networks."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from blog.models import InvalidTransition
from collectors.models import SocialResponse
from collectors.social.moderation import ACTIONS, moderate

from .views import _staff_guard


@require_GET
def social_response_detail(request, response_id):
    guard = _staff_guard(request)
    if guard:
        return guard
    response = get_object_or_404(SocialResponse.objects.select_related("post", "author", "parent"), pk=response_id)
    actions = [(action, status) for action, status in ACTIONS.items() if status != response.status]
    return render(
        request,
        "site_admin/social/detail.html",
        {
            "response": response,
            "actions": [action for action, status in actions if response.can_transition_to(status)],
        },
    )


@require_POST
def social_response_moderate(request, response_id):
    guard = _staff_guard(request)
    if guard:
        return guard
    response = get_object_or_404(SocialResponse.objects.select_related("post", "author"), pk=response_id)
    action = request.POST.get("action", "")
    if action not in ACTIONS:
        messages.error(request, "Choose a valid moderation action.")
        return redirect("site_admin:social_response_detail", response_id=response.pk)
    try:
        changed, akismet = moderate(response, action)
    except InvalidTransition:
        messages.error(request, "This response was deleted, so it can't be changed.")
        return redirect("site_admin:social_response_detail", response_id=response.pk)
    if akismet == "failed":
        messages.warning(request, "Response updated, but Akismet could not be notified.")
    else:
        messages.success(request, "Response updated." if changed else "Nothing to change.")
    if action == "delete":
        return redirect("site_admin:interactions")
    return redirect("site_admin:social_response_detail", response_id=response.pk)
