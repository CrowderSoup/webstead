from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from blog.models import Post, Tag
from strava_integration.models import SPORT_TYPES


class GoalQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def current(self):
        """What the site shows: goals that have begun, and only the newest year's.

        Next year's goals can be set up early, and take over on January 1.
        """
        today = timezone.localdate()
        begun = self.active().filter(Q(year__lte=today.year) | Q(starts_on__lte=today))
        newest = Goal.objects.active().filter(year__lte=today.year).order_by("-year").values("year")[:1]
        return begun.filter(Q(year=None) | Q(year=newest))


class Goal(models.Model):
    """Something to reach in a year or between two dates.

    ``mode`` says what is counted; ``goals.progress`` does the counting.
    """

    LINKED_POSTS = "linked_posts"
    POST_KINDS = "post_kinds"
    ITEMS = "items"
    STRAVA_BEST = "strava_best"
    MODE_CHOICES = [
        (LINKED_POSTS, "Posts you pick"),
        (POST_KINDS, "Every post of a kind"),
        (ITEMS, "Things you log"),
        (STRAVA_BEST, "Your best on Strava"),
    ]

    DISTANCE = "distance"
    MOVING_TIME = "moving_time"
    ELEVATION = "elevation"
    METRIC_CHOICES = [
        (DISTANCE, "Distance"),
        (MOVING_TIME, "Moving time"),
        (ELEVATION, "Elevation gain"),
    ]

    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    note = models.TextField(blank=True, default="")
    mode = models.CharField(max_length=16, choices=MODE_CHOICES, default=ITEMS)
    target = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
        help_text="Meters or seconds for a Strava goal, whatever the site's activity units are.",
    )
    unit = models.CharField(
        max_length=32, blank=True, default="", help_text="What is counted, like books or hikes. Strava goals ignore it."
    )

    year = models.PositiveSmallIntegerField(null=True, blank=True)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)

    # Linked posts
    tag = models.ForeignKey(Tag, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    posts = models.ManyToManyField(Post, blank=True, related_name="goals")
    # Posts the owner said don't count, so the admin stops asking.
    declined = models.ManyToManyField(Post, blank=True, related_name="+")
    # All posts of some kinds
    kinds = models.JSONField(default=list, blank=True)
    # Best Strava activity
    metric = models.CharField(max_length=16, choices=METRIC_CHOICES, blank=True, default="")
    activity_types = models.JSONField(default=list, blank=True, help_text="Strava sport types. Empty means any.")

    order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)

    objects = GoalQuerySet.as_manager()

    class Meta:
        ordering = ["order", "title", "pk"]
        constraints = [
            models.CheckConstraint(
                name="goal_year_or_dates",
                condition=(
                    Q(year__isnull=False, starts_on__isnull=True, ends_on__isnull=True)
                    | Q(
                        year__isnull=True,
                        starts_on__isnull=False,
                        ends_on__isnull=False,
                        ends_on__gte=models.F("starts_on"),
                    )
                ),
                violation_error_message="Set a year, or a start date and an end date that isn't before it.",
            ),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:200].strip("-") or "goal"
            self.slug = base
            suffix = 2
            while Goal.objects.exclude(pk=self.pk).filter(slug=self.slug).exists():
                self.slug = f"{base}-{suffix}"
                suffix += 1
        super().save(*args, **kwargs)

    def clean(self):
        errors = {}
        if self.year is not None and not 1970 <= self.year <= 9998:
            errors["year"] = "Enter a four-digit year."
        kinds = dict(Post.KIND_CHOICES)
        if not isinstance(self.kinds, list) or any(kind not in kinds for kind in self.kinds):
            errors["kinds"] = f"Kinds must be from: {', '.join(kinds)}."
        elif self.mode == self.POST_KINDS and not self.kinds:
            errors["kinds"] = "Pick at least one kind of post to count."
        if not isinstance(self.activity_types, list) or any(t not in SPORT_TYPES for t in self.activity_types):
            errors["activity_types"] = f"Activity types must be from: {', '.join(SPORT_TYPES)}."
        if self.mode == self.STRAVA_BEST and not self.metric:
            errors["metric"] = "Pick what to measure."
        if errors:
            raise ValidationError(errors)

    @property
    def start(self) -> date:
        return date(self.year, 1, 1) if self.year is not None else self.starts_on

    @property
    def end(self) -> date:
        """The last day that counts."""
        return date(self.year, 12, 31) if self.year is not None else self.ends_on

    def progress(self):
        """This goal's GoalProgress. For several goals use progress_for()."""
        from .progress import progress_for

        return progress_for([self])[0]


class GoalItem(models.Model):
    """One thing done towards a goal that counts items, like a book read."""

    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=512)
    creator = models.CharField(max_length=255, blank=True, default="", help_text="Author, director, artist…")
    date = models.DateField(null=True, blank=True)
    url = models.URLField("link", max_length=2000, blank=True, default="")

    class Meta:
        ordering = [models.F("date").desc(nulls_last=True), "-pk"]

    def __str__(self):
        return self.title
