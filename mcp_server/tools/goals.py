"""Goals and their progress.

Active goals are public, so creating, changing, or removing something is
dry-run then confirm. Adding an item applies on the first call.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from blog.models import Post, Tag
from goals.forms import find_posts
from goals.models import Goal, GoalItem
from goals.progress import progress_for, target_from_si, target_to_si
from strava_integration import stats

from . import DESTRUCTIVE, READ_ONLY, WRITE, ToolError, check_confirm_token, make_confirm_token, tool

# Posts listed per goal. Items added by hand are all listed: their ids are
# what remove_goal_item needs.
MAX_POSTS = 20

_PLAIN_FIELDS = ("title", "note", "mode", "unit", "kinds", "metric", "activity_types", "order", "is_active")


def _get_goal(slug) -> Goal:
    goal = Goal.objects.filter(slug=slug).first()
    if goal is None:
        raise ToolError(f"No goal with slug {slug!r}. list_goals shows them.")
    return goal


def _date(arguments, key):
    value = arguments.get(key)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{key} must be an ISO date (YYYY-MM-DD).") from None


def _clean(instance):
    try:
        instance.full_clean()
    except ValidationError as exc:
        problems = [
            text if field == "__all__" else f"{field}: {text}"
            for field, texts in exc.message_dict.items()
            for text in texts
        ]
        raise ToolError(" ".join(problems)) from None


def _progress_row(ctx, progress):
    goal = progress.goal
    items = progress.items if goal.mode == Goal.ITEMS else progress.items[:MAX_POSTS]
    return {
        "slug": goal.slug,
        "title": goal.title,
        "note": goal.note,
        "mode": goal.mode,
        "from": goal.start.isoformat(),
        "until": goal.end.isoformat(),
        "is_active": goal.is_active,
        "current": float(progress.current),
        "target": float(progress.target),
        "unit": progress.unit,
        "progress": progress.summary,
        "percent": round(progress.raw_percent, 1),
        "items_total": len(progress.items),
        "items": [
            {
                "id": item.id,
                "title": item.title,
                "url": ctx.absolute(item.url),
                "date": item.date.isoformat() if item.date else None,
                **({"creator": item.creator} if item.creator else {}),
                **({"value": item.detail} if item.detail else {}),
            }
            for item in items
        ],
    }


@tool(
    name="list_goals",
    title="List goals with progress",
    description=(
        "Goals with how far along each one is, and what counted towards it. mode is linked_posts "
        "(posts with a tag, or picked), post_kinds (all posts of some kinds), items (added with "
        "add_goal_item; each has an id), or strava_best (best single activity). At most "
        f"{MAX_POSTS} posts are listed per goal; items_total is the full count. percent can pass 100."
    ),
    input_schema={
        "type": "object",
        "properties": {"include_inactive": {"type": "boolean"}},
        "additionalProperties": False,
    },
    scopes=["read", "site"],
    annotations=READ_ONLY,
)
def list_goals(ctx, arguments):
    goals = Goal.objects.all() if arguments.get("include_inactive") else Goal.objects.active()
    rows = [_progress_row(ctx, progress) for progress in progress_for(goals)]
    return {"message": f"{len(rows)} goal(s).", "goals": rows}


def _definition(goal, *, tag, posts, units):
    """The goal's settings the way upsert_goal takes them."""
    target, unit = goal.target, goal.unit
    if goal.mode == Goal.STRAVA_BEST:
        target, unit = target_from_si(goal.target, goal.metric, units)
    return {
        **{field: getattr(goal, field) for field in _PLAIN_FIELDS},
        "slug": goal.slug,
        "target": float(target),
        "unit": unit,
        "year": goal.year,
        "starts_on": goal.starts_on.isoformat() if goal.starts_on else None,
        "ends_on": goal.ends_on.isoformat() if goal.ends_on else None,
        "tag": tag,
        "posts": sorted(post.slug for post in posts),
    }


@tool(
    name="upsert_goal",
    title="Create or update a goal",
    description=(
        "Create or update a goal by slug. Two calls: without confirm_token you get a plan and a "
        "confirm_token and nothing is saved; call again with the same arguments plus confirm_token. "
        "title, mode, and target are required when creating; omitted fields stay as they are. "
        "Set year (default this year), or starts_on and ends_on. For linked_posts pass tag and/or "
        "posts (slugs or URLs, replacing the picked ones); for post_kinds pass kinds; for "
        "strava_best pass metric and optionally activity_types (Strava sport types like Run), with "
        "target in the site's activity units: miles or km, feet or meters, minutes for moving_time. "
        "unit names what is counted, like books. is_active=false hides a goal."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slug": {"type": "string", "minLength": 1},
            "title": {"type": "string", "minLength": 1},
            "note": {"type": "string"},
            "mode": {"type": "string", "enum": [mode for mode, _label in Goal.MODE_CHOICES]},
            "target": {"type": "number"},
            "unit": {"type": "string"},
            "year": {"type": "integer"},
            "starts_on": {"type": "string", "description": "First day, YYYY-MM-DD."},
            "ends_on": {"type": "string", "description": "Last day, YYYY-MM-DD."},
            "tag": {"type": ["string", "null"]},
            "posts": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "kinds": {"type": "array", "items": {"type": "string", "enum": [k for k, _label in Post.KIND_CHOICES]}},
            "metric": {"type": "string", "enum": [metric for metric, _label in Goal.METRIC_CHOICES]},
            "activity_types": {"type": "array", "items": {"type": "string"}},
            "order": {"type": "integer"},
            "is_active": {"type": "boolean"},
            "confirm_token": {"type": "string"},
        },
        "required": ["slug"],
        "additionalProperties": False,
    },
    scopes=["site"],
    annotations=DESTRUCTIVE,
)
def upsert_goal(ctx, arguments):
    units = stats.activity_units()
    goal = Goal.objects.select_related("tag").filter(slug=arguments["slug"]).first()
    before, posts = None, []
    if goal is None:
        missing = [key for key in ("title", "mode", "target") if key not in arguments]
        if missing:
            raise ToolError(f"{', '.join(missing)} required when creating a goal.")
        goal = Goal(slug=arguments["slug"], year=timezone.localdate().year)
    else:
        posts = list(goal.posts.all())
        before = _definition(goal, tag=goal.tag.tag if goal.tag else None, posts=posts, units=units)

    measured_before = (goal.mode, goal.metric)
    for field in _PLAIN_FIELDS:
        if field in arguments:
            setattr(goal, field, arguments[field])
    if "year" in arguments and ("starts_on" in arguments or "ends_on" in arguments):
        raise ToolError("Set year, or starts_on and ends_on, not both.")
    if "year" in arguments:
        goal.year, goal.starts_on, goal.ends_on = arguments["year"], None, None
    elif "starts_on" in arguments or "ends_on" in arguments:
        goal.year = None
        goal.starts_on = _date(arguments, "starts_on") or goal.starts_on
        goal.ends_on = _date(arguments, "ends_on") or goal.ends_on
    if "target" in arguments:
        goal.target = Decimal(str(arguments["target"]))
        if goal.mode == Goal.STRAVA_BEST and goal.metric:
            goal.target = target_to_si(goal.target, goal.metric, units)
    elif (goal.mode, goal.metric) != measured_before and Goal.STRAVA_BEST in (goal.mode, measured_before[0]):
        raise ToolError("Pass target too: its unit changes with mode and metric.")

    tag = before["tag"] if before else None
    if "tag" in arguments:
        tag = slugify(arguments["tag"] or "") or None
    if "posts" in arguments:
        try:
            posts = find_posts(arguments["posts"])
        except ValidationError as exc:
            raise ToolError(" ".join(exc.messages)) from None
    _clean(goal)

    after = _definition(goal, tag=tag, posts=posts, units=units)
    changed = [key for key in after if before is None or before[key] != after[key]]
    if not changed:
        return {"message": f"Nothing would change. Goal {goal.slug} already matches.", "goal": after}
    if not check_confirm_token(ctx, "upsert_goal", arguments):
        action = "create" if before is None else "update"
        return {
            "message": (
                f"Nothing changed yet. This would {action} goal {goal.slug} ({', '.join(changed)}). "
                "To go ahead, call upsert_goal again with confirm_token."
            ),
            "plan": {"action": action, "changed": changed, "before": before, "after": after},
            "confirm_token": make_confirm_token(ctx, "upsert_goal", arguments),
        }

    with transaction.atomic():
        goal.tag = Tag.objects.get_or_create(tag=tag)[0] if tag else None
        goal.save()
        goal.posts.set(posts)
    return {
        "message": f"{'Created' if before is None else 'Updated'} goal {goal.slug}.",
        "goal": _progress_row(ctx, goal.progress()),
    }


@tool(
    name="add_goal_item",
    title="Add an item to a goal",
    description=(
        "Add one thing to a goal whose mode is items, like a book finished. Applies on the first "
        "call; each item adds one to the goal's progress. remove_goal_item takes it back."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "description": "The goal's slug."},
            "title": {"type": "string", "minLength": 1},
            "creator": {"type": "string", "description": "Author, director, artist."},
            "date": {"type": "string", "description": "YYYY-MM-DD. Left empty when omitted."},
            "url": {"type": "string"},
        },
        "required": ["goal", "title"],
        "additionalProperties": False,
    },
    scopes=["site"],
    annotations=WRITE,
)
def add_goal_item(ctx, arguments):
    goal = _get_goal(arguments["goal"])
    if goal.mode != Goal.ITEMS:
        raise ToolError(f"Goal {goal.slug} counts by {goal.mode}, not by items added by hand.")
    item = GoalItem(
        goal=goal,
        title=arguments["title"].strip(),
        creator=arguments.get("creator", ""),
        date=_date(arguments, "date"),
        url=arguments.get("url", ""),
    )
    _clean(item)
    item.save()
    return {
        "message": f"Added {item.title!r} to {goal.title} (item {item.pk}).",
        "item_id": item.pk,
        "goal": _progress_row(ctx, goal.progress()),
    }


@tool(
    name="remove_goal_item",
    title="Remove an item from a goal",
    description=(
        "Delete an item from a goal. Two calls: the first returns what would go and a confirm_token; "
        "call again with the same arguments plus confirm_token. list_goals gives item ids."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "description": "The goal's slug."},
            "item_id": {"type": "integer"},
            "confirm_token": {"type": "string"},
        },
        "required": ["goal", "item_id"],
        "additionalProperties": False,
    },
    scopes=["site"],
    annotations=DESTRUCTIVE,
)
def remove_goal_item(ctx, arguments):
    goal = _get_goal(arguments["goal"])
    item = goal.items.filter(pk=arguments["item_id"]).first()
    if item is None:
        raise ToolError(f"Goal {goal.slug} has no item {arguments['item_id']}. list_goals shows item ids.")
    if not check_confirm_token(ctx, "remove_goal_item", arguments):
        return {
            "message": (
                f"Nothing changed yet. This would delete {item.title!r} from {goal.title}. "
                "To go ahead, call remove_goal_item again with confirm_token."
            ),
            "plan": {"action": "delete", "item": {"id": item.pk, "title": item.title, "creator": item.creator}},
            "confirm_token": make_confirm_token(ctx, "remove_goal_item", arguments),
        }
    item.delete()
    return {"message": f"Deleted {item.title!r} from {goal.title}.", "goal": _progress_row(ctx, goal.progress())}
