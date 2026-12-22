"""Visit counts and imported Strava activities. Both are read-only."""
from __future__ import annotations

from datetime import date

from django.db.models import Count

from analytics.models import Visit
from analytics.reports import InvalidDateRange, daily_counts, date_range
from blog import services
from strava_integration.models import StravaAccount, StravaActivity

from . import READ_ONLY, ToolError, tool

# Issue #48 asks the admin for this clamp. The MCP tool does it now so a
# wide or future range cannot scan the whole visits table.
MAX_WINDOW_DAYS = 90
DEFAULT_LIMIT = 20


def _parse_day(value, name):
    if not isinstance(value, str):
        raise ToolError(f"{name} must be an ISO date (YYYY-MM-DD).")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{name} must be an ISO date (YYYY-MM-DD).") from None


def _range(arguments):
    until = _parse_day(arguments["until"], "until") if arguments.get("until") else None
    since = _parse_day(arguments["since"], "since") if arguments.get("since") else None
    try:
        return date_range(since, until, max_days=MAX_WINDOW_DAYS, clamp_future=True)
    except InvalidDateRange as exc:
        raise ToolError(str(exc)) from None


def _groups(qs, group_by, since, until, limit):
    if group_by == "day":
        groups = [
            {"day": day.isoformat(), "count": count}
            for day, count in daily_counts(qs, since, until)
        ]
        return groups, False

    field = group_by
    rows = list(
        qs.values(field).annotate(count=Count("id")).order_by("-count", field)[: limit + 1]
    )
    truncated = len(rows) > limit
    return [{field: row[field], "count": row["count"]} for row in rows[:limit]], truncated


@tool(
    name="analytics",
    title="Visit counts",
    description=(
        "Count visits, grouped by path, referrer, country, or day. Bots "
        "(is_suspected_bot) are excluded unless include_bots is true. The range "
        "defaults to the last 30 days, future dates move to today, and a range "
        "longer than 90 days is clamped. Paths under /admin, /analytics, /mcp, "
        "and /strava/webhook are left out, same as the admin dashboard. limit caps path, referrer, and "
        "country groups (default 20); day returns every day in the range. "
        "Needs the analytics scope."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "since": {"type": "string", "description": "First day, YYYY-MM-DD. Default is 30 days before until."},
            "until": {"type": "string", "description": "Last day, YYYY-MM-DD. Default is today."},
            "group_by": {"type": "string", "enum": ["path", "referrer", "country", "day"]},
            "include_bots": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    },
    scopes=["analytics"],
    annotations=READ_ONLY,
)
def analytics(ctx, arguments):
    days = _range(arguments)
    since, until, notes = days.since, days.until, days.notes
    group_by = arguments.get("group_by", "path")
    include_bots = bool(arguments.get("include_bots", False))
    limit = arguments.get("limit", DEFAULT_LIMIT)
    visits = Visit.objects.tracked().between(since, until)
    if not include_bots:
        visits = visits.humans()
    groups, truncated = _groups(visits, group_by, since, until, limit)
    total = visits.count()
    bots = "Bots included." if include_bots else "Bots excluded."
    extra = (" " + " ".join(notes)) if notes else ""
    return {
        "message": (
            f"{total} visit(s) from {since.isoformat()} to {until.isoformat()}, "
            f"grouped by {group_by}. {bots}{extra}"
        ),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "group_by": group_by,
        "include_bots": include_bots,
        "total": total,
        "groups": groups,
        "truncated": truncated,
    }


@tool(
    name="strava_recent",
    title="Recent imported Strava activities",
    description=(
        "Strava activities already imported onto this site, newest import first. "
        "Each row says whether it already has a post (the importer always links one, "
        "including a deleted post). Activities that were never imported are not listed; "
        "this does not call Strava. Needs the read scope."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    },
    scopes=["read"],
    annotations=READ_ONLY,
)
def strava_recent(ctx, arguments):
    limit = arguments.get("limit", DEFAULT_LIMIT)
    connected = StravaAccount.get_active() is not None
    rows = []
    activities = (
        StravaActivity.objects.select_related("post").order_by("-imported_at", "-id")[:limit]
    )
    for activity in activities:
        post = activity.post
        rows.append(
            {
                "strava_activity_id": activity.strava_activity_id,
                "imported_at": activity.imported_at.isoformat(),
                "has_post": post is not None,
                "post_id": post.pk if post else None,
                "post_url": ctx.absolute(post.get_absolute_url()) if post else "",
                "post_status": services.post_status(post) if post else None,
                "post_kind": post.kind if post else "",
                "post_title": post.title if post else "",
                "published": post.published_on.isoformat() if post and post.published_on else None,
            }
        )
    linked = sum(1 for row in rows if row["has_post"])
    activity_word = "activity" if len(rows) == 1 else "activities"
    linked_verb = "has" if linked == 1 else "have"
    connection = "Strava is connected." if connected else "Strava is not connected."
    return {
        "message": (
            f"{len(rows)} imported Strava {activity_word}. "
            f"{linked} already {linked_verb} a post. {connection}"
        ),
        "connected": connected,
        "activities": rows,
    }
