"""Shared bookkeeping for collectors: the tasks that turn activity on other
services into posts, commits and responses here."""
from contextlib import contextmanager

from django.db import models
from django.utils import timezone


class CollectorState(models.Model):
    """Where one collector got to and how its last run went."""

    name = models.SlugField(max_length=64, unique=True)
    cursor = models.JSONField(default=dict, blank=True, help_text="Where the next run continues from.")
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="", help_text="Blank once a run succeeds.")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    LABELS = {
        "mastodon": "Mastodon",
        "mastodon-notifications": "Mastodon notifications",
        "mastodon-reactions": "Likes and replies from Mastodon",
        "bluesky": "Bluesky",
        "bluesky-reactions": "Likes and replies from Bluesky",
        "strava": "Strava",
        "github-webhook": "GitHub",
        "forgejo-webhook": "Forgejo",
        "forge-digests": "Weekly digests",
        "forge-history": "Fetching a repo's history",
        "forge-backfill": "The forge backfill",
    }

    @property
    def label(self):
        return self.LABELS.get(self.name, self.name)

    @classmethod
    @contextmanager
    def run(cls, name):
        """Record how a run went: ``with CollectorState.run("mastodon") as state``.

        Changes to ``state.cursor`` are saved only if the block succeeds, so a
        failed run is repeated from the same place. Errors are re-raised. Their
        text is shown in the admin, so it must not contain credentials.
        """
        state, _created = cls.objects.get_or_create(name=name)
        try:
            yield state
        except Exception as exc:
            cls.objects.filter(pk=state.pk).update(
                last_error=f"{type(exc).__name__}: {exc}"[:1000], last_error_at=timezone.now()
            )
            raise
        state.last_success_at = timezone.now()
        state.last_error = ""
        state.save(update_fields=["cursor", "last_success_at", "last_error"])


class HiddenRepo(models.Model):
    """A public project whose repo has turned private on the forge.

    Nothing more is collected for it until the repo is public again. What the
    site already shows stays up until the owner decides.
    """

    project = models.OneToOneField("projects.Project", on_delete=models.CASCADE, related_name="hidden_repo")
    noticed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.project} (repo is private)"


class SkippedWriteUp(models.Model):
    """Busy weeks the owner chose not to write about. See ``collectors.unwritten``."""

    project = models.OneToOneField("projects.Project", on_delete=models.CASCADE, related_name="skipped_write_up")
    through = models.DateField(help_text="The Monday of the last week that was skipped.")

    def __str__(self):
        return f"{self.project} through {self.through}"


class CollectedPost(models.Model):
    """That a collector made a post, kept even after the post is gone.

    See ``collectors.posts`` for the rules this serves.
    """

    source = models.CharField(max_length=16)
    source_id = models.CharField(max_length=255)
    # Null once the post was deleted permanently.
    post = models.OneToOneField(
        "blog.Post", null=True, blank=True, on_delete=models.SET_NULL, related_name="collected"
    )
    fingerprint = models.CharField(max_length=64, blank=True, help_text="Hash of what the collector last wrote.")
    withdrawn = models.BooleanField(default=False, help_text="Deleted because it is gone at the source.")
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "source_id"], name="collectors_unique_collected_post"),
        ]

    def __str__(self):
        return f"{self.source} {self.source_id}"


class ForgeReleaseQuerySet(models.QuerySet):
    def public(self):
        """Versions a public reader may see: those of public projects."""
        return self.filter(project__is_public=True)


class ForgeRelease(models.Model):
    """A version of a project: a release on the forge, or just a version tag.

    There is one per tag. Only releases have a post; a tag gets one if a
    release is made for it later. In a template, ``post.forge_release.tag`` and
    ``.prerelease`` describe a release post's version.
    """

    project = models.ForeignKey("projects.Project", on_delete=models.CASCADE, related_name="releases")
    tag = models.CharField(max_length=255)
    prerelease = models.BooleanField(default=False)
    url = models.URLField(max_length=2000, blank=True)
    released_at = models.DateTimeField(help_text="When it was published, or tagged if there is no release.")
    sha = models.CharField(max_length=64, blank=True, help_text="The tagged commit, if known.")
    tagged_at = models.DateTimeField(null=True, blank=True, help_text="The date of the tagged commit, if known.")
    release_id = models.CharField(max_length=64, blank=True, help_text="Blank for a tag without a release.")
    source_id = models.CharField(max_length=255, blank=True, help_text="The id its post was collected under.")
    post = models.OneToOneField(
        "blog.Post", null=True, blank=True, on_delete=models.SET_NULL, related_name="forge_release"
    )

    objects = ForgeReleaseQuerySet.as_manager()

    class Meta:
        ordering = ["-released_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["project", "tag"], name="collectors_unique_release_tag"),
        ]
        indexes = [models.Index(fields=["project", "-released_at"], name="collectors_release_date")]

    def __str__(self):
        return f"{self.project} {self.tag}"

    @property
    def version(self):
        """The tag without a leading v: "1.2.0" for v1.2.0."""
        return self.tag[1:] if self.tag[:1] in "vV" and self.tag[1:2].isdigit() else self.tag


from .social.models import SocialAuthor, SocialPost, SocialResponse  # noqa: E402,F401  (registers the models)
