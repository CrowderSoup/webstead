"""Activities and their totals as text, in the site's units, for templates."""
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from blog.models import Post

from . import stats
from .models import StravaActivity

# "14 runs", but "2 yoga".
_COUNTABLE = {"run", "ride", "walk", "hike", "swim", "row", "sail", "workout"}


@dataclass(frozen=True)
class TypeCount:
    label: str  # "runs", or "run" for one
    count: int
    distance: str  # like "10.6 mi", empty without any


@dataclass(frozen=True)
class Longest:
    title: str
    url: str
    distance: str  # like "10.6 mi"
    date: date


@dataclass(frozen=True)
class DistanceBar:
    start: date
    end: date
    distance: str  # like "10.6 mi"
    percent: int  # of the longest bar


@dataclass(frozen=True)
class ActivityRow:
    post: Post
    type: str  # like "trail run"
    date: datetime
    distance: str  # like "10.6 mi"; this and the rest are empty when unknown
    moving_time: str  # h:mm
    pace: str  # like "10:33/mi"
    elevation: str  # like "312 ft"


@dataclass(frozen=True)
class ActivitySummary:
    start: date
    end: date
    count: int
    distance: str  # like "59.2", without the unit
    unit: str  # mi or km
    moving_time: str  # h:mm
    elevation: str  # like "312 ft"
    types: list[TypeCount]  # most frequent first
    longest: Longest | None
    bars: list[DistanceBar] = field(default_factory=list)


def type_label(activity_type: str, count: int = 1) -> str:
    """"TrailRun" as "trail run", or "trail runs"."""
    if not activity_type:
        return "activity" if count == 1 else "activities"
    label = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", activity_type).lower()
    return f"{label}s" if count != 1 and label.split()[-1] in _COUNTABLE else label


def hours_minutes(seconds: int) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60}:{minutes % 60:02d}"


def pace(activity: StravaActivity, units: str) -> str:
    """Like "10:33/mi". Empty when a distance or time is missing."""
    if not activity.distance_m or not activity.moving_time_s:
        return ""
    distance, unit = stats.distance_value(activity.distance_m, units)
    minutes, seconds = divmod(round(activity.moving_time_s / distance), 60)
    return f"{minutes}:{seconds:02d}/{unit}"


def activity_row(activity: StravaActivity, units: str) -> ActivityRow:
    return ActivityRow(
        post=activity.post,
        type=type_label(activity.activity_type),
        date=activity.started_at or activity.post.published_on,
        distance=stats.distance_display(activity.distance_m, units) if activity.distance_m else "",
        moving_time=hours_minutes(activity.moving_time_s) if activity.moving_time_s else "",
        pace=pace(activity, units),
        elevation=stats.elevation_display(activity.elevation_m, units) if activity.elevation_m else "",
    )


def stored_metrics(post: Post) -> ActivityRow | None:
    """The post's stored numbers. None without any, as for one written by hand."""
    activity = getattr(post, "strava_activity", None)
    if activity is None or not (activity.distance_m or activity.moving_time_s or activity.elevation_m):
        return None
    return activity_row(activity, stats.activity_units())


def summarize(totals: stats.Totals, units: str, parts=()) -> ActivitySummary:
    """``parts`` are the shorter Totals to draw as bars: a month's weeks, a week's days."""
    distance, unit = stats.distance_value(totals.distance_m, units)
    most = max((part.distance_m for part in parts), default=0) or 1
    longest = totals.longest
    return ActivitySummary(
        start=totals.start,
        end=totals.end,
        count=totals.count,
        distance=f"{distance:,.1f}",
        unit=unit,
        moving_time=hours_minutes(totals.moving_time_s),
        elevation=stats.elevation_display(totals.elevation_m, units),
        types=[
            TypeCount(
                type_label(kind.activity_type, kind.count),
                kind.count,
                stats.distance_display(kind.distance_m, units) if kind.distance_m else "",
            )
            for kind in totals.types
        ],
        longest=longest
        and Longest(
            longest.post.title,
            longest.post.get_absolute_url(),
            stats.distance_display(longest.distance_m, units),
            stats.local_date(longest.started_at),
        ),
        bars=[
            DistanceBar(
                part.start, part.end, stats.distance_display(part.distance_m, units), int(part.distance_m * 100 / most)
            )
            for part in parts
        ],
    )


def on_foot(now: datetime) -> ActivitySummary | None:
    """This month's runs, walks and hikes, with a bar for each week. None if there are none."""
    today = stats.local_date(now)
    month = stats.month_totals(today.year, today.month, activity_types=stats.FOOT_TYPES)
    return summarize(month, stats.activity_units(), month.weeks) if month.count else None
