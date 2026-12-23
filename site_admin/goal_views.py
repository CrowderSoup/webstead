from django.contrib import messages
from django.db import transaction
from django.db.models import Max, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from blog.models import Post
from goals.forms import GoalForm, GoalItemFormSet
from goals.models import Goal, GoalItem
from goals.progress import progress_for
from goals.suggestions import might_count
from strava_integration.models import SPORT_TYPES

from .responses import done, failed
from .views import _staff_guard

HOW = {
    Goal.LINKED_POSTS: "You pick which posts count",
    Goal.POST_KINDS: "Counts your posts by itself",
    Goal.ITEMS: "You log each one",
    Goal.STRAVA_BEST: "Your best on Strava, by itself",
}
NEXT_YEAR_FROM = 11  # November


def _year_to_start(today):
    """The year whose goals can start as a copy of the last ones, or None."""
    year = today.year + 1 if today.month >= NEXT_YEAR_FROM else today.year
    years = set(Goal.objects.filter(year__isnull=False).values_list("year", flat=True))
    return year if year not in years and any(earlier < year for earlier in years) else None


def _card(progress, today):
    goal = progress.goal
    left = progress.target - progress.current
    days = (goal.end - today).days
    togo = ""
    if progress.is_complete:
        togo = "Done!"
    elif goal.start <= today <= goal.end and goal.mode != Goal.STRAVA_BEST:
        togo = f"{left.normalize():,f} to go, " + (f"{days} day{'' if days == 1 else 's'} left" if days else "last day")
    return {"progress": progress, "goal": goal, "how": HOW[goal.mode], "togo": togo, "might_count": might_count(progress)}


@require_GET
def goal_list(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    today = timezone.localdate()
    years = sorted(set(Goal.objects.filter(year__isnull=False).values_list("year", flat=True)), reverse=True)
    begun = [year for year in years if year <= today.year]
    year = begun[0] if begun else years[0] if years else today.year
    if request.GET.get("year", "").isdigit() and int(request.GET["year"]) in years:
        year = int(request.GET["year"])
    goals = Goal.objects.filter(Q(year=year) | Q(starts_on__year__lte=year, ends_on__year__gte=year))
    return render(
        request,
        "site_admin/goals/index.html",
        {
            "cards": [_card(progress, today) for progress in progress_for(goals)],
            "year": year,
            "years": years,
            "upcoming": year > today.year,
            "start_year": _year_to_start(today),
        },
    )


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


@require_POST
def goal_log(request, goal_id):
    """Add one thing done, or with ``remove`` take it off again."""
    guard = _staff_guard(request)
    if guard:
        return guard

    goal = get_object_or_404(Goal, pk=goal_id, mode=Goal.ITEMS)
    if request.POST.get("remove", "").isdigit():
        goal.items.filter(pk=request.POST["remove"]).delete()
        return done(request, "Taken off.", to="site_admin:goal_list")
    item = GoalItem(
        goal=goal,
        title=request.POST.get("title", "").strip()[:512],
        creator=request.POST.get("creator", "").strip()[:255],
        date=timezone.localdate(),
    )
    if not item.title:
        return failed(request, "Give it a title first.", to="site_admin:goal_list")
    item.save()
    return done(
        request,
        f"Logged. {_tally(goal)}",
        undo=(reverse("site_admin:goal_log", args=[goal.pk]), {"remove": str(item.pk)}),
        to="site_admin:goal_list",
    )


@require_POST
def goal_count(request, goal_id):
    """Say whether a post counts: ``answer`` is yes, no, or ask to be asked again."""
    guard = _staff_guard(request)
    if guard:
        return guard

    goal = get_object_or_404(Goal, pk=goal_id, mode=Goal.LINKED_POSTS)
    post = get_object_or_404(Post, pk=request.POST.get("post") if request.POST.get("post", "").isdigit() else 0)
    answer = request.POST.get("answer")
    if answer not in ("yes", "no", "ask"):
        raise Http404("Not an answer")
    goal.posts.remove(post)
    goal.declined.remove(post)
    if answer == "ask":
        return done(request, "Put back.", to="site_admin:goal_list")
    (goal.posts if answer == "yes" else goal.declined).add(post)
    return done(
        request,
        f"Counted. {_tally(goal)}" if answer == "yes" else "Not counted.",
        undo=(reverse("site_admin:goal_count", args=[goal.pk]), {"post": str(post.pk), "answer": "ask"}),
        to="site_admin:goal_list",
    )


def _tally(goal):
    progress = goal.progress()
    return f"That's {progress.current_display} of {progress.target_display}."


@require_POST
def goal_start_year(request):
    """Copy the last year's goals into a new one, with nothing counted yet."""
    guard = _staff_guard(request)
    if guard:
        return guard

    year = _year_to_start(timezone.localdate())
    if year is None:
        return failed(request, "There's no new year to start.", to="site_admin:goal_list")
    last = Goal.objects.filter(year__lt=year).aggregate(Max("year"))["year__max"]
    with transaction.atomic():
        for goal in Goal.objects.filter(year=last, is_active=True):
            goal.pk = None
            goal._state.adding = True
            goal.title = goal.title.replace(str(last), str(year))
            goal.slug = f"{goal.slug.removesuffix(f'-{last}')[:240]}-{year}"
            if Goal.objects.filter(slug=goal.slug).exists():
                goal.slug = ""  # save() makes a free one
            goal.year = year
            goal.save()
    when = f" They show on your site from January 1, {year}." if year > timezone.localdate().year else ""
    messages.success(request, f"Your {last} goals are ready for {year}. Change what you like.{when}")
    return redirect(f"{reverse('site_admin:goal_list')}?year={year}")
