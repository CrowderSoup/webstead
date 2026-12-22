"""Projects and the commits collected for them.

A project is private until someone makes it public. Anything the public can
reach (pages, feeds, the sitemap, error messages) must start from
``Project.objects.public()`` or ``ForgeCommit.objects.public()``.
"""
from html import unescape

import markdown

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.text import Truncator, slugify

SUBJECT_MAX_LENGTH = 255


def validate_stack(value):
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValidationError("Stack must be a list of short names.")
    if len(value) > 20 or any(len(item) > 40 for item in value):
        raise ValidationError("Stack can hold up to 20 names of at most 40 characters each.")


class ProjectQuerySet(models.QuerySet):
    def public(self):
        """The only projects a public reader may name or link to."""
        return self.filter(is_public=True)

    def on_bench(self):
        """The project on the bench, or None. Chain after ``public()`` for public pages."""
        return self.filter(is_on_bench=True).first()

    def match_repo(self, forge, repo_name, repo_id=""):
        """The project a webhook's repo belongs to, or None.

        The forge's own repo id survives renames, so it wins over the name. A
        match by name learns the id, and a match by id learns the new name. A
        name whose project already has a different id is another repo that
        reused an old name, so it doesn't match.
        """
        repo_id = str(repo_id or "")
        repos = self.filter(forge=forge)
        project = repos.filter(repo_id=repo_id).first() if repo_id else None
        if project is None:
            project = repos.filter(repo_name__iexact=repo_name).first() if repo_name else None
            if project is None or (repo_id and project.repo_id):
                return None
        changed = []
        if repo_id and not project.repo_id:
            project.repo_id = repo_id
            changed.append("repo_id")
        if repo_name and project.repo_name != repo_name:
            taken = repos.exclude(pk=project.pk).filter(repo_name__iexact=repo_name).exists()
            if not taken:
                project.repo_name = repo_name
                changed.append("repo_name")
        if changed:
            project.save(update_fields=[*changed, "updated_at"])
        return project


class Project(models.Model):
    class Family(models.TextChoices):
        VSUITE = "vsuite", "vSuite"
        INDIEWEB = "indieweb", "IndieWeb"
        HARDWARE = "hardware", "Hardware"
        GAMES = "games", "Games"
        DOTFILES = "dotfiles", "Dotfiles"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        MAINTAINED = "maintained", "Maintained"
        PAUSED = "paused", "Paused"
        RETIRED = "retired", "Retired"

    class Forge(models.TextChoices):
        GITHUB = "github", "GitHub"
        FORGEJO = "forgejo", "Forgejo"

    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    family = models.CharField(max_length=16, choices=Family.choices, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    is_public = models.BooleanField(
        "Public",
        default=False,
        help_text="Private projects are never named or linked on the public site.",
    )
    description = models.TextField(blank=True, help_text="Markdown.")
    stack = models.JSONField(default=list, blank=True, validators=[validate_stack])
    color = models.CharField(
        max_length=7,
        blank=True,
        validators=[RegexValidator(r"^#[0-9a-fA-F]{6}\Z", "Use a hex color like #d56b30.")],
    )
    featured = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0, help_text="Lower numbers come first.")
    started_on = models.DateField(null=True, blank=True)
    runs_on = models.CharField(max_length=255, blank=True, help_text="Where it runs, e.g. a Raspberry Pi 5.")
    live_url = models.URLField(max_length=2000, blank=True)
    related_projects = models.ManyToManyField("self", blank=True)

    repo_url = models.URLField(max_length=2000, blank=True)
    default_branch = models.CharField(max_length=255, default="main")
    forge = models.CharField(max_length=16, choices=Forge.choices, blank=True)
    repo_name = models.CharField(
        "Repository",
        max_length=255,
        blank=True,
        validators=[RegexValidator(r"^[\w.-]+/[\w.-]+\Z", "Use owner/name.")],
        help_text="owner/name on the forge. Webhooks are matched to the project with this.",
    )
    repo_id = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        help_text="The forge's own id for the repo, learned from its first webhook. It survives renames.",
    )

    is_on_bench = models.BooleanField(default=False, editable=False)
    bench_blurb = models.CharField(max_length=500, blank=True, help_text="What you're doing on it right now.")
    bench_target = models.CharField(max_length=255, blank=True, help_text="What done looks like, e.g. v1.0.")
    vtodo_project_id = models.CharField("vTodo project id", max_length=64, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProjectQuerySet.as_manager()

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_on_bench"],
                condition=Q(is_on_bench=True),
                name="projects_one_on_bench",
            ),
            # Forges treat owner/name as case-insensitive.
            models.UniqueConstraint(
                "forge",
                Lower("repo_name"),
                condition=~Q(repo_name=""),
                name="projects_unique_repo_name",
                violation_error_message="Another project already uses that repository.",
            ),
            models.UniqueConstraint(
                fields=["forge", "repo_id"],
                condition=~Q(repo_id=""),
                name="projects_unique_repo_id",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        if bool(self.forge) != bool(self.repo_name):
            raise ValidationError("Set both the forge and the repository, or neither.")

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = self._unique_slug()
        super().save(*args, **kwargs)

    def _unique_slug(self):
        base = slugify(self.name)[:240].strip("-") or "project"
        slug = base
        suffix = 2
        while Project.objects.exclude(pk=self.pk).filter(slug=slug).exists():
            slug = f"{base}-{suffix}"
            suffix += 1
        return slug

    def get_absolute_url(self):
        """Its public page, on themes that have one."""
        return reverse("project", kwargs={"slug": self.slug})

    def html(self):
        return mark_safe(markdown.Markdown(extensions=["fenced_code"]).convert(self.description))

    def summary(self):
        """The description as at most 200 characters of plain text."""
        return Truncator(unescape(strip_tags(self.html())).strip()).chars(200, truncate="…")

    def public_related(self):
        """Related projects a public page may show."""
        return self.related_projects.public()

    def put_on_bench(self):
        """Put this project on the bench. Returns the one it replaced, or None."""
        with transaction.atomic():
            # Lock every project so two swaps at once take turns.
            projects = list(Project.objects.select_for_update().order_by("pk"))
            previous = next((p for p in projects if p.is_on_bench and p.pk != self.pk), None)
            Project.objects.filter(is_on_bench=True).exclude(pk=self.pk).update(is_on_bench=False)
            self.is_on_bench = True
            self.save(update_fields=["is_on_bench", "updated_at"])
        return previous

    def take_off_bench(self):
        self.is_on_bench = False
        self.save(update_fields=["is_on_bench", "updated_at"])


class ForgeCommitQuerySet(models.QuerySet):
    def public(self):
        """Commits a public reader may see: those of public projects."""
        return self.filter(project__is_public=True)

    def dated(self):
        """Without commits from the future (a wrong clock), or one would stay the latest for good."""
        return self.filter(authored_at__lte=timezone.now())


class ForgeCommit(models.Model):
    """One commit on a project's default branch.

    ``bulk_create`` skips ``save()``, so callers that use it pass the message
    through ``subject_line`` themselves.
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="commits")
    sha = models.CharField(max_length=64)
    subject = models.CharField(max_length=SUBJECT_MAX_LENGTH, blank=True)
    authored_at = models.DateTimeField()
    url = models.URLField(max_length=2000, blank=True)

    objects = ForgeCommitQuerySet.as_manager()

    class Meta:
        ordering = ["-authored_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["project", "sha"], name="projects_unique_commit"),
        ]
        indexes = [
            models.Index(fields=["-authored_at"], name="projects_commit_date"),
            models.Index(fields=["project", "-authored_at"], name="projects_commit_project_date"),
        ]

    def __str__(self):
        return f"{self.sha[:7]} {self.subject}"

    @staticmethod
    def subject_line(message):
        """The first line of a commit message, cut to fit ``subject``."""
        lines = (message or "").strip().splitlines()
        return lines[0].strip()[:SUBJECT_MAX_LENGTH] if lines else ""

    def save(self, *args, **kwargs):
        self.subject = self.subject_line(self.subject)
        super().save(*args, **kwargs)
