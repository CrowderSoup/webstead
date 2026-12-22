"""Fill the new metric columns from what the importer stored on each post.

The importer has written two mf2 shapes:

* 7705c92 (2026-08-13): activity-type, name and track only.
* 4550fa6 (2026-08-14) onwards: also x-distance, x-moving-time and
  x-total-elevation-gain, each ``[str(value)]`` of Strava's own number in SI
  units, so they are exact.

Saving an activity in the admin editor drops the x-* values and can replace
the type with free text. Anything that doesn't look exactly like what the
importer wrote stays empty; ``manage.py refill_strava_metrics`` fetches it.

The attached GPX is not used: it is trimmed for privacy, so its distance and
start time are wrong. ``started_at`` comes from ``published_on``, which the
importer sets to the Strava start time.
"""

import re

from django.db import migrations

DECIMAL_RE = re.compile(r"[0-9]{1,9}(\.[0-9]{1,6})?")
INTEGER_RE = re.compile(r"[0-9]{1,9}")

SPORT_TYPES = frozenset((
    "AlpineSki", "BackcountrySki", "Badminton", "Canoeing", "Crossfit", "EBikeRide",
    "Elliptical", "EMountainBikeRide", "Golf", "GravelRide", "Handcycle",
    "HighIntensityIntervalTraining", "Hike", "IceSkate", "InlineSkate", "Kayaking",
    "Kitesurf", "MountainBikeRide", "NordicSki", "Pickleball", "Pilates", "Racquetball",
    "Ride", "RockClimbing", "RollerSki", "Rowing", "Run", "Sail", "Skateboard",
    "Snowboard", "Snowshoe", "Soccer", "Squash", "StairStepper", "StandUpPaddling",
    "Surfing", "Swim", "TableTennis", "Tennis", "TrailRun", "Velomobile", "VirtualRide",
    "VirtualRow", "VirtualRun", "Walk", "WeightTraining", "Wheelchair", "Windsurf",
    "Workout", "Yoga",
))


def _activity_properties(mf2):
    items = mf2.get("activity") if isinstance(mf2, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return {}
    if items[0].get("type") != ["h-activity"]:
        return {}
    properties = items[0].get("properties")
    return properties if isinstance(properties, dict) else {}


def parse_mf2(mf2):
    """Metric values from a post's mf2; None (or "" for the type) when unsure."""
    properties = _activity_properties(mf2)

    def text(key):
        values = properties.get(key)
        if isinstance(values, list) and len(values) == 1 and isinstance(values[0], str):
            return values[0]
        return ""

    def decimal(key):
        return float(text(key)) if DECIMAL_RE.fullmatch(text(key)) else None

    moving_time = text("x-moving-time")
    activity_type = text("activity-type")
    return {
        "distance_m": decimal("x-distance"),
        "moving_time_s": int(moving_time) if INTEGER_RE.fullmatch(moving_time) else None,
        "elevation_m": decimal("x-total-elevation-gain"),
        "activity_type": activity_type if activity_type in SPORT_TYPES else "",
    }


def backfill(apps, schema_editor):
    StravaActivity = apps.get_model("strava_integration", "StravaActivity")
    rows = StravaActivity.objects.using(schema_editor.connection.alias)
    for pk, mf2, published_on in list(rows.values_list("pk", "post__mf2", "post__published_on")):
        rows.filter(pk=pk).update(started_at=published_on, **parse_mf2(mf2))


class Migration(migrations.Migration):

    dependencies = [
        ("strava_integration", "0003_stravaactivity_metrics"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
