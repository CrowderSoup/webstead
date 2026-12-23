from django import forms
from django.core.validators import FileExtensionValidator

from core.widgets import EasyMDETextarea
from files.models import File
from projects.models import Project

INPUT_CLASS = "mt-1 w-full rounded-2xl border border-(--admin-border) bg-white px-3 py-2 text-sm shadow-xs focus:border-(--admin-accent) focus:ring-(--admin-accent)"
MAX_LOGO_BYTES = 1024 * 1024  # a page shows many at once
CHECKBOX_CLASS = "h-4 w-4 rounded border-(--admin-border) text-(--admin-accent) focus:ring-(--admin-accent)"


class ProjectForm(forms.ModelForm):
    stack_text = forms.CharField(
        required=False, label="Stack", help_text="Short names separated by commas, e.g. Django, Postgres."
    )
    logo_upload = forms.FileField(
        required=False,
        label="Upload a logo",
        help_text="Square works best. SVG, PNG, WebP or JPEG, up to 1 MB.",
        validators=[FileExtensionValidator(["svg", "png", "webp", "jpg", "jpeg"])],
        widget=forms.FileInput(attrs={"accept": ".svg,.png,.webp,.jpg,.jpeg"}),
    )
    remove_logo = forms.BooleanField(required=False, label="Remove the logo")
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
        ]
        widgets = {
            "description": EasyMDETextarea(),
            "started_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "color": forms.TextInput(attrs={"placeholder": "#d56b30"}),
            "repo_name": forms.TextInput(attrs={"placeholder": "owner/name"}),
        }

    # Laid out by site_admin/projects/edit.html; is_public and the logo have their own panels there.
    SECTIONS = [
        ("Basics", ["name", "slug", "family", "status", "started_on", "stack_text", "runs_on", "live_url"]),
        ("Repository", ["repo_url", "default_branch", "forge", "repo_name"]),
        ("Display", ["color", "sort_order", "related_projects", "featured"]),
    ]

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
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

    def clean_logo_upload(self):
        upload = self.cleaned_data["logo_upload"]
        if upload and upload.size > MAX_LOGO_BYTES:
            raise forms.ValidationError("This file is larger than 1 MB.")
        return upload

    def save(self, commit=True):
        # A replaced or removed logo stays in the media library.
        if upload := self.cleaned_data["logo_upload"]:
            alt = f"{self.instance.name} logo"[:255]
            self.instance.logo = File.objects.create(kind=File.IMAGE, file=upload, alt_text=alt, owner=self.user)
        elif self.cleaned_data["remove_logo"]:
            self.instance.logo = None
        return super().save(commit)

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
