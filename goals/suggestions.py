"""Posts that might count towards a goal whose posts are picked one by one."""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from blog.models import Post
from strava_integration import stats

from .models import Goal

LOOK_BACK_DAYS = 30
AT_MOST = 3


def might_count(progress) -> list[Post]:
    """Recent live posts that sound like the goal: a "hikes" goal gets posts with
    "hike" in the title or a tag, and Strava hikes. Newest first."""
    goal = progress.goal
    word = (goal.unit or goal.title).lower().split()[-1:]
    word = word[0].removesuffix("s") if word else ""
    today = timezone.localdate()
    if goal.mode != Goal.LINKED_POSTS or len(word) < 3 or not goal.start <= today <= goal.end:
        return []
    since = max(goal.start, today - timedelta(days=LOOK_BACK_DAYS))
    return list(
        Post.objects.live()
        .filter(
            Q(title__icontains=word) | Q(tags__tag__icontains=word) | Q(strava_activity__activity_type__iexact=word),
            published_on__gte=stats.day_start(since),
        )
        .exclude(pk__in=[item.id for item in progress.items])
        .exclude(pk__in=goal.declined.values("pk"))
        .distinct()
        .order_by("-published_on")[:AT_MOST]
    )
