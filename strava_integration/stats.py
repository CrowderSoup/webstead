"""Read-only totals over imported Strava activities.

Only activities whose post is live count, dated by ``started_at`` in the
site's time zone (settings.TIME_ZONE). Weeks start on Monday. Activity posts
without a StravaActivity row (written by hand) have no metrics, so they are
not part of any total here.

Values are SI units; the ``*_display`` helpers convert for people.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.utils import timezone

from core.models import SiteConfiguration

from .importer import FEET_PER_METER, METERS_PER_MILE
from .models import StravaActivity

FOOT_TYPES = ("Run", "TrailRun", "VirtualRun", "Walk", "Hike", "Snowshoe")


@dataclass
class TypeTotal:
    activity_type: str  # Strava sport type, "" when unknown
    count: int = 0
    distance_m: float = 0.0


@dataclass
class Totals:
    """What happened from ``start`` to ``end``, both inclusive."""

    start: date
    end: date
    count: int = 0
    distance_m: float = 0.0
    moving_time_s: int = 0
    elevation_m: float = 0.0
    missing_distance: int = 0  # activities whose distance is unknown, so not in distance_m
    types: list[TypeTotal] = field(default_factory=list)  # most frequent first
    longest: StravaActivity | None = None  # by distance


@dataclass
class MonthTotals(Totals):
    # Monday-to-Sunday weeks cut off at the month's edges, so they add up to
    # the month. Empty weeks are included.
    weeks: list[Totals] = field(default_factory=list)


def week_start(day: date) -> date:
    """The Monday of the week ``day`` is in."""
    return day - timedelta(days=day.weekday())


def day_start(day: date) -> datetime:
    """Midnight at the start of ``day`` in the site's time zone."""
    return datetime.combine(day, time.min, tzinfo=timezone.get_default_timezone())


def local_date(moment: datetime) -> date:
    return moment.astimezone(timezone.get_default_timezone()).date()


def activities_between(start: date, end: date):
    """Live activities started from ``start`` to ``end`` inclusive, newest
    first, with their post (without its content)."""
    return (
        StravaActivity.objects.live()
        .filter(started_at__gte=day_start(start), started_at__lt=day_start(end + timedelta(days=1)))
        .select_related("post")
        .defer("post__content", "post__mf2")
        .order_by("-started_at", "-pk")
    )


def fill(totals: Totals, activities) -> Totals:
    """Add StravaActivity objects to an empty Totals and return it."""
    types = defaultdict(lambda: TypeTotal(""))
    for activity in activities:
        distance = activity.distance_m or 0.0
        totals.count += 1
        totals.distance_m += distance
        totals.moving_time_s += activity.moving_time_s or 0
        totals.elevation_m += activity.elevation_m or 0.0
        if activity.distance_m is None:
            totals.missing_distance += 1
        elif distance and (totals.longest is None or distance > totals.longest.distance_m):
            totals.longest = activity
        by_type = types[activity.activity_type]
        by_type.activity_type = activity.activity_type
        by_type.count += 1
        by_type.distance_m += distance
    totals.types = sorted(types.values(), key=lambda t: (-t.count, t.activity_type))
    return totals


def _split_weeks(activities, start: date, end: date) -> list[Totals]:
    by_week = defaultdict(list)
    for activity in activities:
        by_week[week_start(local_date(activity.started_at))].append(activity)
    weeks = []
    monday = week_start(start)
    while monday <= end:
        week = Totals(start=max(monday, start), end=min(monday + timedelta(days=6), end))
        weeks.append(fill(week, by_week[monday]))
        monday += timedelta(days=7)
    return weeks


def month_totals(year: int, month: int, *, activity_types=None) -> MonthTotals:
    """One month's totals with its weeks, of some activity types or all. One query."""
    start = date(year, month, 1)
    end = (start + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    activities = activities_between(start, end)
    if activity_types is not None:
        activities = activities.filter(activity_type__in=activity_types)
    activities = list(activities)
    totals = fill(MonthTotals(start=start, end=end), activities)
    totals.weeks = _split_weeks(activities, start, end)
    return totals


def week_totals(weeks: int = 1, *, until: date | None = None) -> list[Totals]:
    """The last ``weeks`` full Monday-to-Sunday weeks, oldest first, ending
    with the one ``until`` (default today) is in. One query."""
    last_monday = week_start(until or timezone.localdate(timezone=timezone.get_default_timezone()))
    start = last_monday - timedelta(days=7 * (weeks - 1))
    end = last_monday + timedelta(days=6)
    return _split_weeks(activities_between(start, end), start, end)


# display -----------------------------------------------------------------


def activity_units() -> str:
    return SiteConfiguration.get_solo().activity_units


def distance_value(meters: float, units: str) -> tuple[float, str]:
    """Meters as (value, unit) for SiteConfiguration.activity_units."""
    if units == SiteConfiguration.ACTIVITY_UNITS_METRIC:
        return meters / 1000, "km"
    return meters / METERS_PER_MILE, "mi"


def elevation_value(meters: float, units: str) -> tuple[float, str]:
    if units == SiteConfiguration.ACTIVITY_UNITS_METRIC:
        return meters, "m"
    return meters * FEET_PER_METER, "ft"


def distance_display(meters: float, units: str) -> str:
    """Like "10.6 mi"."""
    value, unit = distance_value(meters, units)
    return f"{value:,.1f} {unit}"


def elevation_display(meters: float, units: str) -> str:
    """Like "312 ft"."""
    value, unit = elevation_value(meters, units)
    return f"{value:,.0f} {unit}"
