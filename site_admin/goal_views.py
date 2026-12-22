from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from goals.forms import GoalForm, GoalItemFormSet
from goals.models import Goal
from goals.progress import progress_for
from strava_integration.models import SPORT_TYPES

from .views import _staff_guard


@require_GET
def goal_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    return render(request, "site_admin/goals/index.html", {"goals": progress_for(Goal.objects.all())})


@require_http_methods(["GET", "POST"])
def goal_edit(request, goal_id=None):
    guard = _staff_guard(request)
    if guard:
        return guard

    goal = get_object_or_404(Goal.objects.select_related("tag"), pk=goal_id) if goal_id is not None else None
    form = GoalForm(request.POST or None, instance=goal)
    formset = GoalItemFormSet(request.POST or None, instance=goal, prefix="items")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            goal = form.save()
            formset.instance = goal
            formset.save()
        messages.success(request, "Goal saved.")
        return redirect("site_admin:goal_edit", goal_id=goal.pk)

    return render(
        request,
        "site_admin/goals/edit.html",
        {"form": form, "formset": formset, "goal_id": goal_id, "sport_types": SPORT_TYPES},
    )


@require_POST
def goal_delete(request, goal_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    get_object_or_404(Goal, pk=goal_id).delete()
    messages.success(request, "Goal deleted.")
    return redirect("site_admin:goal_list")
