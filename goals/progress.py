"""Work out how far along goals are.

``progress_for`` takes any number of goals and runs at most one query per
kind of source, however many goals there are.

Posts and activities count only while their post is live, and are dated in
the site's time zone (settings.TIME_ZONE). Items, and posts picked one by one,
count whatever their date: adding them to the goal is what makes them count.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import F

from blog.models import Post
from strava_integration import stats

from .models import Goal, GoalItem

_METRIC_FIELDS = {
    Goal.DISTANCE: "distance_m",
    Goal.MOVING_TIME: "moving_time_s",
    Goal.ELEVATION: "elevation_m",
}


@dataclass(frozen=True)
class ProgressItem:
    """One thing that counts towards a goal."""

    id: int  # of the GoalItem, or of the post
    title: str
    url: str  # "" when there's nothing to link to
    date: date | None
    creator: str = ""  # manual items only
    detail: str = ""  # Strava goals: the value, like "10.6 mi"


@dataclass(frozen=True)
class GoalProgress:
    goal: Goal
    current: Decimal  # in ``unit``; minutes for moving time
    target: Decimal
    unit: str  # like "books" or "mi"; "" for moving time, which displays as h:mm:ss
    current_display: str  # without the unit
    target_display: str
    raw_percent: float  # can pass 100
    items: list[ProgressItem]  # newest first

    @property
    def percent(self) -> int:
        """0 to 100, rounded down, so 100 means reached."""
        return min(int(self.raw_percent), 100)

    @property
    def summary(self) -> str:
        """Like "10.6 / 13.1 mi"."""
        return f"{self.current_display} / {self.target_display} {self.unit}".strip()

    @property
    def is_complete(self) -> bool:
        return self.raw_percent >= 100


# units ---------------------------------------------------------------------


def _scale(metric: str, units: str) -> tuple[Decimal, str]:
    """How many meters or seconds one display unit is, and its name."""
    if metric == Goal.MOVING_TIME:
        return Decimal(60), "min"
    convert = stats.distance_value if metric == Goal.DISTANCE else stats.elevation_value
    per_si, unit = convert(1.0, units)
    return 1 / Decimal(str(per_si)), unit


def target_to_si(value: Decimal, metric: str, units: str) -> Decimal:
    """A target typed in miles, km, feet, m or minutes, as Goal stores it."""
    return round(value * _scale(metric, units)[0], 3)


def target_from_si(value: Decimal, metric: str, units: str) -> tuple[Decimal, str]:
    scale, unit = _scale(metric, units)
    return round(value / scale, 2), unit


def _number(value: Decimal) -> str:
    """Without trailing zeros: 40, 2.5."""
    return f"{value.normalize():,f}"


def _duration(seconds) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def _metric_display(value, metric: str, units: str) -> tuple[str, str]:
    """A stored value as (text, unit)."""
    if metric == Goal.MOVING_TIME:
        return _duration(value), ""
    display = stats.distance_display if metric == Goal.DISTANCE else stats.elevation_display
    text, unit = display(float(value), units).split(" ")
    return text, unit


# loading -------------------------------------------------------------------


def _slim_posts():
    """Live posts with only what an item needs, newest first."""
    return (
        Post.objects.live()
        .only("title", "slug", "kind", "published_on")
        .order_by("-published_on", "-pk")
    )


def _span(goals):
    """Filter covering every goal's dates; each goal narrows it down itself."""
    return min(goal.start for goal in goals), max(goal.end for goal in goals)


def _posts_in_span(goals):
    start, end = _span(goals)
    return _slim_posts().filter(
        published_on__gte=stats.day_start(start),
        published_on__lt=stats.day_start(end + timedelta(days=1)),
    )


def progress_for(goals) -> list[GoalProgress]:
    """A GoalProgress for each goal, in the same order."""
    goals = list(goals)
    by_mode = defaultdict(list)
    for goal in goals:
        by_mode[goal.mode].append(goal)

    items_by_goal = defaultdict(list)
    if by_mode[Goal.ITEMS]:
        for item in GoalItem.objects.filter(goal__in=by_mode[Goal.ITEMS]):
            items_by_goal[item.goal_id].append(
                ProgressItem(item.pk, item.title, item.url, item.date, creator=item.creator)
            )

    linked = by_mode[Goal.LINKED_POSTS]
    picked_by_goal = defaultdict(list)
    if linked:
        rows = _slim_posts().annotate(picked_by_id=F("goals")).filter(picked_by_id__in={goal.pk for goal in linked})
        for post in rows:
            picked_by_goal[post.picked_by_id].append(post)

    posts_by_tag = defaultdict(list)
    tagged = [goal for goal in linked if goal.tag_id]
    if tagged:
        rows = _posts_in_span(tagged).annotate(goal_tag_id=F("tags")).filter(
            goal_tag_id__in={goal.tag_id for goal in tagged}
        )
        for post in rows:
            posts_by_tag[post.goal_tag_id].append(post)

    posts_by_kind = defaultdict(list)
    if by_mode[Goal.POST_KINDS]:
        kinds = {kind for goal in by_mode[Goal.POST_KINDS] for kind in goal.kinds}
        for post in _posts_in_span(by_mode[Goal.POST_KINDS]).filter(kind__in=kinds):
            posts_by_kind[post.kind].append(post)

    activities, units = [], ""
    if by_mode[Goal.STRAVA_BEST]:
        activities = list(stats.activities_between(*_span(by_mode[Goal.STRAVA_BEST])))
        units = stats.activity_units()

    results = []
    for goal in goals:
        if goal.mode == Goal.STRAVA_BEST:
            results.append(_strava_best(goal, activities, units))
        elif goal.mode == Goal.ITEMS:
            results.append(_count(goal, items_by_goal[goal.pk]))
        elif goal.mode == Goal.POST_KINDS:
            posts = [post for kind in set(goal.kinds) for post in posts_by_kind[kind] if _in_period(goal, post)]
            results.append(_count(goal, _post_items(posts)))
        else:
            posts = picked_by_goal[goal.pk] + [post for post in posts_by_tag[goal.tag_id] if _in_period(goal, post)]
            results.append(_count(goal, _post_items(posts)))
    return results


def _in_period(goal, post) -> bool:
    return goal.start <= stats.local_date(post.published_on) <= goal.end


def _post_items(posts) -> list[ProgressItem]:
    unique = {post.pk: post for post in posts}.values()
    return [
        ProgressItem(post.pk, post.title, post.get_absolute_url(), stats.local_date(post.published_on))
        for post in sorted(unique, key=lambda post: (post.published_on, post.pk), reverse=True)
    ]


def _count(goal, items) -> GoalProgress:
    return GoalProgress(
        goal=goal,
        current=Decimal(len(items)),
        target=goal.target,
        unit=goal.unit,
        current_display=f"{len(items):,}",
        target_display=_number(goal.target),
        raw_percent=float(len(items) / goal.target * 100),
        items=items,
    )


def _strava_best(goal, activities, units) -> GoalProgress:
    field = _METRIC_FIELDS[goal.metric]
    matching = [
        activity
        for activity in activities
        if getattr(activity, field)
        and (not goal.activity_types or activity.activity_type in goal.activity_types)
        and goal.start <= stats.local_date(activity.started_at) <= goal.end
    ]
    best = max(matching, key=lambda activity: getattr(activity, field), default=None)
    value = Decimal(str(getattr(best, field))) if best else Decimal(0)
    current_display, unit = _metric_display(value, goal.metric, units)
    items = []
    if best:
        items.append(
            ProgressItem(
                best.post_id,
                best.post.title,
                best.post.get_absolute_url(),
                stats.local_date(best.started_at),
                detail=f"{current_display} {unit}".strip(),
            )
        )
    return GoalProgress(
        goal=goal,
        current=target_from_si(value, goal.metric, units)[0],
        target=target_from_si(goal.target, goal.metric, units)[0],
        unit=unit,
        current_display=current_display,
        target_display=_metric_display(goal.target, goal.metric, units)[0],
        raw_percent=float(value / goal.target * 100),
        items=items,
    )
