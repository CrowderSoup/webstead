from django.conf import settings
from django.db import models

# Never counted as visits: the admin UIs and machine-to-machine endpoints
# that other services call under a tight response-time budget.
EXCLUDED_PATH_PREFIXES = ("/admin", "/analytics", "/mcp", "/strava/webhook")


class VisitQuerySet(models.QuerySet):
    def tracked(self):
        qs = self
        for prefix in EXCLUDED_PATH_PREFIXES:
            qs = qs.exclude(path__startswith=prefix)
        return qs

    def between(self, since, until):
        return self.filter(started_at__date__gte=since, started_at__date__lte=until)

    def humans(self):
        return self.filter(is_suspected_bot=False)


class Visit(models.Model):
    session_key = models.CharField(max_length=40, db_index=True, blank=True, null=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, db_index=True)
    path = models.CharField(max_length=512)
    referrer = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    country = models.CharField(max_length=2, blank=True)
    region = models.CharField(max_length=64, blank=True)
    city = models.CharField(max_length=128, blank=True)
    response_status_code = models.IntegerField(null=True, blank=True)
    user_agent_details = models.JSONField(null=True, blank=True)
    is_suspected_bot = models.BooleanField(default=False, db_index=True)
    suspected_bot_pattern_version = models.PositiveIntegerField(null=True, blank=True)

    objects = VisitQuerySet.as_manager()

    def __str__(self):
        return self.path

    class Meta:
        indexes = [
            models.Index(fields=["path"]),
            models.Index(fields=["session_key", "started_at"]),
        ]


class UserAgentIgnore(models.Model):
    user_agent = models.TextField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.user_agent

    @classmethod
    def ignore(cls, user_agent: str) -> tuple[bool, int]:
        """Stop recording this user agent and delete its visits.

        Returns (newly_ignored, visits_deleted).
        """
        _, created = cls.objects.get_or_create(user_agent=user_agent)
        UserAgentFalsePositive.objects.filter(user_agent=user_agent).delete()
        deleted, _ = Visit.objects.filter(user_agent=user_agent).delete()
        return created, deleted

    @classmethod
    def ignored_among(cls, user_agents) -> set[str]:
        return set(
            cls.objects.filter(user_agent__in=list(user_agents)).values_list("user_agent", flat=True)
        )


class UserAgentBotRule(models.Model):
    pattern = models.TextField(blank=True, default="")
    enabled = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User agent bot rule"
        verbose_name_plural = "User agent bot rule"

    def save(self, *args, **kwargs):
        if self.pk:
            previous = (
                UserAgentBotRule.objects.filter(pk=self.pk)
                .values("pattern", "enabled", "version")
                .first()
            )
            if previous and (
                previous["pattern"] != self.pattern
                or previous["enabled"] != self.enabled
            ):
                self.version = previous["version"] + 1
        super().save(*args, **kwargs)

    @classmethod
    def get_current(cls):
        """The one rule row, or an unsaved disabled rule if none was saved yet."""
        return cls.objects.order_by("id").first() or cls()


class UserAgentFalsePositive(models.Model):
    user_agent = models.TextField(unique=True)
    note = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("user_agent", "id")

    def __str__(self):
        return self.user_agent
