from django import forms

from core.widgets import EasyMDETextarea
from projects.models import Project

INPUT_CLASS = "mt-1 w-full rounded-2xl border border-(--admin-border) bg-white px-3 py-2 text-sm shadow-xs focus:border-(--admin-accent) focus:ring-(--admin-accent)"
CHECKBOX_CLASS = "h-4 w-4 rounded border-(--admin-border) text-(--admin-accent) focus:ring-(--admin-accent)"


class ProjectForm(forms.ModelForm):
    stack_text = forms.CharField(
        required=False, label="Stack", help_text="Short names separated by commas, e.g. Django, Postgres."
    )
    confirm_public = forms.BooleanField(required=False, label="Yes, make this project public")

    class Meta:
        model = Project
        fields = [
            "name",
            "slug",
            "family",
            "status",
            "is_public",
            "description",
            "color",
            "featured",
            "sort_order",
            "started_on",
            "runs_on",
            "live_url",
            "related_projects",
            "repo_url",
            "default_branch",
            "forge",
            "repo_name",
            "bench_blurb",
            "bench_target",
            "vtodo_project_id",
        ]
        widgets = {
            "description": EasyMDETextarea(),
            "started_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "color": forms.TextInput(attrs={"placeholder": "#d56b30"}),
            "repo_name": forms.TextInput(attrs={"placeholder": "owner/name"}),
        }

    # Laid out by site_admin/projects/edit.html; is_public has its own panel there.
    SECTIONS = [
        ("Basics", ["name", "slug", "family", "status", "started_on", "stack_text", "runs_on", "live_url"]),
        ("Repository", ["repo_url", "default_branch", "forge", "repo_name"]),
        ("Display", ["color", "sort_order", "related_projects", "featured"]),
        ("Bench", ["bench_blurb", "bench_target", "vtodo_project_id"]),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.was_public = bool(self.instance.pk and self.instance.is_public)
        self.fields["related_projects"].queryset = Project.objects.exclude(pk=self.instance.pk)
        self.fields["stack_text"].initial = ", ".join(self.instance.stack)
        self.fields["slug"].widget.attrs["data-slug-source"] = "input[name='name']"
        for field in self.fields.values():
            is_checkbox = isinstance(field.widget, forms.CheckboxInput)
            field.widget.attrs.setdefault("class", CHECKBOX_CLASS if is_checkbox else INPUT_CLASS)

    @property
    def sections(self):
        return [(title, [self[name] for name in names]) for title, names in self.SECTIONS]

    @property
    def needs_public_confirmation(self):
        return self.is_bound and self.has_error("is_public", code="confirm")

    def clean(self):
        cleaned_data = super().clean()
        stack = [item.strip() for item in cleaned_data.get("stack_text", "").split(",")]
        self.instance.stack = [item for item in stack if item]
        try:
            Project._meta.get_field("stack").run_validators(self.instance.stack)
        except forms.ValidationError as exc:
            self.add_error("stack_text", exc)
        if cleaned_data.get("is_public") and not self.was_public and not cleaned_data.get("confirm_public"):
            self.add_error(
                "is_public",
                forms.ValidationError("Confirm that this project should be public.", code="confirm"),
            )
        return cleaned_data
