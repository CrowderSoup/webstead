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


from .social.models import SocialAuthor, SocialPost, SocialResponse  # noqa: E402,F401  (registers the models)
