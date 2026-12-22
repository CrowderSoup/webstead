from urllib.parse import urlparse

from django import forms
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory
from django.utils import timezone
from django.utils.text import slugify

from blog.models import Post, Tag
from strava_integration import stats
from strava_integration.models import SPORT_TYPES

from .models import Goal, GoalItem
from .progress import target_from_si, target_to_si

_INPUT_CLASS = (
    "mt-1 w-full rounded-2xl border border-(--admin-border) bg-white px-3 py-2 text-sm shadow-xs "
    "focus:border-(--admin-accent) focus:ring-(--admin-accent)"
)
_CHECKBOX_CLASS = "h-4 w-4 rounded border-(--admin-border) text-(--admin-accent) focus:ring-(--admin-accent)"


def _style(fields):
    for field in fields.values():
        checkbox = isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple))
        field.widget.attrs.setdefault("class", _CHECKBOX_CLASS if checkbox else _INPUT_CLASS)


def _date_input():
    return forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


class GoalForm(forms.ModelForm):
    kinds = forms.MultipleChoiceField(
        required=False, choices=Post.KIND_CHOICES, widget=forms.CheckboxSelectMultiple, label="Kinds of post"
    )
    tag_text = forms.CharField(
        required=False,
        max_length=64,
        label="Tag",
        help_text="Live posts with this tag count when they were published in the goal's period.",
    )
    posts_text = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
        label="Picked posts",
        help_text="Post URLs or slugs, one per line. These count whatever their date.",
    )
    activity_types = forms.CharField(
        required=False,
        label="Activity types",
        help_text="Strava sport types separated by commas, like Run, TrailRun. Blank means any.",
    )

    class Meta:
        model = Goal
        fields = [
            "title", "slug", "note", "mode", "target", "unit", "year", "starts_on", "ends_on",
            "kinds", "metric", "activity_types", "order", "is_active",
        ]
        widgets = {
            "note": forms.Textarea(attrs={"rows": 3}),
            "starts_on": _date_input(),
            "ends_on": _date_input(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        goal = self.instance
        self.units = stats.activity_units()
        self.fields["activity_types"].widget.attrs["list"] = "sport-type-options"
        self.fields["target"].help_text = (
            f"For a Strava goal: {'km' if self.units == 'metric' else 'miles'} for distance, minutes for moving time, "
            f"{'meters' if self.units == 'metric' else 'feet'} for elevation."
        )
        self.initial["activity_types"] = ", ".join(goal.activity_types)
        if goal.pk:
            if goal.tag:
                self.initial["tag_text"] = goal.tag.tag
            self.initial["posts_text"] = "\n".join(goal.posts.values_list("slug", flat=True))
            if goal.mode == Goal.STRAVA_BEST:
                self.initial["target"] = target_from_si(goal.target, goal.metric, self.units)[0]
        else:
            self.initial.setdefault("year", timezone.localdate().year)
        _style(self.fields)

    def clean_activity_types(self):
        known = {name.lower(): name for name in SPORT_TYPES}
        types = []
        for part in self.cleaned_data["activity_types"].split(","):
            part = part.strip()
            if not part:
                continue
            if part.lower() not in known:
                raise ValidationError(f"{part} isn't a Strava sport type.")
            types.append(known[part.lower()])
        return list(dict.fromkeys(types))

    def clean_tag_text(self):
        value = self.cleaned_data["tag_text"].strip()
        if value and not slugify(value):
            raise ValidationError("Enter a tag with letters or numbers.")
        return slugify(value)

    def clean_posts_text(self):
        return find_posts(self.cleaned_data["posts_text"].split())

    def clean(self):
        cleaned = super().clean()
        target, metric = cleaned.get("target"), cleaned.get("metric")
        if cleaned.get("mode") == Goal.STRAVA_BEST and target is not None and metric:
            if {"mode", "metric", "target"}.intersection(self.changed_data):
                cleaned["target"] = target_to_si(target, metric, self.units)
            else:
                # The stored value, not one rounded for display.
                cleaned["target"] = Goal.objects.values_list("target", flat=True).get(pk=self.instance.pk)
        return cleaned

    def save(self, commit=True):
        tag = self.cleaned_data["tag_text"]
        self.instance.tag = Tag.objects.get_or_create(tag=tag)[0] if tag else None
        goal = super().save(commit)
        goal.posts.set(self.cleaned_data["posts_text"])
        return goal


def find_posts(references) -> list[Post]:
    """Posts named by slug or URL. Raises ValidationError naming any that don't exist."""
    slugs = {ref: urlparse(ref).path.rstrip("/").rsplit("/", 1)[-1] for ref in references}
    posts = {post.slug: post for post in Post.objects.filter(slug__in=slugs.values())}
    missing = [ref for ref, slug in slugs.items() if slug not in posts]
    if missing:
        raise ValidationError(f"No post found for: {', '.join(missing)}")
    return list(posts.values())


class GoalItemForm(forms.ModelForm):
    class Meta:
        model = GoalItem
        fields = ["title", "creator", "date", "url"]
        widgets = {"date": _date_input(), "url": forms.URLInput(attrs={"placeholder": "https://"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self.fields)


GoalItemFormSet = inlineformset_factory(Goal, GoalItem, form=GoalItemForm, extra=3, can_delete=True)
