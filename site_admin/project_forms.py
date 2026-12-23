from django import forms
from django.core.files.base import ContentFile
from django.core.validators import FileExtensionValidator

from collectors.forge.api import MAX_LOGO_BYTES
from collectors.forge.repos import parse_repo
from files.models import File
from projects.models import Project


def set_logo(project, upload, owner):
    """Keep ``upload`` as the project's logo. The old one stays in the media library."""
    alt = f"{project.name} logo"[:255]
    project.logo = File.objects.create(kind=File.IMAGE, file=upload, alt_text=alt, owner=owner)


def logo_from_repo(project, client, owner):
    """Use the logo in the project's repo. False if it has none."""
    found = client.logo(project.repo_name, project.default_branch)
    if found is None:
        return False
    set_logo(project, ContentFile(found[1], name=found[0]), owner)
    return True


class RepoField(forms.CharField):
    """A repo's address, as (forge, owner/name, address)."""

    def to_python(self, value):
        value = super().to_python(value)
        if not value:
            return ("", "", "")
        try:
            return parse_repo(value)
        except ValueError:
            raise forms.ValidationError("That doesn't look like a repo. Paste its address.") from None

    def validate(self, value):
        super().validate(value[2])


class ProjectForm(forms.ModelForm):
    stack_text = forms.CharField(required=False, label="Built with", help_text="Separated by commas.")
    repo = RepoField(
        required=False,
        label="Repository",
        help_text="On GitHub or your Forgejo, its commits and releases show on the project's page.",
    )
    logo_upload = forms.FileField(
        required=False,
        label="Upload a logo",
        help_text="Square works best. SVG, PNG, WebP or JPEG, up to 1 MB.",
        validators=[FileExtensionValidator(["svg", "png", "webp", "jpg", "jpeg"])],
        widget=forms.FileInput(attrs={"accept": ".svg,.png,.webp,.jpg,.jpeg"}),
    )
    remove_logo = forms.BooleanField(required=False, label="Remove the logo")

    class Meta:
        model = Project
        fields = [
            "name", "slug", "family", "status", "description", "color", "started_on", "runs_on", "live_url",
            "related_projects", "default_branch",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "started_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "color": forms.TextInput(attrs={"placeholder": "#d56b30"}),
            "live_url": forms.URLInput(attrs={"placeholder": "https://"}),
            "related_projects": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["related_projects"].queryset = Project.objects.exclude(pk=self.instance.pk)
        self.fields["default_branch"].required = False
        self.fields["stack_text"].initial = ", ".join(self.instance.stack)
        self.fields["repo"].initial = self.instance.repo_url or self.instance.repo_name

    def clean_logo_upload(self):
        upload = self.cleaned_data["logo_upload"]
        if upload and upload.size > MAX_LOGO_BYTES:
            raise forms.ValidationError("This file is larger than 1 MB.")
        return upload

    def clean_default_branch(self):
        return self.cleaned_data["default_branch"] or "main"

    def clean(self):
        cleaned_data = super().clean()
        stack = [item.strip() for item in cleaned_data.get("stack_text", "").split(",")]
        self.instance.stack = [item for item in stack if item]
        try:
            Project._meta.get_field("stack").run_validators(self.instance.stack)
        except forms.ValidationError as exc:
            self.add_error("stack_text", exc)
        if "repo" in cleaned_data and "repo" in self.changed_data:
            before = (self.instance.forge, self.instance.repo_name.lower())
            self.instance.forge, self.instance.repo_name, self.instance.repo_url = cleaned_data["repo"]
            if (self.instance.forge, self.instance.repo_name.lower()) != before:
                self.instance.repo_id = ""  # learned again from the next push
            taken = Project.objects.exclude(pk=self.instance.pk).filter(
                forge=self.instance.forge, repo_name__iexact=self.instance.repo_name
            )
            if self.instance.repo_name and taken.exists():
                self.add_error("repo", f"{taken.first().name} already uses that repository.")
        return cleaned_data

    def save(self, commit=True):
        if upload := self.cleaned_data["logo_upload"]:
            set_logo(self.instance, upload, self.user)
        elif self.cleaned_data["remove_logo"]:
            self.instance.logo = None
        return super().save(commit)


class RepoForm(forms.Form):
    """Start a project from its repo's address."""

    repo = RepoField(label="Repository", widget=forms.TextInput(attrs={"placeholder": "github.com/you/thing"}))

    def clean_repo(self):
        forge, name, url = self.cleaned_data["repo"]
        if not forge:
            raise forms.ValidationError("This site can only read from GitHub or your Forgejo. Add it by hand instead.")
        if there := Project.objects.filter(forge=forge, repo_name__iexact=name).first():
            raise forms.ValidationError(f"{there.name} already uses that repository.")
        return forge, name, url
